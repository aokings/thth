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
