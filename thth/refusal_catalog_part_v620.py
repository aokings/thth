"""断りの目録の項目（6.2.0 の積み残し: 起こし方の片づけ・採取の置き場）。thth/refusal_catalog.py が読む。

- `per_account_timer_retired`: 口座ごとの timer をやめた（6.1.2 の `thth systemd <口座>` の断り。目録には 6.2.0 で載せた・
  監査 6.1.2 の軽い 4）。文の正本は `thth/cli.py` の `PER_ACCOUNT_TIMER_RETIRED`（1 行の断り）で、ここは 3 つの欄。
- `wrapper_default_main`: 2 つ目の括りを開く前に、ラッパの既定の main を外す（監査 6.2.0 の軽い 9・`thth/ws_admin.py`）。
- `collect_dir_gitignored`: 採取の置き場が repo の `.gitignore` で無視されている（`thth/collect.py`・
  `docs/依頼_music-research_返信の置き場_2026-12-01.md`）。

原則 `docs/原則_前向きな断り.md`: なぜ・どうすれば通るか・どうすればもっと良くなるか。
"""
from __future__ import annotations

_C = ("cli",)
_SINCE = "6.2.0"


def _entry(why, fix, command, better, kind="refusal"):
    return {"kind": kind, "why": why, "fix": fix, "command": command, "better": better, "doors": _C,
            "since": _SINCE}


ENTRIES = {
    "wrapper_default_main": _entry(
        "Mac のラッパ（bin/thth-remote）に、名指しが無ければ main を付ける既定が残っています（印 "
        "WRAPPER_DEFAULT_MAIN_UNTIL）。このまま 2 つ目の括りを開くと、括りを名指ししない打ち方が黙って main に入ります。"
        "台帳もフォルダも書いていません。",
        "ラッパの「名指しが無ければ main」の数行と印を外して commit し、VM の app と Mac の ~/.local/bin/thth を"
        "差し替えてから、同じ thth admin ws add を打ち直してください（レーンは鍵の道か THTH_WS で名指しします）。",
        "thth admin ws list",
        "外す前に、各レーンの打ち方が鍵の道か THTH_WS の名指しになっているかを確かめると、外した日に断られるレーンが"
        "出ません。"),
    "per_account_timer_retired": _entry(
        "口座ごとの timer（thth@<口座>.timer・thth-collect@<口座>.timer）は 6.1.2 でやめました。毎分の見回り 1 本"
        "（thth tick）が、用のある口座だけをその分に起こします（出る時刻が 10 分刻みに丸まらない・口座を足すたびに"
        "unit を置かなくてよい）。",
        "見回りの unit を 1 回だけ置きます: thth systemd --tick と thth systemd --tick --service の出力を"
        "/etc/systemd/system/ に置いて systemctl enable --now thth-tick.timer（cron なら * * * * * thth tick）。"
        "置いてある口座ごとの timer は、見回りを入れたら止めてください。",
        "thth systemd --tick",
        "出す・出さないは台帳の scheduled（thth account set <口座> scheduled false --by <名前>）だけで切り替えられます。"),
    "collect_dir_gitignored": _entry(
        "採取の置き場（台帳の replies_dir など・既定 data/sns/replies）が、口座の repo の .gitignore で無視されています。"
        "採ったものを repo に載せられないので、レーンの側から返信や数字が見えません。採ったものは repo の作業木に"
        "残しています（消していません・投稿は止めていません）。",
        "repo の .gitignore に、置き場の親を許す行を足して commit・push してください（`/*` で全部を無視する形なら"
        " !/data/ と /data/* と !/data/sns/ の 3 行）。次の採取の回が、残っている分をまとめて載せます。",
        "thth collect <口座>",
        "許すのは data/sns/ だけにすると、ほかのデータは手元に残せます。置き場は data/sns/replies のままにすると、"
        "ほかの project と揃います。"),
}
