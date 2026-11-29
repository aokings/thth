"""段 T2 の柵: レーンの鍵と媒体の結び付き（設計 第2版 §2.2・§2.6 の T2・§7「鍵と媒体の控え」）。

- 媒体がその括りの物でなければ、VM は鍵を出さない（前向きな断り `medium_not_in_workspace`）。
- 媒体を添えた鍵には、隣のファイル `lane-media.json` に「hash → 媒体・レーン」の控えが付く。鍵の行は 7 欄のまま。
- 控えの無い鍵（前に出した鍵・コネクタの鍵）でも THTH の命令は通る。媒体を引く関数は None（段 T1 が断りに使う）。
  取り消した鍵・入れ替わった前の鍵の媒体も引けない。
- 6.0.0 の形の読み手（`git show v6.0.0:thth/lane_keys.py`・鍵の行 7 欄）が、T2 のあとの表を読める。
- 古い VM（6.0.0 の `_valid_lane_action`・`medium` を知らない）は媒体付きの頼みを断るだけで、鍵を作らない。
- CLI: `--medium` を start に足し、手元の鍵のファイルに表示用の `medium` を書く（古い読み手 `load` も読める）。
  `--medium` が無ければレーンの名の頭から当て、当たらず端末でもなければ `medium_required` で断る（start を打たない）。
"""
from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tests.test_ws_lane_login import LANE, OWNER, Login, _key, home, world  # noqa: F401

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _environment_gate_off(monkeypatch):
    """世界は repo を根の外に置くので、置き場の検め（`server_passthrough._environment_ok`）は外す（test_ws_lane_login と同じ）。"""
    from thth import server_passthrough
    monkeypatch.setattr(server_passthrough, "_environment_ok", lambda context: None)


@pytest.fixture
def media(world):
    """対応表に媒体を載せる: garden（持ち主 gamma）に gamma と gamma-shop・orchard（持ち主 delta）に delta。"""
    from thth import ws_admin
    for ws, medium in (("garden", "gamma"), ("garden", "gamma-shop"), ("orchard", "delta")):
        ws_admin.media_add(ws, medium)
    return world


def _old_module(name, path):
    """6.0.0 のファイルを、今の `thth` の中の別の名の部品として読み込む（相対の import は今の部品を引く）。"""
    try:
        source = subprocess.run(["git", "show", f"v6.0.0:{path}"], capture_output=True, text=True, timeout=20, cwd=REPO)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git が無い")
    if source.returncode != 0:
        pytest.skip("v6.0.0 が読めない")
    module = types.ModuleType("thth." + name)
    module.__package__ = "thth"
    module.__file__ = str(REPO / path)
    sys.modules["thth." + name] = module
    try:
        exec(compile(source.stdout, str(REPO / path), "exec"), module.__dict__)
    finally:
        sys.modules.pop("thth." + name, None)
    return module


def _lane_rows(workspace="garden"):
    from thth import lane_keys
    return [row for row in lane_keys.read(workspace) if row["lane"] == LANE]


# ---- VM: 括りの物でない媒体では鍵を出さない ----------------------------------------------------------------

@pytest.mark.parametrize("medium", ["delta", "nowhere"])
def test_a_medium_outside_the_workspace_gets_no_key(media, medium):
    from thth import activity, lane_media
    root, path = media
    with pytest.raises(ValueError, match="medium_not_in_workspace"):
        activity.issue_lane_key(path, OWNER, None, LANE, _key(1), medium=medium)
    assert _lane_rows() == []
    assert lane_media.read("garden") == {}
    # Worker から来た頼み（sync の操作）でも同じ断りが端末へ返る。
    got = activity.apply(OWNER, {"id": "A" * 43, "kind": "lane_key", "workspace": "garden", "lane": LANE,
                                 "sha256": _key(2), "medium": medium}, path)
    assert (got["outcome"], got["reason"]) == ("failed", "medium_not_in_workspace")
    assert _lane_rows() == []


def test_the_refusal_says_why_and_how_to_pass():
    from thth.refusal_catalog_part_ws import ENTRIES
    entry = ENTRIES["medium_not_in_workspace"]
    assert "鍵を作っていません" in entry["why"] and "--medium" in entry["fix"] and entry["better"]


# ---- VM: 控えが付く・鍵の行は 7 欄のまま -------------------------------------------------------------------

