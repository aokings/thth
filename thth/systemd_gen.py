"""`thth systemd`: 見回り・保守・世間の層・常駐の unit を生成して標準出力に出す（手で書くと刻みがずれる）。

**6.1.2 で口座ごとの timer（`thth@<口座>.timer`・`thth-collect@<口座>.timer`）をやめた**
（`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md`）。毎分の見回り 1 本（`thth-tick.timer` →
`thth tick`）が、用のある口座だけ口座の回（`thth run <口座> --why …`）を起こす。口座を足しても unit を置かない
（台帳の `scheduled` が唯一のスイッチ）。`thth systemd <口座>` は前向きな断り（`cli.cmd_systemd`）。

**静かな時間帯（quiet_hours）は unit に出さない**（真実の置き場を 1 つにする）。夜は選ぶ側（`select`）だけが見る。

`offset_minutes` は口座名から決まる分（`sha256` の先頭 8 桁の余り）。組み込みの `hash()` は使わない
（`PYTHONHASHSEED` でプロセスごとに変わる）。見回りの全件の見直しの分（`thth/tick.py`）と世間の層の分に使う。
"""
from __future__ import annotations

import hashlib


def offset_minutes(account_name: str, tick_minutes: int) -> int:
    """名前から起点（分）を決める（`sha256` 先頭 8 桁 mod `tick_minutes`）。"""
    digest = hashlib.sha256(account_name.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % tick_minutes


# 見回り（6.1.2）。毎分の :00 に起き、systemd が寄せる幅を 1 秒にする（既定の 1 分だと起きる秒が 0〜数秒ぶれる・L20）。
TICK_ONCALENDAR = "*:*:00"
TICK_ACCURACY = "1s"
# 見回り 1 回の上限（10 分で新しい子を起こすのをやめ、居る子（各 300 秒まで）を待って終わる）。
TICK_TIMEOUT_SECONDS = 960


def render_tick_timer() -> str:
    """`thth-tick.timer` の中身（`thth systemd --tick`）。"""
    return (
        "# 生成: `thth systemd --tick`（手で編集しない）。口座ごとの timer（thth@<口座>.timer）の代わり。\n"
        "[Unit]\n"
        "Description=THTH tick（毎分の見回り: 用のある口座だけ口座の回を起こす）\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={TICK_ONCALENDAR}\n"
        f"AccuracySec={TICK_ACCURACY}\n"
        "# 止まっていた間の分は追わない（起きた最初の分の見回りが、時刻の過ぎた口座を全部起こす）。\n"
        "Persistent=false\n"
        "Unit=thth-tick.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_tick_service() -> str:
    """`thth-tick.service` の中身（`thth systemd --tick --service`）。oneshot なので同時に 1 つ。"""
    return (
        "# 生成: `thth systemd --tick --service`（手で編集しない）。\n"
        "[Unit]\n"
        "Description=THTH tick（毎分の見回り）\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "User=wt\n"
        "Environment=THTH_ROOT=/srv/thth\n"
        "ExecStart=/srv/thth/app/bin/thth tick\n"
        f"TimeoutStartSec={TICK_TIMEOUT_SECONDS}\n"
    )


# `thth maintain` の timer は **1 日 1 回・アカウント別ではない**（`thth maintain`
# 自身が全アカウントを見て回る）。時刻は明け方に置く。`Persistent=true` なので VM が落ちていた日も起動後に 1 回走る
# ——60 日の時限に対して「その日走らなかった」を作らないため。
MAINTAIN_ONCALENDAR = "*-*-* 04:17:00"


def render_maintain_timer() -> str:
    """`thth-maintain.timer` の中身を返す（`thth systemd --maintain`）。"""
    return (
        "# 生成: `thth systemd --maintain`（手で編集しない）。\n"
        "[Unit]\n"
        "Description=THTH maintain（全アカウントのトークン保守・1 日 1 回）\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={MAINTAIN_ONCALENDAR}\n"
        "# VM が落ちていた日も起動後に 1 回走らせる（走らなかった日を作らない）。\n"
        "Persistent=true\n"
        "RandomizedDelaySec=0\n"
        "Unit=thth-maintain.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_maintain_service() -> str:
    """`thth-maintain.service` の中身を返す（`thth systemd --maintain --service`）。

    見回り（`thth-tick.service`）と分ける。**投稿が止まっていてもトークンの
    保守は走る**という切り分けが、unit の粒度としても見えるようにする。
    """
    return (
        "# 生成: `thth systemd --maintain --service`（手で編集しない）。\n"
        "[Unit]\n"
        "Description=THTH maintain（全アカウントのトークン保守）\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "User=wt\n"
        "Environment=THTH_ROOT=/srv/thth\n"
        "ExecStart=/srv/thth/app/bin/thth maintain\n"
        "TimeoutStartSec=300\n"
    )


# 権限の不使用の見張りの最小の読み（`thth admin meta keepalive`・計画 Meta 全部盛り §3.3）。1 日 1 回で、
# 打つのは 25 日使っていない読むだけの権限だけ（何も要らない日は網に出ない）。`thth maintain` と分けるのは、
# 置いた VM でだけ呼び出しが始まるようにするため。
META_KEEPALIVE_ONCALENDAR = "*-*-* 04:47:00"


def render_meta_keepalive_timer() -> str:
    """`thth-meta-keepalive.timer` の中身（`thth systemd --meta-keepalive`）。"""
    return (
        "# 生成: `thth systemd --meta-keepalive`（手で編集しない）。\n"
        "[Unit]\n"
        "Description=THTH 権限の不使用の見張りの最小の読み（1 日 1 回）\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={META_KEEPALIVE_ONCALENDAR}\n"
        "# VM が落ちていた日も起動後に 1 回走らせる（同じ日の 2 回目は叩かない）。\n"
        "Persistent=true\n"
        "RandomizedDelaySec=0\n"
        "Unit=thth-meta-keepalive.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_meta_keepalive_service() -> str:
    """`thth-meta-keepalive.service` の中身（`thth systemd --meta-keepalive --service`）。"""
    return (
        "# 生成: `thth systemd --meta-keepalive --service`（手で編集しない）。\n"
        "[Unit]\n"
        "Description=THTH 権限の不使用の見張りの最小の読み\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "User=wt\n"
        "Environment=THTH_ROOT=/srv/thth\n"
        "ExecStart=/srv/thth/app/bin/thth admin meta keepalive\n"
        "TimeoutStartSec=300\n"
    )


# 世間の層（`thth map collect <project>`・設計 3.5.0）の timer は **project ごと・1 日 1 回**。
# 明け方（05 時台）に置き、分は project 名のハッシュでずらす（同じ分に複数の project が
# 検索を叩かない）。**世間の層を有効にする `THTH_MAP_WORLD=1` は service にだけ置く**
# （masaru 10/12「全部やって良い」・Meta の許可された用途の原文で確認・
# `docs/整理_Meta承認で解放されたものとされていないもの_2026-10-12.md`）。手で
# `thth map show` を打つ人のシェルには置かないので、見るときは 1 行の頭に付ける。
MAP_UNIT_PREFIX = "thth-map@"


def render_map_timer(project: str) -> str:
    """`thth-map@<project>.timer` の中身（`thth systemd --map <project>`）。"""
    minute = offset_minutes(f"{project}-map", 60)
    return (
        f"# 生成: `thth systemd --map {project}`（手で編集しない）。\n"
        "[Unit]\n"
        f"Description=THTH map collect for {project}（世間の層・1 日 1 回）\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* 05:{minute:02d}:00\n"
        "# VM が落ちていた日も起動後に 1 回走らせる（同じ日の 2 回目は叩かない・規律 (e)）。\n"
        "Persistent=true\n"
        "RandomizedDelaySec=0\n"
        f"Unit={MAP_UNIT_PREFIX}{project}.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_map_service() -> str:
    """`thth-map@.service`（雛形・`thth systemd --map <project> --service`）。"""
    return (
        "# 生成: `thth systemd --map <project> --service`（手で編集しない）。\n"
        "# 雛形 unit（`%i` に project 名が入る）。1 つ置けば全 project で使える。\n"
        "[Unit]\n"
        "Description=THTH map collect for %i（世間の層）\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "User=wt\n"
        "Environment=THTH_ROOT=/srv/thth\n"
        "Environment=THTH_MAP_WORLD=1\n"
        "# 括りの印: project の台帳のある括りに入る（括りが main だけなら今と同じ・thth/cli.py _enter_account_workspace）。\n"
        "Environment=THTH_WS_FROM_ACCOUNT=1\n"
        "ExecStart=/srv/thth/app/bin/thth map collect %i\n"
        "TimeoutStartSec=600\n"
    )


def render_worker_service(credentials: str) -> str:
    """Render a long-running worker; never read credentials or operate systemd.

    ExecStart is systemd syntax, not shell syntax. Limit this operator-supplied
    path to literal absolute ASCII components, excluding $, %, quoting and
    controls rather than silently expanding a different credentials file.
    """
    import re
    if (not isinstance(credentials, str)
            or not re.fullmatch(r'/[A-Za-z0-9._/-]+', credentials)
            or any(part in ('', '.', '..') for part in credentials.split('/')[1:])):
        raise ValueError('credentials: use an absolute ASCII path with letters, digits, /, ., _, - only')
    return (
        '# Generated by thth systemd --worker --credentials PATH\n'
        '# Save as thth-worker.service; credentials remain in their private file.\n'
        '[Unit]\n'
        'Description=THTH worker (invitations, /activity, safety controls)\n'
        'After=network-online.target\n'
        'Wants=network-online.target\n\n'
        '[Service]\n'
        'Type=simple\n'
        'User=wt\n'
        'Environment=THTH_ROOT=/srv/thth\n'
        # Git creates the managed clone's own files; a 002 umask would make them
        # group-writable and thth's isolation checks then refuse the repository.
        'UMask=0077\n'
        f'ExecStart=/srv/thth/app/bin/thth worker --credentials {credentials}\n'
        'Restart=on-failure\n'
        'RestartSec=5\n\n'
        '[Install]\n'
        'WantedBy=multi-user.target\n'
    )
