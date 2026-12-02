"""段 T1 の柵: 部品の通り道（設計 第2版 §2.3・§7・段取り_T1_部品の通り道_2026-11-29.md）。

- 開くのは括り・レーン・媒体の控えがそろった鍵だけ。口座の鍵は無い口と同じ（`unsupported_operation`）。
  控えの無い鍵・コネクタの鍵・取り消した鍵は `part_medium_unbound`。
- 印の出どころ: 常駐の環境や頼みの控えに `THTH_WS`・`THTH_MEDIUM` などがあっても、鍵の値で上書きする。
  運べる控えは部品の表の名前だけ。標準入力は渡さない。
- 部品の名前は表の 2 つだけ（h2d は関門ができるまで閉じる）。引数の形（数・長さ・制御文字）の違いは断る。
- 一覧の正本は部品の側: THTH は hub の命令の名前を持たない。一覧に無い命令は hub の断りがそのまま返る。
- 手元: `thth --lane <レーン> hub …` が `part_command` を頼む。答えの括りが控えと違えば `workspace_mismatch`。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_ws_lane_login import LANE, OWNER, _key, home, world  # noqa: F401

REPO = Path(__file__).resolve().parent.parent
MEDIA_HUB = Path(os.environ.get("THTH_TEST_MEDIA_HUB", "/Volumes/NexDev/Developer/media-hub"))


@pytest.fixture(autouse=True)
def _environment_gate_off(monkeypatch):
    """世界は repo を根の外に置くので、置き場の検め（`server_passthrough._environment_ok`）は外す（T2 の柵と同じ）。"""
    from thth import server_passthrough
    monkeypatch.setattr(server_passthrough, "_environment_ok", lambda context: None)


@pytest.fixture
def media(world):
    from thth import ws_admin
    for ws, medium in (("garden", "gamma"), ("orchard", "delta")):
        ws_admin.media_add(ws, medium)
    return world


@pytest.fixture
def fake_hub(tmp_path, monkeypatch):
    """打たれた argv・環境・標準入力の長さを JSON で返す偽の hub。"""
    script = tmp_path / "fake_hub.py"
    script.write_text("#!" + sys.executable + "\n"
                      "import json, os, sys\n"
                      "keys = [k for k in os.environ if k.startswith(('THTH_', 'H2D_', 'HUB_'))]\n"
                      "print(json.dumps({'argv': sys.argv[1:], 'env': {k: os.environ[k] for k in keys},"
                      " 'stdin': len(sys.stdin.read())}))\n")
    script.chmod(0o700)
    monkeypatch.setenv("THTH_HUB_BIN", str(script))
    return script


def _context(path, sha):
    from thth import lane_keys
    (context,) = [c for d, _e, _r, c in lane_keys.contexts(path) if d == sha]
    return context


def _issue(media, n, medium="gamma", lane=LANE):
    from thth import activity
    _root, path = media
    activity.issue_lane_key(path, OWNER, None, lane, _key(n), medium=medium)
    return _context(path, _key(n))


def _ask(context, **fields):
    from thth import server_writes
    request = {"operation": "part_command", "account": "gamma-garden", "part": "hub", "argv": ["status", "list"]}
    request.update(fields)
    return server_writes.serve(context, request, via="http")


# ---- 開く鍵・開かない鍵 ------------------------------------------------------------------------------------

def test_an_account_key_sees_no_such_operation():
    from thth.report_service import ReportContext, ReportServiceError
    for ctx in (ReportContext({"gamma-garden": "gammaproj"}),
                ReportContext({"gamma-garden": "gammaproj"}, workspace="garden")):
        with pytest.raises(ReportServiceError, match="unsupported_operation"):
            _ask(ctx)


@pytest.mark.parametrize("lane", [LANE, "connector-claude-ai"])
def test_a_lane_key_without_a_medium_record_is_refused(media, fake_hub, lane):
    from thth import activity
    from thth.report_service import ReportServiceError
    _root, path = media
    activity.issue_lane_key(path, OWNER, None, lane, _key(1))
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(_context(path, _key(1)))


def test_a_revoked_key_is_refused_even_with_a_record(media, fake_hub):
    from thth import activity
    from thth.report_service import ReportServiceError
    context = _issue(media, 2)
    assert _ask(context)["rc"] == 0
    activity.revoke_lane_key(OWNER, "garden", _key(2))
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(context)


# ---- 印の出どころ -------------------------------------------------------------------------------------------

def test_the_marks_come_from_the_key_and_win_over_everything(media, fake_hub, monkeypatch):
    context = _issue(media, 3)
    # 常駐の環境に、別の括り・媒体・控えが立っていても上書きされる。
    for name, value in (("THTH_WS", "orchard"), ("THTH_MEDIUM", "delta"), ("THTH_LANE", "other"),
                        ("THTH_KEY_ID", "f" * 12), ("H2D_ACTOR", "thth:orchard/delta"), ("HUB_MAIL_STDIN", "1"),
                        ("HUB_SESSION", "from-the-worker")):
        monkeypatch.setenv(name, value)
    out = _ask(context, argv=["status", "post", "--state", "working"],
               carry={"HUB_CWD": "/Users/x/Developer/gamma", "HUB_SESSION": "s-1"})
    assert out["rc"] == 0, out["stderr"]
    got = json.loads(out["stdout"])
    assert got["argv"] == ["status", "post", "--state", "working"]
    env = got["env"]
    assert env["THTH_WS"] == "garden" and env["THTH_MEDIUM"] == "gamma" and env["THTH_LANE"] == LANE
    assert env["THTH_KEY_ID"] == _key(3)[:12]
    assert env["HUB_CWD"] == "/Users/x/Developer/gamma" and env["HUB_SESSION"] == "s-1"
    assert "HUB_MAIL_STDIN" not in env and "H2D_ACTOR" not in env and "HUB_HOST_SESSION" not in env
    assert got["stdin"] == 0
    assert (out["workspace"], out["medium"], out["lane"], out["part"]) == ("garden", "gamma", LANE, "hub")


@pytest.mark.parametrize("carry", [
    {"THTH_WS": "orchard"}, {"THTH_MEDIUM": "delta"}, {"HUB_STATE": "/tmp/x"}, {"PATH": "/tmp"},
    {"HUB_CWD": "a\nb"}, {"HUB_CWD": "x" * 1025}, {"HUB_CWD": 1}, ["HUB_CWD"],
])
def test_only_the_parts_carry_names_ride_along(media, fake_hub, carry):
    from thth.report_service import ReportServiceError
    context = _issue(media, 4)
    with pytest.raises(ReportServiceError, match="invalid_request"):
        _ask(context, carry=carry)


def test_the_h2d_marks_follow_the_key_too(media):
    from thth import server_parts
    context = _issue(media, 5)
    marks = server_parts.marks(context, "gamma", server_parts.PARTS["h2d"])
    assert marks["H2D_ACTOR_MEDIUM"] == "gamma" and marks["H2D_ACTOR"] == "thth:garden/gamma"
    env = server_parts.environment(context, "gamma", server_parts.PARTS["h2d"], {"HUB_CWD": "/x"},
                                   base={"H2D_ACTOR": "thth:orchard/delta", "H2D_MCP_MEDIUM": "delta", "PATH": "/bin"})
    assert env["H2D_ACTOR"] == "thth:garden/gamma" and "H2D_MCP_MEDIUM" not in env and "HUB_CWD" not in env
    assert env["PATH"] == "/bin"


# ---- 部品の名前と引数の形 -----------------------------------------------------------------------------------

@pytest.mark.parametrize("part,code", [("h2d", "part_not_open"), ("sh", "part_unsupported"),
                                       ("thth", "part_unsupported"), (None, "part_unsupported"),
                                       ("/srv/hub/app/hub/hub.py", "part_unsupported")])
def test_only_the_table_of_parts_opens(media, fake_hub, part, code):
    from thth.report_service import ReportServiceError
    context = _issue(media, 6)
    with pytest.raises(ReportServiceError, match=code):
        _ask(context, part=part)


@pytest.mark.parametrize("fields", [
    {"argv": []}, {"argv": "status list"}, {"argv": ["status", 1]}, {"argv": ["status", "a\x00b"]},
    {"argv": ["status", "a\nb"]}, {"argv": ["x" * 4001]}, {"argv": ["a"] * 65}, {"stdin": "body"},
    {"workspace": "orchard"}, {"env": {"THTH_WS": "orchard"}},
])
def test_the_shape_of_the_request_is_checked(media, fake_hub, fields):
    from thth.report_service import ReportServiceError
    context = _issue(media, 7)
    with pytest.raises(ReportServiceError, match="invalid_request"):
        _ask(context, **fields)


def test_a_missing_hub_is_part_unavailable(media, monkeypatch, tmp_path):
    from thth.report_service import ReportServiceError
    context = _issue(media, 8)
    monkeypatch.setenv("THTH_HUB_BIN", str(tmp_path / "no-such-hub"))
    with pytest.raises(ReportServiceError, match="part_unavailable"):
        _ask(context)


# ---- 一覧の正本は部品の側 ----------------------------------------------------------------------------------

HUB_COMMANDS = ("roster", "promise", "callname", "approve", "handoff", "decide", "pulse", "answer", "observe")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            yield from _strings(v)


def test_thth_keeps_no_copy_of_the_hub_command_list():
    """THTH の側に hub の命令の名前の表が無い（あれば正本が 2 つになる・設計 §7「一覧の正本が 1 つ」）。"""
    from thth import remote, server_parts
    for module in (server_parts, remote):
        for name, value in vars(module).items():
            if name.startswith("__") or callable(value) or isinstance(value, type(os)):
                continue
            for text in _strings(value):
                assert text not in HUB_COMMANDS, (module.__name__, name, text)


def test_a_command_outside_the_list_returns_the_hubs_own_refusal(media, fake_hub, monkeypatch, tmp_path):
    """本物の hub（media-hub の `hub/hub.py`）に印つきで打つと、一覧に無い命令は hub が断り、その答えがそのまま返る。"""
    hub_py = MEDIA_HUB / "hub" / "hub.py"
    if not hub_py.is_file():
        pytest.skip("media-hub が手元に無い")
    wrapper = tmp_path / "real_hub"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {hub_py} \"$@\"\n")
    wrapper.chmod(0o700)
    monkeypatch.setenv("THTH_HUB_BIN", str(wrapper))
    monkeypatch.setenv("HUB_STATE", str(tmp_path / "hub-state"))
    context = _issue(media, 9)
    out = _ask(context, argv=["answer", "--project", "gamma", "--answer", "yes"])
    assert out["rc"] == 2, out
    refused = json.loads(out["stdout"])
    assert refused["cause"] == "not_allowed" and "hub answer" in refused["error"]
    assert not (tmp_path / "hub-state").exists() or not any((tmp_path / "hub-state").rglob("*.json"))


# ---- 断りの符丁と目録 ---------------------------------------------------------------------------------------

def test_the_refusals_are_safe_and_say_why_and_how():
    from thth.refusal_catalog_part_ws import ENTRIES
    from thth.server_writes import SAFE_ERRORS
    for code in ("part_unsupported", "part_not_open", "part_medium_unbound", "part_unavailable"):
        assert code in SAFE_ERRORS
    for code in ("part_unsupported", "part_not_open", "part_medium_unbound", "part_needs_lane"):
        entry = ENTRIES[code]
        assert "何も打っていません" in entry["why"] and entry["fix"] and entry["better"], code
    assert "--medium" in ENTRIES["part_medium_unbound"]["command"]


# ---- 手元の入口 ---------------------------------------------------------------------------------------------

class Calls:
    def __init__(self, answer):
        self.answer, self.seen = answer, []

    def __call__(self, operation, account, **fields):
        self.seen.append((operation, account, fields))
        return self.answer


def _cli(monkeypatch, argv, answer, workspace="garden"):
    from thth import cli, remote
    calls = Calls(answer)
    monkeypatch.setattr(remote, "call", calls)
    monkeypatch.setattr(remote, "load", lambda: {"url": "https://thth.me", "key": "k", "workspace": workspace})
    monkeypatch.setattr(remote, "lane_account", lambda: "gamma-garden")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID", raising=False)
    return cli.main(list(argv)), calls


def test_cli_sends_part_command_and_prints_the_answer(home, monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    answer = {"part": "hub", "rc": 0, "stdout": "送った: gamma working\n", "stderr": "", "truncated": False,
              "workspace": "garden", "medium": "gamma", "lane": LANE}
    rc, calls = _cli(monkeypatch, ["--lane", LANE, "hub", "status", "post", "--state", "working"], answer)
    assert rc == 0
    ((operation, account, fields),) = calls.seen
    assert (operation, account, fields["part"]) == ("part_command", "gamma-garden", "hub")
    assert fields["argv"] == ["status", "post", "--state", "working"]
    assert fields["carry"] == {"HUB_CWD": os.getcwd(), "HUB_SESSION": "sess-1"}
    assert "送った: gamma working" in capsys.readouterr().out


def test_cli_passes_the_hubs_refusal_and_rc_through(home, monkeypatch, capsys):
    answer = {"part": "hub", "rc": 2, "stdout": '{"cause": "not_allowed"}\n', "stderr": "", "truncated": False,
              "workspace": "garden"}
    rc, _calls = _cli(monkeypatch, ["--lane", LANE, "hub", "answer"], answer)
    assert rc == 2 and "not_allowed" in capsys.readouterr().out


def test_cli_stops_on_a_workspace_mismatch(home, monkeypatch, capsys):
    answer = {"part": "hub", "rc": 0, "stdout": "SECRET-OF-ORCHARD", "stderr": "", "workspace": "orchard"}
    rc, _calls = _cli(monkeypatch, ["--lane", LANE, "hub", "roster"], answer)
    out = capsys.readouterr()
    assert rc == 2 and "workspace_mismatch" in out.err and "SECRET-OF-ORCHARD" not in out.out + out.err


def test_cli_without_a_lane_refuses_kindly(home, monkeypatch, capsys):
    rc, calls = _cli(monkeypatch, ["hub", "roster"], {})
    assert rc == 2 and calls.seen == []
    assert "part_needs_lane" in capsys.readouterr().err


def test_no_stdin_reaches_the_part(media, fake_hub, monkeypatch):
    """標準入力は渡さない（hub の印つきの一覧に標準入力を読む命令は無い・常駐の標準入力を部品に読ませない）。"""
    from thth import server_parts
    seen = {}
    real = subprocess.run

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(server_parts.subprocess, "run", spy)
    assert _ask(_issue(media, 10))["rc"] == 0
    assert seen.get("stdin") is subprocess.DEVNULL and "input" not in seen


def test_the_whole_vm_door_from_the_bundle(media, fake_hub):
    """Worker の束から VM が拾う形（`api_requests.handle`）で、媒体の控えのある鍵は hub に届き、控えの無い鍵は断りの符丁が返る。"""
    from thth import activity, api_requests
    _root, path = media
    activity.issue_lane_key(path, OWNER, None, LANE, _key(11), medium="gamma")
    body = {"account": "gamma-garden", "part": "hub", "argv": ["roster"], "carry": {"HUB_SESSION": "s-2"}}
    item = {"request_id": ("q" * 42) + "1.gamma-garden", "account": "gamma-garden", "operation": "part_command",
            "key_sha256": _key(11), "body": body, "workspace": "garden"}
    got = api_requests.handle(OWNER, item, path)["result"]
    assert got["rc"] == 0 and got["medium"] == "gamma", got
    assert json.loads(got["stdout"])["env"]["THTH_MEDIUM"] == "gamma"
    activity.issue_lane_key(path, OWNER, None, "gamma-other", _key(12))
    item = {**item, "request_id": ("q" * 42) + "2.gamma-garden", "key_sha256": _key(12)}
    assert api_requests.handle(OWNER, item, path)["result"] == {"error": "part_medium_unbound"}



# ---- 監査 T1（第6・11/29）で足した柵 ---------------------------------------------------------------------------

def test_a_connector_lane_gets_no_medium_and_cannot_enter_even_with_a_record(media, fake_hub):
    """監査の 1: コネクタの鍵は、鍵を出す所で媒体を付けられず、控えを手で置いても VM が断る（守りを Worker の 1 枚にしない）。"""
    from thth import activity, lane_media
    from thth.report_service import ReportServiceError
    _root, path = media
    with pytest.raises(ValueError, match="invalid_action"):
        activity.issue_lane_key(path, OWNER, None, "connector-claude-ai", _key(20), medium="gamma")
    activity.issue_lane_key(path, OWNER, None, "connector-claude-ai", _key(20))
    lane_media.record("garden", _key(20), "gamma", "connector-claude-ai", keep=[_key(20)])
    assert lane_media.lookup(_key(20), "garden") is not None
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(_context(path, _key(20)))


def test_cli_refuses_a_connector_lane_without_asking(home, monkeypatch, capsys):
    rc, calls = _cli(monkeypatch, ["--lane", "connector-claude-ai", "hub", "roster"], {})
    out = capsys.readouterr()
    assert rc == 2 and calls.seen == [] and "part_medium_unbound" in out.err and "login --lane connector" not in out.err


def test_the_map_setting_of_the_worker_reaches_the_part(media, fake_hub, monkeypatch):
    """監査の 3: 落とすのは名前の一致だけ。`THTH_WS_MAP`（THTH と hub が同じ対応表を読む設定）は落とさない。"""
    from thth import ws_admin
    context = _issue(media, 21)
    # 6.2.1（監査 6.1.0 の軽い 3）: 通り道は打つたびに対応表で媒体の括りを引き直すので、本物の対応表の道を立てる。
    table = str(ws_admin.map_path())
    monkeypatch.setenv("THTH_WS_MAP", table)
    env = json.loads(_ask(context)["stdout"])["env"]
    assert env["THTH_WS_MAP"] == table and env["THTH_WS"] == "garden"


def test_the_environment_gate_is_asked_first(media, fake_hub, monkeypatch):
    """監査の 4: 置き場の検め（監査 6.0.1 の危ない 1）が落ちれば、hub を打たずに断る。"""
    from thth import server_parts, server_passthrough
    from thth.report_service import ReportServiceError
    context = _issue(media, 22)

    def refuse(ctx):
        raise ReportServiceError("lane_key_environment_refused")

    monkeypatch.setattr(server_passthrough, "_environment_ok", refuse)
    ran = []
    monkeypatch.setattr(server_parts.subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(ReportServiceError, match="lane_key_environment_refused"):
        _ask(context)
    assert ran == []


def test_the_workers_own_marks_and_names_never_reach_the_part(media, fake_hub, monkeypatch):
    """監査の 5: 頼みが控えを運ばなくても、常駐の環境の控え・名乗り・置き場の名は落ちる。"""
    context = _issue(media, 23)
    dropped = ("HUB_CWD", "HUB_SESSION", "HUB_HOST_SESSION", "HUB_MAIL_STDIN", "THTH_ACTOR", "THTH_ACCOUNTS_DIR",
               "THTH_REMOTE_CONFIG", "H2D_ACTOR", "H2D_ACTOR_MEDIUM", "H2D_MCP_MEDIUM")
    for name in dropped:
        monkeypatch.setenv(name, "from-the-worker")
    env = json.loads(_ask(context, carry={})["stdout"])["env"]
    for name in dropped:
        assert name not in env, name


def test_an_expired_key_is_refused_even_when_handed_straight_in(media, fake_hub, monkeypatch):
    """監査の 6: 遠くの道の手前（`api_requests._context`）が期限を見なくても、控えを引く所で断る。"""
    import datetime as real
    from thth import lane_media
    from thth.report_service import ReportServiceError
    context = _issue(media, 24)
    later = real.datetime.now(real.timezone.utc) + real.timedelta(days=400)

    class Clock(real.datetime):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr(lane_media.datetime, "datetime", Clock)
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(context)


def test_a_record_for_another_lane_does_not_open(media, fake_hub):
    from thth import activity, lane_media
    from thth.report_service import ReportServiceError
    _root, path = media
    activity.issue_lane_key(path, OWNER, None, LANE, _key(25))
    lane_media.record("garden", _key(25), "gamma", "gamma-other", keep=[_key(25)])
    assert lane_media.lookup(_key(25), "garden") is None
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(_context(path, _key(25)))


def test_a_record_in_another_workspace_does_not_open(media, fake_hub, monkeypatch):
    from thth import activity, lane_media
    from thth.report_service import ReportServiceError
    _root, path = media
    activity.issue_lane_key(path, OWNER, None, LANE, _key(26))
    context = _context(path, _key(26))
    asked = []
    real = lane_media.lookup

    def spy(sha, workspace=None):
        asked.append(workspace)
        return real(sha, workspace)

    monkeypatch.setattr(lane_media, "lookup", spy)
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(context)
    assert asked == ["garden"], "the record is looked up only in the key's own workspace"
    monkeypatch.setattr(lane_media, "lookup", lambda sha, workspace=None:
                        {"workspace": "orchard", "lane": LANE, "medium": "delta"})
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(context)
    monkeypatch.setattr(lane_media, "lookup", lambda sha, workspace=None:
                        {"workspace": "garden", "lane": "gamma-other", "medium": "gamma"})
    with pytest.raises(ReportServiceError, match="part_medium_unbound"):
        _ask(context)
