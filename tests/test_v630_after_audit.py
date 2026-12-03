"""監査 6.3.0（`docs/監査_6.3.0_2026-12-03.md`）の「出したあとでよい」の残りの柵（軽い 4・5・7・8・10 と、初めの監査の L5）。"""
from __future__ import annotations

import argparse
import datetime
import json
import os

import pytest

from tests.conftest import commit_and_push_path, run_thth, write_queue_file
from tests.test_incident_notifications import notify, row as outbox_row, setup  # noqa: F401 — fixture
from tests.test_stop_preview import _args, _changed, _draft, _fm, _make, _until
from tests.test_v331_outbox_retention import _save_row
from tests.test_v621_outbox_full import _event, _held_pairs
from thth import accounts, incident, jst, recent_gone, stop_preview, writeback

# ---- 軽い 4: 「消えた」の知らせを外したら記録に残す ----


def _back_again(tmp_path, factory):
    from tests import test_recent_post_gone as rp
    account = rp._account(tmp_path, factory)
    name = account["name"]
    rp._sent(name, "5005", "2026-12-01T09:38:00+09:00")
    rp._sent(name, "6006", "2026-12-01T09:30:00+09:00")
    state = accounts.state_dir_for(name)
    recent_gone.note(state, [{"post_id": "5005", "posted_at": "2026-12-01T09:38:00+09:00", "age_hours": 0.5}],
                     now=rp.NOW - datetime.timedelta(minutes=30))
    rc, lines = rp._collect(name, rp._gone("none"))
    assert rc == 0, lines
    return rp, name, state, lines


def test_軽い4_また読めて外したらlogに1行とboardに1日だけ残りstuckには入らない(tmp_path, isolated_account_factory):
    rp, name, _state, lines = _back_again(tmp_path, isolated_account_factory)
    said = [line for line in lines if "また読めた" in line]
    assert len(said) == 1 and "5005" in said[0] and "アプリで見えるか確かめて" in said[0]
    row = rp._row(name)
    assert row["recent_gone"] == [] and row["stuck"] is None
    (item,) = row["recent_back"]
    assert item["post_id"] == "5005" and item["back_at"] == jst.iso(rp.NOW) and "アプリで見えるか" in item["message"]
    assert [i["post_id"] for i in rp._row(name, now=rp.NOW + datetime.timedelta(hours=23))["recent_back"]] == ["5005"]
    late = rp._row(name, now=rp.NOW + datetime.timedelta(hours=24, minutes=1))
    assert late["recent_back"] == [] and late["recent_gone"] == []


def test_軽い4_次の採取では繰り返さず_もう一度消えれば消えた側に戻る(tmp_path, isolated_account_factory):
    rp, name, state, _lines = _back_again(tmp_path, isolated_account_factory)
    _rc, again = rp._collect(name, rp._gone("none"), now=rp.NOW + datetime.timedelta(hours=3))
    assert not [line for line in again if "また読めた" in line]
    later = rp.NOW + datetime.timedelta(hours=4)
    recent_gone.note(state, [{"post_id": "5005", "posted_at": "x", "age_hours": 4}], now=later)
    row = rp._row(name, now=later)
    assert [i["post_id"] for i in row["recent_gone"]] == ["5005"] and row["recent_back"] == []


def test_軽い4_人が戻したときと取り下げた投稿は出さない_古い記録でも1日は落とさない(tmp_path):
    now = datetime.datetime(2026, 12, 1, 12, 0, tzinfo=jst.JST)
    state = str(tmp_path)
    for pid in ("1", "2"):
        recent_gone.note(state, [{"post_id": pid, "posted_at": "x", "age_hours": 1}],
                         now=now - datetime.timedelta(days=6, hours=20))
    recent_gone.mark_back(state, "1", now=now)               # retract --restored
    recent_gone.mark_back(state, "2", now=now, seen=True)    # 採取
    assert [i["post_id"] for i in recent_gone.visible_back(state, now=now)] == ["2"]
    assert recent_gone.visible_back(state, now=now, retracted_ids=["2"]) == []
    # 消えた記録から 7 日を過ぎても、外してから 1 日は書く回に落とさない。
    soon = now + datetime.timedelta(hours=10)
    recent_gone.note(state, [{"post_id": "3", "posted_at": "x", "age_hours": 1}], now=soon)
    assert set(recent_gone.read(state)) == {"2", "3"}


def test_軽い4_遠くの小さなboardにも出て_空なら今までと同じ形():
    from thth import remote_board
    plain = {"account": "a", "recent_gone": []}
    empty = remote_board.compact({"schema": "x", "accounts": [{**plain, "recent_back": []}]})
    assert empty == remote_board.compact({"schema": "x", "accounts": [plain]})
    got = remote_board.compact({"schema": "x", "accounts": [{**plain, "recent_back": [{"post_id": "1"}]}]})
    assert got["accounts"][0]["recent_back"] == [{"post_id": "1"}]