def test_a_medium_in_the_workspace_gets_a_key_and_a_record(media):
    from thth import activity, lane_keys, lane_media
    root, path = media
    assert activity.issue_lane_key(path, OWNER, None, LANE, _key(3), medium="gamma-shop") == ("garden", "gamma-garden")
    (row,) = _lane_rows()
    assert set(row) == lane_keys.FIELDS and len(row) == 7
    assert lane_media.read("garden") == {_key(3): {"medium": "gamma-shop", "lane": LANE}}
    assert oct(lane_media.path_for("garden").stat().st_mode & 0o777) == "0o600"
    assert lane_media.path_for("garden").parent == lane_keys.path_for("garden").parent
    assert lane_media.medium_of(_key(3)) == "gamma-shop"
    assert lane_media.lookup(_key(3)) == {"workspace": "garden", "lane": LANE, "medium": "gamma-shop"}
    # 同じ操作が 2 度来ても控えは 1 つ。Worker の頼みの形（medium 付き）でも同じ。
    got = activity.apply(OWNER, {"id": "B" * 43, "kind": "lane_key", "workspace": None, "lane": LANE,
                                 "sha256": _key(3), "medium": "gamma-shop"}, path)
    assert got["outcome"] == "done"
    assert len(_lane_rows()) == 1 and len(lane_media.read("garden")) == 1


def test_the_previous_and_the_revoked_key_have_no_medium(media):
    from thth import activity, lane_media
    root, path = media
    activity.issue_lane_key(path, OWNER, None, LANE, _key(4), medium="gamma")
    activity.issue_lane_key(path, OWNER, None, LANE, _key(5), medium="gamma")
    assert lane_media.medium_of(_key(4)) is None, "the previous key of the lane is revoked"
    assert lane_media.medium_of(_key(5)) == "gamma"
    activity.revoke_lane_key(OWNER, "garden", _key(5))
    assert lane_media.medium_of(_key(5)) is None
    # 落ちた行の控えは、次の発行で落ちる（ファイルが増え続けない）。
    activity.issue_lane_key(path, OWNER, None, LANE, _key(6), medium="gamma")
    activity.issue_lane_key(path, OWNER, None, LANE, _key(7), medium="gamma")
    assert _key(4) not in lane_media.read("garden")


# ---- 控えの無い鍵: THTH の命令は通る・媒体は None ---------------------------------------------------------

@pytest.mark.parametrize("lane", [LANE, "connector-claude-ai"])
def test_a_key_without_a_record_still_runs_thth_commands(media, monkeypatch, lane):
    from thth import activity, lane_keys, lane_media
    from thth import server_passthrough as sp
    root, path = media
    activity.issue_lane_key(path, OWNER, None, lane, _key(8))
    assert lane_media.read("garden") == {}
    assert lane_media.medium_of(_key(8)) is None and lane_media.lookup(_key(8)) is None
    (context,) = [c for d, _e, _r, c in lane_keys.contexts(path) if d == _key(8)]
    assert (context.workspace, context.lane) == ("garden", lane)

    class Done:
        returncode, stdout, stderr = 0, "BOARD", ""

    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **k: Done())
    out = sp.execute(context, {"operation": "ws_command", "account": "gamma-garden", "argv": ["board"]})
    assert out["workspace"] == "garden" and "error" not in out


def test_a_broken_record_file_does_not_stop_the_keys(media):
    from thth import activity, lane_keys, lane_media
    root, path = media
    activity.issue_lane_key(path, OWNER, None, LANE, _key(9), medium="gamma")
    lane_media.path_for("garden").write_text("{")
    assert lane_media.medium_of(_key(9)) is None
    assert [d for d, *_ in lane_keys.contexts(path) if d == _key(9)] == [_key(9)]


# ---- 6.0.0 の読み手と、古い VM -----------------------------------------------------------------------------

def test_the_600_reader_reads_the_table_after_t2(media):
    from thth import activity
    root, path = media
    activity.issue_lane_key(path, OWNER, None, LANE, _key(10), medium="gamma")
    activity.issue_lane_key(path, OWNER, None, "gamma-two", _key(11))
    old = _old_module("_v600_lane_keys", "thth/lane_keys.py")
    rows = old.read("garden")
    assert {row["sha256"] for row in rows} == {_key(10), _key(11)}
    assert all(len(row) == 7 for row in rows)
    # 6.0.0 の照合の口もこの括りの鍵を使う（表ごと読めなくなっていない）。
    assert {d for d, *_ in old.contexts(path)} >= {_key(10), _key(11)}


def test_an_old_vm_refuses_a_request_with_a_medium_and_makes_no_key(media):
    from thth import lane_media
    root, path = media
    old = _old_module("_v600_activity", "thth/activity.py")
    action = {"id": "C" * 43, "kind": "lane_key", "workspace": "garden", "lane": LANE, "sha256": _key(12),
              "medium": "gamma"}
    assert old._valid_lane_action(action) is False
    got = old.apply(OWNER, action, path)
    assert (got["outcome"], got["reason"]) == ("failed", "invalid_action")
    assert _lane_rows() == [] and lane_media.read("garden") == {}
    # 媒体の無い頼み（今の 3 組から来る形）は、古い VM でも今までどおり鍵になる。
    plain = {k: v for k, v in action.items() if k != "medium"}
    assert old.apply(OWNER, plain, path)["outcome"] == "done"


