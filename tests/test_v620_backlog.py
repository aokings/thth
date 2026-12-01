"""6.2.0 の積み残し（監査 6.1.2 の「出したあとでよい」5・6・7・8・9・12、軽い 1・4、監査 6.1.1 の軽い 2、
返信の置き場が `.gitignore` で無視されているときの前向きな断り）の柵。

正本: `docs/監査_6.1.2_2026-12-01.md`・`docs/監査_6.1.1_2026-12-01.md`・
`docs/依頼_music-research_返信の置き場_2026-12-01.md`・`docs/原則_前向きな断り.md`。
"""
from __future__ import annotations

import datetime
import json
import os
import re

import pytest

from tests.conftest import FIXED_NOW_JST, commit_and_push_path, write_queue_file
from thth import accounts, approval, core, jst, post_gate, queuefile, tick, wake
from thth.adapters import base

NOW = FIXED_NOW_JST  # 2026-09-09 10:00 JST


class _Media:
    """偽の媒体。出した順に (本文, 返信先) を控える。"""

    def __init__(self, at=NOW):
        self.calls = []
        self.at = at

    def publish(self, post, *, dry_run=False, on_container_created=None, before_publish=None, **_kwargs):
        if on_container_created:
            on_container_created(f"container-{len(self.calls) + 1}")
        self.calls.append((post.text, post.reply_to))
        return base.PublishResult(post_id=f"9{len(self.calls):06d}", url=None, ts=jst.iso(self.at))

    def fetch_post(self, post_id):
        return {"author_key": "0123456789abcdef"}


def _place(account, name, *, minutes_ago=5, **fm):
    at = NOW - datetime.timedelta(minutes=minutes_ago)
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


# ================================================================== 5. 束が関門で待つ間も投稿と返信を止めない

SEGMENTS = ["束の 1 段目です。", "束の 2 段目です。"]