# ---- 軽い 5: 確認の値に SNS の添付の中身 ----

def _with_image(account, name="img.md", file="img/a.png"):
    path = _draft(account, name)
    repo = writeback.repo_toplevel(path)
    image = os.path.join(repo, "img", "a.png")
    os.makedirs(os.path.dirname(image), exist_ok=True)
    with open(image, "wb") as f:
        f.write(b"first")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.replace("status: draft", f"media:\n  - file: {file}\n    alt: 図\nstatus: draft", 1))
    commit_and_push_path(image)
    commit_and_push_path(path)
    return path, repo, image


def _swap(image):
    with open(image, "wb") as f:
        f.write(b"second")
    commit_and_push_path(image)


@pytest.mark.parametrize("command", ["withdraw", "hold"])
def test_軽い5_見せたあとに添付の中身が変われば書かない(isolated_account, command):
    path, _repo, image = _with_image(isolated_account)
    value = json.loads(run_thth(_args(command, path, "--dry-run")).stdout)["confirm"]
    _swap(image)
    r = run_thth(_args(command, path, "--confirm", value))
    assert r.returncode == 1 and "confirm_mismatch" in r.stdout + r.stderr
    assert not _changed(command, path)
    value = json.loads(run_thth(_args(command, path, "--dry-run")).stdout)["confirm"]
    assert run_thth(_args(command, path, "--confirm", value)).returncode == 0
    assert _changed(command, path)


def test_軽い5_取り消しの値は添付の差し替えで変わらない(isolated_account):
    """差し替わった原稿こそ止めたい。差し替わった添付は承認の指紋と合わず、取り消さなくても出ない。"""
    path, repo, image = _with_image(isolated_account)
    values = []
    for command in ("revoke", "hold"):
        values.append(stop_preview.confirm_value(command, False, {}, [path], repo, lambda p, r: None))
    _swap(image)
    assert stop_preview.confirm_value("revoke", False, {}, [path], repo, lambda p, r: None) == values[0]
    assert stop_preview.confirm_value("hold", False, {}, [path], repo, lambda p, r: None) != values[1]


@pytest.mark.parametrize("file", ["img/none.png", "img"])
def test_軽い5_添付を読めなくても止められる(isolated_account, file):
    path, repo, _image = _with_image(isolated_account, file=file)
    (name, why), = stop_preview.attached_shas(path, repo)
    assert name == file and why.endswith("Error")
    value = json.loads(run_thth(_args("hold", path, "--dry-run")).stdout)["confirm"]
    assert run_thth(_args("hold", path, "--confirm", value)).returncode == 0
    assert _changed("hold", path)


