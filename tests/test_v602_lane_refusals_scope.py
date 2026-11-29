"""落ちたレーンの鍵の記録を、括りの鍵の board に漏らさない・書けたときだけ済んだとする（監査 6.0.2 の危ない 1・軽い 3）。

危ない 1: 記録 `state/lane-key-refusals.json` は共通の根に 1 つで、全部の括りの行が入る。`report.board_summary` が
絞らずに `app.lane_key_refusals` に入れていたので、括り B の鍵で board を読むと main の名とレーンの名が見えた。
直し: 括りを名指しして読む board（通り道は `THTH_WS` を付ける）はその括りの行だけ。名指しの無い board（VM の管理者）は全行。

軽い 3: 記録が書けなくても `worker._LAST_REFUSED` が進み、次の一巡で書き直さなかった。直し: 書けたときだけ進める。
journal の 1 行は言ったものから変わったときだけ（書き直しで言い直さない）。古い記録は各行の `at` で判じられる。
"""
from __future__ import annotations

import json
import os

import pytest

from thth import accounts, report, worker, worker_version


ROWS = [{"workspace": "main", "lane": "kanto-ops", "reason": "resource_outside_root"},
        {"workspace": "other", "lane": "other-ops", "reason": "secret_outside_root"}]


@pytest.fixture
def two_workspaces(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "accounts").mkdir(parents=True)
    (root / "ws" / "other" / "accounts").mkdir(parents=True)
    monkeypatch.setenv("THTH_ROOT", str(root))
    for name in ("THTH_WS", "THTH_ACCOUNTS_DIR", "THTH_WS_MAP", "THTH_LANE"):
        monkeypatch.delenv(name, raising=False)
    assert worker_version.record_lane_refusals(ROWS)
    return root


def _refusals():
    return report.board_summary()["app"]["lane_key_refusals"]


def test_a_workspace_board_does_not_show_main_rows(two_workspaces, monkeypatch):
    """括り other の鍵で読む board（THTH_WS=other）に、main の名とレーンの名が出ない。"""
    monkeypatch.setenv("THTH_WS", "other")
    got = _refusals()
    assert [(r["workspace"], r["lane"]) for r in got] == [("other", "other-ops")]
    assert "main" not in json.dumps(got) and "kanto-ops" not in json.dumps(got)


def test_use_workspace_also_narrows_the_rows(two_workspaces):
    with accounts.use_workspace("other"):
        assert [r["workspace"] for r in _refusals()] == ["other"]
    with accounts.use_workspace("main"):
        assert [r["workspace"] for r in _refusals()] == ["main"]


def test_the_admin_board_without_a_name_shows_every_row(two_workspaces):
    assert [r["workspace"] for r in _refusals()] == ["main", "other"]


def test_rows_carry_when_the_record_was_written(two_workspaces):
    """worker が止まっている間は記録が古いまま。各行に書いた時刻を付け、人向けの行にも出す。"""
    rows = worker_version.lane_refusals()
    assert all(isinstance(r["at"], str) and r["at"] for r in rows)
    line = worker_version.lane_refusal_lines(rows[:1])[0]
    assert rows[0]["at"] + " の記録" in line


def test_a_failed_write_is_tried_again_and_said_once(tmp_path, monkeypatch, capsys):
    """書けなかった一巡のあと、次の一巡で書き直す。journal の 1 行は 1 回だけ。"""
    tries = []
    results = iter([False, True, True])

    def record(rows):
        tries.append(list(rows))
        return next(results)

    monkeypatch.setattr(worker_version, "record_lane_refusals", record)
    path = tmp_path / "report-credentials.json"
    worker._note_lane_refusals(path, ROWS[:1])   # 書けない
    worker._note_lane_refusals(path, ROWS[:1])   # 書き直す（書けた）
    worker._note_lane_refusals(path, ROWS[:1])   # 変わらないので何もしない
    assert len(tries) == 2
    assert capsys.readouterr().err.count("lane_key_environment_refused") == 1
