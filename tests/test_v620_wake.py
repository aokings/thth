"""6.2.0 起こし方の柵（`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md` §9 の 15 本）。

口座ごとの 10 分の timer をやめ、毎分の見回り（`thth tick`）が控え（`state/<口座>/next.json`）と起こし札
（`state/_wake/<口座>.<わけ>`）を見て、用のある口座の回（`thth run <口座> --why …`）だけを起こす。
予約の投稿も出す直前に 1 日の上限と連投の柵を通す（口座は止めず、原稿を待たせる）。

番号は設計 §9 の表の番号。
"""
from __future__ import annotations

import datetime
import os
import threading
import time

import pytest

from tests.conftest import FIXED_NOW_JST, make_queue_text, parse_verified, run_git, run_thth, write_queue_file
from tests.test_meta_stage6 import (TH_ACCOUNT, TH_USER, _th_adapter, _th_body, env, th,  # noqa: F401
                                    th_reply)
from thth import (accounts, approval_ledger, cli, collect, core, guard, jst, post_gate, post_jitter,
                  queuefile, systemd_gen, tick, wake, wakeplan, webhook, writeback)
from thth import select as select_mod
from thth.adapters import base

NOW = FIXED_NOW_JST  # 2026-09-09 10:00 JST


class _Media:
    """偽の媒体。出した順に本文を控える。公開の時刻は回の時刻。"""

    def __init__(self, at=NOW, delay=0.0):
        self.calls = []
        self.at = at
        self.delay = delay

    def publish(self, post, *, dry_run=False, on_container_created=None, **_kwargs):
        if self.delay:
            time.sleep(self.delay)
        self.calls.append(post.text)
        return base.PublishResult(post_id=f"8{len(self.calls):06d}", url=None, ts=jst.iso(self.at))

    def fetch_post(self, post_id):
        return {"author_key": "0123456789abcdef"}


def _place(account, name, *, at=None, minutes_ago=5, **fm):
    at = at or NOW - datetime.timedelta(minutes=minutes_ago)
    front = {"account": account["name"], "publish_at": jst.iso(at), "status": "approved", **fm}
    return write_queue_file(account["queue_dir"], name, body=f"## threads\n\n{name} の本文です。\n",
                            fm_overrides=front)


def _status(path):
    return queuefile.parse(path).front_matter.get("status")


def _throw(account, media, at):
    media.at = at
    lines = []
    result = core.throw_once(account["name"], production_flag=True, adapter_factory=lambda *_: media,
                             now=at, log=lines.append)
    return result, lines


def _plan(post_at=None, collect_at=None, looked_at=None, repo_head=None, written_at=None):
    return {"v": 1, "post_at": post_at, "collect_at": collect_at, "looked_at": looked_at,
            "repo_head": repo_head, "written_at": written_at}


# ================================================================== 1. 控えから起こすかを決める

def test_01_控えの時刻と札とrepoの先頭と全件の見直しで起こすかを決める():
    name = "alpha-threads"
    now = NOW.replace(minute=7)
    looked = now - datetime.timedelta(minutes=3)   # 全件の見直しはまだ
    # 控えが無い・読めない → 起こす（起きた回が書き直す）
    assert tick.decide(name, scheduled=True, plan=None, wakes=set(), remote_head=None, now=now) == {"sweep"}
    # 何も来ていなければ起こさない
    quiet = _plan(post_at=now + datetime.timedelta(minutes=5), looked_at=looked, repo_head="a")
    assert tick.decide(name, scheduled=True, plan=quiet, wakes=set(), remote_head="a", now=now) == frozenset()
    # この分の内に出す時刻 → post（`scheduled: false` なら出さない）
    due = _plan(post_at=now + datetime.timedelta(seconds=40), looked_at=looked)
    assert tick.decide(name, scheduled=True, plan=due, wakes=set(), remote_head=None, now=now) == {"post"}
    assert tick.decide(name, scheduled=False, plan=due, wakes=set(), remote_head=None, now=now) == frozenset()
    # 数字の刻み → collect（`scheduled: false` でも採る）
    numbers = _plan(collect_at=now + datetime.timedelta(seconds=10), looked_at=looked)
    assert tick.decide(name, scheduled=False, plan=numbers, wakes=set(), remote_head=None, now=now) == {"collect"}
    # 札 → wake（Webhook の札は webhook も）
    assert tick.decide(name, scheduled=True, plan=quiet, wakes={"webhook"}, remote_head="a", now=now) \
        == {"wake", "webhook"}
    # repo の先頭が動いた → wake
    assert tick.decide(name, scheduled=True, plan=quiet, wakes=set(), remote_head="b", now=now) == {"wake"}
    # 全件の見直し: 15 分空いた → sweep
    old = _plan(looked_at=now - datetime.timedelta(minutes=15))
    assert tick.decide(name, scheduled=True, plan=old, wakes=set(), remote_head=None, now=now) == {"sweep"}
    # 散らした分（口座名の hash）に当たれば 10 分ごとに見直す
    offset = tick.sweep_offset(name)
    at = NOW.replace(minute=offset)
    plan = _plan(looked_at=at - datetime.timedelta(minutes=10))
    assert "sweep" in tick.decide(name, scheduled=True, plan=plan, wakes=set(), remote_head=None, now=at)


