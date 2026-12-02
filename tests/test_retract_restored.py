"""媒体が復元した投稿の `--already-gone` の記録を外す（`thth retract --restored`・運用 #11108・12/2）。"""
from __future__ import annotations

import argparse
import datetime
import json
import os

import pytest

from tests.test_v21b_approved_writes import (
    ACCOUNT, _account_with_token, _parse_fm, _posted_queue, _sent_record)
from thth import accounts, collect, jst, recent_gone, remote, retract_cli, sent as sent_mod, writeback
from thth.adapters import base
from thth.adapters import threads as threads_mod

MARKED = {"retracted_at": "2026-09-09T00:00:00+09:00", "retracted_by": "x",
          "retract_reason": "消された" + sent_mod.ALREADY_GONE_MARK}
SEEN = {"source": "media", "kind": "post", "path": "", "text": "本文", "front_matter": {},
        "url": "https://example.invalid/p", "posted_at": None}


def _args(confirm=None, **kw):
    return argparse.Namespace(**{**dict(account=ACCOUNT, post_id="555", reason="復元", by="masaru",
                                        confirm=confirm, json=True, wait=0, already_gone=False,
                                        restored=True), **kw})


@pytest.fixture(autouse=True)
def _no_delete(monkeypatch):
    monkeypatch.setattr(threads_mod.ThreadsAdapter, "delete_post",
                        lambda self, pid: (_ for _ in ()).throw(AssertionError("DELETE を呼んだ")))
    monkeypatch.setattr(retract_cli, "outside_post", lambda *a: dict(SEEN))


def _digest(capsys):
    assert retract_cli.cmd_retract(_args()) == 1
    return json.loads(capsys.readouterr().out)["digest"]


def _state():
    return accounts.state_dir_for(ACCOUNT)


def test_原稿と控えの印を外し履歴と採取を戻す(isolated_account_factory, tmp_path, capsys):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    _sent_record()
    sent_mod.mark_retracted(_state(), "555", **MARKED)
    now = jst.now_jst()
    recent_gone.note(_state(), [{"post_id": "555", "posted_at": "x", "age_hours": 1}], now=now)
    gone = {}
    collect.mark_gone(gone, "555", "insights", now)
    collect.mark_gone(gone, "777", "insights", now)
    collect.write_gone(_state(), gone, now=now)
    before = open(path, encoding="utf-8").read()
    digest = _digest(capsys)
    assert open(path, encoding="utf-8").read() == before            # 一段目は何も変えない
    assert retract_cli.cmd_retract(_args(digest)) == 0
    fm = _parse_fm(path)
    assert not fm.get("retracted_at") and fm["restored_at"] and fm["restored_by"] == "masaru"
    row = sent_mod.read(_state(), "555")
    assert "retracted_at" not in row and row["text"]
    assert row["restorations"][0]["retract_reason"] == MARKED["retract_reason"]
    assert sent_mod.last_restored_at(row) == fm["restored_at"]
    assert recent_gone.visible(ACCOUNT, _state(), now=now) == []    # board の黄も戻らない
    assert MARKED["retracted_at"] in fm["restored_from"]
    assert set(collect.read_gone(_state())) == {"777"}              # 次の回から取りに行く
    done = json.loads(capsys.readouterr().out)
    assert done["restored"] is True and done["push_error"] is None
    repo = writeback.repo_toplevel(path)
    sha = writeback._run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    parent = writeback._run_git(repo, ["rev-parse", "HEAD^"]).stdout.strip()
    assert writeback._own_writeback_files(repo, sha, [parent]) == {os.path.relpath(
        os.path.realpath(path), os.path.realpath(repo))}
    assert retract_cli.cmd_retract(_args()) == 1                    # 外す記録がもう無い
    assert "外す記録がありません" in capsys.readouterr().out


def test_片方だけ外れて止まっても打ち直せる(isolated_account_factory, tmp_path, capsys):
    account = _account_with_token(isolated_account_factory, tmp_path)
    _posted_queue(account, retracted_at="", restored_at="2026-09-10T00:00:00+09:00")
    _sent_record()
    sent_mod.mark_retracted(_state(), "555", **MARKED)
    assert retract_cli.cmd_retract(_args(_digest(capsys))) == 0
    assert "retracted_at" not in sent_mod.read(_state(), "555")


@pytest.mark.parametrize("error", [base.PostUnreadable("無い"), base.PostNotOwn("違う")])
def test_媒体で自分の投稿と読めなければ外さない(isolated_account_factory, tmp_path, capsys, monkeypatch, error):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    digest = _digest(capsys)

    def boom(*a):
        raise error
    monkeypatch.setattr(retract_cli, "outside_post", boom)
    assert retract_cli.cmd_retract(_args(digest)) == 1              # 二段目でも読み直す
    assert _parse_fm(path)["retracted_at"]