def _place_bundle(account, name="thread.md", *, minutes_ago=3):
    publish_at = jst.iso(NOW - datetime.timedelta(minutes=minutes_ago))
    until = jst.iso(NOW + datetime.timedelta(hours=1))
    sha = approval.compute_bundle_sha(segments=SEGMENTS, account=account["name"], topic=None,
                                      publish_at=publish_at, continue_until=until)
    body = "\n\n".join(seg if i == 0 else f"<!-- thth: {i + 1}/{len(SEGMENTS)} -->\n\n{seg}"
                       for i, seg in enumerate(SEGMENTS))
    posts = "".join(f"  - index: {i + 1}\n" for i in range(len(SEGMENTS)))
    text = (f"---\nthth: 2\naccount: {account['name']}\npublish_at: {publish_at}\ncontinue_until: {until}\n"
            f"status: approved\napproved_sha: {sha}\napproved_by: テスト\nposts:\n{posts}---\n"
            f"# 経緯\n\nメモ。\n\n## threads\n\n{body}\n")
    path = os.path.join(account["queue_dir"], name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    commit_and_push_path(path, message=f"test: {name}")
    return path


def _gate_always(monkeypatch, *, reason=post_gate.BURST, minutes=7):
    found = {"reason": reason, "next_at": NOW + datetime.timedelta(minutes=minutes), "rule": "post.burst",
             "used": 3, "count": 3}
    monkeypatch.setattr(post_gate, "check", lambda *_a, **_k: dict(found))
    return found


def test_05_束が関門で待つ間も返信はふつうの道で出る(isolated_account_factory, monkeypatch):
    account = isolated_account_factory(production=True, min_interval_hours=0, quiet_hours=None)
    _place_bundle(account)
    reply = _place(account, "r.md", reply_to="17990", minutes_ago=4)
    _gate_always(monkeypatch)
    media = _Media()
    result, lines = _throw(account, media, NOW)
    # 束の根は関門で待つ（出ない）。返信は出る（束の待ちで口座の返信を止めない）。
    assert all(text not in SEGMENTS for text, _to in media.calls)
    assert _status(reply) == "posted"
    assert any("待たせます" in line for line in lines)
    assert result.exit_code == 0


def test_05_束の候補にも関門の明ける時刻を重ねる(isolated_account_factory, monkeypatch):
    account = isolated_account_factory(production=True, min_interval_hours=0, quiet_hours=None)
    _place_bundle(account)
    found = _gate_always(monkeypatch)
    cfg = accounts.load_account(account["name"])
    at, why = core.next_post_plan(account["name"], cfg, now=NOW)
    assert (at, why) == (found["next_at"], post_gate.BURST)


# ================================================================== 6. 1 日の上限の待ちは夜を越えた時刻を言う

def test_06_上限の待ちは夜のある口座では夜明けを言い_0時を過ぎても控えが消えない(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=0, daily_max_posts=1,
                                       quiet_hours=["22:00", "07:00"])
    first = _place(account, "a.md", minutes_ago=20)
    second = _place(account, "b.md", minutes_ago=10)
    media = _Media()
    _throw(account, media, NOW)
    assert _status(first) == "posted"
    result, lines = _throw(account, media, NOW + datetime.timedelta(minutes=1))
    assert result.action == core.GATE_ACTION and _status(second) == "approved"
    dawn = datetime.datetime(2026, 9, 10, 7, 0, tzinfo=jst.JST)
    assert result.next_at == jst.iso(dawn)
    line = next(line for line in lines if "待たせます" in line)
    assert "翌日 0 時に出ます" not in line and jst.iso(dawn) in line
    cfg = accounts.load_account(account["name"])
    assert core.next_post_plan(account["name"], cfg, now=NOW + datetime.timedelta(minutes=2)) \
        == (dawn, post_gate.DAILY)
    state = accounts.state_dir_for(account["name"])
    # 0 時を過ぎても、夜明けまでは board の gate_held に残る（出ていないのに消えない）。
    after_midnight = datetime.datetime(2026, 9, 10, 0, 30, tzinfo=jst.JST)
    assert [row["file"] for row in post_gate.visible(state, now=after_midnight)] == ["b.md"]
    stuck = post_gate.stuck_row(account["name"], post_gate.visible(state, now=NOW))
    assert "翌日 0 時" not in stuck["what"] and "07:00" in stuck["what"]


def test_06_夜の無い口座は今までどおり翌日0時(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=0, daily_max_posts=1, quiet_hours=None)
    _place(account, "a.md", minutes_ago=20)
    _place(account, "b.md", minutes_ago=10)
    media = _Media()
    _throw(account, media, NOW)
    result, _ = _throw(account, media, NOW + datetime.timedelta(minutes=1))
    assert result.next_at == jst.iso(datetime.datetime(2026, 9, 10, 0, 0, tzinfo=jst.JST))


# ================================================================== 7・8・9. 見回り

class _Proc:
    """`polls` 回だけ居続ける偽の子。"""

    def __init__(self, polls=1):
        self.left = polls

    def poll(self):
        if self.left <= 0:
            return 0
        self.left -= 1
        return None


class _Clock:
    def __init__(self, step=1.0):
        self.t = 0.0
        self.step = step

    def __call__(self):
        return self.t


def _quiet_tick(monkeypatch):
    monkeypatch.setattr(tick, "app_check", lambda *_a, **_k: None)
    monkeypatch.setattr(tick, "remote_head", lambda _repo: None)


def test_07_走っている口座に来た札は捨てず_子が終わったら起こし直す(isolated_account, monkeypatch):
    _quiet_tick(monkeypatch)
    name = isolated_account["name"]
    started = []

    def spawn(entry, whys):
        started.append(sorted(whys))
        return _Proc(polls=3 if len(started) == 1 else 0)
    clock = _Clock()

    def sleep(_s):
        clock.t += 1
        if clock.t == 1:
            wake.put(name, wake.WEBHOOK)     # 1 回目の子が走っている間に Webhook の札が来る
    runner = tick.Runner(spawn=spawn, clock=clock)
    assert tick.run(runner=runner, clock=clock, sleep=sleep) == 0
    assert len(started) == 2 and "webhook" in started[1]
    assert os.listdir(wake.home()) == []


def test_07_見回りが切り上げても札は置き直す(isolated_account, monkeypatch):
    _quiet_tick(monkeypatch)
    monkeypatch.setattr(tick, "SPAWN_LIMIT_SECONDS", 5)
    name = isolated_account["name"]
    clock = _Clock()

    def sleep(_s):
        clock.t += 1
        if clock.t == 1:
            wake.put(name, wake.WEBHOOK)
    runner = tick.Runner(spawn=lambda entry, whys: _Proc(polls=8), clock=clock)
    tick.run(runner=runner, clock=clock, sleep=sleep)
    # 子が終わったのは起こす期限（10 分）のあと。札は次の分の見回りへ残る。
    assert wake.peek() == {name: {wake.WEBHOOK}}


def test_08_長引いた見回りでも台帳とrepoの先頭を見直す(isolated_account_factory, monkeypatch):
    _quiet_tick(monkeypatch)
    first = isolated_account_factory()
    checks = []
    real_check = tick.check_repos
    monkeypatch.setattr(tick, "check_repos", lambda repos, **kw: checks.append(1) or real_check(repos, **kw))
    started = []

    def spawn(entry, whys):
        started.append(entry["name"])
        return _Proc(polls=6 if entry["name"] == first["name"] else 0)
    clock = _Clock()

    def sleep(_s):
        clock.t += 30
        if clock.t == 30:
            isolated_account_factory("added-threads")   # 見回りの途中で口座を足す
    runner = tick.Runner(spawn=spawn, clock=clock)
    tick.run(runner=runner, clock=clock, sleep=sleep)
    assert started[0] == first["name"] and "added-threads" in started
    assert len(checks) >= 2


def test_09_控えを書かなかった口座は10分は時刻のわけで起こさない_札は待たせない():
    name = "alpha-threads"
    woke = NOW
    stale = {"v": 1, "post_at": NOW - datetime.timedelta(minutes=5), "collect_at": None,
             "looked_at": NOW - datetime.timedelta(minutes=20), "repo_head": None,
             "written_at": NOW - datetime.timedelta(minutes=5)}
    one = NOW + datetime.timedelta(minutes=1)
    assert tick.decide(name, scheduled=True, plan=stale, wakes=set(), remote_head=None, now=one,
                       woke_at=woke) == frozenset()
    assert tick.decide(name, scheduled=True, plan=None, wakes=set(), remote_head=None, now=one,
                       woke_at=woke) == frozenset()
    assert tick.decide(name, scheduled=True, plan=stale, wakes={wake.WEBHOOK}, remote_head=None, now=one,
                       woke_at=woke) == {"wake", "webhook"}
    later = NOW + tick.UNWRITTEN_BACKOFF
    assert "post" in tick.decide(name, scheduled=True, plan=stale, wakes=set(), remote_head=None, now=later,
                                 woke_at=woke)
    # 書き直した回（written_at が起こした時刻より後）なら待たない
    fresh = dict(stale, written_at=NOW + datetime.timedelta(seconds=30))
    assert "post" in tick.decide(name, scheduled=True, plan=fresh, wakes=set(), remote_head=None, now=one,
                                 woke_at=woke)


def test_09_控えを書けない口座を毎分は起こさない(isolated_account, monkeypatch):
    _quiet_tick(monkeypatch)
    started = []
    minutes = iter([NOW, NOW, NOW, NOW + datetime.timedelta(minutes=1)] + [NOW + datetime.timedelta(minutes=1)] * 20)

    def now_fn():
        return next(minutes)
    runner = tick.Runner(spawn=lambda entry, whys: started.append(entry["name"]) or _Proc(polls=0),
                         now_fn=now_fn)
    tick.run(runner=runner, sleep=lambda _s: None, now_fn=now_fn)
    assert len(started) == 1                 # 控えが無いので起こした（子は控えを書かずに終わる）
    runner = tick.Runner(spawn=lambda entry, whys: started.append(entry["name"]) or _Proc(polls=0),
                         now_fn=now_fn)
    tick.run(runner=runner, sleep=lambda _s: None, now_fn=now_fn)
    assert len(started) == 1                 # 1 分後の見回りは起こさない


# ================================================================== 12. 重なった予約は 10 分の歩幅で起こす

def test_12_同じ時刻に重なった予約は前の投稿から10分の歩幅で起こす(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=0, quiet_hours=None)
    paths = [_place(account, f"p{i}.md", minutes_ago=5) for i in range(3)]
    media = _Media()
    _throw(account, media, NOW)
    assert [_status(p) for p in paths].count("posted") == 1
    cfg = accounts.load_account(account["name"])
    later = NOW + datetime.timedelta(minutes=1)
    at, why = core.next_post_plan(account["name"], cfg, now=later)
    assert (at, why) == (NOW + core.POST_STRIDE, core.STRIDE_WHY)
    # 見回りは 2 分後（控えの寄せ）に起こさず、10 分後の分に起こす。
    plan = {"v": 1, "post_at": at, "collect_at": None, "looked_at": later, "repo_head": None, "written_at": later}
    two = NOW + datetime.timedelta(minutes=2)
    assert "post" not in tick.decide(account["name"], scheduled=True, plan=plan, wakes=set(), remote_head=None,
                                     now=two)
    assert "post" in tick.decide(account["name"], scheduled=True, plan=plan, wakes=set(), remote_head=None,
                                 now=NOW + datetime.timedelta(minutes=10))


def test_12_人が数分ずつ離した予約は歩幅で遅らせない(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=0, quiet_hours=None)
    _place(account, "p0.md", minutes_ago=5)
    _place(account, "p1.md", minutes_ago=-3)
    media = _Media()
    _throw(account, media, NOW)
    cfg = accounts.load_account(account["name"])
    at, why = core.next_post_plan(account["name"], cfg, now=NOW + datetime.timedelta(seconds=30))
    assert why == "future" and at.replace(second=0) == NOW + datetime.timedelta(minutes=3)


# ================================================================== 軽い 1. timer の行は口座ごとの意味

# hub の在庫の見張り（media-hub `hub/stock.py`）の読み方の写し。形（キーと値の型）を変えない柵。
HUB_TIMER_RE = re.compile(r"timer\s*:\s*\S+\s+enabled=(\S+)\s+active=(\S+)")


class _Systemctl:
    def __init__(self, enabled="enabled", active="active"):
        self.enabled, self.active = enabled, active

    def __call__(self, cmd, **_kw):
        import subprocess
        word = self.enabled if cmd[1] == "is-enabled" else self.active
        return subprocess.CompletedProcess(cmd, 0, stdout=word + "\n", stderr="")


def _timer_line(timer):
    return f"  timer       : {timer['unit']} enabled={timer['enabled']} active={timer['active']}"


@pytest.mark.parametrize("scheduled,expect", [(True, True), (False, False)])
def test_軽い1_見回りが動いていても予約しない口座は回らないと言う(isolated_account_factory, monkeypatch,
                                                  scheduled, expect):
    from thth import account_report
    account = isolated_account_factory(scheduled=scheduled)
    cfg = accounts.load_account(account["name"])
    monkeypatch.setattr(account_report.shutil, "which", lambda _name: "/bin/systemctl")
    monkeypatch.setattr(account_report.subprocess, "run", _Systemctl())
    timer = account_report._timer_state(account["name"], cfg)
    assert set(timer) == {"unit", "known", "enabled", "active"}
    assert timer["unit"] == "thth-tick.timer" and timer["known"] is True
    assert isinstance(timer["enabled"], str) and isinstance(timer["active"], str)
    m = HUB_TIMER_RE.search(_timer_line(timer))
    assert (m.group(1) == "enabled" and m.group(2) == "active") is expect


# ================================================================== 監査 6.1.1 の軽い 2. 承認の画面の確定のカード

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "mcp", "ui", "approvals.html")
QREL = "docs/sns/queue/a.md"


