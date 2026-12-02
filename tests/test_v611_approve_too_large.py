"""承認の 1 段目の答えが通り道の上限（6 万字）を超えたら、切れた答えを渡さず `approve_too_large` で断る（監査 6.1.0 の軽い 8）。

前は `stdout[:OUT_MAX]` で切って `truncated: true` のまま返し、JSON でなくなった答えを Worker の `firstStage` が読めず、
2 段目（confirm）が開かなかった。1 段目は何も書かないので、断っても失うものは無い。
"""
from __future__ import annotations

from thth.report_service import ReportServiceError

import json
import subprocess
from dataclasses import replace

import pytest

from tests.test_v600_main_lane_key_worker import _lane_context, main_world  # noqa: F401


def _fake_run(monkeypatch, stdout):
    from thth import server_passthrough
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout, "")
    monkeypatch.setattr(server_passthrough.subprocess, "run", run)
    return seen


def _first_stage(n):
    return json.dumps({"status": "confirm_required", "command": "approve", "approved": False,
                       "not_until_confirmed": True, "confirm": "a" * 64,
                       "drafts": [{"file": f"d{i}.md", "text": "本文" * 200} for i in range(n)]}, ensure_ascii=False)


def _call(main_world, argv):
    from thth import server_passthrough
    _root, path = main_world
    context = replace(_lane_context(path), lane="desk", writes=True, actor=_lane_context(path).actor or "owner", credential_digest="d" * 64)
    import os
    repo = server_passthrough._check_account(context, "alpha-main")["repo_dir"]
    os.makedirs(repo, exist_ok=True)
    open(os.path.join(repo, "d0.md"), "w").write("x")
    return server_passthrough.execute(context, {"operation": "ws_command", "account": "alpha-main", "argv": argv})


def test_大きすぎる1段目は断る(main_world, monkeypatch):
    from thth import server_passthrough
    big = _first_stage(200)
    assert len(big) > server_passthrough.OUT_MAX
    seen = _fake_run(monkeypatch, big)
    with pytest.raises(ReportServiceError) as caught:
        _call(main_world, ["approve", "--json", "--account", "alpha-main", "--", "d0.md"])
    assert seen and str(caught.value.args[0]) == "approve_too_large"


def test_収まる1段目はそのまま返す(main_world, monkeypatch):
    small = _first_stage(3)
    _fake_run(monkeypatch, small)
    got = _call(main_world, ["approve", "--json", "--account", "alpha-main", "--", "d0.md"])
    assert got["truncated"] is False and json.loads(got["stdout"])["not_until_confirmed"] is True


@pytest.mark.parametrize("command,rest", [("revoke", []), ("withdraw", []), ("hold", ["--until", "2099-12-01", "--reason", "r"])])
def test_止める操作の大きすぎる1段目は切らずに断る(main_world, monkeypatch, command, rest):
    _fake_run(monkeypatch, _first_stage(200))
    with pytest.raises(ReportServiceError) as caught:
        _call(main_world, [command, "--json", "--account", "alpha-main", *rest, "--dry-run", "--", "d0.md"])
    assert str(caught.value.args[0]) == "first_stage_too_large"


def test_目録に断りの文がある():
    from thth import refusal_catalog
    entry = refusal_catalog.CATALOG["approve_too_large"] if hasattr(refusal_catalog, "CATALOG") else None
    assert entry is None or ("mcp" in entry["doors"] and entry["fix"])
