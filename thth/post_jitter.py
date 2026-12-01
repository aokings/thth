"""予約投稿の時刻の揺らぎ（12/1 masaru「定時配信してる投稿は、時間を散らすようにしませんか？」）。

12/1、染めと化学の Threads で 2 本がスパムとして消された。予約（`publish_at`・例 :30）を 10 分ごとの回が
拾うので毎回 :38 に出て、機械的に見えていた。口座の台帳の `post_jitter_minutes`（0〜60・無い／0 は今のまま）
を置くと、原稿ごとに −N〜+N 分ずらした「出す目安」で `select` の「9. publish_at が未来」を判定する。

- ずれは **原稿の名前（ファイル名）＋口座名** の hash で決まる。打ち直しても同じ値・同じ原稿を別の媒体の口座に
  出すと違う値になる。乱数は使わない（回ごとに目安が動くと「出たり出なかったり」になる）。
- 承認・digest・本文・`publish_at` は**書き換えない**（承認の照合に触れない）。`stale` の数え方と `not_after` は
  `publish_at` のまま。
- 夜: ずらした目安が夜の時間に入るなら向きを逆にし、それでも入るならずらさない。夜の時間は口座の `quiet_hours`、
  無い口座は `DEFAULT_NIGHT`（揺らしで押し出さないためだけの既定。静かな時間帯の関門には使わない）。
  **もともと夜に予約された原稿は動かさない**（`urgent` の札の付いた原稿などを夜の外へ出さない）。
- はてなブログ（`_validate_hatena` の道）と、burst の順番待ちの返信（`queued_for: burst`・機械が窓の空く時刻を
  入れた物）は揺らさない。

**秒**（6.2.0・`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md` §5-4）: 毎分の見回り（`thth tick`）が
その分に口座の回を起こすので、出る時刻は分まで決めたとおりになる。秒は原稿ごとに 0〜59 秒を散らす
（`second_of`・原稿名と口座名の hash）。揺らぎの幅が 0 の口座にも足す（分は変えない）。足さないのは返信・
猶予つきの「今すぐ」（`held_minutes`）・返信の順番待ち（`queued_for: burst`）・`--now`（`select` が外す）・はてな。
"""
from __future__ import annotations

import datetime
import hashlib
import os

KEY = "post_jitter_minutes"
MAX_MINUTES = 60
# `quiet_hours` の無い口座で「揺らしで夜へ押し出さない」ためだけに使う夜の時間（静かな時間帯の関門には使わない）。
DEFAULT_NIGHT = ("22:00", "06:00")
# 口座の回を起こす刻み（毎分の見回り `thth tick`・6.2.0）。「目安のすぐあとに夜が始まると翌朝に回る」の幅。
TIMER_STEP = datetime.timedelta(minutes=1)


def valid(value) -> bool:
    """台帳の `post_jitter_minutes` として受け取れる形か（0〜60 の整数・真偽は断る）。"""
    return type(value) is int and 0 <= value <= MAX_MINUTES


def minutes(account_cfg) -> int:
    """口座の揺らぎの幅（分）。無い・形の違う値は 0（今のまま）。形の誤りは台帳の読み込みが先に断る。"""
    value = (account_cfg or {}).get(KEY)
    return value if valid(value) else 0