def _html():
    with open(HTML, encoding="utf-8") as f:
        return f.read()


def _js_fn(html, name):
    m = re.search(r"function " + name + r"\(.*?\n}\n", html, re.S)
    assert m, name
    return m.group(0)


NO_NODE = object()


def _card_from_in_node(first_stage: dict):
    """画面の `cardFrom` を node で 1 段目の答えに当てる（node が無ければ `NO_NODE`）。"""
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        return NO_NODE
    html = _html()
    lines = [line for line in html.splitlines()
             if line.startswith(("var ACCOUNT=", "var CONFIRM=", "var LABEL=", "var state="))]
    script = "\n".join([*lines, _js_fn(html, "present"), _js_fn(html, "cardFrom"),
                        "const d=JSON.parse(require('fs').readFileSync(0,'utf8'));",
                        "process.stdout.write(JSON.stringify(cardFrom(d)));"])
    got = subprocess.run([node, "-e", script], input=json.dumps(first_stage), capture_output=True, text=True,
                         timeout=30)
    assert got.returncode == 0, got.stderr
    return json.loads(got.stdout)


def test_承認の画面は1段目のrepoの中の相対パスで確定のカードを出す(tmp_path, isolated_account_factory):
    from tests.conftest import init_git_pair, make_queue_text, run_thth
    pair = init_git_pair(tmp_path, seed_content=make_queue_text({"status": "draft"}, body="## threads\n\n本文です。\n"))
    isolated_account_factory(repo_dir=pair["work"], production=True, quiet_hours=None, min_interval_hours=0)
    path = os.path.join(pair["work"], QREL)
    first = json.loads(run_thth(["approve", path, "--json"]).stdout)
    assert first["status"] == "confirm_required"
    assert os.path.isabs(first["files"][0]["file"]) and first["files"][0]["rel"] == QREL
    # 画面の原稿の型（FILE）は絶対パスを断り、相対パスを通す。
    js = re.search(r"FILE=/(.+?)/;", _html()).group(1)
    pattern = re.compile(js.replace("\\/", "/"))
    assert pattern.fullmatch(first["files"][0]["file"]) is None and pattern.fullmatch(QREL)
    card_from = _js_fn(_html(), "cardFrom")
    assert "x.rel" in card_from and "FILE.test(x.rel)" in card_from
    card = _card_from_in_node(first)
    if card is not NO_NODE:
        assert card is not None, "確定のカードが出ない（cardFrom が null）"
        assert card["files"][0]["file"] == QREL and card["args"]["files"] == [QREL]


