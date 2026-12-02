"""監査の積み残しの直しの柵（6.2.1 に向けて・版は上げない）。

- 監査 6.2.0（`docs/監査_6.2.0_2026-12-02.md`）の軽い 6・8・10。
- 監査 6.1.0（`docs/監査_6.1.0_2026-11-30.md`）の軽い 3・4・7・9（2 つ目の括りを開く前に要る物）。
"""
from __future__ import annotations

import datetime
import json
import os

import pytest

from tests.test_v620_autoset import ACCOUNT, CFG, NOW, _files, _write, acct  # noqa: F401
from thth import autoset, jst


# ================================================================== 6.2.0 の軽い 6. board の stuck の since と 1 枠

def _tight_setup(acct):  # noqa: F811
    for i in range(1, 9):
        _write(acct["queue_dir"], f"w6-{i:02d}.md", by="2026-09-10")
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=NOW)
    # 口座が止まっていた（9/10 の夕方まで回が来なかった）→ 置き直すと入り切らない。
    late = datetime.datetime(2026, 9, 10, 18, 0, tzinfo=jst.JST)
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=late)
    autoset.note_tight(ACCOUNT, CFG, _files(acct), now=late)
    return late


def test_620軽い6_置き切れない見込みのsinceは初めて見た時刻で読むたびの今にならない(acct):  # noqa: F811
    late = _tight_setup(acct)
    assert autoset.load(ACCOUNT)[autoset.TIGHT_KEY], "口座の回が初めて見た時刻を控える"
    # 次の回（30 分後）が置き直しても、控えの時刻は動かない。
    later = late + datetime.timedelta(minutes=30)
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=later)
    autoset.note_tight(ACCOUNT, CFG, _files(acct), now=later)
    for read_at in (later, late + datetime.timedelta(hours=2)):
        row = autoset.stuck_row(ACCOUNT, CFG, _files(acct), now=read_at)
        assert row["code"] == autoset.TIGHT
        assert row["since"] == jst.iso(late), (row["since"], read_at)


def test_620軽い6_見込みが消えた束の控えは落ちる(acct):  # noqa: F811
    late = _tight_setup(acct)
    # 出し切りを過ぎると見込みの束ではなくなる（過ぎた知らせの側へ）。
    after = datetime.datetime(2026, 9, 11, 9, 0, tzinfo=jst.JST)
    autoset.note_tight(ACCOUNT, CFG, _files(acct), now=after)
    assert autoset.load(ACCOUNT)[autoset.TIGHT_KEY] == {}
    assert late < after


def test_620軽い6_出し切りを過ぎた知らせのsinceは出し切りの時刻(acct):  # noqa: F811
    _write(acct["queue_dir"], "w6-01.md", by="2026-09-10")
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=NOW)
    deadline = jst.iso(autoset.deadline_for(datetime.date(2026, 9, 10), CFG))
    for read_at in (datetime.datetime(2026, 9, 11, 9, 0, tzinfo=jst.JST),
                    datetime.datetime(2026, 9, 12, 15, 0, tzinfo=jst.JST)):
        row = autoset.stuck_row(ACCOUNT, CFG, _files(acct), now=read_at)
        assert row["code"] == autoset.DEADLINE_PASSED and row["since"] == deadline, row