def test_軽い5_束の段の添付とサムネイルと字幕も入り_URLは外へ取りに行かない(isolated_account, monkeypatch):
    import socket
    import urllib.request
    path, repo, _image = _with_image(isolated_account)

    def never(*a, **k):
        raise AssertionError("外へ出た")
    monkeypatch.setattr(urllib.request, "urlopen", never)
    monkeypatch.setattr(socket, "create_connection", never)
    with open(path, encoding="utf-8") as f:
        text = f.read().replace("thth: 1", "thth: 2", 1)
    posts = ("posts:\n  - index: 1\n    media:\n      - file: img/a.png\n        alt: 図\n  - index: 2\n"
             "    attachments: [{\"type\": \"link\", \"url\": \"https://example.com/x.png\","
             " \"thumbnail_file\": \"img/b.png\", \"thumbnail_alt\": \"b\"}]\n")
    text = text.replace("media:\n  - file: img/a.png\n    alt: 図\n", posts, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    got = dict(stop_preview.attached_shas(path, repo))
    assert len(got["img/a.png"]) == 64 and got["img/b.png"] == "FileNotFoundError" and len(got) == 2
    fm = {"media": [{"file": "v.mp4", "thumbnail_file": "t.png"}], "captions": [{"file": "c.vtt"}],
          "attachments": [{"type": "quote", "uri": "https://example.com/1"}]}
    assert stop_preview._attached_files([fm]) == ["c.vtt", "t.png", "v.mp4"]


# ---- 軽い 7: hold の止め直しは、前の期限と理由を置き換えると 1 段目に出す ----

def test_軽い7_止め直しの1段目に前の期限と理由を出す(isolated_account):
    path, other = _draft(isolated_account), _draft(isolated_account, "b.md")
    first = run_thth(_args("hold", path, "--dry-run"))
    plain = json.loads(first.stdout)
    assert "置き換えます" not in plain["effect"] and "previous" not in plain["files"][0]
    assert run_thth(_args("hold", path)).returncode == 0
    until = (datetime.datetime.now(jst.JST).date() + datetime.timedelta(days=20)).isoformat()
    again = ["hold", path, other, "--by", "テスト", "--reason", "別の試し", "--until", until, "--json", "--dry-run"]
    got = json.loads(run_thth(again).stdout)
    assert "もう止めてある 1 本" in got["effect"] and "置き換えます" in got["effect"]
    for word in (_until(), "試し", until, "別の試し"):
        assert word in got["effect"]
    by_file = {os.path.basename(r["file"]): r for r in got["files"]}
    assert by_file["a.md"]["previous"] == {"until": _until(), "reason": "試し"} and "previous" not in by_file["b.md"]
    undo = json.loads(run_thth(["hold", path, "--by", "テスト", "--undo", "--json", "--dry-run"]).stdout)
    assert "置き換えます" not in undo["effect"]


# ---- 軽い 8: 上限で落とした本数 ----

def _status(s, capsys, monkeypatch):
    monkeypatch.setattr(accounts, "load_account", lambda name: s.cfg)
    incident.cmd_notifications(argparse.Namespace(action="status", account="demo", input=None))
    return json.loads(capsys.readouterr().out)


def test_軽い8_落とした本数を箱に控え足していきstatusに出す(setup, monkeypatch, capsys):  # noqa: F811
    s = setup
    monkeypatch.setattr(incident, "_send", lambda *a, **k: False)
    _save_row(s, {"version": 1, "last": "success", "events": _held_pairs(50), "held": 0})
    notify(s, "success", result=False)
    assert "dropped" not in outbox_row(s), "溢れていなければ控えない"
    assert _status(s, capsys, monkeypatch)["dropped_events"] == 0
    _save_row(s, {"version": 1, "last": "success", "events": _held_pairs(130), "held": 0})
    notify(s, "success", result=False)
    assert outbox_row(s)["dropped"]["count"] == 30 and len(outbox_row(s)["events"]) == incident.OUTBOX_MAX
    value = outbox_row(s)
    value["events"] += [_event(200 + i, "notice", "confirm_due: 1") for i in range(5)]
    _save_row(s, value)
    notify(s, "success", result=False)
    got = _status(s, capsys, monkeypatch)
    assert got["dropped_events"] == 35 and jst.parse(got["last_dropped_at"])
    assert "dropped_events" not in incident.summary(s.cfg, s.state), "board の答えには足さない"


def test_軽い8_控えの形が違っても箱は壊れたことにせず_読めない箱は0本と言わない(setup, monkeypatch, capsys):  # noqa: F811
    s = setup
    for bad in ("x", [], {"count": "3"}, {"count": -1}, {"count": True}):
        _save_row(s, {"version": 1, "last": "success", "events": [], "held": 0, "dropped": bad})
        got = _status(s, capsys, monkeypatch)
        assert got["outbox"] == "ok" and got["dropped_events"] == 0
    _save_row(s, {"version": 9})
    got = _status(s, capsys, monkeypatch)
    assert got["outbox"] == "unreadable" and got["dropped_events"] is None


# ---- 軽い 10 ----

@pytest.mark.parametrize("command", ["revoke", "withdraw", "hold"])
def test_軽い10_下見はqueueを1回だけ数える(isolated_account, command, monkeypatch, capsys):
    from thth import cli, report
    path = _make(command, isolated_account)
    calls = []
    real = report._schedule_rows
    monkeypatch.setattr(report, "_schedule_rows", lambda *a, **k: calls.append(1) or real(*a, **k))
    real_fms = stop_preview._fms   # どの原稿もオートセットに見せる（前は確認の値でも数えていた原稿）
    monkeypatch.setattr(stop_preview, "_fms", lambda paths: [(p, {**fm, "publish_by": "x"}) for p, fm in real_fms(paths)])
    args = _args(command, path, "--dry-run")
    if command == "hold":
        args[args.index("--until") + 1] = (jst.now_jst().date() + datetime.timedelta(days=7)).isoformat()
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["confirm"]
    assert len(calls) == 1, calls


@pytest.mark.parametrize("command", ["revoke", "withdraw", "hold"])
@pytest.mark.parametrize("many", [False, True])
def test_軽い10_みなgitの外でもjsonはJSONを返す(isolated_account, tmp_path, command, many):
    paths = []
    for name in ("x.md", "y.md")[:2 if many else 1]:
        paths.append(str(tmp_path / name))
        with open(paths[-1], "w", encoding="utf-8") as f:
            f.write("---\nthth: 1\naccount: a\nstatus: draft\n---\n本文\n")
    args = _args(command, paths[0], "--dry-run")
    args[2:2] = paths[1:]
    r = run_thth(args)
    got = json.loads(r.stdout)
    assert r.returncode == 1 and got["status"] == "refused" and got["files"] == [] and "confirm" not in got
    assert len(got["refused"]) == len(paths) and "git repo の中" in got["refused"][0]["reason"]
    args.remove("--json")
    r = run_thth(args)
    assert r.returncode == 1 and r.stdout == "" and "git repo の中" in r.stderr


@pytest.mark.parametrize("broken,said,never", [("note_tight", "見込みを控えられません", "置き方に失敗"),
                                               ("maintain", "置き方に失敗", "見込みを控えられません")])
def test_軽い10_控えが落ちても置き方に失敗と言わない(isolated_account_factory, monkeypatch, broken, said, never):
    from tests.conftest import FIXED_NOW_JST
    from tests.test_v620_autoset import ACCOUNT, _write
    from thth import autoset, core
    acct = isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=2,
                                    post_jitter_minutes=25, daily_max_posts=8)
    _write(acct["queue_dir"], "w6-01.md", by="2026-09-16")
    monkeypatch.setattr(autoset, broken, lambda *a, **k: (_ for _ in ()).throw(OSError("満杯")))
    lines = []
    result = core.throw_once(ACCOUNT, now=FIXED_NOW_JST, log=lines.append)
    assert result.action == "none"
    assert [line for line in lines if said in line and "OSError" in line], lines
    assert not [line for line in lines if never in line], lines