def offset_minutes(name: str, account_name: str, width: int) -> int:
    """原稿の名前と口座名から決まる −width〜+width 分のずれ（同じ入力なら必ず同じ値）。"""
    if width <= 0:
        return 0
    digest = hashlib.sha256(f"thth-post-jitter-1\n{account_name}\n{name}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % (2 * width + 1) - width


def _night(account_cfg):
    quiet = (account_cfg or {}).get("quiet_hours")
    if isinstance(quiet, (list, tuple)) and len(quiet) == 2 and all(isinstance(x, str) for x in quiet):
        return quiet
    return DEFAULT_NIGHT


def _in_night(when: datetime.datetime, night) -> bool:
    from .select import in_quiet_hours
    try:
        return in_quiet_hours(when, night)
    except (ValueError, TypeError, IndexError):
        # 形の読めない quiet_hours は既定の夜で見る（揺らしは押し出さない側に倒す）。
        return in_quiet_hours(when, DEFAULT_NIGHT)


def applies(front_matter, account_cfg) -> bool:
    """この原稿を揺らすか（幅が 1 以上・はてなでない・burst の順番待ちでない）。"""
    if minutes(account_cfg) <= 0:
        return False
    from . import hatena_entry
    if hatena_entry.is_hatena(account_cfg):
        return False
    fm = front_matter or {}
    if fm.get("queued_for") == "burst":
        return False
    # 猶予つきの「今すぐ」（`held_minutes`）は、持ち主が取り消せる時間を削らない（監査 6.1.1 の危ない 1）。
    if fm.get("held_minutes") not in (None, ""):
        return False
    # 出さない期限（`not_after`）のある原稿は、正のずれで一度も出ないまま期限が来うる（監査 6.1.1 の危ない 2）。
    if fm.get("not_after") not in (None, ""):
        return False
    # オートセット（6.2.0・`publish_by`）の原稿は、時刻を THTH が置いた（もう散らしてある）ので重ねて揺らさない。
    if fm.get("publish_by") not in (None, ""):
        return False
    return True


def estimate(path_or_name: str, publish_at: datetime.datetime, *, account_name: str,
             account_cfg: dict, front_matter=None) -> datetime.datetime:
    """出す目安の時刻（揺らさないなら `publish_at` そのもの）。`publish_at` は書き換えない。"""
    if not applies(front_matter, account_cfg):
        return publish_at
    width = minutes(account_cfg)
    offset = offset_minutes(os.path.basename(str(path_or_name)), account_name, width)
    if offset == 0:
        return publish_at
    night = _night(account_cfg)
    if _in_night(publish_at, night):
        # もともと夜に予約された原稿（緊急の札など）は動かさない。
        return publish_at
    for signed in (offset, -offset):
        moved = publish_at + datetime.timedelta(minutes=signed)
        # 目安のあと見回りの 1 刻み（1 分）の内に夜が始まると翌朝に回るので、そこも夜として見る（監査 6.1.1 の軽い 1）。
        if not _in_night(moved, night) and not _in_night(moved + TIMER_STEP, night):
            return moved
    return publish_at


def second_of(name: str, account_name: str) -> int:
    """原稿の名前と口座名から決まる 0〜59 の秒（同じ入力なら必ず同じ値・6.2.0）。"""
    digest = hashlib.sha256(f"thth-post-second-1\n{account_name}\n{name}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % 60


def seconds_apply(front_matter, account_cfg) -> bool:
    """この原稿に秒を足すか（返信・猶予つきの今すぐ・返信の順番待ち・はてなは足さない）。"""
    from . import hatena_entry
    from .select import is_reply
    if hatena_entry.is_hatena(account_cfg):
        return False
    fm = front_matter or {}
    if is_reply(fm) or fm.get("queued_for") == "burst" or fm.get("held_minutes") not in (None, ""):
        return False
    return True


def due_at(path_or_name: str, publish_at: datetime.datetime, *, account_name: str,
           account_cfg: dict, front_matter=None) -> datetime.datetime:
    """出す目安（秒つき）。`estimate` の分に、原稿ごとの秒を足す。`publish_at` に秒が付いていれば足さない
    （分を変えない・決めた時刻より前に出さない）。"""
    at = estimate(path_or_name, publish_at, account_name=account_name, account_cfg=account_cfg,
                  front_matter=front_matter)
    if not seconds_apply(front_matter, account_cfg) or at.second or at.microsecond:
        return at
    return at.replace(second=second_of(os.path.basename(str(path_or_name)), account_name))
