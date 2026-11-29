"""monban のレビュー 11/29 の 2: BASE の店の鍵を、期限の日を 2 つ目の欄にした種類 `base-token` で受ける。

家の係の表の命令は固定で `{account}` しか差し替えないので、`--expires` の要る BASE の鍵が契約に乗らなかった。
欄は 4 つまでなので、monban は変えずに済む。送る先は偽物だけ。値は試験の値。
"""
from __future__ import annotations

import json

from tests.test_store_base import env  # noqa: F401
from tests.test_v5200_secret_accept import accept, answer
from thth import cli, secret_accept


def test_base_tokenは2つ目の欄の期限で置き期限の日は秘密として扱わない(capsys, env, monkeypatch):
    from tests.test_store_base import STORE, run
    from thth.shop import cli as store_cli
    from thth.shop import ledger
    monkeypatch.setattr(store_cli, "READ_SECRET", None)
    assert run(capsys, "shop", "add", STORE, "--kind", "base", "--project", "nigamilab", "--by", "m")[0] == 0
    value = env["token"]
    for bad in ("2027/01/31", "2020-01-01", "あした"):
        rc, out, err = accept(capsys, "base-token", STORE, f"{value}\n{bad}\n".encode())
        assert (rc, answer(out)["code"]) == (10, "invalid_input"), bad
        assert value not in out + err
    rc, out, _ = accept(capsys, "base-token", STORE, f"{value}\n2027-01-31\n".encode(), "--expires", "2027-01-31")
    assert (rc, answer(out)["code"]) == (19, "invalid_arguments")          # 欄と旗の二重は断る
    rc, out, err = accept(capsys, "base-token", STORE, f"{value}\n2027-01-31\n".encode())
    assert (rc, answer(out)["code"]) == (0, "ok"), (out, err)
    token = json.load(open(ledger.load(STORE)["token"], encoding="utf-8"))
    assert token["expires_on"] == "2027-01-31" and token["access_token"] == value
    assert value not in out + err


def test_base_tokenはBASE以外の店に置かない(capsys, env, monkeypatch):
    from tests.test_store_base import run
    from thth.shop import cli as store_cli
    monkeypatch.setattr(store_cli, "READ_SECRET", None)
    rc_, *_ = run(capsys, "shop", "add", "nigamilab-stores", "--kind", "stores", "--project", "nigamilab",
                  "--url", "https://shop.example/", "--by", "m")
    assert rc_ == 0
    rc, out, _ = accept(capsys, "base-token", "nigamilab-stores", b"fake-token-v604\n2027-01-31\n")
    assert (rc, answer(out)["code"]) == (12, "wrong_kind")


def test_家の係の表にbase_tokenが2つの欄で載る(capsys):
    assert cli.main(["secret", "kinds", "--json"]) == 0
    rows = {row["kind"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["base-token"]["fields"] == ["token", "expires_on"]
    assert len(rows["base-token"]["fields"]) <= 4                          # monban の欄の上限
    assert "base-token" not in secret_accept.UNCHECKED_KINDS
