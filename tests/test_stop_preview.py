"""止める向きの操作の 1 段目（`--dry-run`）と 2 段目（`--confirm`）・`thth/stop_preview.py`（masaru 12/3「はい、外して直す」）。"""
from __future__ import annotations

import datetime
import json

import pytest

from tests.conftest import approve_via_cli, commit_and_push_path, run_thth, write_queue_file
from thth import approval_ledger, jst, queuefile

BODY = "1 行目です。\n2 行目です。\n\n最後の段落です。" + "長い本文。" * 60


def _draft(account, name="a.md", body=None):
    return write_queue_file(account["queue_dir"], name, fm_overrides={"status": "draft", "approved_sha": None},
                            body="## threads\n\n" + (body or BODY) + "\n")


def _fm(path):
    approval_ledger._LOAD_CACHE.clear()
    approval_ledger._HOLDS_CACHE.clear()
    return queuefile.parse(path).front_matter


def _until():
    return (datetime.datetime.now(jst.JST).date() + datetime.timedelta(days=7)).isoformat()


def _args(command, path, *extra):
    args = [command, path, "--by", "テスト", "--reason", "試し", "--json"]
    return [*args, *(["--until", _until()] if command == "hold" else []), *extra]


def _make(command, account, name="a.md"):
    path = _draft(account, name)
    if command == "revoke":
        assert approve_via_cli(path).returncode == 0
    return path


def _changed(command, path):
    fm = _fm(path)
    return {"revoke": fm.get("status") == "draft", "withdraw": fm.get("status") == "withdrawn",
            "hold": bool(fm.get("held_until"))}[command]


COMMANDS = pytest.mark.parametrize("command", ["revoke", "withdraw", "hold"])


@COMMANDS
def test_下見は本文の全文と宛先と時刻と起きる事を返し何も書かない(isolated_account, command):
    path = _make(command, isolated_account)
    r = run_thth(_args(command, path, "--dry-run"))
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["status"] == "confirm_required" and got["command"] == command and got["not_until_confirmed"] is True
    one = got["files"][0]
    assert BODY in one["text"] and one["account"] and one["media"] == "threads"
    assert one["publish_at"] and one["publish_at"] in one["when"]
    assert got["effect"] and len(got["confirm"]) == 32 and got["reason"] == "試し"
    assert not _changed(command, path)


@COMMANDS
def test_値を付ければ行う(isolated_account, command):
    path = _make(command, isolated_account)
    value = json.loads(run_thth(_args(command, path, "--dry-run")).stdout)["confirm"]
    r = run_thth(_args(command, path, "--confirm", value))
    assert r.returncode == 0, r.stderr
    assert _changed(command, path)


@COMMANDS
def test_見せたあとに本文が変われば1本も書かない(isolated_account, command):
    path = _make(command, isolated_account)
    other = _make(command, isolated_account, "b.md")
    two = _args(command, path)
    two.insert(2, other)
    value = json.loads(run_thth([*two, "--dry-run"]).stdout)["confirm"]
    with open(other, encoding="utf-8") as f:
        text = f.read()
    with open(other, "w", encoding="utf-8") as f:
        f.write(text.replace("最後の段落", "差し替えた段落"))
    commit_and_push_path(other)
    r = run_thth([*two, "--confirm", value])
    assert r.returncode == 1 and "confirm_mismatch" in r.stdout + r.stderr
    assert not _changed(command, path)


@COMMANDS
@pytest.mark.parametrize("value", ["", "0" * 32])
def test_違う値では書かない(isolated_account, command, value):
    path = _make(command, isolated_account)
    r = run_thth(_args(command, path, "--confirm", value))
    assert r.returncode == 1 and "confirm_mismatch" in r.stdout + r.stderr
    assert not _changed(command, path)


@COMMANDS
def test_理由や本数を変えた2段目は通らない(isolated_account, command):
    path = _make(command, isolated_account)
    value = json.loads(run_thth(_args(command, path, "--dry-run")).stdout)["confirm"]
    changed = _args(command, path, "--confirm", value)
    changed[changed.index("試し")] = "別の理由"
    assert run_thth(changed).returncode == 1
    other = _make(command, isolated_account, "b.md")
    more = _args(command, path, "--confirm", value)
    more.insert(2, other)
    assert run_thth(more).returncode == 1
    assert not _changed(command, path) and not _changed(command, other)


def test_別の操作の値は使えない(isolated_account):
    path = _draft(isolated_account)
    value = json.loads(run_thth(_args("withdraw", path, "--dry-run")).stdout)["confirm"]
    assert run_thth(_args("hold", path, "--confirm", value)).returncode == 1
    assert not _changed("hold", path)


def test_できない原稿は1段目で断り値を出さない(isolated_account):
    path = _draft(isolated_account)   # 承認していない
    r = run_thth(_args("revoke", path, "--dry-run"))
    got = json.loads(r.stdout)
    assert r.returncode == 1 and got["status"] == "refused" and "confirm" not in got
    assert "承認されていません" in got["refused"][0]["reason"]


@pytest.mark.parametrize("command", ["withdraw", "hold"])
def test_戻す方も2段で(isolated_account, command):
    path = _draft(isolated_account)
    assert run_thth(_args(command, path)).returncode == 0
    undo = [command, path, "--by", "テスト", "--undo", "--json"]
    got = json.loads(run_thth([*undo, "--dry-run"]).stdout)
    assert got["undo"] is True and _changed(command, path), "下見では戻らない"
    assert run_thth([*undo, "--confirm", got["confirm"]]).returncode == 0
    assert not _changed(command, path)


def test_待つ一覧に止めた本数を添えるのは通り道だけ(isolated_account, monkeypatch):
    path = _draft(isolated_account)
    assert run_thth(_args("hold", path)).returncode == 0
    plain = run_thth(["schedule", "--unapproved", "--json"])
    monkeypatch.setenv("THTH_PASS_NOTES", "1")
    noted = run_thth(["schedule", "--unapproved", "--json"])
    assert json.loads(plain.stdout) == json.loads(noted.stdout)
    assert "止めている" not in plain.stderr
    assert "止めている下書きが 1 本" in noted.stderr