# ---- 初めの監査の L5: UTF-8 でない .md の混じるディレクトリ ----

def _sjis(account, name="z.md"):
    path = os.path.join(account["queue_dir"], name)
    with open(path, "wb") as f:
        f.write("---\nthth: 1\naccount: x\nstatus: draft\n---\n本文です\n".encode("cp932"))
    commit_and_push_path(path)
    return path


def _positive(text):
    return all(word in text for word in ("z.md", "UTF-8", "なぜ:", "通すには:", "もっと良く:"))


@pytest.mark.parametrize("command", ["revoke", "withdraw", "hold"])
def test_L5_止める操作は読めない1本を名指しで断りほかは進める(isolated_account, command):
    path = _make(command, isolated_account)
    _sjis(isolated_account)
    args = _args(command, isolated_account["queue_dir"])
    r = run_thth([*args, "--dry-run"])
    assert "Traceback" not in r.stderr, r.stderr
    seen = json.loads(r.stdout)
    assert [os.path.basename(x["file"]) for x in seen["files"]] == ["a.md"]
    assert _positive(seen["refused"][0]["reason"])
    r = run_thth([*args, "--confirm", seen["confirm"]])
    assert "Traceback" not in r.stderr and r.returncode == 1
    got = json.loads(r.stdout)
    assert got["count"] == 1 and _positive(got["refused"][0]["reason"]) and _changed(command, path)


@pytest.mark.parametrize("command", ["withdraw", "hold"])
def test_L5_戻す方も黙って外さない(isolated_account, command):
    path = _draft(isolated_account)
    assert run_thth(_args(command, path)).returncode == 0
    _sjis(isolated_account)
    r = run_thth([command, isolated_account["queue_dir"], "--by", "テスト", "--undo", "--json"])
    assert "Traceback" not in r.stderr and r.returncode == 1
    got = json.loads(r.stdout)
    assert got["count"] == 1 and _positive(got["refused"][0]["reason"]) and not _changed(command, path)


@pytest.mark.parametrize("named", [False, True])
def test_L5_承認は1本でも読めなければ1本も承認しない(isolated_account, named):
    path = _draft(isolated_account)
    bad = _sjis(isolated_account)
    targets = [path, bad] if named else [isolated_account["queue_dir"]]
    for extra in ([], ["--confirm", "0" * 64, "--by", "テスト"]):
        r = run_thth(["approve", *targets, "--json", *extra])
        assert r.returncode == 1 and "Traceback" not in r.stderr, r.stderr
        assert _positive(r.stderr) and "1 本も承認しませんでした" in r.stderr and "confirm_required" not in r.stdout
    assert _fm(path)["status"] == "draft"


def test_L5_読める原稿だけのディレクトリは今までどおり(isolated_account):
    _draft(isolated_account)
    write_queue_file(isolated_account["queue_dir"], "p.md")   # 承認済みは承認の対象に入らない
    r = run_thth(["approve", isolated_account["queue_dir"], "--json"])
    assert r.returncode == 1 and json.loads(r.stdout)["count"] == 1
