"""リモートの board が main（33 口座）で切れない（受け入れ 6.0.1 の気づき 1・THTH開発 第24 11/29 の頼み）。

11/29 の本番: main 33 口座の `board --json` が 6 万字を超え、通り道の上限（`server_passthrough.OUT_MAX`）で切れて
`truncated: true`。切れた答えは JSON として読めないので、Worker は文字のまま渡し（`callback/src/mcp.js` の finish）、
claude.ai の画面は「表示できる結果が不足しています」になった。直し: 通り道が board を小さな形
（`thth/remote_board.py`）にして返す。切るときも JSON の形を保つ。
"""
from __future__ import annotations

import json

import pytest

from tests.conftest import make_account_json
from tests.test_v600_main_lane_key_worker import LANE, _lane_context, main_world  # noqa: F401

N_ACCOUNTS = 33


def _thirty_three(root):
    """main_world の 2 口座に 31 口座を足して 33 口座。どの口座の repo も根の下・秘密も根の下。"""
    for i in range(N_ACCOUNTS - 2):
        name = f"acct{i:02d}-main"
        repo = root / "repos" / name
        (repo / "docs" / "sns" / "queue").mkdir(parents=True)
        (repo / "data" / "sns" / "replies").mkdir(parents=True)
        make_account_json(str(root / "accounts"), name, repo_dir=str(repo), project=f"proj{i:02d}")


def _full_board(monkeypatch, root):
    import contextlib
    import io
    from thth import cli
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = cli.main(["board", "--json"])
    assert rc == 0
    return out.getvalue()


def test_main_with_33_accounts_board_is_long(main_world, monkeypatch):
    """この世界が本番の形の写しであること: 小さくしない board は通り道の上限を超える。"""
    from thth import server_passthrough
    root, path = main_world
    _thirty_three(root)
    full = _full_board(monkeypatch, root)
    print("full board chars:", len(full))
    assert len(json.loads(full)["accounts"]) == N_ACCOUNTS
    assert len(full) > server_passthrough.OUT_MAX


def _remote_board(path):
    from thth import server_passthrough
    return server_passthrough.execute(_lane_context(path),
                                      {"operation": "ws_command", "account": "alpha-main", "argv": ["board", "--json"]})


def test_remote_board_for_33_accounts_comes_back_whole_as_json(main_world):
    root, path = main_world
    _thirty_three(root)
    assert LANE.startswith("connector-")
    got = _remote_board(path)
    assert got["rc"] == 0, got["stderr"]
    assert got["truncated"] is False
    board = json.loads(got["stdout"])          # 切れていない JSON
    assert board["schema"] == "thth.board.remote/1" and board["board_schema"] == "thth.board/1"
    assert len(board["accounts"]) == N_ACCOUNTS and "accounts_omitted" not in board
    assert "names_only_from" not in board["compact"]
    row = next(r for r in board["accounts"] if r["account"] == "beta-main")
    # 画面（queue.html の draw）と AI が読む欄は残る。
    for key in ("account", "project", "approved_waiting", "type_mismatch", "unapproved_soon", "held_soon"):
        assert key in row, key
    # 落とす欄（台帳の置き場・版の細部）。
    assert "accounts_dir" not in board and "release_check" not in board.get("app", {})
    assert len(got["stdout"]) <= 30000


def test_screen_reads_the_small_board(main_world):
    """画面の ththRender は output.accounts が並びなら描く（`mcp/ui/queue.html` の known）。"""
    root, path = main_world
    _thirty_three(root)
    board = json.loads(_remote_board(path)["stdout"])
    assert isinstance(board["accounts"], list) and all(isinstance(r, dict) for r in board["accounts"])
    html = open("mcp/ui/queue.html", encoding="utf-8").read()
    assert "Array.isArray(d.accounts)" in html


def test_compact_keeps_json_when_over_the_budget():
    """上限を超えても JSON の形を保ち、後ろの口座を名前だけ→落として数を残す。"""
    from thth import remote_board
    rows = [{"account": f"a{i:03d}", "project": "p" * 200, "approved_waiting": 1,
             "unapproved_soon": {"count": 50, "paths": [f"docs/sns/queue/{j}.md" for j in range(50)]},
             "held_soon": {"count": 0, "items": []}, "error": None} for i in range(400)]
    board = {"schema": "thth.board/1", "accounts": rows, "generated_at": "x", "accounts_dir": {"path": "/srv"}}
    small = remote_board.compact(board, budget=8000)
    text = json.dumps(small, ensure_ascii=False, separators=(",", ":"))
    assert len(text) <= 8000
    assert json.loads(text)["schema"] == "thth.board.remote/1"
    roomy = remote_board.compact({**board, "accounts": rows[:3]}, budget=10 ** 6)
    assert roomy["accounts"][0]["unapproved_soon"]["paths_more"] == 45
    assert len(roomy["accounts"][0]["unapproved_soon"]["paths"]) == remote_board.LIST_MAX
    assert small["accounts_omitted"] > 0 and small["compact"]["names_only_from"] == 0
    assert set(small["accounts"][-1]) <= {"account", "error"}


@pytest.mark.parametrize("stdout", ['{"error": "accounts_dir_unreadable"}', "not json"])
def test_compact_leaves_other_answers_alone(stdout):
    from thth import remote_board
    got = remote_board.compact_text(stdout)
    assert got is None or json.loads(got) == json.loads(stdout)