def test_the_new_vm_takes_both_shapes():
    from thth import activity
    base = {"id": "D" * 43, "kind": "lane_key", "workspace": None, "lane": LANE, "sha256": _key(13)}
    assert activity._valid_lane_action(base)
    assert activity._valid_lane_action({**base, "medium": "gamma"})
    assert activity._valid_lane_action({**base, "medium": "gamma", "writes": False})
    for bad in ("Gamma", "", None, 7, "a/b", "a" * 65):
        assert not activity._valid_lane_action({**base, "medium": bad}), bad


# ---- CLI ---------------------------------------------------------------------------------------------------

DONE = {"outcome": "done", "reason": None, "workspace": "garden", "account": "gamma-garden"}
ANSWER = {"workspace": "garden", "lane": LANE, "owner": OWNER, "writes": True, "accounts": 1}


def _login(monkeypatch, argv, outcome=DONE):
    from thth import cli, remote
    fake = Login(outcome)
    monkeypatch.setattr(remote, "_login_exchange", fake)
    monkeypatch.setattr(remote, "_sleep", lambda s: None)
    monkeypatch.setattr(remote, "call", lambda op, account, **kw: ANSWER)
    return cli.main(list(argv)), fake


def test_cli_sends_the_medium_and_keeps_it_in_the_key_file(home, monkeypatch, capsys):
    from thth import remote
    rc, fake = _login(monkeypatch, ("login", "--lane", LANE, "--medium", "gamma", "--no-browser"))
    assert rc == 0, capsys.readouterr()
    assert fake.starts[0]["medium"] == "gamma"
    path = home / ".config/thth/lanes" / (LANE + ".json")
    data = json.loads(path.read_text())
    assert data["medium"] == "gamma" and data["lane"] == LANE
    # 手元の読み手は欄が増えても読める（url と key だけ取る）。`login --lane` がこの process のレーンにしてある
    # （monkeypatch で立てると、後片づけで値が戻ってほかの試験に漏れる）。
    assert remote.current_lane() == LANE
    assert set(remote.load()) == {"url", "key", "workspace"}
    assert "媒体 gamma" in capsys.readouterr().out


def test_cli_without_a_medium_and_without_a_terminal_gives_a_key_without_a_medium(home, monkeypatch, capsys, tmp_path):
    """非対話で `--medium` を省いたら、今までどおり媒体の無い鍵（start に欄を載せない・手元の控えも無い）。
    知らせを 1 行出す（第25 11/29: 各レーンの login し直しの段取りを壊さない）。"""
    monkeypatch.setenv("THTH_WS_MAP", str(tmp_path / "no-map.json"))
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(""))
    rc, fake = _login(monkeypatch, ("login", "--lane", LANE, "--no-browser"))
    captured = capsys.readouterr()
    assert rc == 0, captured
    assert len(fake.starts) == 1 and "medium" not in fake.starts[0]
    data = json.loads((home / ".config/thth/lanes" / (LANE + ".json")).read_text())
    assert "medium" not in data
    assert "媒体の無い鍵です" in captured.err and f"--lane {LANE} --medium" in captured.err


def test_a_lane_action_without_a_medium_makes_the_old_seven_field_key_and_no_record(media):
    """VM の側: 媒体の無い頼みは今と同じ 7 欄の鍵で、控え（lane-media.json）は作らない。"""
    from thth import activity, lane_keys, lane_media
    _root, path = media
    assert activity.issue_lane_key(path, OWNER, None, LANE, _key(4)) == ("garden", "gamma-garden")
    (row,) = _lane_rows()
    assert set(row) == lane_keys.FIELDS and len(row) == 7
    assert not lane_media.path_for("garden").exists()
    assert lane_media.medium_of(_key(4)) is None


def test_cli_guesses_the_medium_from_the_lane_head_when_the_map_is_at_hand(home, monkeypatch, capsys, tmp_path):
    from thth import workspaces_map
    table = tmp_path / "map.json"
    workspaces_map.write({"schema": workspaces_map.SCHEMA, "unlisted": None,
                          "workspaces": {"garden": {"owner": OWNER, "lead": "gamma"},
                                         "orchard": {"owner": "delta", "lead": "delta"}},
                          "media": {"gamma": "garden", "delta": "orchard"}}, table)
    monkeypatch.setenv("THTH_WS_MAP", str(table))
    rc, fake = _login(monkeypatch, ("login", "--lane", LANE, "--no-browser"))
    assert rc == 0, capsys.readouterr()
    assert fake.starts[0]["medium"] == "gamma"


@pytest.mark.parametrize("argv", [("login", "--medium", "gamma", "--no-browser"),
                                  ("login", "--lane", LANE, "--medium", "Bad", "--no-browser"),
                                  ("login", "--stdin", "--lane", LANE, "--medium", "gamma")])
def test_cli_refuses_a_misplaced_medium(home, monkeypatch, capsys, argv):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("k" * 24 + "\n"))
    rc, fake = _login(monkeypatch, argv)
    assert rc == 2 and fake.starts == []
    assert "lane_medium_invalid" in capsys.readouterr().err
