"""運用 #9880（11/29）: `thth account set <口座> username <名前>` で名札の名前を置く・外す。

11/26 に kopicha-ig の台帳へ username を手で足した（`account set` が invalid_setting で断った）。username は
ストーリーのカードの名札に出すだけで照合に使わないので、トークンがあっても変えられる。数字だけは断る。
"""
from __future__ import annotations

import json
import os

from thth import cli, story


def _ledger(account):
    with open(os.path.join(account["accounts_dir"], account["name"] + ".json"), encoding="utf-8") as f:
        return json.load(f)


def test_usernameを置いて外せて名札に出る(capsys, tmp_path, isolated_account_factory):
    token_path = str(tmp_path / "account.token")
    account = isolated_account_factory(token=token_path, handle="17841437318552220")
    with open(token_path, "w", encoding="utf-8") as f:
        json.dump({"access_token": "FAKE-V604", "user_id": "1", "username": "x"}, f)
    name = account["name"]
    assert cli.main(["account", "set", name, "username", "@kopi_chaba", "--by", "t"]) == 0   # 鍵があっても通る
    assert _ledger(account)["username"] == "kopi_chaba"
    assert story._label(_ledger(account), name) == "@kopi_chaba"
    capsys.readouterr()
    assert cli.main(["account", "set", name, "username", "kopi_chaba", "--by", "t", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changed"] is False
    assert cli.main(["account", "set", name, "username", "-", "--by", "t"]) == 0
    assert "username" not in _ledger(account)


def test_数字だけや使えない字のusernameは断り台帳を変えない(capsys, tmp_path, isolated_account_factory):
    account = isolated_account_factory(token=str(tmp_path / "t.token"))
    name = account["name"]
    before = _ledger(account)
    for bad in ("17841437318552220", "kopi chaba", "こぴ", "a" * 65):
        capsys.readouterr()
        rc = cli.main(["account", "set", name, "username", bad, "--by", "t"])
        out, err = capsys.readouterr()
        assert rc != 0 and "invalid_username" in out + err, bad
    assert _ledger(account) == before


def test_usernameはMCPの設定の道からは変えられない():
    from thth import account_settings
    assert "username" not in account_settings.KEYS