def test_cli_lane_keeps_the_full_board_while_it_fits(main_world):
    """CLI のレーン（connector- でない）は、上限に収まる間は今までの全部の欄（hub が名前で読む形）。"""
    from dataclasses import replace
    from thth import server_passthrough
    root, path = main_world
    other = replace(_lane_context(path), lane="desk")
    got = server_passthrough.execute(other, {"operation": "ws_command", "account": "alpha-main",
                                             "argv": ["board", "--json"]})
    board = json.loads(got["stdout"])
    assert board["schema"] == "thth.board/1" and "accounts_dir" in board


def test_cli_lane_gets_the_small_board_when_the_full_one_is_too_long(main_world):
    from dataclasses import replace
    from thth import server_passthrough
    root, path = main_world
    _thirty_three(root)
    other = replace(_lane_context(path), lane="desk")
    got = server_passthrough.execute(other, {"operation": "ws_command", "account": "alpha-main",
                                             "argv": ["board", "--json"]})
    assert got["truncated"] is False
    assert len(json.loads(got["stdout"])["accounts"]) == N_ACCOUNTS


# --------------------------------------------------------------------------- 監査 6.0.1 の軽い 4

@pytest.mark.parametrize("account", ["alpha-main", "beta-main"])
def test_main_lane_key_can_use_account_status(main_world, account):
    """通り道でない口（account_status）も、main のレーンの鍵で答える（beta-main は秘密が根の外）。
    6.0.1 までは `server_writes.current` が括りにも入らず外も許さない古い検めを呼び、request_failed だった。"""
    from thth import api_requests
    from tests.test_v601_lane_key_remote_gate import _item, _owner_map
    from tests.test_v600_main_lane_key_worker import OWNER, _key
    root, path = main_world
    _owner_map(root)
    got = api_requests.handle(OWNER, _item(account, "account_status", {}, _key("lane")), path)
    assert "error" not in got["result"], got["result"]


def test_diagnose_does_not_report_an_isolation_problem_for_the_main_lane_key(main_world):
    from thth import admin_diagnose
    root, path = main_world
    assert admin_diagnose._isolation(_lane_context(path)) is None


# --------------------------------------------------------------------------- 監査 6.0.1 の軽い 1

def test_a_failing_lane_key_is_said_once_and_shown_on_the_board(main_world, monkeypatch, tmp_path, capsys):
    """落ちたレーンの鍵の知らせは、顔ぶれが変わったときだけ 1 行。board（JSON・人向け・リモートの小さな形）にも出る。"""
    from thth import cli, worker
    from tests.test_v600_main_lane_key_worker import _quiet_worker
    from tests.test_v601_lane_key_remote_gate import _break_main
    root, path = main_world
    _quiet_worker(monkeypatch)
    worker.run_once(path)
    assert "lane_key_environment_refused" not in capsys.readouterr().err
    _break_main(root, tmp_path)
    for _ in range(3):
        worker.run_once(path)
    err = capsys.readouterr().err
    assert err.count("lane_key_environment_refused") == 1, err
    board = json.loads(_remote_board_text(path))
    assert [{k: r[k] for k in ("workspace", "lane", "reason")} for r in board["app"]["lane_key_refusals"]] == [
        {"workspace": "main", "lane": LANE, "reason": "resource_outside_root"}]
    assert all(r["at"] for r in board["app"]["lane_key_refusals"])
    assert cli.main(["board"]) == 0
    assert f"レーンの鍵が使えません**: 括り main・レーン {LANE}" in capsys.readouterr().out
    # 直すと 1 行で戻り、board から消える。
    (root / "accounts" / "gamma-main.json").rename(tmp_path / "gamma-main.json.aside")
    worker.run_once(path)
    worker.run_once(path)
    err = capsys.readouterr().err
    assert err.count(f"lane_key_environment_ok: main {LANE}") == 1 and "refused" not in err, err
    assert json.loads(_remote_board_text(path))["app"]["lane_key_refusals"] == []


def _remote_board_text(path):
    from dataclasses import replace
    from thth import server_passthrough
    # 検めに落ちた鍵では通り道に入れないので、写しの資格（同じ括り・別のレーン・検めを通す口座だけ）で読む。
    context = replace(_lane_context(path), lane="connector-probe", allowed_accounts={"alpha-main": "alphaproj"})
    import thth.server_passthrough as sp
    original = sp._environment_ok
    sp._environment_ok = lambda c: None
    try:
        got = server_passthrough.execute(context, {"operation": "ws_command", "account": "alpha-main",
                                                   "argv": ["board", "--json"]})
    finally:
        sp._environment_ok = original
    assert got["rc"] == 0, got["stderr"]
    return got["stdout"]


def test_一番上の欄そのものが大きくても上限に収まる():
    """監査 6.0.2 の軽い 2: running や落ちたレーンの行が大きいと、口座を全部落としても上限を超えた。"""
    from thth import remote_board
    board = {"schema": "thth.board/1", "generated_at": "x", "running": [{"cmd": "大" * 141000}],
             "accounts": [{"account": "a", "approved_waiting": 1}]}
    small = remote_board.compact(board)
    text = json.dumps(small, ensure_ascii=False, separators=(",", ":"))
    assert len(text) <= remote_board.BUDGET
    assert small == {"schema": "thth.board.remote/1", "compact": {"overflow": True, "full": remote_board.FULL}}