def test_01_控えは今より前の時刻を2分後に寄せる_書けば読める(isolated_account):
    name = isolated_account["name"]
    written = wakeplan.write(name, now=NOW, post_at=NOW - datetime.timedelta(minutes=1), post_why="due",
                             collect_at=NOW + datetime.timedelta(hours=1), looked_at=NOW, repo_head="abc")
    assert written["post_why"] == "retry"
    plan = wakeplan.read(name)
    assert plan["post_at"] == NOW + wakeplan.RETRY and plan["collect_at"] == NOW + datetime.timedelta(hours=1)
    # 渡さなかった欄は前のまま
    wakeplan.write(name, now=NOW, post_at=None, post_why="none")
    again = wakeplan.read(name)
    assert again["repo_head"] == "abc" and again["looked_at"] == NOW and again["post_at"] is None


# ================================================================== 2. 秒つきの時刻をその分に起こす

def _name_with_second(second, account="nigamilab-threads"):
    for i in range(5000):
        name = f"s{i:04d}.md"
        if post_jitter.second_of(name, account) == second:
            return name
    raise AssertionError("見つからない")


def test_02_0937_20の原稿は0937に起き_20秒より前は選ばず_10分に丸めない(tmp_path):
    account = "nigamilab-threads"
    cfg = {"media": "threads", "quiet_hours": None, "min_interval_hours": 0, "stale_days": 7, "hashtags": False}
    name = _name_with_second(20, account)
    publish = NOW.replace(hour=9, minute=37)
    path = os.path.join(str(tmp_path), name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(make_queue_text({"publish_at": jst.iso(publish)}, body=f"## threads\n\n{name}\n"))
    files = [parse_verified(path)]

    def select(now):
        return select_mod.select_one(files, account_name=account, account_cfg=cfg, now=now,
                                     last_post_at=None, recent_texts=set())
    early = select(publish)                                   # 09:37:00
    assert early.chosen is None
    assert early.next_at == publish.replace(second=20) and early.next_why == "future"
    assert select(publish.replace(second=20)).chosen is not None
    # 見回りは 09:37 の分に起こす（09:40 まで待たない・09:36 には起こさない）
    plan = _plan(post_at=early.next_at, looked_at=publish - datetime.timedelta(minutes=3))
    assert "post" in tick.decide(account, scheduled=True, plan=plan, wakes=set(), remote_head=None, now=publish)
    before = publish - datetime.timedelta(minutes=1)
    assert "post" not in tick.decide(account, scheduled=True, plan=plan, wakes=set(), remote_head=None, now=before)


# ================================================================== 3. 1 日の上限で待たせる（止めない）

@pytest.fixture
def limited(isolated_account_factory):
    return isolated_account_factory(production=True, min_interval_hours=0, daily_max_posts=1)


def test_03_1日の上限に当たった予約は承認のまま翌日0時へ_口座は止めない(limited):
    first = _place(limited, "a.md", minutes_ago=20)
    second = _place(limited, "b.md", minutes_ago=10)
    media = _Media()
    result, _ = _throw(limited, media, NOW)
    assert result.exit_code == 0 and len(media.calls) == 1 and _status(first) == "posted"
    result, lines = _throw(limited, media, NOW + datetime.timedelta(minutes=1))
    assert result.action == core.GATE_ACTION and result.exit_code == 0
    assert len(media.calls) == 1 and _status(second) == "approved"
    assert guard.stopped(limited["name"]) is None
    assert any("翌日 0 時" in line or "まで待たせます" in line for line in lines)
    cfg = accounts.load_account(limited["name"])
    at, why = core.next_post_plan(limited["name"], cfg, now=NOW + datetime.timedelta(minutes=2))
    assert (at, why) == (datetime.datetime(2026, 9, 10, 0, 0, tzinfo=jst.JST), post_gate.DAILY)
    held = post_gate.visible(accounts.state_dir_for(limited["name"]), now=NOW)
    assert [row["file"] for row in held] == ["b.md"]
    assert post_gate.stuck_row(limited["name"], held)["level"] == "yellow"
    # 待つ間、毎分の回は runs に同じ行を積まない（1 日 1 行）
    _throw(limited, media, NOW + datetime.timedelta(minutes=2))
    state = accounts.state_dir_for(limited["name"])
    runs = "".join(open(os.path.join(state, f), encoding="utf-8").read()
                   for f in os.listdir(state) if f.startswith("runs-"))
    assert runs.count('"post_gate"') == 1
    # 翌日になれば出る
    _throw(limited, media, datetime.datetime(2026, 9, 10, 0, 1, tzinfo=jst.JST))
    assert _status(second) == "posted"


def test_03_関門を外す1行ENABLEDをFalseにすると今までどおり出す(limited, monkeypatch):
    monkeypatch.setattr(post_gate, "ENABLED", False)
    _place(limited, "a.md", minutes_ago=20)
    second = _place(limited, "b.md", minutes_ago=10)
    media = _Media()
    _throw(limited, media, NOW)
    _throw(limited, media, NOW + datetime.timedelta(minutes=1))
    assert len(media.calls) == 2 and _status(second) == "posted"


# ================================================================== 4. 連投の柵で待たせる（止めない）

def test_04_同じ分に4本の予約は3本出して4本目は窓が空くまで待つ_口座は止めない(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=0, max_per_run=4,
                                       burst={"count": 3, "minutes": 10})
    paths = [_place(account, f"p{i}.md", minutes_ago=10 - i) for i in range(4)]
    media = _Media()
    result, _ = _throw(account, media, NOW)
    assert len(media.calls) == 3
    assert [_status(p) for p in paths] == ["posted"] * 3 + ["approved"]
    assert guard.stopped(account["name"]) is None
    cfg = accounts.load_account(account["name"])
    at, why = core.next_post_plan(account["name"], cfg, now=NOW + datetime.timedelta(minutes=1))
    assert why == post_gate.BURST and at == NOW + datetime.timedelta(minutes=10)


# ================================================================== 5. 緊急の札は夜を越えるが上限には掛かる

def test_05_緊急の札は夜でも出るが1日の上限には掛かる(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=0, max_per_run=2,
                                       quiet_hours=["22:00", "07:00"], daily_max_posts=1)
    night = NOW.replace(hour=23)
    first = _place(account, "u1.md", at=night - datetime.timedelta(minutes=10), urgent=True)
    second = _place(account, "u2.md", at=night - datetime.timedelta(minutes=5), urgent=True)
    media = _Media()
    result, _ = _throw(account, media, night)
    assert _status(first) == "posted"                     # 夜を越えた
    assert _status(second) == "approved"                  # 上限で待つ
    assert guard.stopped(account["name"]) is None


# ================================================================== 6. 同時の 2 回でも出るのは 1 本

def test_06_同じ口座の回が2つ同時に起きても出るのは1本(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=0)
    path = _place(account, "one.md")
    media = _Media(delay=0.5)
    results = []

    def go():
        results.append(core.throw_once(account["name"], production_flag=True,
                                       adapter_factory=lambda *_: media, now=NOW, log=lambda _l: None))
    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(media.calls) == 1 and _status(path) == "posted"


# ================================================================== 7. Webhook → 札 → 台帳に写す

def test_07_常駐がWebhookの行を落とすと札ができ_札の回が返信を台帳に写す(th, monkeypatch):
    from thth import replies, sent as sent_mod
    now = jst.parse("2026-10-30T12:00:00+09:00")
    sent_mod.write(accounts.state_dir_for(TH_ACCOUNT), post_id="1789", text="お知らせ", body_hash="0" * 64,
                   sent_at=jst.iso(now - datetime.timedelta(hours=30)))
    th["worker"].add("threads", TH_USER, "replies", th_reply(1))
    webhook.pull_once()
    assert wake.peek() == {TH_ACCOUNT: {"webhook"}}
    # 同じ行がもう一度来ても（新しい行が無ければ）札は置き直さない
    wake.take()
    webhook.pull_once()
    assert wake.peek() == {}
    adapter = _th_adapter()

    def never(*_a, **_k):
        raise AssertionError("Webhook の回は刻みも取り直しもしない")
    monkeypatch.setattr(adapter, "fetch_post", _th_body, raising=False)
    for name in ("conversation", "insights", "account_insights", "recent_posts", "mentions"):
        monkeypatch.setattr(adapter, name, never, raising=False)
    adapter._thth_account_bound = None
    collect.collect_once(TH_ACCOUNT, adapter=adapter, now=now, mode=collect.MODE_WEBHOOK)
    assert [r["reply_id"] for r in replies.load(TH_ACCOUNT)["replies"]] == ["17901"]


# ================================================================== 8. 書く道が札を置く

def test_08_管理しているrepoにcommitすると札_回の中では置かない(isolated_account):
    name = isolated_account["name"]
    repo = isolated_account["repo_dir"]
    for i, quiet in enumerate((False, True)):
        rel = f"docs/note{i}.md"
        with open(os.path.join(repo, rel), "w", encoding="utf-8") as f:
            f.write("x\n")
        wake.take()
        if quiet:
            with wake.suppressed():
                ok, _err = writeback.commit_local(repo, rel_path=rel, message="test")
            assert ok and wake.peek() == {}
        else:
            ok, _err = writeback.commit_local(repo, rel_path=rel, message="test")
            assert ok and wake.peek() == {name: {"write"}}


def test_08_承認の台帳を書くと札(isolated_account):
    name = isolated_account["name"]
    path = _place(isolated_account, "led.md", status="draft")
    wake.take()
    approval_ledger.record([{"account": name, "file": approval_ledger.rel_key(path, isolated_account["repo_dir"]),
                             "state": approval_ledger.APPROVED, "fields": {}, "via": "cli",
                             "repo": isolated_account["repo_dir"]}])
    assert wake.peek() == {name: {"write"}}


def test_08_止めた口座を戻すと札(isolated_account):
    name = isolated_account["name"]
    from thth import publish_hold
    publish_hold.hold(name, publish_hold.X_NOT_PERMITTED)
    wake.take()
    assert publish_hold.release(name, by="masaru") is True
    assert wake.peek() == {name: {"resume"}}


# ================================================================== 9. 次に出せる時刻のわけ

def test_09_選ぶ所が次に出せる時刻とわけを返す(tmp_path):
    account = "nigamilab-threads"
    base_cfg = {"media": "threads", "quiet_hours": ["22:00", "06:00"], "min_interval_hours": 0,
                "stale_days": 7, "hashtags": False}

    def one(publish, now, *, cfg=base_cfg, last=None, second=0):
        name = _name_with_second(second, account)
        path = os.path.join(str(tmp_path), name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(make_queue_text({"publish_at": jst.iso(publish)}, body=f"## threads\n\n{name}\n"))
        return select_mod.select_one([parse_verified(path)], account_name=account, account_cfg=cfg, now=now,
                                     last_post_at=last, recent_texts=set())
    # 時刻前 → その時刻（秒つき）
    later = one(NOW + datetime.timedelta(hours=2), NOW, second=7)
    assert (later.next_at, later.next_why) == (NOW + datetime.timedelta(hours=2, seconds=7), "future")
    # 夜 → 夜明け
    night = NOW.replace(hour=23)
    dark = one(night - datetime.timedelta(minutes=5), night)
    assert dark.chosen is None and dark.next_why == "quiet_hours"
    assert dark.next_at == datetime.datetime(2026, 9, 10, 6, 0, tzinfo=jst.JST)
    # 最短の間隔 → 前の投稿 + 間隔
    spaced = one(NOW - datetime.timedelta(minutes=5), NOW, cfg=dict(base_cfg, min_interval_hours=1),
                 last=NOW - datetime.timedelta(minutes=30))
    assert (spaced.next_at, spaced.next_why) == (NOW + datetime.timedelta(minutes=30), "min_interval")
    # 出せる → 今
    ready = one(NOW - datetime.timedelta(minutes=5), NOW)
    assert ready.chosen is not None and (ready.next_at, ready.next_why) == (NOW, "due")


# ================================================================== 10. 数字は刻みちょうどに取る

def test_10_出て1時間の刻みは投稿の1時間後の分に起こす():
    posted = NOW.replace(minute=3, second=40)
    at = collect._next_mark_at(posted, 0.1, (1, 6, 24), [])
    assert at == posted + datetime.timedelta(hours=1)
    # 記録した刻みは飛ばす
    assert collect._next_mark_at(posted, 1.2, (1, 6, 24), [{"marks": [6]}]) == posted + datetime.timedelta(hours=24)
    # 見回りはその分（60〜61 分の内）に採取の回を起こす
    plan = _plan(collect_at=at, looked_at=at - datetime.timedelta(minutes=3))
    minute = at.replace(second=0)
    assert "collect" in tick.decide("x", scheduled=True, plan=plan, wakes=set(), remote_head=None, now=minute)
    late = (minute + datetime.timedelta(minutes=1)) - posted
    assert datetime.timedelta(minutes=60) <= late <= datetime.timedelta(minutes=62)


# ================================================================== 11. 同じ repo は並べない

class _Proc:
    def __init__(self):
        self.done = False

    def poll(self):
        return 0 if self.done else None


def test_11_同じrepoの口座は1つずつ_違うrepoは並べる():
    procs = {}

    def spawn(entry, whys):
        procs[entry["name"]] = _Proc()
        return procs[entry["name"]]
    runner = tick.Runner(spawn=spawn, clock=lambda: 0.0)
    for name, repo in (("a-threads", "/r/one"), ("a-x", "/r/one"), ("b-threads", "/r/two")):
        runner.offer({"name": name, "ws": "main", "scheduled": True, "repo": repo}, frozenset({"post"}))
    first = [n for n, _w in runner.step()]
    assert sorted(first) == ["a-threads", "b-threads"]
    assert runner.step() == []          # a-threads が居る間は a-x を起こさない
    procs["a-threads"].done = True
    assert [n for n, _w in runner.step()] == ["a-x"]


# ================================================================== 12. 読めない札で落ちない

def test_12_読めない札は退け_見回りは落ちない(isolated_account, monkeypatch):
    os.makedirs(wake.home(), exist_ok=True)
    for bad in ("noext", "x.unknown", "...write"):
        open(os.path.join(wake.home(), bad), "w").close()
    wake.put(isolated_account["name"], wake.MANUAL)
    monkeypatch.setattr(tick, "app_check", lambda *_a, **_k: None)
    monkeypatch.setattr(tick, "remote_head", lambda _repo: None)
    started = []
    runner = tick.Runner(spawn=lambda entry, whys: started.append((entry["name"], whys)) or _DoneProc())
    assert tick.run(runner=runner, sleep=lambda _s: None) == 0
    assert sorted(os.listdir(wake.bad_home())) == ["...write", "noext", "x.unknown"]
    assert os.listdir(wake.home()) == []
    assert started and started[0][0] == isolated_account["name"] and "wake" in started[0][1]
    assert tick.last()["woke"] == 1


class _DoneProc:
    def poll(self):
        return 0


# ================================================================== 13. unit

def test_13_見回りのunitは毎分0秒_口座ごとのtimerは前向きに断る(isolated_account):
    timer = systemd_gen.render_tick_timer()
    assert "OnCalendar=*:*:00" in timer and "AccuracySec=1s" in timer
    refused = run_thth(["systemd", isolated_account["name"]])
    assert refused.returncode == 2 and "thth systemd --tick" in refused.stderr


# ================================================================== 14. 引数なしの run は全部

def test_14_引数なしのrunは更新と投稿と採取の全部_わけつきは要るものだけ(tmp_path, isolated_account_factory,
                                                         monkeypatch):
    token = tmp_path / "account.token"
    token.write_text("{}\n", encoding="utf-8")
    account = isolated_account_factory(token=str(token), production=True)
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)
    called = []
    monkeypatch.setattr(cli.selfupdate_mod, "pull_and_reexec", lambda *_a, **_k: called.append("update"))
    monkeypatch.setattr(cli.core, "throw_once",
                        lambda *_a, **_k: called.append("throw") or core.ThrowResult(0, "production", "skip", "無い"))
    monkeypatch.setattr(cli.collect_mod, "run_collect",
                        lambda *_a, **k: called.append(("collect", k.get("mode"))) or 0)
    cli.main(["run", account["name"]])
    assert called == ["update", "throw", ("collect", collect.MODE_FULL)]
    assert wakeplan.read(account["name"])["looked_at"] is not None
    called.clear()
    cli.main(["run", account["name"], "--why", "collect"])
    assert called == [("collect", collect.MODE_FULL)]
    called.clear()
    cli.main(["run", account["name"], "--why", "webhook"])
    assert called == [("collect", collect.MODE_WEBHOOK)]


# ================================================================== 15. Threads の delete

def test_15_Threadsのdeleteは出て間もない自分の投稿を1回だけ記録_取り下げたものは記録しない(th):
    from thth import recent_gone, sent as sent_mod
    now = jst.parse("2026-10-30T12:00:00+09:00")
    state = accounts.state_dir_for(TH_ACCOUNT)
    for pid in ("1796", "1797"):
        sent_mod.write(state, post_id=pid, text="お知らせ", body_hash="0" * 64,
                       sent_at=jst.iso(now - datetime.timedelta(hours=1)))
    sent_mod.mark_retracted(state, "1797", retracted_at=jst.iso(now), retracted_by="masaru",
                            retract_reason="test")
    for pid in ("1796", "1797"):
        th["worker"].add("threads", TH_USER, "delete", {"id": pid, "deleted_at": "t"})
    webhook.pull_once()
    cfg = accounts.load_account(TH_ACCOUNT)
    assert collect._note_webhook_deletes(TH_ACCOUNT, cfg, now=now, log=lambda _l: None) == ["1796"]
    assert collect._note_webhook_deletes(TH_ACCOUNT, cfg, now=now, log=lambda _l: None) == []
    assert list(recent_gone.read(state)) == ["1796"]


def test_16_予約しない口座は見回りが起こさない(monkeypatch):
    """監査 6.1.2 の危ない 2: `scheduled: false` の口座（店・審査の試し・個人の口座）に自動の採取を始めない。
    口座ごとの timer を置いていたのも予約で出す口座だけだった。1 口座の想定外の例外で全体を落とさない（軽い 10）。"""
    import contextlib
    from thth import accounts, tick
    cfgs = {"on": {"scheduled": True}, "off": {"scheduled": False}, "boom": None}

    def load(name):
        if cfgs[name] is None:
            raise RuntimeError("想定外")
        return cfgs[name]
    monkeypatch.setattr(accounts, "list_workspace_dirs", lambda: ["main"])
    monkeypatch.setattr(accounts, "use_workspace", lambda ws: contextlib.nullcontext())
    monkeypatch.setattr(accounts, "list_account_names", lambda: list(cfgs))
    monkeypatch.setattr(accounts, "load_account", load)
    monkeypatch.setattr(accounts, "repo_state", lambda cfg: "none")
    assert [e["name"] for e in tick.entries()] == ["on"]
