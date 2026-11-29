"""承認の画面の前に、Worker を変えずに積む 2 つ（設計_承認の画面_2026-11-29 の 7 の 1・2・第25 11/29 の頼み）。

1. 承認の台帳（`thth approvals <口座> --json`）は 1 口座で 64〜76 万字（11/29 VM: kopicha-threads 642,228 字・
   music-research-threads 760,664 字）。通り道の上限 60,000 字で切れて JSON でなくなる。→ `thth.read.remote/1`。
2. `thth approve --json` の 1 段目の答えを、Worker が hold・revoke・withdraw の 1 段目に返す形
   （`callback/src/mcp.js` の `confirm_required`: status・command・account・confirm・next）にそろえる。
"""
from __future__ import annotations

import json
import subprocess

import pytest

from tests.conftest import run_thth, write_queue_file
from tests.test_v600_main_lane_key_worker import LANE, _lane_context, main_world  # noqa: F401


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _ledger(n=693, holds=128):
    items = [{"file": f"docs/sns/queue/2026-11-{i % 28 + 1:02d}-th-post-{i}.md",
              "state": "approved" if i % 5 else "revoked", "approved_sha": f"{i:064x}",
              "at": f"2026-11-{i % 28 + 1:02d}T{i % 24:02d}:00:00+09:00", "by": "こぴちゃ 第17（masaru の一任）",
              "gate": f"A2611{i % 28 + 1:02d}-{i}", "via": "cli", "revoked_reason": None if i % 5 else "直す",
              "withdrawn_reason": None,
              "history": [{"event": "approved", "at": "2026-11-01T00:00:00+09:00", "by": "x" * 40,
                           "approved_sha": f"{i:064x}", "gate": "A", "via": "cli"}] * 3} for i in range(n)]
    hold_rows = [{"file": f"docs/sns/queue/h-{i}.md", "until": "2026-12-31", "reason": "試しで止める" * 5,
                  "by": "運用 第10", "at": f"2026-11-{i % 28 + 1:02d}T09:00:00+09:00"} for i in range(holds)]
    return {"account": "alpha-main", "ok": True, "ledger": "/srv/thth/state/alpha-main/approvals.json",
            "items": items, "holds": hold_rows, "holds_problem": None}


def test_承認の台帳は数と新しい行を返す():
    from thth import remote_reads, server_passthrough
    payload = _ledger()
    assert _size(payload) > server_passthrough.OUT_MAX
    small = remote_reads.compact(payload, "approvals")
    assert _size(small) <= remote_reads.BUDGET
    assert small["schema"] == "thth.read.remote/1" and small["report_type"] == "approvals"
    assert small["n"] == 693 and sum(small["counts"].values()) == 693 and small["holds_n"] == 128
    assert small["items"] and small["items_more"] == 693 - len(small["items"])
    ats = [row["at"] for row in small["items"]]
    assert ats == sorted(ats, reverse=True)  # 新しい順
    row = small["items"][0]
    assert "history" not in row and "approved_sha" not in row and len(row["approved_sha_head"]) == 12
    assert {"file", "state", "at", "by", "gate"} <= set(row)
    assert small["holds"] and small["holds"][0]["until"] == "2026-12-31"


def test_承認の台帳は収まれば全部の行():
    from thth import remote_reads
    small = remote_reads.compact(_ledger(n=4, holds=1), "approvals")
    assert len(small["items"]) == 4 and "items_more" not in small and len(small["holds"]) == 1


@pytest.mark.parametrize("stdout", ['{"account": "a", "ok": false, "problem": "読めない", "items": []}', "not json",
                                    '{"error": "accounts_dir_unreadable"}'])
def test_承認の台帳の断りは触らない(stdout):
    from thth import remote_reads
    got = remote_reads.compact_text(stdout, "approvals")
    assert got is None or json.loads(got) == json.loads(stdout)


def test_承認の台帳もコネクタの通り道で切れない(main_world, monkeypatch):
    from thth import server_passthrough
    _root, path = main_world
    assert LANE.startswith("connector-")

    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, json.dumps(_ledger(), ensure_ascii=False), "")
    monkeypatch.setattr(server_passthrough.subprocess, "run", run)
    got = server_passthrough.execute(_lane_context(path), {"operation": "ws_command", "account": "alpha-main",
                                                           "argv": ["approvals", "--json", "--", "alpha-main"]})
    assert got["truncated"] is False and got["rc"] == 0
    assert json.loads(got["stdout"])["report_type"] == "approvals"


def test_approveの1段目はWorkerの1段目と同じ名で答える(isolated_account):
    path = write_queue_file(isolated_account["queue_dir"], "a.md", body="## threads\n\n本文です。\n",
                            fm_overrides={"account": isolated_account["name"], "status": "draft",
                                          "approved_sha": None, "publish_at": "2026-09-30T08:00:00+09:00"})
    result = run_thth(["approve", str(path), "--json"])
    assert result.returncode == 1, result.stderr
    first = json.loads(result.stdout)
    assert first["status"] == "confirm_required" and first["command"] == "approve"
    assert first["account"] == isolated_account["name"]
    assert first["confirm"] == first["bundle_digest"] and first["approved"] is False
    assert "confirm" in first["next"] and first["files"][0]["text"]