def test_620軽い6_関門の黄があってもboardのstuckにautoset_tightが読める形は同じ(acct, monkeypatch):  # noqa: F811
    from thth import post_gate, report
    late = _tight_setup(acct)
    gate = {"code": post_gate.CODE, "since": "2026-09-10T17:00:00+09:00",
            "what": "今日の投稿の上限に達したので、予約 1 本を 07:00 へ回しました（a.md）",
            "fix": "待てば 07:00 に出ます", "better": "1 日の予約の本数を上限の内に組むと、翌日へ回りません",
            "level": "yellow"}
    monkeypatch.setattr(post_gate, "stuck_row", lambda name, items: dict(gate) if name == ACCOUNT else None)
    board = report.board_summary(now=late + datetime.timedelta(hours=1))
    (row,) = [r for r in board["accounts"] if r.get("account") == ACCOUNT]
    stuck = row["stuck"]
    # 載るのは重いほう（関門の黄）で、キーと型はそのまま。隠れていた見込みは what に符丁と 1 文で添える。
    assert set(stuck) == set(gate) and all(type(stuck[k]) is type(gate[k]) for k in gate), stuck
    assert stuck["code"] == post_gate.CODE and stuck["since"] == gate["since"] and stuck["level"] == "yellow"
    assert stuck["what"].startswith(gate["what"]) and autoset.TIGHT in stuck["what"], stuck["what"]
    # 関門の黄が無ければ、今までどおり見込みの行がそのまま載る。
    monkeypatch.setattr(post_gate, "stuck_row", lambda name, items: None)
    board = report.board_summary(now=late + datetime.timedelta(hours=1))
    (row,) = [r for r in board["accounts"] if r.get("account") == ACCOUNT]
    assert row["stuck"]["code"] == autoset.TIGHT and "ほかにも" not in row["stuck"]["what"]


# ================================================================== 6.2.0 の軽い 8. 1 回の承認に束が 2 つ

N8 = 7


def _approve_first(capsys, paths):
    from thth import cli
    rc = cli.main(["approve", *paths, "--json"])
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_620軽い8_1回の承認に束が2つあるとあとの束の見込みは先の束の見込みを避ける(acct, capsys):  # noqa: F811
    first = [_write(acct["queue_dir"], f"a6-{i:02d}.md", by="2026-09-10", status="draft") for i in range(1, N8 + 1)]
    second = [_write(acct["queue_dir"], f"b6-{i:02d}.md", by="2026-09-10", publish_from="2026-09-09",
                     status="draft") for i in range(1, N8 + 1)]
    # 束ごとなら、どちらも 1 段目を通る（同じ期間に N8 本は入る）。
    for paths in (first, second):
        rc, out, err = _approve_first(capsys, paths)
        assert rc == 1 and json.loads(out)["status"] == "confirm_required", out + err
    # 2 つを 1 回で頼むと、合わせて入り切らないので 1 段目で断る（確定のあとの autoset_tight で知るのでなく）。
    rc, out, err = _approve_first(capsys, first + second)
    assert autoset.WINDOW_TOO_SMALL in out + err, out + err
    assert "confirm_required" not in out, out


# ================================================================== 6.2.0 の軽い 10. 画面のカードの 2 段目の断り

def _second_refusal_in_node(first_stage: dict, asked):
    """画面の `cardFrom` → 2 段目が confirm_required で断られた → `secondRefusal` の文（node が無ければ NO_NODE）。"""
    import shutil
    import subprocess
    from tests.test_v620_backlog import NO_NODE, _html, _js_fn
    node = shutil.which("node")
    if node is None:
        return NO_NODE
    html = _html()
    lines = [line for line in html.splitlines()
             if line.startswith(("var ACCOUNT=", "var CONFIRM=", "var LABEL=", "var state="))]
    fns = [_js_fn(html, name) for name in ("present", "cardFrom", "secondRefusal")]
    script = "\n".join([*lines, *fns,
                        "const d=JSON.parse(require('fs').readFileSync(0,'utf8'));",
                        "state.asked=d.asked;var card=cardFrom(d.first);",
                        "process.stdout.write(JSON.stringify({args:card.args,"
                        "text:secondRefusal({error:'confirm_required'},card),"
                        "other:secondRefusal({error:'confirm_mismatch'},card)}));"])
    got = subprocess.run([node, "-e", script], input=json.dumps({"first": first_stage, "asked": asked}),
                         capture_output=True, text=True, timeout=30)
    assert got.returncode == 0, got.stderr
    return json.loads(got.stdout)


FIRST10 = {"status": "confirm_required", "command": "approve", "account": "kopicha-threads",
           "confirm": "abcdefghijkl0123", "files": [{"file": "/srv/x/queue/b.md", "rel": "queue/b.md"},
                                                    {"file": "/srv/x/queue/a.md", "rel": "queue/a.md"}]}


