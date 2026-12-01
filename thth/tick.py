"""毎分の見回り `thth tick`（6.1.2・`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md` §5）。

口座ごとの 10 分の timer 21 本（`thth@<口座>.timer`）に替わる、ただ 1 本の起こし役。`thth-tick.timer`（毎分 :00・
`AccuracySec=1s`）か cron の `* * * * * thth tick` で起き、**用のある口座だけ**口座の回（`thth run <口座> --why …`）を
子で走らせる。常駐ではない: 子が居る間だけ居続け、居なくなったら終わる（死んでも固まっても次の分に新しい process が起きる）。

1 回の流れ（§5-2）:

1. 自分の錠を取る（`state/_tick/lock`・待たない。取れなければ終わる）。
2. app の更新を見る（10 分に 1 回・`selfupdate.pull_and_reexec`。進んでいたら新しい版で exec しなおす）。
3. repo の先頭を見る（repo ごとに 2 分に 1 回・`git ls-remote`）。口座の控えの `repo_head` と違えば、その口座を起こす。
   作業木には触らないのでロックは要らない。続けて 3 回見られなければ `state/_tick/last.json` に残す（board が出す）。
4. 起こし札（`thth/wake.py`）を読んで消す。読めない札は `state/_wake_bad/` へ退ける。
5. 口座ごとに起こすかを決める（`plan`）。どれか 1 つでも当たれば起こす: 札がある・控えが無い（読めない・版が違う）・
   repo の先頭が動いた・控えの `post_at` か `collect_at` がこの分の終わりまでに来る・全件の見直しの時刻
   （10 分ごと。分は口座名の hash で散らす・`systemd_gen.offset_minutes`）。`scheduled: false` の口座は出さない。
6. 子で走らせる。同じ repo の口座は 1 つずつ順に（ロック待ちをさせない）。違う repo は並べてよい（同時は 4 つまで）。
   子 1 つの上限は 300 秒（今の service の時間切れと同じ）。
7. 子が居る間は 1 秒ごとに 4〜6 を見直す（台帳と repo の先頭は 1 分ごと・6.2.0）。走っている口座に来た札は捨てず、
   その子が終わったら起こし直す。始まって 10 分たったら新しい子を起こすのをやめ、居る子を待って終わる。起こせずに
   残った札は置き直す（次の分の見回りが拾う）。
8. 起こした回が控えを書き直さなかった口座は、10 分の間は札だけで起こす（`state/_tick/woke.json`・毎分起こさない）。

**出す判断は口座の回がロックの中で今までどおりする**（`core.throw_once`・同じロック・inflight・承認の照合）。
見回りは「いつ起こすか」だけを決める。古い timer と同時に動いても、同じロックと inflight を通る（§6-4）。
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import subprocess
import sys
import time

from . import accounts, jst, wake, wakeplan

# 札から来たわけ（`decide`）。走っている口座に来たら捨てずに、その子のあとで起こす。
CARD_WHYS = frozenset({"wake", "webhook"})

APP_CHECK_EVERY = datetime.timedelta(minutes=10)
REPO_CHECK_EVERY = datetime.timedelta(minutes=2)
REPO_FAILS_STUCK = 3
MAX_CHILDREN = 4
CHILD_TIMEOUT_SECONDS = 300
SPAWN_LIMIT_SECONDS = 600
LOOP_SECONDS = 1
LS_REMOTE_TIMEOUT = 20
# 全件の見直しの分を口座名の hash で散らす（古い timer の起点と同じ計算・`systemd_gen.offset_minutes`）。
SWEEP_MINUTES = 10
# 散らした分に当たらなくても、これだけ空けば見直す（分を取りこぼした・控えの時計がずれた）。
SWEEP_LATE = datetime.timedelta(minutes=15)
# 散らした分に当たっても、これより近ければ見直さない（同じ 10 分の中で 2 度しない）。
SWEEP_MIN_GAP = datetime.timedelta(minutes=5)
# 起こした回が控えを書き直さなかった口座（書けない・落ちた・時間切れ）は、これだけ空くまで時刻のわけで起こし直さない
# （6.2.0・監査 6.1.2 の軽い 9。毎分起こし続けない）。札（新しい合図）は待たせない。口座ごとの timer のころの間と同じ。
UNWRITTEN_BACKOFF = datetime.timedelta(minutes=10)
# 見回りが長引いたとき、台帳と repo の先頭を見直す間（6.2.0・監査 6.1.2 の軽い 8）。repo は `REPO_CHECK_EVERY` で間引く。
REFRESH_SECONDS = 60


def home() -> str:
    return os.path.join(accounts.common_root(), "state", "_tick")


def _read_json(name, default):
    try:
        with open(os.path.join(home(), name), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(name, data) -> None:
    os.makedirs(home(), mode=0o700, exist_ok=True)
    path = os.path.join(home(), name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def last() -> dict | None:
    """最後の見回りの控え（board・doctor が読む）。無ければ None。"""
    data = _read_json("last.json", {})
    return data or None


# --------------------------------------------------------------------------- 起こすかを決める（純粋な関数）

def sweep_offset(name: str) -> int:
    from .systemd_gen import offset_minutes
    return offset_minutes(name, SWEEP_MINUTES)


def sweep_due(name: str, looked_at, now) -> bool:
    """全件の見直しの時刻か。控えに見た時刻が無ければ True。"""
    if looked_at is None:
        return True
    gap = now - looked_at
    if gap >= SWEEP_LATE:
        return True
    return gap >= SWEEP_MIN_GAP and now.minute % SWEEP_MINUTES == sweep_offset(name)


def backing_off(plan, woke_at, now) -> bool:
    """前に起こした回が控えを書き直さなかったので、時刻のわけで起こすのを待つ間か（6.2.0・監査 6.1.2 の軽い 9）。"""
    if woke_at is None or now - woke_at >= UNWRITTEN_BACKOFF:
        return False
    written = plan.get("written_at") if plan else None
    return written is None or written < woke_at


def decide(name: str, *, scheduled: bool, plan, wakes, remote_head, now, woke_at=None) -> frozenset:
    """1 口座を起こすわけ（空なら起こさない）。

    `plan` は控え（`wakeplan.read` の値・None は無い／読めない）、`wakes` は札のわけ、`remote_head` は repo の先頭
    （見ていなければ None）。比べるのは**この分の終わりまで**（09:37:20 の目安は 09:37 の見回りで起こす。10 分に丸めない）。
    `woke_at` は見回りが最後にこの口座を起こした時刻（`state/_tick/woke.json`）。その回が控えを書き直さなかったなら、
    `UNWRITTEN_BACKOFF` の間は札だけで起こす（控えが書けない口座を毎分起こし続けない）。
    """
    whys = set()
    end = now.replace(second=59, microsecond=999999)
    if wakes:
        whys.add("wake")
        if wake.WEBHOOK in wakes:
            whys.add("webhook")
    if backing_off(plan, woke_at, now):
        return frozenset(whys)
    if plan is None:
        whys.add("sweep")
        return frozenset(whys)
    if remote_head is not None and plan.get("repo_head") and remote_head != plan.get("repo_head"):
        whys.add("wake")
    if scheduled and plan.get("post_at") is not None and plan["post_at"] <= end:
        whys.add("post")
    if plan.get("collect_at") is not None and plan["collect_at"] <= end:
        whys.add("collect")
    if sweep_due(name, plan.get("looked_at"), now):
        whys.add("sweep")
    if not scheduled:
        whys.discard("post")
    return frozenset(whys)


# --------------------------------------------------------------------------- 口座と repo を読む

def entries() -> list:
    """全部の括りの口座: `{"name", "ws", "scheduled", "repo"}`。読めない台帳は起こす（控えが無いのと同じ扱い）。"""
    out = []
    for ws in accounts.list_workspace_dirs():
        try:
            with accounts.use_workspace(ws):
                names = accounts.list_account_names()
                for name in names:
                    try:
                        cfg = accounts.load_account(name)
                        # 予約で出す口座（`scheduled: true`）だけを回す。口座ごとの timer を置いていたのもこの口座だけで、
                        # `scheduled: false` の口座（店・審査の試し・持ち主の個人の口座など）に自動の採取を始めない
                        # （監査 6.1.2 の危ない 2・今の動きを変えない）。
                        if not cfg.get("scheduled", True):
                            continue
                        repo = None
                        if accounts.repo_state(cfg) == accounts.REPO_OK:
                            repo = os.path.realpath(accounts.resolved_repo_dir(cfg))
                    except Exception:  # noqa: BLE001 — 1 口座の想定外で見回り全体を落とさない（監査 6.1.2 の軽い 10）
                        continue  # 退出中・止めた・壊れた台帳は起こさない（回が断るだけ）
                    out.append({"name": name, "ws": ws, "scheduled": True, "repo": repo})
        except accounts.AccountError:
            continue
    return out


def read_plan(entry) -> dict | None:
    with accounts.use_workspace(entry["ws"]):
        return wakeplan.read(entry["name"])


def _git(repo, args, timeout=LS_REMOTE_TIMEOUT):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def remote_head(repo: str) -> str | None:
    """repo の上流の枝の先頭（`git ls-remote`・作業木に触らない）。見られなければ None。"""
    try:
        upstream = _git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=10)
        if upstream.returncode != 0 or "/" not in upstream.stdout.strip():
            return None
        remote, branch = upstream.stdout.strip().split("/", 1)
        got = _git(repo, ["ls-remote", remote, f"refs/heads/{branch}"])
    except (OSError, subprocess.SubprocessError):
        return None
    if got.returncode != 0:
        return None
    line = got.stdout.strip().split("\n", 1)[0]
    sha = line.split("\t", 1)[0].strip()
    return sha or None


def check_repos(repos, *, now, persist=True) -> dict:
    """repo ごとに 2 分に 1 回、先頭を見る。`{repo: 先頭}`（この回に見た物だけ）。失敗は数えて控える。"""
    state = _read_json("repos.json", {})
    heads = {}
    for repo in sorted(set(r for r in repos if r)):
        row = state.get(repo) if isinstance(state.get(repo), dict) else {}
        checked = jst.parse(row.get("checked_at")) if isinstance(row.get("checked_at"), str) else None
        if checked is not None and now - checked < REPO_CHECK_EVERY:
            continue
        head = remote_head(repo)
        if head is None:
            row = {"checked_at": jst.iso(now), "head": row.get("head"), "fails": int(row.get("fails") or 0) + 1}
        else:
            row = {"checked_at": jst.iso(now), "head": head, "fails": 0}
            heads[repo] = head
        state[repo] = row
    if persist:
        try:
            _write_json("repos.json", state)
        except OSError:
            pass
    return heads


def repo_failures() -> list:
    """続けて `REPO_FAILS_STUCK` 回以上、先頭を見られなかった repo（board の stuck・読むだけ）。"""
    state = _read_json("repos.json", {})
    return sorted(repo for repo, row in state.items()
                  if isinstance(row, dict) and int(row.get("fails") or 0) >= REPO_FAILS_STUCK)


# --------------------------------------------------------------------------- 子を走らせる

def _child_cmd(name, whys) -> list:
    return [sys.executable, os.path.join(accounts.APP_DIR, "bin", "thth"), "run", name,
            "--why", ",".join(sorted(whys))]


def _spawn(entry, whys):
    env = {**os.environ, accounts.WS_ENV: entry["ws"]}
    env.pop("THTH_WS_FROM_ACCOUNT", None)
    return subprocess.Popen(_child_cmd(entry["name"], whys), env=env)


def app_check(now, *, log) -> None:
    """app の更新を 10 分に 1 回だけ見る（進んでいたら exec しなおす・戻らない）。"""
    data = _read_json("app.json", {})
    at = jst.parse(data.get("checked_at")) if isinstance(data.get("checked_at"), str) else None
    if at is not None and now - at < APP_CHECK_EVERY:
        return
    try:
        _write_json("app.json", {"checked_at": jst.iso(now)})
    except OSError:
        pass
    from . import selfupdate
    stale = selfupdate.pull_and_reexec(sys.argv, log=log)
    if stale:
        print(stale, file=sys.stderr)


class Runner:
    """子の口座の回を、同じ repo は 1 つずつ・同時は `MAX_CHILDREN` まで走らせる。"""

    def __init__(self, *, spawn=_spawn, clock=time.monotonic, max_children=MAX_CHILDREN, now_fn=jst.now_jst):
        self.spawn = spawn
        self.clock = clock
        self.now_fn = now_fn
        self.max_children = max_children
        self.running = {}     # name → (process, entry, started)
        self.queue = []       # (entry, whys)
        self.pending = {}     # 走っている口座に来た札 → (entry, whys)。その子が終わったら並べる（監査 6.1.2 の軽い 7）
        self.started = {}     # この見回りで起こした口座 → 起こした時刻（`may_offer_again`・`woke.json`）

    def busy_repos(self) -> set:
        return {entry["repo"] or entry["name"] for _p, entry, _s in self.running.values()}

    def offer(self, entry, whys) -> None:
        name = entry["name"]
        if name in self.running:
            # 走っている口座への札は捨てない（6.2.0・監査 6.1.2 の軽い 7）: その子が札より前に台帳を読み終えていると、
            # Webhook の行は全件の見直しまで最長 10 分待つ。子が終わったら札のわけでもう一度起こす。
            if whys & CARD_WHYS:
                before = self.pending.get(name)
                self.pending[name] = (entry, frozenset(whys | (before[1] if before else frozenset())))
            return
        for i, (queued, queued_whys) in enumerate(self.queue):
            if queued["name"] == name:
                self.queue[i] = (queued, frozenset(queued_whys | whys))
                return
        self.queue.append((entry, whys))

    def leftover(self) -> dict:
        """起こせずに残った札のわけ `{口座: わけ}`（並び・走っている口座の札）。見回りの終わりに札を置き直す。"""
        out = {}
        for entry, whys in [*self.queue, *self.pending.values()]:
            card = whys & CARD_WHYS
            if card:
                out[entry["name"]] = out.get(entry["name"], frozenset()) | card
        return out

    def step(self, *, may_spawn=True) -> list:
        """終わった子を拾い、空いた所へ並びを出す。起こした `(name, whys)` を返す。"""
        for name, (proc, _entry, started) in list(self.running.items()):
            if proc.poll() is not None:
                del self.running[name]
            elif self.clock() - started > CHILD_TIMEOUT_SECONDS:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                print(f"tick_child_timeout: {name}", file=sys.stderr)
                del self.running[name]
            else:
                continue
            if name in self.pending:
                entry, whys = self.pending.pop(name)
                self.offer(entry, whys)
        launched = []
        if not may_spawn:
            return launched
        rest = []
        for entry, whys in self.queue:
            key = entry["repo"] or entry["name"]
            if len(self.running) >= self.max_children or key in self.busy_repos():
                rest.append((entry, whys))
                continue
            # 起こした時刻は子を起こす前に取る（子が書く控えの `written_at` より必ず前・`backing_off`）。
            self.started[entry["name"]] = self.now_fn()
            self.running[entry["name"]] = (self.spawn(entry, whys), entry, self.clock())
            launched.append((entry["name"], whys))
        self.queue = rest
        return launched


def read_woke() -> dict:
    """見回りが最後に口座を起こした時刻 `{口座: datetime}`（`state/_tick/woke.json`・読めなければ空）。"""
    out = {}
    for name, raw in _read_json("woke.json", {}).items():
        at = jst.parse(raw) if isinstance(raw, str) else None
        if at is not None:
            out[name] = at
    return out


def note_woke(woke: dict, names, at) -> None:
    """起こした口座の時刻を控える（書けなくても見回りは続ける・控えが書けない口座を毎分起こさない柵が緩むだけ）。"""
    if not names:
        return
    for name in names:
        woke[name] = at
    keep = at - UNWRITTEN_BACKOFF * 6
    try:
        _write_json("woke.json", {name: jst.iso(t) for name, t in sorted(woke.items()) if t >= keep})
    except OSError:
        pass


def plan_round(rows, *, now, wakes, heads, woke=None) -> list:
    """`[(entry, whys, plan)]`（起こす口座だけ）。"""
    out = []
    woke = woke or {}
    for entry in rows:
        try:
            plan = read_plan(entry)
        except accounts.AccountError:
            plan = None
        whys = decide(entry["name"], scheduled=entry["scheduled"], plan=plan,
                      wakes=wakes.get(entry["name"]) or set(),
                      remote_head=heads.get(entry["repo"]) if entry["repo"] else None, now=now,
                      woke_at=woke.get(entry["name"]))
        if whys:
            out.append((entry, whys, plan))
    return out


def may_offer_again(name, plan, wakes, started_at, *, moved=False) -> bool:
    """この見回りで一度起こした口座をもう一度起こしてよいか: 新しい札が来た・repo の先頭が動いた・その回が控えを書き直した。

    控えを書けなかった回（`written_at` が古い）は、同じ見回りの中では起こし直さない（毎秒起こし続けない）。
    """
    if wakes.get(name) or moved:
        return True
    if started_at is None:
        return True
    written = plan.get("written_at") if plan else None
    return written is not None and written > started_at


def run(*, dry_run=False, log=print, runner=None, clock=time.monotonic, sleep=time.sleep, now_fn=jst.now_jst) -> int:
    os.makedirs(home(), mode=0o700, exist_ok=True)
    lock_fd = os.open(os.path.join(home(), "lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("tick_busy: 前の見回りがまだ居ます（この分は何もしません）", file=sys.stderr)
            return 0
        now = now_fn()
        started_at = now
        if not dry_run:
            app_check(now, log=log)
        rows = entries()
        heads = check_repos([e["repo"] for e in rows], now=now, persist=not dry_run)
        wakes = wake.peek() if dry_run else wake.take()
        woke_at = read_woke()
        planned = plan_round(rows, now=now, wakes=wakes, heads=heads, woke=woke_at)
        if dry_run:
            out = [{"account": e["name"], "workspace": e["ws"], "why": sorted(w)} for e, w, _p in planned]
            print(json.dumps({"at": jst.iso(now), "wake": out}, ensure_ascii=False, indent=1))
            return 0
        runner = runner or Runner(clock=clock, now_fn=now_fn)
        began = clock()
        refreshed = began
        woke = 0
        for entry, whys, _plan in planned:
            runner.offer(entry, whys)
        while True:
            may_spawn = clock() - began < SPAWN_LIMIT_SECONDS
            launched = runner.step(may_spawn=may_spawn)
            woke += len(launched)
            for name, _w in launched:
                note_woke(woke_at, [name], runner.started.get(name) or now_fn())
            if not runner.running and (not runner.queue or not may_spawn):
                break
            sleep(LOOP_SECONDS)
            if may_spawn:
                # 子が居る間も、札と控えの時刻を見直す（長い公開の間に別の口座の時刻が来ても待たせない）。
                now = now_fn()
                fresh = wake.take()
                heads = {}
                if clock() - refreshed >= REFRESH_SECONDS:
                    # 6.2.0（監査 6.1.2 の軽い 8）: 長引いた見回りでも、台帳（足した・止めた口座）と repo の先頭を見直す。
                    refreshed = clock()
                    rows = entries()
                    heads = check_repos([e["repo"] for e in rows], now=now)
                for entry, whys, plan in plan_round(rows, now=now, wakes=fresh, heads=heads, woke=woke_at):
                    if not may_offer_again(entry["name"], plan, fresh, runner.started.get(entry["name"]),
                                           moved=bool(entry["repo"] and heads.get(entry["repo"]))):
                        continue
                    runner.offer(entry, whys)
        # 起こせずに残った札は置き直す（見回りが 10 分で切り上げた・走っている口座に来た札。次の分の見回りが拾う）。
        for name, card in runner.leftover().items():
            wake.put(name, wake.WEBHOOK if wake.WEBHOOK in card else wake.MANUAL)
        try:
            _write_json("last.json", {"at": jst.iso(now_fn()), "started_at": jst.iso(started_at), "woke": woke,
                                      "repo_failures": repo_failures()})
        except OSError:
            pass
        return 0
    finally:
        os.close(lock_fd)


def command(args) -> int:
    return run(dry_run=bool(getattr(args, "dry_run", False)))


def register(sub) -> None:
    p = sub.add_parser("tick", help="毎分の見回り: 用のある口座だけ口座の回（thth run）を起こす（thth-tick.timer か cron が呼ぶ）")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="どの口座をなぜ起こすかを出すだけ（札を消さない・子を起こさない）")
    p.set_defaults(func=command)
