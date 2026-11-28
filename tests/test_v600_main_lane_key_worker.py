"""6.0.0 の本番の止まり（11/28 23:42〜）の柵: main の括りにレーンの鍵が 1 行あっても worker が止まらない。

起きたこと: masaru が claude.ai のコネクタを「読むだけ」で許し、`private/lane-keys.json`（main の括りの表）に 1 行入った。
`report_http.load_credentials` がレーンの鍵の資格を足し、worker の `run_once` の起動前の検めが、その資格（main の全口座）の
秘密の道（`~/.config/thth/…`）を `resource_outside_root` で断り、worker が丸ごと exit 2 を 5 秒おきに繰り返した。

決め（THTH開発 第24 の頼み）:
1. レーンの鍵の 1 行の検めが落ちても、worker と報告の口は丸ごと止まらない（その行だけ使えないと言って続ける）。
   資格のファイルの行は今までどおり止める。
2. main の括りのレーンの鍵は、main の口座の秘密が根の外にあっても通る（main は秘密を括りの外に置いてよい）。
   ほかの資源の道（repo・state など）は今までどおり根の下。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import make_account_json

LANE = "connector-claude-ai-87035c"
OWNER = "gamma"


def _key(n):
    return hashlib.sha256(f"v600-lane-{n}".encode()).hexdigest()


@pytest.fixture
def main_world(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("THTH_ROOT", str(root))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("THTH_WS", "THTH_ACCOUNTS_DIR", "THTH_WS_MAP", "THTH_LANE"):
        monkeypatch.delenv(name, raising=False)
    import thth.accounts as accounts_mod
    monkeypatch.setattr(accounts_mod, "APP_DIR", str(tmp_path / "app"))
    monkeypatch.setenv("THTH_APP_DIR", str(tmp_path / "app"))
    (root / "accounts").mkdir(mode=0o700)
    for name in ("alpha", "beta"):
        repo = root / "repos" / name
        (repo / "docs" / "sns" / "queue").mkdir(parents=True)
        (repo / "data" / "sns" / "replies").mkdir(parents=True)
    # alpha は秘密も根の下。beta は秘密が根の外（本番の asmon-kanto-fb と同じ形・main ではよい決まり）。
    make_account_json(str(root / "accounts"), "alpha-main", repo_dir=str(root / "repos" / "alpha"), project="alphaproj")
    make_account_json(str(root / "accounts"), "beta-main", repo_dir=str(root / "repos" / "beta"), project="betaproj",
                      env="~/.config/thth/beta-main.env", token="~/.config/thth/beta-main.token")
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    private = root / "private"
    private.mkdir(mode=0o700)
    path = private / "report-credentials.json"
    path.write_text(json.dumps({"schema_version": 1, "root": str(root), "credentials": [
        {"sha256": _key("file"), "expires_at": expires, "revoked": False, "accounts": {"alpha-main": "alphaproj"},
         "scope": "user", "writes": False, "actor": OWNER}]}))
    path.chmod(0o600)
    from thth import lane_keys
    lane_keys.change("main", lambda keys: keys.append(
        {"sha256": _key("lane"), "expires_at": expires, "revoked": False, "actor": OWNER, "workspace": "main",
         "lane": LANE, "writes": False}) or True)
    return root, str(path)


def _quiet_worker(monkeypatch):
    """worker の検めのあとの外への道（招待・動きの一覧・Webhook）は止める（ここで見るのは検めだけ）。"""
    from thth import activity, invites, webhook
    monkeypatch.setattr(invites, "run_once", lambda path: None)
    monkeypatch.setattr(activity, "run_once", lambda path: None)
    monkeypatch.setattr(webhook, "run_due", lambda: None)


def _lane_context(path):
    from thth import lane_keys
    (context,) = [c for d, _e, _r, c in lane_keys.contexts(path) if d == _key("lane")]
    return context


def test_the_main_lane_key_covers_an_account_whose_secret_is_outside_the_root(main_world):
    """本番の形の写し: main のレーンの鍵の資格に、秘密が根の外の口座が入る。前の検めはこれを断っていた。"""
    from thth.report_isolation import IsolationError, validate_environment
    root, path = main_world
    context = _lane_context(path)
    assert context.workspace == "main" and context.lane == LANE and context.writes is False
    assert set(context.allowed_accounts) == {"alpha-main", "beta-main"}
    with pytest.raises(IsolationError, match="resource_outside_root"):
        validate_environment(str(root), context.allowed_accounts, allow_empty=True)


def test_worker_run_once_passes_with_one_main_lane_key(main_world, monkeypatch, capsys):
    from thth import worker
    root, path = main_world
    _quiet_worker(monkeypatch)
    worker.run_once(path)
    assert "lane_key_environment_refused" not in capsys.readouterr().err


def test_main_lane_key_still_refuses_a_repo_outside_the_root(main_world, tmp_path):
    """秘密だけ外を許す。repo などほかの資源の道は今までどおり根の下でなければ断る。"""
    from thth import accounts
    from thth.report_isolation import IsolationError, validate_context
    root, path = main_world
    (tmp_path / "elsewhere").mkdir()
    make_account_json(str(root / "accounts"), "gamma-main", repo_dir=str(tmp_path / "elsewhere"), project="gammaproj")
    with pytest.raises(IsolationError, match="resource_outside_root"):
        validate_context(str(root), _lane_context(path))
    assert accounts.current_workspace() == "main"


def test_a_lane_key_that_fails_the_check_does_not_stop_the_worker(main_world, monkeypatch, tmp_path, capsys):
    from thth import worker
    root, path = main_world
    (tmp_path / "elsewhere").mkdir()
    make_account_json(str(root / "accounts"), "gamma-main", repo_dir=str(tmp_path / "elsewhere"), project="gammaproj")
    _quiet_worker(monkeypatch)
    ran = []
    from thth import webhook
    monkeypatch.setattr(webhook, "run_due", lambda: ran.append(True))
    worker.run_once(path)
    err = capsys.readouterr().err
    assert f"lane_key_environment_refused: main {LANE}" in err
    assert ran == [True], "the worker went on to the rest of its loop"


def test_a_broken_file_credential_still_stops_the_worker(main_world, monkeypatch, tmp_path):
    """資格のファイルの行（運営者の置いた資格）が崩れたら、今までどおり止めて気づかせる。"""
    from thth import worker
    from thth.report_isolation import IsolationError
    root, path = main_world
    (tmp_path / "elsewhere").mkdir()
    make_account_json(str(root / "accounts"), "alpha-main", repo_dir=str(tmp_path / "elsewhere"), project="alphaproj")
    _quiet_worker(monkeypatch)
    with pytest.raises(IsolationError):
        worker.run_once(path)


def test_the_report_server_opens_with_one_main_lane_key(main_world):
    from thth import report_http
    root, path = main_world
    server = report_http.PrivateReportServer(path, port=0)
    try:
        assert server.server_address[1] > 0
    finally:
        server.server_close()


def test_remote_read_board_goes_through_for_the_main_lane_key(main_world):
    """リモートの読む道（thth_board → 通り道 ws_command）が、main のレーンの鍵で答えを返す。"""
    from thth import server_passthrough
    root, path = main_world
    got = server_passthrough.execute(_lane_context(path),
                                     {"operation": "ws_command", "account": "beta-main", "argv": ["board", "--json"]})
    assert got["workspace"] == "main"
    assert got["rc"] == 0, got["stderr"]
    assert "accounts" in json.loads(got["stdout"])


def test_after_the_worker_makes_a_main_lane_key_the_next_check_still_passes(main_world, monkeypatch, capsys):
    """第24 11/28 23:54: 表を脇へ置いても、Worker に残っていた lane_key の頼みを worker が拾って表を作り直した。
    頼みを処理して main のレーンの鍵ができたあとの次の一巡の検めで、worker が落ちないこと。"""
    from thth import activity, lane_keys, worker
    root, path = main_world
    (root / "workspaces.json").write_text(json.dumps({"schema": "thth.workspaces/1", "unlisted": "main",
                                                      "workspaces": {"main": {"owner": OWNER, "lead": "media-hub"}},
                                                      "media": {}}))
    lane_keys.change("main", lambda keys: keys.clear() or True)  # 脇へ置いたあとの形（表に行が無い）
    _quiet_worker(monkeypatch)
    worker.run_once(path)
    # Worker に残っていた頼み（読むだけのコネクタ）を拾って、main の表に作る。
    got = activity.apply(OWNER, {"id": "C" * 43, "kind": "lane_key", "workspace": None, "lane": LANE,
                                 "sha256": _key("again"), "writes": False}, path)
    assert got["outcome"] == "done" and got["workspace"] == "main", got
    assert [row["lane"] for row in lane_keys.read("main")] == [LANE]
    worker.run_once(path)  # 次の一巡
    assert "lane_key_environment_refused" not in capsys.readouterr().err
