"""運用通知の outbox が溢れても止まらない（music-research-threads・2026-11-19 から `outbox_full`）。"""
from __future__ import annotations

import datetime

import pytest

from tests.test_incident_notifications import notify, row, setup  # noqa: F401 — fixture
from tests.test_v331_outbox_retention import _save_row
from thth import incident, jst


def _event(i, state, reason, *, accepted=None, repo="no_source"):
    at = jst.now_jst() - datetime.timedelta(days=3) + datetime.timedelta(minutes=i)
    return {"id": f"{i:032x}", "state": state, "reason": reason, "at": jst.iso(at),
            "file": None, "repo": repo, "accepted": accepted or {}, "api_diagnostic": {}}


def _held_pairs(n):
    return [_event(i, "blocked", "approved_but_held: invalid 1") if i % 2 == 0
            else _event(i, "recovered", "held_cleared") for i in range(n)]


def _no_recipients(s):
    s.cfg.pop("notification_email")
    config = incident._load(incident.config_path(), {})
    config.pop("admin_email")
    incident._save(incident.config_path(), config)


def test_宛先の無い口座の101件は次の回で畳まれて通知が進む(setup):  # noqa: F811
    s = setup
    _no_recipients(s)
    _save_row(s, {"version": 1, "last": "success", "events": _held_pairs(101), "held": 0})
    assert notify(s, "success", result=False) == "processed"
    assert len(row(s)["events"]) == incident.RETENTION_CAP
    assert row(s)["events"][-1]["id"] == f"{100:032x}", "古い側から畳む"
    notify(s)   # 新しい止まりが記録される
    assert row(s)["last"] == "fail" and incident.stuck("demo", s.state)["code"] == "publish_timeout"


def test_101件でも読む側は読めないと言わない(setup):  # noqa: F811
    s = setup
    _save_row(s, {"version": 1, "last": "success", "events": _held_pairs(101), "held": 0})
    assert incident.stuck("demo", s.state) is None
    assert incident.summary(s.cfg, s.state)["outbox"] == "ok"


def test_SMTPが受け付けない間も上限で止まらず開いた止まりは残る(setup, monkeypatch):  # noqa: F811
    s = setup
    monkeypatch.setattr(incident, "_send", lambda *a, **k: False)
    notify(s)
    value = row(s)
    opened = value["events"][0]
    _save_row(s, dict(value, events=[opened] + _held_pairs(130)))
    notify(s)
    events = row(s)["events"]
    assert len(events) == incident.OUTBOX_MAX and events[0]["id"] == opened["id"]
    assert events[-1]["id"] == f"{129:032x}"


def test_開いた止まりだけで溢れてもいちばん新しい1件は残る(setup):  # noqa: F811
    value = {"version": 1, "last": "fail",
             "events": [_event(i, "blocked", "publish_timeout") for i in range(150)]}
    incident._trim(value)
    assert len(value["events"]) == incident.OUTBOX_MAX and value["events"][-1]["id"] == f"{149:032x}"
    incident._validate(value)


def test_今も解けていないheldは宛先が無くても消えない(setup):  # noqa: F811
    s = setup
    value = {"version": 1, "last": "success", "held": 1, "held_notified": True,
             "events": [_event(0, "blocked", "approved_but_held: invalid 1")]
             + [_event(i, "notice", "confirm_due: 1") for i in range(1, 140)]}
    _save_row(s, value)
    incident._prune(value, jst.now_jst(), ())
    assert value["events"][0]["id"] == f"{0:032x}" and len(value["events"]) == incident.OUTBOX_MAX
    _save_row(s, value)
    assert incident.stuck("demo", s.state)["code"] == "approved_but_held"


def test_鍵の止まりの控えも溢れた箱で止まらない(setup):  # noqa: F811
    s = setup
    _save_row(s, {"version": 1, "last": "success", "events": _held_pairs(101), "held": 0})
    incident.note_token("demo", "token_refresh_failed", state_dir=s.state)
    assert incident.stuck("demo", s.state)["code"] == "token_refresh_failed"
    assert len(row(s)["events"]) <= incident.OUTBOX_MAX


@pytest.mark.parametrize("roles", [("user",), ("admin",)])
def test_片方の宛先だけの口座は付いている側の受領を待つ(roles):
    key = "a" * 64
    now = jst.now_jst()
    events = [_event(i, "notice", "confirm_due: 1", accepted={roles[0]: key}) for i in range(60)]
    value = {"version": 1, "last": "success", "events": events}
    incident._prune(value, now, roles)
    assert len(value["events"]) == incident.RETENTION_CAP
    value = {"version": 1, "last": "success",
             "events": [_event(i, "notice", "confirm_due: 1") for i in range(60)]}
    incident._prune(value, now, roles)
    assert len(value["events"]) == 60