def test_DELETEを呼んだ取り下げは外さない(isolated_account_factory, tmp_path, capsys):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **{**MARKED, "retract_reason": "誤字"})
    assert retract_cli.cmd_retract(_args()) == 1
    assert "外しません" in capsys.readouterr().out
    assert _parse_fm(path)["retracted_at"]


def test_番号違いと旗の併用は断る(isolated_account_factory, tmp_path, capsys):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    assert retract_cli.cmd_retract(_args("0" * 12)) == 1
    assert retract_cli.cmd_retract(_args(already_gone=True)) == 2
    assert _parse_fm(path)["retracted_at"]


def test_遠くの道は本当の削除にせず断る(monkeypatch):
    monkeypatch.setattr(remote, "call", lambda *a, **k: pytest.fail("サーバを呼んだ"))
    with pytest.raises(remote.RemoteError):
        remote._retract(_args(), ACCOUNT)


def test_復元より前の削除の知らせでは消えたことにしない(isolated_account_factory, tmp_path, monkeypatch):
    _account_with_token(isolated_account_factory, tmp_path)
    _sent_record()
    sent_mod.mark_retracted(_state(), "555", **MARKED)
    sent_mod.mark_restored(_state(), "555", restored_at="2026-09-09T12:00:00+09:00", restored_by="x",
                           restore_reason="復元")
    from thth import webhook
    rows = [{"field": "delete", "value": {"id": "555"}, "received_at": "2026-09-08T10:00:00+09:00"}]
    monkeypatch.setattr(webhook, "rows_for", lambda name: rows)
    now = datetime.datetime.fromisoformat("2026-09-09T13:00:00+09:00")
    note = lambda: collect._note_webhook_deletes(ACCOUNT, {"media": "threads"}, now=now, log=lambda s: None)
    assert note() == []
    rows.append({"field": "delete", "value": {"id": "555"}, "received_at": "2026-09-09T12:30:00+09:00"})
    assert note() == ["555"]                                        # 復元のあとに消えたら知らせる


def _origin_fm(path):
    repo = writeback.repo_toplevel(path)
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(repo))
    return writeback._run_git(repo, ["show", "@{u}:" + rel]).stdout


@pytest.mark.parametrize("with_sent", [True, False])
@pytest.mark.parametrize("how", ["commit", "push", "kill"])
def test_commitかpushで止まれば成功と言わず打ち直しで済む(isolated_account_factory, tmp_path, capsys,
                                                          monkeypatch, how, with_sent):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    if with_sent:
        _sent_record()
        sent_mod.mark_retracted(_state(), "555", **MARKED)
    digest = _digest(capsys)
    with monkeypatch.context() as m:
        if how == "commit":
            m.setattr(writeback, "commit_local", lambda *a, **k: (False, "index.lock"))
        elif how == "push":
            m.setattr(writeback, "push_committed", lambda *a, **k: (False, "届かない"))
        else:
            m.setattr(writeback, "commit_and_push", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        if how == "kill":
            with pytest.raises(KeyboardInterrupt):
                retract_cli.cmd_retract(_args(digest))
        else:
            assert retract_cli.cmd_retract(_args(digest)) == 1
            assert json.loads(capsys.readouterr().out)["ok"] is False
    if with_sent:
        assert sent_mod.read(_state(), "555")["retracted_at"]       # 控えは残っている
    capsys.readouterr()
    if how == "push" and not with_sent:
        assert writeback.sync_repo(writeback.repo_toplevel(path))[0]  # 次の同期が押し直す
    else:
        assert retract_cli.cmd_retract(_args(_digest(capsys))) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True
    assert "restored_at: 20" in _origin_fm(path)
    assert "retracted_at: 20" not in _origin_fm(path)
    if with_sent:
        row = sent_mod.read(_state(), "555")
        assert "retracted_at" not in row and len(row["restorations"]) == 1


def test_原稿だけに印があってもsentに履歴を残す(isolated_account_factory, tmp_path, capsys):
    account = _account_with_token(isolated_account_factory, tmp_path)
    _posted_queue(account, **MARKED)
    _sent_record()
    assert retract_cli.cmd_retract(_args(_digest(capsys))) == 0
    row = sent_mod.read(_state(), "555")
    assert row["restorations"][0]["retracted_at"] == MARKED["retracted_at"]


def test_記録を付けずに待った投稿は控えだけ直す(isolated_account_factory, tmp_path, capsys):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account)
    before = open(path, encoding="utf-8").read()
    now = jst.now_jst()
    recent_gone.note(_state(), [{"post_id": "555", "posted_at": "x", "age_hours": 1}], now=now)
    gone = {}
    collect.mark_gone(gone, "555", "insights", now)
    collect.write_gone(_state(), gone, now=now)
    assert retract_cli.cmd_retract(_args(_digest(capsys))) == 0
    assert recent_gone.visible(ACCOUNT, _state(), now=now) == [] and collect.read_gone(_state()) == {}
    assert open(path, encoding="utf-8").read() == before


