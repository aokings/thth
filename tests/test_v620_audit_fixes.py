"""監査 6.2.0（`docs/監査_6.2.0_2026-12-02.md`）の直しの柵。

危ない 1: 出られない原稿が束に 1 本あっても、ほかの根が置いた時刻に出る（口座の回を何回か回す形）。
軽い 1・2・3・4・5・12・13 の柵もここに置く。承認の画面（危ない 2）は `test_v620_backlog.py` と同じ作りで
node の本物の描画を当てる。
"""
from __future__ import annotations

import datetime
import os

import pytest

from tests.conftest import FIXED_NOW_JST, parse_verified
from tests.test_v620_autoset import ACCOUNT, _write
from thth import autoset, core, jst, queuefile
from thth import select as select_mod

NOW = FIXED_NOW_JST  # 2026-09-09 10:00 JST
STEP = datetime.timedelta(minutes=10)


def _cfg(interval):
    return {"media": "threads", "quiet_hours": ["22:00", "06:00"], "min_interval_hours": interval, "stale_days": 7,
            "hashtags": False, "post_jitter_minutes": 25, "daily_max_posts": 8}


def _files(queue_dir):
    names = sorted(n for n in os.listdir(queue_dir) if n.endswith(".md"))
    return [parse_verified(os.path.join(queue_dir, n)) for n in names]


def _rounds(files, cfg, *, start, until):
    """口座の回（`core._throw_locked` と同じ順: 置く → 選ぶ → 出す）を `STEP` ごとに回す。出したら手元の
    front-matter を posted にする（disk と git は触らない・select と maintain は渡した並びだけを見る）。"""
    posted, events = {}, []
    now = start
    while now <= until:
        events.extend(autoset.maintain(ACCOUNT, cfg, files, now=now))
        last = core.last_post_at(files, ACCOUNT)
        result = select_mod.select_one(files, account_name=ACCOUNT, account_cfg=cfg, now=now, last_post_at=last,
                                       recent_texts=set())
        if result.chosen is not None:
            fm = result.chosen.front_matter
            fm.update({"status": "posted", "post_id": f"p{len(posted)}", "posted_at": jst.iso(now)})
            posted[os.path.basename(result.chosen.path)] = now
            continue  # 同じ分にもう 1 回（max_per_run の外の返信と同じく、選べる限り）
        now += STEP
    return posted, events


@pytest.mark.parametrize("interval", [2, 0])
def test_危ない1_出られない根が1本あってもほかの根が置いた時刻に出る(isolated_account_factory, interval):
    acct = isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=interval,
                                    post_jitter_minutes=25, daily_max_posts=8)
    cfg = _cfg(interval)
    by = (NOW + datetime.timedelta(days=3)).date()
    # 名前の順で先頭の 1 本は出さない期限（not_after）がもう過ぎている = select が時刻のほかの理由で止める。
    _write(acct["queue_dir"], "w6-00.md", by=by.isoformat(), cfg=cfg, not_after="2026-09-09T09:00:00+09:00")
    for i in range(1, 10):
        _write(acct["queue_dir"], f"w6-{i:02d}.md", by=by.isoformat(), cfg=cfg)
    files = _files(acct["queue_dir"])
    autoset.maintain(ACCOUNT, cfg, files, now=NOW)
    placed = {row["file"]: row for row in autoset.load(ACCOUNT)["items"].values()}
    # 止められている原稿は枠を取らない（理由だけを持つ）。
    assert placed["w6-00.md"]["placed_at"] is None and placed["w6-00.md"]["blocked"] == queuefile.NOT_AFTER_PASSED
    first = {name: jst.parse(row["placed_at"]) for name, row in placed.items() if row["placed_at"]}
    assert len(first) == 9
    posted, events = _rounds(files, cfg, start=NOW, until=autoset.deadline_for(by, cfg))
    assert sorted(posted) == [f"w6-{i:02d}.md" for i in range(1, 10)], (posted, events)
    assert not [e for e in events if e["why"] == "late"], events
    rows = autoset.load(ACCOUNT)["items"]
    assert all(row.get("replaced", 0) == 0 for row in rows.values()), rows
    width = datetime.timedelta(minutes=25)
    for name, at in posted.items():
        # 置いた時刻（揺らぎの幅と回の歩幅の内）に出た。間隔 2 時間なら前の投稿の揺らぎのぶん待つことがある。
        slack = width + STEP + (width if interval else datetime.timedelta(0))
        assert first[name] - width <= at <= first[name] + slack, (name, first[name], at)
    # 間隔 0 でも夕方に寄らない（3 日に散る）。
    assert len({at.date() for at in posted.values()}) >= 2


def test_危ない1_遅れた行だけを置き直しほかの行は動かさない(isolated_account_factory):
    acct = isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=2,
                                    post_jitter_minutes=25, daily_max_posts=8)
    cfg = _cfg(2)
    by = (NOW + datetime.timedelta(days=3)).date()
    for i in range(1, 7):
        _write(acct["queue_dir"], f"w6-{i:02d}.md", by=by.isoformat(), cfg=cfg)
    files = _files(acct["queue_dir"])
    autoset.maintain(ACCOUNT, cfg, files, now=NOW)
    first = {row["file"]: row["placed_at"] for row in autoset.load(ACCOUNT)["items"].values()}
    earliest = min(first, key=lambda n: first[n])
    # 口座が止まっていた（出ないまま、いちばん早い行が遅れのしきいを越えた）。
    later = jst.parse(first[earliest]) + autoset.late_of(cfg) + datetime.timedelta(minutes=1)
    events = autoset.maintain(ACCOUNT, cfg, files, now=later)
    assert [e["why"] for e in events] == ["late"] and events[0]["n"] == 1
    second = {row["file"]: row["placed_at"] for row in autoset.load(ACCOUNT)["items"].values()}
    assert second[earliest] != first[earliest] and jst.parse(second[earliest]) >= later
    assert {n: v for n, v in second.items() if n != earliest} == {n: v for n, v in first.items() if n != earliest}
