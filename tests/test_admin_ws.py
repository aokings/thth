"""`thth admin` の下の命令は括りを選ぶ（監査 6.0.0 の 8・確かめ_監査6.0.0の8_adminと括り_2026-11-29.md の 2〜6）。

`admin` は名指しの印があっても名指し無しで通る（`cli.NO_NAME_COMMANDS`）。中で括りを選ばないと、名指しの無い
打ち方は黙って main の物だけを読んでいた。直し（`thth/admin_ws.py`）:

- admin の下の命令は全部 `admin_ws.across()` の中で打つ（`admin_report.register` が包む）。一覧と数えは全部の括り。
- 口座・project・報告の id・広場の id・持ち主の組を名指しする命令は、その物のある括りに入る。
- 同じ部品を board・morning（括りの中の命令）が呼ぶときは、今の括りだけ（ほかの括りの物を混ぜない）。
- 招待の名前の空きは全部の括りで見る。招待の記録と作る口座は main のまま（審査員の道・今の答えを変えない）。
- deletion sync と admin_log の置き場は審査の間は変えない（`admin_ws.PARTS` の later）。

柵: 括りを 2 つ置き、ほかの括りにだけある口座・報告・project を admin の命令が拾うこと。
"""
from __future__ import annotations

import argparse
import json
import os

import pytest

from tests.conftest import make_account_json
from tests.test_v600_main_lane_key_worker import main_world  # noqa: F401
from thth import accounts, admin_ws, cli

OTHER = "zed-other"


@pytest.fixture
def two(main_world):  # noqa: F811
    """main_world（main に alpha-main・beta-main）に、括り other と口座 zed-other（project zedproj）を足す。"""
    root, path = main_world
    ws = root / "ws" / "other"
    (ws / "accounts").mkdir(parents=True, mode=0o700)
    repo = ws / "repos" / "zed"
    (repo / "docs" / "sns" / "queue").mkdir(parents=True)
    (repo / "data" / "sns" / "replies").mkdir(parents=True)
    (ws / "secrets").mkdir(mode=0o700)
    make_account_json(str(ws / "accounts"), OTHER, repo_dir=str(repo), project="zedproj",
                      env=str(ws / "secrets" / f"{OTHER}.env"), token=str(ws / "secrets" / f"{OTHER}.token"))
    return root, ws


def _json(capsys, *argv):
    rc = cli.main(list(argv))
    out = capsys.readouterr().out
    assert rc == 0, out
    return json.loads(out)


# ------------------------------------------------------------------ 部品の一覧（新しい部品の入れ忘れを止める）

def _admin_parser():
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return sub.choices["admin"]


def _leaves(parser, path=()):
    func = parser._defaults.get("func")
    if func is not None:
        yield path, func
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from _leaves(child, (*path, name))


def test_every_admin_command_is_wrapped():
    """admin の下の命令は全部 `admin_ws` が包む（包まない命令は名指し無しで main だけを読む）。"""
    leaves = list(_leaves(_admin_parser()))
    assert len(leaves) > 40
    bare = [" ".join(path) for path, func in leaves if not getattr(func, "_admin_across", False)]
    assert bare == []


def test_every_admin_part_has_a_way_to_choose_workspaces():
    """`admin_report.register` が足す部品は全部 `admin_ws.PARTS` に載る（選び方を決めずに足させない）。"""
    import inspect
    import re
    from thth import admin_report
    source = inspect.getsource(admin_report.register)
    parts = set(re.findall(r"from \. import (\w+)", source)) | {"admin_report"}
    assert parts == set(admin_ws.PARTS), parts ^ set(admin_ws.PARTS)
    assert set(admin_ws.PARTS.values()) <= {"walk", "common", "named", "later"}


# ------------------------------------------------------------------ 一覧と名指し

def test_inventory_lists_the_other_workspace(two, capsys):
    got = _json(capsys, "admin", "inventory", "--json")
    rows = got["by_account"]
    assert OTHER in rows and rows[OTHER]["workspace"] == "other"
    # main の行の形は今のまま（workspace を足さない）。
    assert "workspace" not in rows["alpha-main"]


def test_account_by_name_enters_its_workspace(two, capsys):
    got = _json(capsys, "admin", "account", OTHER, "--json")
    assert list(got["by_account"]) == [OTHER] and got["by_account"][OTHER]["ledger"] == "available"