def test_620軽い10_AIが呼んだ1段目の確定が合わなければどう呼び直すかを前向きに言う():
    from tests.test_v620_backlog import NO_NODE
    got = _second_refusal_in_node(FIRST10, None)
    if got is NO_NODE:
        pytest.skip("node が無い")
    text = got["text"]
    # 出ない側のまま（何もしていない）・なぜ・通る直し方（そのまま頼める呼び方）・より良く。
    assert text and "何もしていません" in text and "なぜ" in text and "通る直し方" in text and "より良く" in text, text
    assert "wait" in text and "並び" in text
    assert "thth_approve を account kopicha-threads と files（queue/b.md・queue/a.md の順）だけ" in text, text
    assert got["other"] is None  # confirm_mismatch は今までどおり THTH の断りの文


def test_620軽い10_画面が聞いた1段目なら10分を過ぎたときの言い方():
    from tests.test_v620_backlog import NO_NODE
    asked = {"command": "approve", "args": {"account": "kopicha-threads", "files": ["queue/b.md"]}}
    got = _second_refusal_in_node(FIRST10, asked)
    if got is NO_NODE:
        pytest.skip("node が無い")
    assert got["args"] == asked["args"]
    assert "10 分" in got["text"] and "通る直し方" in got["text"] and "AI に" not in got["text"], got["text"]


def test_620軽い10_画面の断りの行とWorkerの次の一手():
    from tests.test_v620_backlog import _html
    html = _html()
    assert "secondRefusal(d,state.card)" in html, "2 段目の confirm_required でカードの断りを出す"
    with open(os.path.join(os.path.dirname(__file__), "..", "callback", "src", "mcp.js"), encoding="utf-8") as f:
        assert "files の並びと wait の有無まで同じ" in f.read()
    from thth import refusal_catalog
    worker = refusal_catalog.door_parts("confirm_required", "worker")
    assert "files の並びと wait の有無まで同じ" in worker["fix"], worker


# ================================================================== 6.1.0 の軽い 3. 媒体と括りの照らしを打つたびに

from tests.test_t1_part_command import _ask, _issue, fake_hub, media  # noqa: E402,F401
from tests.test_ws_lane_login import home, world  # noqa: E402,F401


def test_610軽い3_媒体をほかの括りへ移したら前の括りの鍵ではhubを打てない(media, fake_hub, monkeypatch):  # noqa: F811
    from thth import server_passthrough, ws_admin
    monkeypatch.setattr(server_passthrough, "_environment_ok", lambda context: None)  # 世界は根の外（T1 の柵と同じ）
    from thth import workspaces_map as wm
    from thth.report_service import ReportServiceError
    context = _issue(media, 41)
    assert _ask(context)["rc"] == 0
    # 対応表で gamma を orchard へ移す（鍵は garden で出したまま・365 日生きる）。
    data = ws_admin._load_raw()
    data["media"]["gamma"] = "orchard"
    wm.write(data, ws_admin.map_path())
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(context)
    # 戻せば通る。表が読めないときは閉じる側。
    data["media"]["gamma"] = "garden"
    wm.write(data, ws_admin.map_path())
    assert _ask(context)["rc"] == 0
    with open(ws_admin.map_path(), "w", encoding="utf-8") as f:
        f.write("{")
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(context)


def test_610軽い3_断りの文は媒体が移った場合も言う():
    from thth import refusal_catalog
    entry = refusal_catalog.get("part_medium_unbound")
    assert "ほかの括りへ移った" in entry["why"] and "移った先の括り" in str(entry["fix"]) and entry["better"]


# ================================================================== 6.1.0 の軽い 4. main を移す台本と lane-media.json

@pytest.fixture
def _reopen_tombs(tmp_path):
    from tests import test_ws_main_move as t
    yield
    t._open_tombs(tmp_path)  # 開けない印だけ開けておく（後片付けは pytest・test_ws_main_move と同じ）


