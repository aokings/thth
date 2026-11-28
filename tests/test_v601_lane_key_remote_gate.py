"""監査 6.0.1（`docs/監査_6.0.1_2026-11-29.md`）の直しの柵。

- 危ない 1: 検めに落ちたレーンの鍵の頼みは、遠くの道（api_requests → server_writes.serve → server_passthrough）でも断る
  （`lane_key_environment_refused`）。6.0.0 までは worker が丸ごと止まることがこの道のただ 1 つの門だった。
- 危ない 2: main のレーンの鍵なら、main の広告の台帳の鍵（`thth ads add` の既定 `~/.config/thth/<名前>.token`）も
  根の外でよい。本番の main には広告の台帳が 2 本ある。
- 軽い 2: 報告の口の起動はレーンの行で止まらない・レーンの鍵の頼みは 503・main でない括りの鍵には外を許さない。
- 軽い 3: 括りに入る所の誤り（WorkspaceError）も検めの断り（IsolationError）になる。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import make_account_json
from tests.test_v600_main_lane_key_worker import LANE, OWNER, _key, _lane_context, _quiet_worker, main_world  # noqa: F401

BEARER = "A" * 43
FILE_BEARER = "B" * 43


def _owner_map(root, extra=None):
    ws = {"main": {"owner": OWNER, "lead": "media-hub"}}
    ws.update(extra or {})
    (root / "workspaces.json").write_text(json.dumps({"schema": "thth.workspaces/1", "unlisted": "main",
                                                      "workspaces": ws, "media": {}}))


def _item(account, operation, body, digest, n="1"):
    return {"request_id": (n * 43)[:43] + "." + account, "account": account, "operation": operation,
            "key_sha256": digest, "body": {"account": account, **body}, "workspace": "main"}


def _break_main(root, tmp_path):
    """根の外に repo を持つ口座を main に足す（レーンの鍵の検めが resource_outside_root で落ちる形）。"""
    (tmp_path / "elsewhere" / "docs" / "sns" / "queue").mkdir(parents=True)
    (tmp_path / "elsewhere" / "data" / "sns" / "replies").mkdir(parents=True)
    make_account_json(str(root / "accounts"), "gamma-main", repo_dir=str(tmp_path / "elsewhere"), project="gammaproj")


def _main_ads(root, name="alpha-ads"):
    from thth.ads import ledger as ads_ledger
    data = ads_ledger.build(name, act_id="1234567890", project="alphaproj")
    assert data["token"].startswith("~/.config/thth/"), "the default place of an ad key is outside the root"
    (root / "adaccounts").mkdir(mode=0o700, exist_ok=True)
    (root / "adaccounts" / f"{name}.json").write_text(json.dumps(data))


# --------------------------------------------------------------------------- 危ない 1

def test_remote_route_refuses_a_lane_key_that_fails_the_check(main_world, monkeypatch, tmp_path, capsys):
    from thth import api_requests, worker
    root, path = main_world
    _owner_map(root)
    _break_main(root, tmp_path)
    _quiet_worker(monkeypatch)
    worker.run_once(path)
    assert "lane_key_environment_refused" in capsys.readouterr().err
    for n, (account, op, body) in enumerate([("alpha-main", "ws_command", {"argv": ["board", "--json"]}),
                                             ("gamma-main", "ws_command", {"argv": ["approvals", "--json", "--", "gamma-main"]}),
                                             ("alpha-main", "lane_status", {})]):
        got = api_requests.handle(OWNER, _item(account, op, body, _key("lane"), n=str(n + 1)), path)
        assert got["result"] == {"error": "lane_key_environment_refused"}, (op, got["result"])


def test_remote_route_answers_for_a_healthy_main_lane_key(main_world):
    from thth import api_requests
    root, path = main_world
    _owner_map(root)
    got = api_requests.handle(OWNER, _item("beta-main", "ws_command", {"argv": ["board", "--json"]}, _key("lane")), path)
    assert got["result"].get("rc") == 0, got["result"]
    got = api_requests.handle(OWNER, _item("alpha-main", "lane_status", {}, _key("lane"), n="2"), path)
    assert got["result"].get("workspace") == "main", got["result"]


# --------------------------------------------------------------------------- 危ない 2

def test_main_lane_key_with_an_ad_account_in_the_default_place(main_world, monkeypatch, capsys):
    from thth import api_requests, worker
    from thth.report_isolation import validate_context
    root, path = main_world
    _owner_map(root)
    _main_ads(root)
    context = _lane_context(path)
    assert "alpha-ads" in context.allowed_accounts
    validate_context(str(root), context)
    _quiet_worker(monkeypatch)
    worker.run_once(path)
    assert "lane_key_environment_refused" not in capsys.readouterr().err
    got = api_requests.handle(OWNER, _item("alpha-main", "ws_command", {"argv": ["board", "--json"]}, _key("lane")), path)
    assert got["result"].get("rc") == 0, got["result"]


def test_file_and_admin_rows_still_refuse_an_ad_key_outside_the_root(main_world):
    from thth.report_isolation import IsolationError, validate_context
    from thth.report_service import ReportContext
    root, path = main_world
    _main_ads(root)
    for context in (ReportContext({"alpha-ads": "alphaproj"}, scope="user"),
                    ReportContext({"alpha-ads": "alphaproj"}, scope="admin")):
        with pytest.raises(IsolationError, match="resource_outside_root"):
            validate_context(str(root), context)


# --------------------------------------------------------------------------- 軽い 2

def test_non_main_lane_key_gets_no_outside_secret(main_world):
    """main でない括りのレーンの鍵には外を許さない（広告の鍵は secret_path_problem の縛りの外なので、ここで効く）。"""
    from thth import accounts, lane_keys
    from thth.ads import ledger as ads_ledger
    from thth.report_isolation import IsolationError, validate_context
    root, path = main_world
    g = root / "ws" / "garden"
    for d in ("accounts", "secrets", "private", "adaccounts"):
        (g / d).mkdir(parents=True, mode=0o700, exist_ok=True)
    _owner_map(root, {"garden": {"owner": OWNER, "lead": "x"}})
    data = ads_ledger.build("g-ads", act_id="1234567891", project="gproj")
    (g / "adaccounts" / "g-ads.json").write_text(json.dumps(data))
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    lane_keys.change("garden", lambda keys: keys.append(
        {"sha256": _key("garden"), "expires_at": expires, "revoked": False, "actor": OWNER, "workspace": "garden",
         "lane": "connector-garden", "writes": False}) or True)
    (context,) = [c for d, _e, _r, c in lane_keys.contexts(path) if d == _key("garden")]
    assert "g-ads" in context.allowed_accounts
    with pytest.raises(IsolationError, match="resource_outside_root"):
        validate_context(str(root), context)
    assert accounts.current_workspace() == "main"


def _post(port, bearer, body, path="/report"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request("POST", path, json.dumps(body), {"Authorization": "Bearer " + bearer, "Content-Type": "application/json",
                                                   "Host": f"127.0.0.1:{port}"})
    response = conn.getresponse()
    out = (response.status, json.loads(response.read().decode() or "{}"))
    conn.close()
    return out


def _with_bearers(path):
    from thth import lane_keys
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    lane_keys.change("main", lambda keys: keys.append(
        {"sha256": hashlib.sha256(BEARER.encode()).hexdigest(), "expires_at": expires, "revoked": False,
         "actor": OWNER, "workspace": "main", "lane": "connector-probe", "writes": True}) or True)
    cfg = json.loads(open(path).read())
    cfg["credentials"].append({"sha256": hashlib.sha256(FILE_BEARER.encode()).hexdigest(), "expires_at": expires,
                               "revoked": False, "accounts": {"alpha-main": "alphaproj"}, "scope": "user",
                               "writes": False, "actor": OWNER})
    open(path, "w").write(json.dumps(cfg))


@pytest.mark.parametrize("broken_at", ["before_start", "after_start"])
def test_report_server_opens_and_answers_503_for_a_lane_key_that_fails_the_check(main_world, tmp_path, capsys, broken_at):
    from thth import report_http
    root, path = main_world
    _with_bearers(path)
    if broken_at == "before_start":
        _break_main(root, tmp_path)
    server = report_http.PrivateReportServer(path, port=0)  # 起動はレーンの行で止まらない
    if broken_at == "before_start":
        assert "lane_key_environment_refused: main connector-probe" in capsys.readouterr().err
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        if broken_at == "after_start":
            _break_main(root, tmp_path)
        body = {"operation": "analytics_report", "account": "alpha-main"}
        assert _post(port, BEARER, body) == (503, {"error": "environment_unavailable"})
        assert _post(port, FILE_BEARER, body)[0] == 200
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------------------- 軽い 3

def test_an_error_entering_the_workspace_is_a_check_refusal(main_world, monkeypatch):
    from thth import accounts
    from thth.report_isolation import IsolationError, validate_context
    root, path = main_world
    context = _lane_context(path)

    def broken(name):
        raise accounts.WorkspaceError("workspace_moving")

    monkeypatch.setattr(accounts, "use_workspace", broken)
    with pytest.raises(IsolationError, match="invalid_report_environment"):
        validate_context(str(root), context)