def test_控えを書けなければ記録を変えずに断る(isolated_account_factory, tmp_path, capsys, monkeypatch):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    digest = _digest(capsys)
    monkeypatch.setattr(collect, "forget_gone", lambda *a, **k: (_ for _ in ()).throw(OSError("満杯")))
    assert retract_cli.cmd_retract(_args(digest)) == 1
    assert _parse_fm(path)["retracted_at"]


def test_forget_goneは書けなければ投げる(tmp_path, monkeypatch):
    now = jst.now_jst()
    gone = {}
    collect.mark_gone(gone, "1", "insights", now)
    collect.write_gone(str(tmp_path), gone, now=now)
    monkeypatch.setattr(collect.os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "満杯")))
    with pytest.raises(OSError):
        collect.forget_gone(str(tmp_path), "1", now=now)


def test_また読めた投稿は古い知らせで戻らず新しく消えたら戻る(tmp_path):
    now = datetime.datetime.fromisoformat("2026-09-09T13:00:00+09:00")
    item = {"post_id": "1", "posted_at": "x", "age_hours": 1}
    assert recent_gone.note(str(tmp_path), [item], now=now) == ["1"]
    recent_gone.mark_back(str(tmp_path), "1", now=now)
    later = now + datetime.timedelta(hours=1)
    old = {**item, "seen_at": now - datetime.timedelta(hours=1)}
    assert recent_gone.note(str(tmp_path), [old], now=later) == []
    assert recent_gone.visible("a", str(tmp_path), now=later) == []
    assert recent_gone.note(str(tmp_path), [item], now=later) == ["1"]
    assert len(recent_gone.visible("a", str(tmp_path), now=later)) == 1


def test_採取でまた数が読めたら知らせが消える(tmp_path, isolated_account_factory):
    from tests import test_recent_post_gone as rp
    account = rp._account(tmp_path, isolated_account_factory)
    name = account["name"]
    rp._sent(name, "5005", "2026-12-01T09:38:00+09:00")
    rp._sent(name, "6006", "2026-12-01T09:30:00+09:00")
    recent_gone.note(accounts.state_dir_for(name),
                     [{"post_id": "5005", "posted_at": "x", "age_hours": 0.5}], now=rp.NOW)
    assert rp._collect(name, rp._gone("none"))[0] == 0
    assert rp._row(name)["recent_gone"] == []


@pytest.mark.parametrize("done", [True, False])
def test_人の書きかけを一緒にcommitしない(isolated_account_factory, tmp_path, capsys, done):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    digest = _digest(capsys)
    if done:
        assert retract_cli.cmd_retract(_args(digest)) == 0
    before = _origin_fm(path)
    with open(path, "a", encoding="utf-8") as f:
        f.write("\nHUMAN DRAFT\n")
    capsys.readouterr()
    assert retract_cli.cmd_retract(_args(None if done else digest)) == 1
    out = capsys.readouterr().out
    assert ("外す記録がありません" if done else "commit していない変更") in out
    assert _origin_fm(path) == before and "HUMAN DRAFT" in open(path, encoding="utf-8").read()


def test_知らせは審査中に記録しないと書く():
    assert "審査" in recent_gone.message("a", "1", {})


def test_止まった書きかけに人の変更が混ざれば成功と言わない(isolated_account_factory, tmp_path, capsys, monkeypatch):
    """監査 6.3.0 の軽い 1: commit で止まる → 人が足す → 打ち直し、で commit しないまま「外しました」と言わない。"""
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    _sent_record()
    sent_mod.mark_retracted(_state(), "555", **MARKED)
    digest = _digest(capsys)
    with monkeypatch.context() as m:
        m.setattr(writeback, "commit_local", lambda *a, **k: (False, "index.lock"))
        assert retract_cli.cmd_retract(_args(digest)) == 1
    with open(path, "a", encoding="utf-8") as f:
        f.write("\nHUMAN DRAFT\n")
    capsys.readouterr()
    digest = _digest(capsys)
    assert retract_cli.cmd_retract(_args(digest)) == 1
    assert "commit していない変更" in capsys.readouterr().out
    assert sent_mod.read(_state(), "555")["retracted_at"]
    assert "HUMAN DRAFT" not in _origin_fm(path)