def test_tokens_cover_every_workspace(two, capsys):
    got = _json(capsys, "admin", "tokens", "--json")
    assert OTHER in {row["account"] for row in got["tokens"]}


def test_watch_show_by_name_enters_its_workspace(two, capsys):
    got = _json(capsys, "admin", "watch", "show", OTHER, "--json")
    assert got["account"] == OTHER


def test_budget_x_posts_counts_every_workspace_under_admin_only(two):
    from thth import budget_x_posts
    with admin_ws.across():
        assert OTHER in budget_x_posts.report()["accounts"]
    # board・morning（括りの中の命令）からは今の括りだけ。名指しが無ければ main。
    assert OTHER not in budget_x_posts.report()["accounts"]
    with accounts.use_workspace("other"):
        assert set(budget_x_posts.report()["accounts"]) == {OTHER}


def test_meta_watch_sees_every_workspace_under_admin_only(two):
    from thth import permission_watch
    with admin_ws.across():
        rows = permission_watch._rows(permission_watch.jst.now_jst())
    assert {(row["name"], row["ws"]) for row in rows} >= {(OTHER, "other"), ("alpha-main", "main")}
    rows = permission_watch._rows(permission_watch.jst.now_jst())
    assert OTHER not in {row["name"] for row in rows}


def test_reports_list_and_show_cover_every_workspace(two, capsys):
    from thth import report_inbox
    with accounts.use_workspace("other"):
        filed = report_inbox.file_report(OTHER, kind="bug", title="ほかの括り", body="中身", by="other-session")
    got = _json(capsys, "admin", "reports", "list", "--json")
    row = next(r for r in got["reports"] if r["report_id"] == filed["report_id"])
    assert row["workspace"] == "other"
    shown = _json(capsys, "admin", "reports", "show", filed["report_id"], "--json")
    assert shown["report_id"] == filed["report_id"]
    # 括りの中の一覧（名指しの無い報告の口）には出ない。
    assert filed["report_id"] not in {r["report_id"] for r in report_inbox.list_reports()["reports"]}


def test_plaza_join_by_project_lands_in_its_workspace(two, capsys):
    from thth import plaza
    _json(capsys, "admin", "plaza", "join", "zedproj", "--by", "admin-session", "--json")
    with accounts.use_workspace("other"):
        assert "zedproj" in plaza.members()
    assert "zedproj" not in plaza.members()
    listed = _json(capsys, "admin", "plaza", "list", "--json")
    assert "zedproj" in listed["joined_projects"]


# ------------------------------------------------------------------ 招待（審査員の道）

def test_invite_name_must_be_free_in_every_workspace(two):
    from thth import invites
    assert invites._account_free("brand-new") is True
    assert invites._account_free(OTHER) is False
    assert invites._account_free("alpha-main") is False


def test_invite_records_stay_in_main(two, capsys, monkeypatch):
    """招待の口（作る・一覧）は名指しの括りに入らず main のまま。括りが増えても招待の置き場は変わらない。"""
    leaves = dict(_leaves(_admin_parser()))
    assert ("invite", "create") in leaves and ("draft", "put") in leaves
    with admin_ws.across():
        assert admin_ws._target_workspace(argparse.Namespace(project="zedproj"), ("invite", "create")) is None
        assert admin_ws._target_workspace(argparse.Namespace(account=OTHER), ("draft", "put")) is None
        assert admin_ws._target_workspace(argparse.Namespace(account=OTHER), ("watch", "show")) == "other"


def test_main_only_world_answers_as_before(main_world, capsys):  # noqa: F811
    """括りが main だけなら、回すのは main だけ・どの名指しも main・行に workspace を足さない。"""
    with admin_ws.across():
        assert admin_ws.workspaces() == ["main"]
        assert admin_ws.of_account("alpha-main") == "main"
        assert admin_ws.of_account("nobody") == "main"
        assert admin_ws.of_project("alphaproj") == "main"
    got = _json(capsys, "admin", "inventory", "--json")
    assert all("workspace" not in row for row in got["by_account"].values())
    from thth import invites
    assert invites._account_free("alpha-main") is False and invites._account_free("brand-new") is True


def test_a_named_admin_command_stays_in_that_workspace(two, monkeypatch, capsys):
    """名指し（THTH_WS）のある admin の命令は、その括りだけ。"""
    monkeypatch.setenv("THTH_WS", "other")
    got = _json(capsys, "admin", "inventory", "--json")
    assert set(got["by_account"]) == {OTHER}
