"""3.22.0・点検 §B-21: 運営者の CLI だけが口座を timer に載せる印（`scheduled`）を変えられる。"""
from __future__ import annotations

import json

import pytest

from thth import account_settings, admin_log
from tests.test_v212_server_writes import env, remote  # noqa: F401
from tests.test_v3120_activity import thth, read_ledger
from tests.test_v3120_guard import ledger  # noqa: F401


def test_招待の口座をscheduled_trueにでき_見回りが拾うと言う(env):
    ledger(env, scheduled=False)
    done = thth("account", "set", "alpha", "scheduled", "true", "--by", "masaru")
    assert done.returncode == 0, done.stderr
    assert read_ledger(env)["scheduled"] is True
    assert "scheduled False → True" in done.stdout
    # 6.2.0: 口座ごとの timer は置かない（見回りが台帳の scheduled を読む）。
    assert "thth tick" in done.stdout and "thth@alpha.timer" not in done.stdout
    rows, _ = admin_log.read(event="settings_set")
    assert rows[-1]["diff"] == {"scheduled": [False, True]} and rows[-1]["by"] == "masaru"
    # timer に載ったので猶予が書ける（それまでは schedule_unavailable）。
    assert thth("account", "set", "alpha", "hold_minutes", "10", "--by", "masaru").returncode == 0


def test_猶予があるとfalseに戻さない(env):
    ledger(env, scheduled=True)
    assert thth("account", "set", "alpha", "hold_minutes", "10", "--by", "masaru").returncode == 0
    done = thth("account", "set", "alpha", "scheduled", "false", "--by", "masaru")
    assert done.returncode == 2 and "schedule_unavailable" in done.stderr and "hold_minutes 0" in done.stderr
    assert read_ledger(env)["scheduled"] is True
    assert thth("account", "set", "alpha", "hold_minutes", "0", "--by", "masaru").returncode == 0
    done = thth("account", "set", "alpha", "scheduled", "false", "--by", "masaru", "--json")
    assert json.loads(done.stdout) == {"account": "alpha", "key": "scheduled", "before": True,
                                       "after": False, "changed": True}


@pytest.mark.parametrize("value", ["yes", "1", "", "True!"])
def test_trueとfalse以外は断る(env, value):
    ledger(env, scheduled=False)
    before = read_ledger(env)
    done = thth("account", "set", "alpha", "scheduled", value, "--by", "masaru")
    assert done.returncode == 2 and "invalid_setting" in done.stderr
    assert read_ledger(env) == before


def test_by無しは断る(env):
    ledger(env, scheduled=False)
    assert thth("account", "set", "alpha", "scheduled", "true").returncode == 2
    assert read_ledger(env)["scheduled"] is False


def test_MCPやthth_meの口からは変えられない(env):
    """`change()`（MCP の thth_settings・/activity が通る口）は scheduled を知らない。"""
    ledger(env, scheduled=False)
    for tighten_only in (True, False):
        with pytest.raises(account_settings.SettingsError, match="invalid_setting"):
            account_settings.change("alpha", "scheduled", "true", by="llm", via="mcp",
                                    tighten_only=tighten_only)
    assert read_ledger(env)["scheduled"] is False


@pytest.mark.parametrize("words", [
    ("set", "alpha", "scheduled", "true"),
    ("set", "alpha", "hold_minutes", "10"),
    ("resume", "alpha"),
    ("leave", "alpha"),
])
def test_dry_runはmigrate以外では何も書かずに断る(env, words):
    """#7177（11/06・11/08）: `account set … --dry-run` が --dry-run を読まず台帳を書いていた。"""
    ledger(env, scheduled=False)
    before = read_ledger(env)
    log_before, _ = admin_log.read(event="settings_set")
    done = thth("account", *words, "--by", "masaru", "--dry-run")
    assert done.returncode == 2, done.stdout
    assert "--dry-run は account migrate だけの口です" in done.stderr
    assert "何も書かずに止めました" in done.stderr
    assert read_ledger(env) == before
    assert admin_log.read(event="settings_set")[0] == log_before
    if words[0] == "set":
        assert "thth account status alpha" in done.stderr
