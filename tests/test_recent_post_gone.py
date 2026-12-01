"""出たばかりの自分の投稿が媒体から消えたら board と hub の知らせ（`stuck`）に出す（12/1 運用の頼み #10852）。

**見つかった形**: 12/1 染めと化学の Threads の 2 本（11/30 19:38・12/1 09:38 に出た）が Threads にスパムとして
消された。採取は約 1 時間後に `collect_gone.json` に印を付けたが、採取の失敗に数えないので誰にも届かなかった。

柵:
- 出て 48 時間の内に数（insights）の印が初めて付いた投稿は、board の `recent_gone` と `stuck`（level yellow）に出る。
- 2 回目の採取（確かめ直し）で記録を作り直さない（`gone_at` が動かない・log も出ない）。
- 48 時間より後に消えたもの・返信の投稿は出ない。
- `thth retract … --already-gone` の記録がある投稿は出ない。
- 記録から 7 日を過ぎたら出ない。
"""
from __future__ import annotations

import datetime

from thth import accounts as accounts_mod
from thth import collect as collect_mod
from thth import jst
from thth import recent_gone as recent_gone_mod
from thth import report as report_mod
from thth import sent as sent_mod
from tests.test_collect_gone import GONE_BODY, Adapter, http_error

NOW = datetime.datetime(2026, 12, 1, 10, 40, tzinfo=jst.JST)


def _account(tmp_path, factory):
    return factory(name="dye-threads", repo_dir=str(tmp_path / "repos" / "_none"), media="threads",
                   handle="dye", production=True, scheduled=False)


def _sent(name, post_id, sent_at, reply_to=None):
    sent_mod.write(accounts_mod.state_dir_for(name), post_id=post_id, text="本文",
                   body_hash="h", sent_at=sent_at, reply_to=reply_to)


def _gone(*ids):
    failures = {}
    for pid in ids:
        failures[(pid, "insights")] = lambda: http_error(400, GONE_BODY)
        failures[(pid, "conversation")] = lambda: http_error(400, GONE_BODY)
    return Adapter(failures)


def _collect(name, adapter, now=NOW):
    lines = []
    rc = collect_mod.run_collect(name, adapter=adapter, now=now, log=lines.append)
    return rc, lines


def _row(name, now=NOW):
    return next(r for r in report_mod.board_summary(now=now)["accounts"] if r["account"] == name)


def test_出て48時間の内に消えた投稿はboardとstuckに1回だけ出る(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    name = account["name"]
    _sent(name, "1001", "2026-12-01T09:38:00+09:00")   # 出て約 1 時間で消えた
    _sent(name, "2002", "2026-12-01T09:00:00+09:00")   # 残っている
    rc, lines = _collect(name, _gone("1001"))
    assert rc == 0, lines
    said = [line for line in lines if "媒体から消えました" in line]
    assert len(said) == 1 and "1001" in said[0]
    assert "なぜ:" in said[0] and "通すには:" in said[0] and "もっと良く:" in said[0]
    assert "post_jitter_minutes" in said[0] and "--already-gone" in said[0]

    row = _row(name)
    assert [item["post_id"] for item in row["recent_gone"]] == ["1001"]
    first = row["recent_gone"][0]
    assert first["gone_at"] == jst.iso(NOW) and first["age_hours"] == 1.0
    stuck = row["stuck"]
    assert stuck["code"] == recent_gone_mod.CODE and stuck["level"] == "yellow"
    assert stuck["since"] == jst.iso(NOW)
    assert stuck["what"] and stuck["fix"] and stuck["better"]

    # 確かめ直しの時刻（24 時間後）に 2 回目の採取が「無い」の印を付け直しても、鳴らし直さない。
    later = NOW + datetime.timedelta(hours=collect_mod._GONE_RETRY_HOURS[0], minutes=1)
    adapter2 = _gone("1001")
    rc2, lines2 = _collect(name, adapter2, now=later)
    assert rc2 == 0, lines2
    assert "1001" in adapter2.insight_calls   # 確かめ直しには行った
    mark = collect_mod.read_gone(accounts_mod.state_dir_for(name))["1001"]["insights"]
    assert mark["tries"] == 2
    assert not [line for line in lines2 if "媒体から消えました" in line]
    row2 = _row(name, now=later)
    assert [(i["post_id"], i["gone_at"]) for i in row2["recent_gone"]] == [("1001", jst.iso(NOW))]
    assert row2["stuck"]["since"] == jst.iso(NOW)

    # 記録から 7 日を過ぎたら出ない。
    gone_by = NOW + datetime.timedelta(days=recent_gone_mod.SHOW_DAYS, minutes=1)
    row3 = _row(name, now=gone_by)
    assert row3["recent_gone"] == [] and row3["stuck"] is None


def test_48時間より後に消えたものは出ない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    name = account["name"]
    _sent(name, "3003", "2026-11-28T10:00:00+09:00")   # 出て 72 時間 40 分（刻み 72 時間を跨いだ）
    rc, lines = _collect(name, _gone("3003"))
    assert rc == 0, lines
    assert "3003" in collect_mod.read_gone(accounts_mod.state_dir_for(name))   # 印は今までどおり
    assert not [line for line in lines if "媒体から消えました" in line]
    row = _row(name)
    assert row["recent_gone"] == [] and row["stuck"] is None


def test_返信の投稿は出ない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    name = account["name"]
    _sent(name, "4004", "2026-12-01T09:38:00+09:00", reply_to="9999")
    assert _collect(name, _gone("4004"))[0] == 0
    row = _row(name)
    assert row["recent_gone"] == [] and row["stuck"] is None


def test_already_goneで記録した投稿は出ない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    name = account["name"]
    _sent(name, "5005", "2026-12-01T09:38:00+09:00")
    _sent(name, "6006", "2026-12-01T09:30:00+09:00")
    assert _collect(name, _gone("5005"))[0] == 0
    assert [i["post_id"] for i in _row(name)["recent_gone"]] == ["5005"]
    # 見終えて `thth retract … --already-gone` で記録した（取り下げの印が sent/ に足される）。
    sent_mod.mark_retracted(accounts_mod.state_dir_for(name), "5005",
                            retracted_at="2026-12-01T11:00:00+09:00", retracted_by="試験",
                            retract_reason="媒体に消されていた（媒体の画面で既に消えていた・DELETE は呼んでいない）")
    row = _row(name, now=NOW + datetime.timedelta(minutes=30))
    assert row["recent_gone"] == [] and row["stuck"] is None


def test_先にalready_goneで記録した投稿は採取が取りに行かず記録もしない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    name = account["name"]
    _sent(name, "7007", "2026-12-01T09:38:00+09:00")
    _sent(name, "8008", "2026-12-01T09:30:00+09:00")
    sent_mod.mark_retracted(accounts_mod.state_dir_for(name), "7007",
                            retracted_at="2026-12-01T10:00:00+09:00", retracted_by="試験",
                            retract_reason="自分で取り下げた")
    adapter = _gone("7007")
    assert _collect(name, adapter)[0] == 0
    assert "7007" not in adapter.insight_calls
    assert recent_gone_mod.read(accounts_mod.state_dir_for(name)) == {}
    assert _row(name)["recent_gone"] == []


def test_みな無いと答えた回は鍵の疑いとして控えない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    name = account["name"]
    for pid in ("9001", "9002", "9003"):
        _sent(name, pid, "2026-12-01T09:38:00+09:00")
    rc, lines = _collect(name, _gone("9001", "9002", "9003"))
    assert rc == 1   # gone_all は今までどおり失敗に数える
    assert _row(name)["recent_gone"] == []
