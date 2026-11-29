"""リモートの数字の報告と毎朝の一枚が切れない（THTH画面 第2 11/29・board の直し `test_v602_remote_board_compact.py` と同じ型）。

11/29 の本番（VM で `--json` を測った）: analytics-report --project kopicha --window-days 7 は 625,301 字、
28 日の --compare-previous は 5,150,800 字、morning kopicha は 341,995 字（--counts-only でも 129,480 字）。
通り道の上限（`server_passthrough.OUT_MAX` 60,000 字）で切れて `truncated: true`・JSON でなくなり、コネクタで
morning kopicha --counts-only を呼ぶと output は文字の 60,000 字だった。画面（`mcp/ui/numbers.html`）も AI も読めない。
直し: 通り道が明細を落とした小さな形（`thth/remote_reads.py`）にして返す。数は作り直さない。
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import pytest

from tests.test_v600_main_lane_key_worker import LANE, _lane_context, main_world  # noqa: F401


def _post(i):
    return {"post_id": str(i), "posted_at": "2026-11-20T09:00:00+09:00", "views_24h": i, "likes_24h": 1,
            "text": "本文" * 40, "marks": {str(h): {"views": h} for h in range(24)}, "shape_at": "24h"}


def _snapshot(accounts=7, posts=133):
    """本番の activity_snapshot の形（11/29 kopicha の欄の名前どおり）を、明細で大きくした物。"""
    nodes = {}
    for a in range(accounts):
        nodes[f"acct{a}-threads"] = {
            "summary": f"自分の投稿 {posts} 本、24h views 中央値 8（n=24）",
            "posts": {"n": posts, "views_24h": {"median": 8, "n": 24, "iqr": 9.0, "min": 0, "max": 32},
                      # 比べの答えの深さ（口座→投稿→期間→metrics→views→数）
                      "current": {"n_total": posts, "metrics": {k: {"median": 8, "spread_reason": "r" * 40}
                                                                for k in ("views", "likes", "replies", "reposts")}},
                      "by_post": [_post(i) for i in range(posts)],
                      "by_mark": {str(h): {"n": posts} for h in range(24)},
                      "marks_by_post": [{"post_id": str(i), "marks": list(range(24))} for i in range(posts)]},
            "engagements": {"n": 5, "reacted": 2, "by_branch": [_post(i) for i in range(posts)],
                            "by_thread": [_post(i) for i in range(posts)], "by_thread_strata": {"topic": {}}},
            "cannot_say": [f"言えないこと {k}" for k in range(9)],
            "collection": {"last_success_at": "2026-11-29T08:00:00+09:00", "last_attempt_ok": True},
        }
    return {"schema_version": 1, "report_type": "activity_snapshot", "generated_at": "2026-11-29T12:25:30+09:00",
            "period": {"start": "2026-11-22", "end": "2026-11-29", "window_days": 7},
            "filters": {"account": None, "project": "kopicha"}, "min_n": 5, "by_account": nodes,
            "measurement": {"note": "x" * 300}, "cannot_say": [], "limitations": ["前期間との比較は含まない"],
            "provenance": {"source": "after"}}


def _morning(accounts=7, items=300):
    by_account = {f"acct{a}-threads": {"value": {"medium": "threads", "replies": {"value": {
        "n": items, "denominator": items + 3, "window": {"days": 14},
        "items": [{"id": str(i), "text": "相手の返信の本文" * 10} for i in range(items)]}}}, "cannot_say": None}
        for a in range(accounts)}
    sections = [{"section": "unanswered", "title": "返していないもの", "value": {"by_account": by_account}},
                {"section": "world", "title": "世の中", "value": {"items": [{"text": "w" * 200}] * items}}]
    return {"schema": "thth.observe/1", "schema_version": 1, "report_type": "observe", "target": "kopicha",
            "accounts": [f"acct{a}-threads" for a in range(accounts)], "sections": sections,
            "sections_by_name": {s["section"]: s for s in sections}, "calls": [{"argv": ["x"] * 50}] * 40,
            "counts_only": False, "cannot_say": [], "limitations": []}


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def test_この世界の答えは通り道の上限を超える():
    from thth import server_passthrough
    assert _size(_snapshot()) > server_passthrough.OUT_MAX
    assert _size(_morning()) > server_passthrough.OUT_MAX


def test_数字の報告は明細を落として数を残す():
    from thth import remote_reads
    small = remote_reads.compact(_snapshot(), "analytics-report")
    assert _size(small) <= remote_reads.BUDGET
    assert small["schema"] == "thth.read.remote/1" and small["report_type"] == "activity_snapshot"
    node = small["by_account"]["acct0-threads"]
    # 画面（numbers.html）と AI が読む数は 1 つも変わらない。
    assert node["summary"].startswith("自分の投稿 133 本") and node["posts"]["n"] == 133
    assert node["posts"]["views_24h"]["median"] == 8 and node["engagements"]["reacted"] == 2
    assert "by_post" not in node["posts"] and "by_branch" not in node["engagements"]
    assert {"by_post", "by_mark", "marks_by_post", "measurement", "provenance"} <= set(small["compact"]["dropped"])
    # 並びは先頭 5 件と残りの数。
    assert len(node["cannot_say"]) == 5 and node["cannot_say_more"] == 4
    assert "analytics-report --json" in small["compact"]["full"]


def test_毎朝の一枚は返していない数を残す():
    from thth import remote_reads
    small = remote_reads.compact(_morning(), "morning")
    assert _size(small) <= remote_reads.BUDGET
    replies = small["sections_by_name"]["unanswered"]["value"]["by_account"]["acct3-threads"]["value"]["replies"]["value"]
    # numbers.html の observeNumbers が読む n・denominator・window.days。
    assert replies["n"] == 300 and replies["denominator"] == 303 and replies["window"]["days"] == 14
    assert replies["items_more"] >= 295
    assert small["sections"] == ["unanswered", "world"]  # 同じ中身の二重を節の名だけに
    assert "calls" in small["compact"]["dropped"]


def test_どこまで小さくしてもJSONの形を保つ():
    from thth import remote_reads
    for command, payload in (("analytics-report", _snapshot(accounts=60)), ("morning", _morning(accounts=200))):
        small = remote_reads.compact(payload, command, budget=2000)
        text = json.dumps(small, ensure_ascii=False, separators=(",", ":"))
        assert len(text) <= 2000, command
        assert json.loads(text)["schema"] == "thth.read.remote/1"
        assert small["compact"].get("overflow") is True


def test_深さを削った所には印が残る():
    from thth import remote_reads
    payload = _snapshot(accounts=40)
    first = _size(remote_reads.compact(payload, "analytics-report", budget=10 ** 7))
    small = remote_reads.compact(payload, "analytics-report", budget=first - 1)
    assert small["compact"]["depth"] == 6 and small["compact"]["list_max"] == 5
    posts = small["by_account"]["acct0-threads"]["posts"]
    assert posts["n"] == 133 and posts["current"]["n_total"] == 133  # 浅い所の数は残る
    assert posts["current"]["metrics"] == {"_depth_cut": 4}           # 落とした所に数の印
    assert "_depth_cut" in json.dumps(small)


@pytest.mark.parametrize("command", ["analytics-report", "morning"])
@pytest.mark.parametrize("stdout", ['{"error": "accounts_dir_unreadable"}', "not json", '{"by_account": 3}'])
def test_ほかの答えは触らない(command, stdout):
    from thth import remote_reads
    got = remote_reads.compact_text(stdout, command)
    assert got is None or json.loads(got) == json.loads(stdout)


def _fake_run(monkeypatch, payload):
    from thth import server_passthrough
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload, ensure_ascii=False), "")
    monkeypatch.setattr(server_passthrough.subprocess, "run", run)
    return seen


@pytest.mark.parametrize("argv,payload", [
    (["analytics-report", "--json", "--project", "alphaproj", "--window-days", "7"], _snapshot()),
    (["morning", "--json", "--", "alphaproj"], _morning()),
])
def test_コネクタの通り道は切れずにJSONで返す(main_world, monkeypatch, argv, payload):
    from thth import server_passthrough
    _root, path = main_world
    assert LANE.startswith("connector-")
    seen = _fake_run(monkeypatch, payload)
    got = server_passthrough.execute(_lane_context(path), {"operation": "ws_command", "account": "alpha-main",
                                                           "argv": argv})
    assert seen, "CLI が打たれていない"
    assert got["truncated"] is False and got["rc"] == 0
    body = json.loads(got["stdout"])
    assert body["schema"] == "thth.read.remote/1"


def test_CLIのレーンは収まる間は全部の欄(main_world, monkeypatch):
    from thth import server_passthrough
    _root, path = main_world
    small = _snapshot(accounts=1, posts=3)
    _fake_run(monkeypatch, small)
    other = replace(_lane_context(path), lane="desk")
    got = server_passthrough.execute(other, {"operation": "ws_command", "account": "alpha-main",
                                             "argv": ["analytics-report", "--json", "--project", "alphaproj"]})
    assert json.loads(got["stdout"]) == small


def test_CLIのレーンでも上限を超えれば小さな形(main_world, monkeypatch):
    from thth import server_passthrough
    _root, path = main_world
    _fake_run(monkeypatch, _morning())
    other = replace(_lane_context(path), lane="desk")
    got = server_passthrough.execute(other, {"operation": "ws_command", "account": "alpha-main",
                                             "argv": ["morning", "--json", "--", "alphaproj"]})
    assert got["truncated"] is False
    assert json.loads(got["stdout"])["schema"] == "thth.read.remote/1"


@pytest.mark.parametrize("command,payload,big", [
    ("analytics-report", _snapshot(accounts=2, posts=3), "periods"),
    ("morning", _morning(accounts=2, items=3), "marked"),
])
def test_一番上の欄そのものが大きくても上限に収まる(command, payload, big):
    """監査 6.0.2 の軽い 2: 最後の逃げ道が一番上の欄をそのまま写すので、そこが大きいと上限を超えた。"""
    from thth import remote_reads
    payload = {**payload, big: {"x": "大" * 125000}}
    small = remote_reads.compact(payload, command)
    text = json.dumps(small, ensure_ascii=False, separators=(",", ":"))
    assert len(text) <= remote_reads.BUDGET
    assert small == {"schema": "thth.read.remote/1",
                     "compact": {"overflow": True, "full": remote_reads.FULL[command]}}


# ---- 受け入れ 6.0.2 の 2・3（THTH開発 第25 11/29）----

def _morning_today(accounts=7, steps=52):
    """本物の朝の一枚（11/29 kopicha）の形: 道具の節の静的な表・次の一手 52 件・口座ごとの今日の行。"""
    body = _morning(accounts=accounts)
    acct = body["accounts"]
    today = {"section": "today", "title": "今日", "value": {"by_account": {a: {"value": {
        "medium": "threads", "waiting_items": {"value": {"n": 82, "limit": 10, "basis": "b",
                                                         "items": [{"file": "f" * 40, "text": "t" * 200}] * 10}}}}
        for a in acct}}}
    nxt = {"section": "next_steps", "title": "次の一手", "value": {"n": steps, "steps": [
        {"kind": "reply", "account": acct[i % accounts], "post_id": f"p{i}", "age_hours": 1.5} for i in range(steps)]}}
    tool = {"section": "tool", "title": "道具", "value": {"version": "6.0.2", "changed_since_last_read": True,
                                                          "capabilities": {f"m{i}": "表" * 400 for i in range(100)}}}
    for s in (tool, today, nxt):
        body["sections"].append(s)
        body["sections_by_name"][s["section"]] = s
    return body


@pytest.mark.parametrize("command", ["morning", "observe"])
def test_毎朝の一枚は口座の行と次の一手を残す(command):
    """受け入れ 6.0.2 の 2: list_max 0 で accounts・sections・next_steps が全部 [] になり、数しか読めなかった。"""
    from thth import remote_reads
    payload = _morning_today()
    assert _size(payload) > 60000
    small = remote_reads.compact(payload, command)
    assert _size(small) <= remote_reads.BUDGET
    assert "capabilities" in small["compact"]["dropped"]
    assert len(small["accounts"]) == 7
    assert small["sections"] == ["unanswered", "world", "tool", "today", "next_steps"]
    steps = small["sections_by_name"]["next_steps"]["value"]
    assert len(steps["steps"]) == 10 and steps["steps_more"] == 42 and steps["steps"][0]["kind"] == "reply"
    waiting = small["sections_by_name"]["today"]["value"]["by_account"]["acct0-threads"]["value"]["waiting_items"]
    assert waiting["value"]["n"] == 82


def test_深さを削っても入れ物の中の数は残る(monkeypatch):
    """朝の一枚は数が深い所（節→値→口座→値→返信→値→n）にある。深さ 7 で落としても n と分母は残す。"""
    from thth import remote_reads
    monkeypatch.setitem(remote_reads.STEPS, "morning", ((0, 7),))
    small = remote_reads.compact(_morning(), "morning", budget=10 ** 7)
    assert small["compact"]["depth"] == 7
    replies = small["sections_by_name"]["unanswered"]["value"]["by_account"]["acct0-threads"]["value"]["replies"]
    assert replies["value"]["n"] == 300 and replies["value"]["denominator"] == 303
    assert replies["value"]["_depth_cut"] == 2  # window と items を落とした印


def _schedule(n=1253):
    return [{"account": f"acct{i % 9}-threads", "file": f"2026-12-{i % 28 + 1:02d}-post-{i}.md",
             "publish_at": "2026-12-01T19:00:00+09:00", "status": "approved" if i % 6 else "draft",
             "topic": "t", "reply_to": None, "reply_to_file": None, "reply_to_unresolved": None, "waiting_for": None,
             "past": i < 400, "head": "見出し" * 30, "queued_for": None, "not_after": None, "expired": False,
             "urgent": False, "path": "docs/sns/queue/" + "p" * 60, "held_until": None, "held_reason": None,
             "repo": {"behind": 0, "ahead": 0, "head": "b397d4ad", "fetched_at": "2026-11-29T15:49:29+09:00",
                      "reason": None}} for i in range(n)]


def test_予約の一覧は口座ごとの数とこれからの行を返す():
    """受け入れ 6.0.2 の 3: main の schedule --json は 1,253 行・107 万字で、切れた JSON が返った。"""
    from thth import remote_reads
    rows = _schedule()
    assert _size(rows) > 60000
    small = remote_reads.compact(rows, "schedule")
    assert _size(small) <= remote_reads.BUDGET and small["schema"] == "thth.read.remote/1"
    assert small["n"] == 1253 and small["items"] and small["items_more"] == 1253 - len(small["items"])
    assert not any(item.get("past") for item in small["items"])  # これからの行を先に
    assert sum(sum(c.values()) for c in small["by_account"].values()) == 1253
    assert "repo" not in small["items"][0] and len(small["items"][0]["head"]) <= remote_reads.HEAD_MAX + 1


def test_予約の一覧は収まれば全部の行():
    from thth import remote_reads
    small = remote_reads.compact(_schedule(20), "schedule")
    assert small["n"] == 20 and len(small["items"]) == 20 and "items_more" not in small


def test_未返信は返信を先頭から残す():
    from thth import remote_reads
    payload = {"account": "acct-threads", "n_total": 900, "replies": [{"id": str(i), "text": "返信" * 100}
                                                                       for i in range(900)], "summary": "s"}
    small = remote_reads.compact(payload, "unanswered")
    assert _size(small) <= remote_reads.BUDGET
    assert small["n_total"] == 900 and len(small["replies"]) >= 5 and small["replies"][0]["id"] == "0"
    assert small["replies_more"] == 900 - len(small["replies"])


@pytest.mark.parametrize("command", ["schedule", "observe", "unanswered"])
@pytest.mark.parametrize("stdout", ['{"error": "accounts_dir_unreadable"}', "not json"])
def test_増やした3本もほかの答えは触らない(command, stdout):
    from thth import remote_reads
    got = remote_reads.compact_text(stdout, command)
    assert got is None or json.loads(got) == json.loads(stdout)


@pytest.mark.parametrize("argv,payload", [
    (["schedule", "--json"], _schedule()),
    (["observe", "--json", "--", "alphaproj"], _morning_today()),
    (["unanswered", "--json", "--", "alpha-main"],
     {"account": "alpha-main", "n_total": 900, "replies": [{"id": str(i), "text": "返信" * 100} for i in range(900)]}),
])
def test_増やした3本もコネクタの通り道で切れない(main_world, monkeypatch, argv, payload):
    from thth import server_passthrough
    _root, path = main_world
    _fake_run(monkeypatch, payload)
    got = server_passthrough.execute(_lane_context(path), {"operation": "ws_command", "account": "alpha-main",
                                                           "argv": argv})
    assert got["truncated"] is False and got["rc"] == 0
    assert json.loads(got["stdout"])["schema"] == "thth.read.remote/1"


def test_元の答えに数でない_depth_cutの欄があっても縮めが落ちない():
    from thth import remote_reads
    payload = {"_depth_cut": "x", "a": {"b": 1}, "c": [1, 2]}
    out = remote_reads._prune(payload, frozenset(), 5, set(), depth=1)
    assert out["_depth_cut"] == 2