def test_610軽い4_mainを移すと鍵の媒体の控えも括りへ移り戻すと根へ戻る(tmp_path, monkeypatch, _reopen_tombs):
    from tests import test_ws_main_move as t
    root = t.build(tmp_path)
    record = {"schema": "thth.lane-media/1", "keys": {"cd" * 32: {"medium": "alphaproj", "lane": "alpha-desk"}}}
    t._write(root / "private" / "lane-media.json", json.dumps(record))
    before = t.snap(root)
    assert t.run("check", root) == 0
    assert t.run("move", root) == 0
    monkeypatch.setenv("THTH_ROOT", str(root))
    for name in ("THTH_WS", "THTH_ACCOUNTS_DIR", "THTH_WS_MAP"):
        monkeypatch.delenv(name, raising=False)
    from thth import accounts, lane_media
    monkeypatch.setattr(accounts, "APP_DIR", str(tmp_path / "noapp"))
    moved = root / "ws" / "main" / "private" / "lane-media.json"
    assert lane_media.path_for("main") == moved and moved.is_file()
    assert not (root / "private" / "lane-media.json").exists()
    assert lane_media.read("main") == record["keys"]
    assert t.run("back", root) == 0
    assert (root / "private" / "lane-media.json").is_file()
    after = t.snap(root)
    extra = set(after) ^ set(before)  # 移していた間に置いた止めの鍵のファイルだけ（test_ws_main_move と同じ）
    assert all(k.startswith("state/_leave/") and k.endswith(".lock") for k in extra), extra
    assert {k: v for k, v in after.items() if k not in extra} == before
    assert t.mv.PRIVATE_WS >= {"lane-keys.json", "lane-media.json"}


# ================================================================== 6.1.0 の軽い 7. 同じ名の口座が 2 つの括りに

from tests.test_admin_ws import OTHER, two  # noqa: E402,F401
from tests.test_v600_main_lane_key_worker import main_world  # noqa: E402,F401


def test_610軽い7_同じ名の口座が2つの括りにあるとadminの命令はtracebackでなく前向きに断る(two, capsys):  # noqa: F811
    from tests.conftest import make_account_json
    from thth import cli
    root, other = two
    # main にもある alpha-main と同じ名の台帳を、ほかの括りにも置く（timer の入口と同じ止まり）。
    make_account_json(str(other / "accounts"), "alpha-main", repo_dir=str(other / "repos" / "zed"),
                      project="alphaproj2", env=str(other / "secrets" / "a.env"),
                      token=str(other / "secrets" / "a.token"))
    rc = cli.main(["admin", "account", "alpha-main"])
    err = capsys.readouterr().err
    assert rc == 2, err
    assert err.startswith("account_in_two_workspaces: ") and "Traceback" not in err, err
    assert "通すには: " in err and "もっと良く: " in err, err
    rc = cli.main(["admin", "account", "alpha-main", "--json"])
    got = json.loads(capsys.readouterr().out)
    assert rc == 2 and got["error"] == "account_in_two_workspaces" and got["why"] and got["fix"] and got["better"]


def test_610軽い7_projectが2つの括りにあるときの符丁は目録の物():
    import inspect
    from thth import admin_ws, refusal_catalog
    assert "projects_in_two_workspaces" not in inspect.getsource(admin_ws)
    assert refusal_catalog.get("project_in_two_workspaces") is not None


# ================================================================== 6.1.0 の軽い 9. ラッパが先の旗を飛ばして admin を見分ける

@pytest.mark.parametrize("argv, main", [
    (["--json", "admin", "ws", "list"], False),
    (["--lane", "admin", "board"], True),        # --lane の値は命令の名ではない
    (["--lane=x", "--json", "admin", "ws", "list"], False),
    (["--json", "worker"], False),
    (["--json", "board"], True),
    (["admin", "ws", "list"], False),
    (["board", "admin"], True),                  # 命令の名は先頭の旗でない引数だけ
    (["--version"], True),
])
def test_610軽い9_ラッパは先の旗を飛ばして命令の名を見る(tmp_path, argv, main):
    import subprocess
    from tests.test_v453_approve_redo import _wrapper_env_cmd
    wrapper, env, log = _wrapper_env_cmd(tmp_path)
    subprocess.run(["/bin/bash", str(wrapper), *argv], env=env, text=True, timeout=30, check=True)
    line = log.read_text().splitlines()[-1]
    assert line.startswith("THTH_WS=main; export THTH_WS; ") is main, (argv, line)