# ================================================================== 返信の置き場が .gitignore で無視されている

def test_無視された置き場はpushの失敗を毎回出さず前向きな断りを1回_許せば残りを載せる(tmp_path,
                                                                    isolated_account_factory):
    import subprocess
    from tests.conftest import init_git_pair, make_queue_text, run_git
    from tests.test_collect import FakeAdapter
    from thth import collect as collect_mod
    at = datetime.datetime(2026, 9, 10, 12, 0, tzinfo=jst.JST)
    pair = init_git_pair(tmp_path, seed_content=make_queue_text({
        "status": "posted", "post_id": "POST1", "posted_at": "2026-09-10T10:00:00+09:00"}))
    work = pair["work"]
    # music-research の形: `/*` で全部を無視し、許した物だけ載せる（data/ が許しに無い）。
    with open(os.path.join(work, ".gitignore"), "w", encoding="utf-8") as f:
        f.write("/*\n!/.gitignore\n!/docs/\n")
    run_git(work, ["add", ".gitignore"])
    run_git(work, ["commit", "-m", "gitignore"])
    run_git(work, ["push"])
    account = isolated_account_factory(repo_dir=work, production=True)
    lines = []
    rc = collect_mod.run_collect(account["name"], adapter=FakeAdapter(replies_rows=[{"id": "R1", "text": "返信"}]),
                                 now=at, log=lines.append)
    said = [line for line in lines if collect_mod.IGNORED_CODE in line]
    assert rc == 0 and len(said) == 1
    assert not any("push できませんでした" in line for line in lines)
    line = said[0]
    assert "!/data/  /data/*  !/data/sns/" in line                      # 足す行
    assert "data/sns/replies" in line and "当たった行 .gitignore:1:/*" in line   # なぜ
    assert "通すには" in line and "もっと良く" in line
    assert os.path.exists(os.path.join(work, "data", "sns", "replies", "POST1.ndjson"))   # 消していない
    # 次の回は黙る（毎回出さない）
    again = []
    later = at + datetime.timedelta(hours=5)
    rc = collect_mod.run_collect(account["name"], adapter=FakeAdapter(replies_rows=[{"id": "R2", "text": "次"}]),
                                 now=later, log=again.append)
    assert rc == 0 and not any(collect_mod.IGNORED_CODE in line or "push できませんでした" in line for line in again)
    # 断りの行のとおりに許すと、次の回が残っている分をまとめて載せる
    with open(os.path.join(work, ".gitignore"), "a", encoding="utf-8") as f:
        f.write("!/data/\n/data/*\n!/data/sns/\n")
    run_git(work, ["add", ".gitignore"])
    run_git(work, ["commit", "-m", "allow data/sns"])
    run_git(work, ["push"])
    collect_mod.run_collect(account["name"], adapter=FakeAdapter(), now=later + datetime.timedelta(hours=20),
                            log=lambda _l: None)
    in_origin = subprocess.run(["git", "-C", pair["bare"], "ls-tree", "-r", "--name-only", "main"],
                               capture_output=True, text=True).stdout
    assert "data/sns/replies/POST1.ndjson" in in_origin, in_origin


# ================================================================== 目録（監査 6.1.2 の軽い 4・新しい符丁）

@pytest.mark.parametrize("code", ["per_account_timer_retired", "collect_dir_gitignored"])
def test_目録に6_2_0で載り3つの欄がそろう(code):
    from thth import refusal_catalog as rc
    entry = rc.CATALOG[code]
    assert entry["since"] == "6.2.0" and not entry["retired"]
    assert entry["why"] and entry["fix"]["text"] and entry["fix"]["command"] and entry["better"]
