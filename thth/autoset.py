"""オートセット（6.2.0・`docs/設計_オートセット_2026-12-01.md`）。

原稿に `publish_at`（時刻）でなく `publish_by`（出し切り日・JST の日付）を書くと、何日に何本・何時何分は THTH が
決めて置く。承認するのは本文・口座・返信の相手・期間（`publish_from`〜`publish_by`）・順の指定（`gap_days`）で、
**置いた時刻は承認の指紋に入れない**（`approval.compute_autoset_sha`・版の語 `thth-autoset-1`）。置き直しても
承認し直しは要らない。本文か期間を変えれば今までどおり承認し直し。

- スイッチは口座の揺らぎ（`post_jitter_minutes`）の 1 つだけ（§6-1）。揺らぎが 0 の口座は前向きに断る
  （`autoset_jitter_off`）。はてなブログ（`autoset_not_for_hatena`）とスレッド連投（`autoset_bundle_unsupported`）は外す。
- 置いた時刻の控え: `state/<口座>/autoset.json`（同じ所の `autoset.lock` を flock で取り、一時ファイルから
  `os.replace` で入れ替える・承認の台帳 `approvals.json` と同じ作り）。鍵は原稿の repo の中の相対パス。行は
  承認の指紋（`sha`）を持ち、承認し直した原稿の古い行は使わない。**古い版はこのファイルを読まない**——6.1.x に
  戻しても `publish_at` の無い原稿は `publish_at_invalid` で出ない側に倒れる（§7-1）。
- 決め方は乱数を使わない（§5-2）。すべて sha256 から作る（Python の `hash()` と `random` は打ち直しでぶれる）。
  日の重みは口座名と日付だけから（束の中身に依らない）・原稿の位置は原稿名と口座名から。
- 出し切り日（その日の夜の始まり）を過ぎた原稿は出さない（masaru 12/1）。`autoset_deadline_passed` で要確認に
  出す（承認済みのまま・口座は止めない）。前もって、出し切り日までに置き切れない見込みになったら
  `autoset_tight`（board の stuck に黄）。
- 置く・置き直すのは、承認の確定（`thth approve --confirm`・repo のロックの中）と口座の回（`thth run`・口座の
  ロックの中）と `thth autoset <口座> --replace` だけ。読むだけの口（schedule・board・morning）は書かない。
- 出る分は毎分の見回り（`thth tick`・6.1.2）が `next.json` の `post_at` の分に口座の回を起こすので、置いた分に出る
  （§8-2 の 1 は解けている）。
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import json
import math
import os
import re
import uuid

from . import jst

WORD = "thth-autoset-1"
# 置き方の算法の版（指紋には入れない・置いた控えに残す）。
ALGO = 1
FILE = "autoset.json"
LOCK = "autoset.lock"
VERSION = 1
LOG_MAX = 50

BY_KEY = "publish_by"
FROM_KEY = "publish_from"
GAP_KEY = "gap_days"
GAP_MAX = 14
# 根→返信（`reply_to_file`）の返信を根の何分あとに置くか（§5-5）。
REPLY_MIN = 2
REPLY_MAX = 20
# 最短の間隔（`min_interval_hours`）が 0 の口座でも、根どうしをこれだけは離す。
MIN_SPACING = datetime.timedelta(minutes=10)
# 同じ project の別の口座の置いた時刻と、これより近ければ引き直す（§5-2）。
PROJECT_GAP = datetime.timedelta(minutes=10)
PROJECT_RETRIES = 8
# 置いた時刻をこれだけ過ぎても出ていなければ置き直す（§8-2 の 5・推し: 最短の間隔と同じ長さ。0 の口座は 2 時間）。
LATE_FALLBACK = datetime.timedelta(hours=2)
# その日の最後に置く時刻を夜の始まりのこれだけ前までにする（監査 6.2.0 の軽い 2）。
END_MARGIN = datetime.timedelta(minutes=15)
# 夜の時間の無い口座の夜（`post_jitter.DEFAULT_NIGHT` と同じ・§5-1）。
DEFAULT_NIGHT = ("22:00", "06:00")
# 「通る直し方」の日付を探す先（出し切り日から）。
SEARCH_DAYS = 60

# ---- 断りの符丁（どれも目録 `thth/refusal_catalog_part_autoset.py` に なぜ・直し方・より良く がある）----
AND_PUBLISH_AT = "autoset_and_publish_at"
BY_INVALID = "autoset_by_invalid"
GAP_INVALID = "autoset_gap_invalid"
JITTER_OFF = "autoset_jitter_off"
NOT_FOR_HATENA = "autoset_not_for_hatena"
GAP_UNREACHABLE = "autoset_gap_unreachable"
DEADLINE_PASSED = "autoset_deadline_passed"
BUNDLE_UNSUPPORTED = "autoset_bundle_unsupported"
WINDOW_TOO_SMALL = "autoset_window_too_small"
TIGHT = "autoset_tight"
UNPLACED = "autoset_unplaced"
CODES = (AND_PUBLISH_AT, BY_INVALID, GAP_INVALID, JITTER_OFF, NOT_FOR_HATENA, GAP_UNREACHABLE,
         DEADLINE_PASSED, BUNDLE_UNSUPPORTED, WINDOW_TOO_SMALL, TIGHT, UNPLACED)
# 断りの棚卸し（`tools/count_refusals.py`）が名で拾う集合。字面で並べる（名の参照は棚卸しに数えられない）。
REFUSALS = ("autoset_and_publish_at", "autoset_by_invalid", "autoset_gap_invalid", "autoset_jitter_off",
            "autoset_not_for_hatena", "autoset_gap_unreachable", "autoset_deadline_passed",
            "autoset_bundle_unsupported", "autoset_window_too_small", "autoset_tight", "autoset_unplaced")
assert REFUSALS == CODES
# lint の 1 行が符丁そのもので始まるもの（`lint._REASON_TABLE` が読む）。
LINT_CODES = (AND_PUBLISH_AT, BY_INVALID, GAP_INVALID, JITTER_OFF, NOT_FOR_HATENA, BUNDLE_UNSUPPORTED)

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_MINUTE = datetime.timedelta(minutes=1)


class SpecError(ValueError):
    """front-matter のオートセットの書き方が違う（`args[0]` が符丁）。"""


@dataclasses.dataclass(frozen=True)
class Spec:
    by: datetime.date
    frm: datetime.date | None
    gap: int | None


@dataclasses.dataclass(frozen=True)
class Unplaced:
    """select が「まだ置いていない／置き切れなかった」を時刻の代わりに運ぶ印（`overflow` は置き切れなかった）。"""
    overflow: bool = False


# ---------------------------------------------------------------- 書き方

def _raw(fm, key):
    value = (fm or {}).get(key)
    if value is None:
        return None
    return str(value).strip() or None


def is_autoset(fm) -> bool:
    return _raw(fm, BY_KEY) is not None


def touches(fm) -> bool:
    """オートセットの鍵（`publish_by`・`publish_from`・`gap_days`）のどれかを書いた原稿か。"""
    return any(_raw(fm, key) is not None for key in (BY_KEY, FROM_KEY, GAP_KEY))


def _day(raw) -> datetime.date:
    if raw is None or not _DATE.fullmatch(raw):
        raise SpecError(BY_INVALID)
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError as exc:
        raise SpecError(BY_INVALID) from exc


def spec_of(fm) -> Spec:
    """front-matter の書き方を読む。違えば `SpecError(符丁)`（時刻に依らない誤りだけ）。"""
    from . import queuefile
    if not is_autoset(fm):
        if _raw(fm, GAP_KEY) is not None:
            raise SpecError(GAP_INVALID)
        raise SpecError(BY_INVALID)
    if _raw(fm, "publish_at") is not None:
        raise SpecError(AND_PUBLISH_AT)
    by = _day(_raw(fm, BY_KEY))
    frm = _day(_raw(fm, FROM_KEY)) if _raw(fm, FROM_KEY) is not None else None
    if frm is not None and frm > by:
        raise SpecError(BY_INVALID)
    gap = None
    raw_gap = _raw(fm, GAP_KEY)
    if raw_gap is not None:
        if not re.fullmatch(r"[0-9]{1,2}", raw_gap) or not 1 <= int(raw_gap) <= GAP_MAX:
            raise SpecError(GAP_INVALID)
        if queuefile.reply_to_file_of(fm) is None:
            # 1 版目の `gap_days` は「問いの翌日に答え」（reply_to_file の返信）だけ（§8-2 の 2）。
            raise SpecError(GAP_INVALID)
        gap = int(raw_gap)
    return Spec(by, frm, gap)


def static_problem(fm) -> str | None:
    """時刻に依らない書き方の誤り（無ければ None）。オートセットの鍵を書いていない原稿は None。"""
    if not touches(fm):
        return None
    try:
        spec_of(fm)
    except SpecError as exc:
        return exc.args[0]
    return None


def account_problem(account_cfg) -> str | None:
    """口座がオートセットを受けられるか（はてなでない・揺らぎがオン）。"""
    from . import hatena_entry, post_jitter
    if hatena_entry.is_hatena(account_cfg or {}):
        return NOT_FOR_HATENA
    if post_jitter.minutes(account_cfg) <= 0:
        return JITTER_OFF
    return None


def lint_errors(fm, account_cfg, *, now=None) -> list:
    """`thth lint` の行（符丁で始まる・誤りは承認できない）。出し切り日を過ぎていれば警告。"""
    if not touches(fm):
        return []
    problem = static_problem(fm)
    if problem is not None:
        return [f"{problem}: {_LINT_TEXT[problem]}"]
    if account_cfg is not None:
        problem = account_problem(account_cfg)
        if problem is not None:
            return [f"{problem}: {_LINT_TEXT[problem]}"]
        now = jst.to_jst(now) if now is not None else jst.now_jst()
        if now > deadline_of(fm, account_cfg):
            return [f"warning: {DEADLINE_PASSED}: 出し切り日 {_raw(fm, BY_KEY)} を過ぎています"
                    "（承認はできません・THTH は出しません。延ばすなら publish_by を書き換えてください）"]
    return []


_LINT_TEXT = {
    AND_PUBLISH_AT: "publish_at と publish_by の両方があります（時刻を決めて出すなら publish_at だけ、"
                    "THTH に置かせるなら publish_by だけを残します）",
    BY_INVALID: "publish_by・publish_from は JST の日付（例 2026-12-14）で、publish_from は publish_by より前か同じ日に"
                "します（publish_from だけを書いたときも、publish_by を足します）",
    GAP_INVALID: f"gap_days は 1〜{GAP_MAX} の整数で、reply_to_file の返信の原稿にだけ書きます"
                 "（publish_by も要ります）",
    JITTER_OFF: "この口座は揺らぎがオフ（post_jitter_minutes が 0）なので、THTH は時刻を置きません。"
                "揺らぎをオンにするか、publish_at で時刻を書きます",
    NOT_FOR_HATENA: "はてなブログの口座ではオートセットを使えません（記事は publish_at で時刻を書きます）",
    BUNDLE_UNSUPPORTED: "スレッド連投（thth: 2）ではオートセットを使えません（publish_at と continue_until で書きます）",
}


# ---------------------------------------------------------------- 夜と開いている時間

def night_of(account_cfg) -> tuple:
    """置かない時間（口座の `quiet_hours`・無ければ 22:00〜06:00）。始めと終わりが同じなら無いものとして既定。"""
    quiet = (account_cfg or {}).get("quiet_hours")
    if (isinstance(quiet, (list, tuple)) and len(quiet) == 2 and all(isinstance(x, str) for x in quiet)
            and quiet[0] != quiet[1]):
        try:
            _hhmm(quiet[0]), _hhmm(quiet[1])
            return tuple(quiet)
        except ValueError:
            pass
    return DEFAULT_NIGHT


def _hhmm(text) -> datetime.time:
    hour, minute = str(text).split(":")
    return datetime.time(int(hour), int(minute))


def open_window(day: datetime.date, night) -> tuple:
    """`day` の開いている時間 `[始め, 終わり)`（終わりは夜の始まり）。"""
    start_t, end_t = _hhmm(night[0]), _hhmm(night[1])
    start = datetime.datetime.combine(day, end_t, tzinfo=jst.JST)
    if start_t > end_t:
        end = datetime.datetime.combine(day, start_t, tzinfo=jst.JST)
    else:
        end = datetime.datetime.combine(day + datetime.timedelta(days=1), start_t, tzinfo=jst.JST)
    return start, end


def deadline_for(by: datetime.date, account_cfg) -> datetime.datetime:
    """出し切りの時刻: 出し切り日の夜の始まりと、出し切り日の翌日 0 時の早いほう（§2-4）。

    監査 6.2.0 の軽い 3: 夜の始まりが 0 時を越える口座（例 01:00〜07:00）で、出し切りが翌日にずれていた。"""
    end = open_window(by, night_of(account_cfg))[1]
    midnight = datetime.datetime.combine(by + datetime.timedelta(days=1), datetime.time(0, 0), tzinfo=jst.JST)
    return min(end, midnight)


def deadline_of(fm, account_cfg) -> datetime.datetime:
    """出し切りの時刻（`deadline_for`・§2-4）。読めなければ ValueError。"""
    spec = spec_of(fm)
    return deadline_for(spec.by, account_cfg)


def start_of(fm, account_cfg) -> datetime.datetime | None:
    """置き始めの時刻（`publish_from` の開いている時間の始め）。省けば None（承認を確定した時から）。"""
    spec = spec_of(fm)
    if spec.frm is None:
        return None
    return open_window(spec.frm, night_of(account_cfg))[0]


def deadline_passed(fm, account_cfg, now) -> bool:
    """出し切りを過ぎたか（読めない書き方は過ぎた側に倒す・fail-closed）。"""
    try:
        return jst.to_jst(now) >= deadline_of(fm, account_cfg)
    except ValueError:
        return True


def spacing_of(account_cfg) -> datetime.timedelta:
    try:
        hours = float((account_cfg or {}).get("min_interval_hours") or 0)
    except (TypeError, ValueError):
        hours = 0.0
    return max(datetime.timedelta(minutes=int(round(hours * 60))), MIN_SPACING)


def late_of(account_cfg) -> datetime.timedelta:
    try:
        hours = float((account_cfg or {}).get("min_interval_hours") or 0)
    except (TypeError, ValueError):
        hours = 0.0
    return datetime.timedelta(minutes=int(round(hours * 60))) if hours > 0 else LATE_FALLBACK


def daily_max_of(account_cfg) -> int:
    from . import accounts
    try:
        value = accounts.guard_limits(account_cfg or {}).get("daily_max_posts")
    except Exception:  # noqa: BLE001 — 台帳の表が読めなければ既定の 8
        value = None
    return value if type(value) is int and value >= 0 else 8


# ---------------------------------------------------------------- 決め方の元（sha256 だけ）

def _unit(*parts) -> float:
    digest = hashlib.sha256("\n".join((WORD,) + tuple(str(p) for p in parts)).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def day_weight(account: str, day: datetime.date) -> float:
    """日の重み（0.5〜1.5）。口座名と日付だけから決まる（束の中身に依らない）。"""
    return 0.5 + _unit("day", account, day.isoformat())


def item_value(name: str, account: str, salt: int = 0) -> float:
    """原稿の位置の値（0〜1）。原稿名と口座名から決まる。`salt` は同じ project の口座と重なったときの引き直し。"""
    if salt:
        return _unit("item", name, account, salt)
    return _unit("item", name, account)


# ---------------------------------------------------------------- 置き方（純粋な関数）

@dataclasses.dataclass
class Item:
    name: str                    # 原稿のファイル名（並びと位置の元）
    key: str                     # 置いた控えの鍵（repo の中の相対パス）
    parent: str | None = None    # reply_to_file の名前（返信なら）
    gap: int | None = None

    @property
    def root(self) -> bool:
        return self.parent is None


@dataclasses.dataclass
class Plan:
    times: dict                  # 名前 → 置いた時刻
    overflow: list               # 置き切れなかった名前
    per_day: dict                # 日付 → 根の本数
    problem: str | None = None   # gap_days の組が入らない（GAP_UNREACHABLE）
    lower: int = 0
    upper: int = 0
    mean: float = 0.0


def _ceil_minute(at: datetime.datetime) -> datetime.datetime:
    at = jst.to_jst(at)
    if at.second or at.microsecond:
        at = at.replace(second=0, microsecond=0) + _MINUTE
    return at


def _floor_minute(at: datetime.datetime) -> datetime.datetime:
    return jst.to_jst(at).replace(second=0, microsecond=0)


def _segments(lo, hi, occupied, spacing) -> list:
    """`[lo, hi]`（分の閉区間）から、置いてある時刻の前後 `spacing` の内（端は含めない）を除いた区間の並び。"""
    segs = [(lo, hi)]
    for at in sorted(occupied):
        left_end = _floor_minute(at - spacing)
        right_start = _ceil_minute(at + spacing)
        out = []
        for a, b in segs:
            if a <= left_end:
                out.append((a, min(b, left_end)))
            if right_start <= b:
                out.append((max(a, right_start), b))
        segs = [(a, b) for a, b in out if a <= b]
    return segs


def _capacity(seg, spacing) -> int:
    a, b = seg
    return int((b - a) // spacing) + 1


@dataclasses.dataclass
class _Day:
    day: datetime.date
    weight: float
    segments: list
    hard: int
    part: float = 1.0            # その日の開いている時間のうち置ける割合（当日の残り・出し切りの日の早じまい）


def _days(*, account, start, deadline, night, occupied, day_counts, daily_max, spacing) -> list:
    out = []
    first = (start - datetime.timedelta(days=1)).date()
    day = first
    while True:
        ws, we = open_window(day, night)
        if ws >= deadline:
            break
        lo = max(ws, _ceil_minute(start))
        # 夜の始まりの END_MARGIN 前までに置く（秒の揺らし・順番待ちで夜に入らない・監査 6.2.0 の軽い 2）。
        full_hi = we - END_MARGIN
        hi = min(full_hi, deadline - _MINUTE)
        if lo <= hi:
            occ = [at for at in occupied if lo - spacing < at < hi + spacing]
            segs = _segments(lo, hi, occ, spacing)
            cap = sum(_capacity(seg, spacing) for seg in segs)
            hard = max(0, min(daily_max - day_counts.get(day, 0), cap))
            # 当日の残り（夜の手前で置く・止まった明けの置き直し）は、残りの開いている時間の割合で重みを掛ける
            # （監査 6.2.0 の軽い 1・設計 §5-6）。
            part = min(1.0, max(0.0, (hi - lo + _MINUTE) / (full_hi - ws + _MINUTE)))
            out.append(_Day(day, day_weight(account, day) * part, segs, hard, part))
        day += datetime.timedelta(days=1)
        if day > deadline.date() + datetime.timedelta(days=1):
            break
    return out


def _allocate(n: int, days: list) -> tuple:
    """日ごとの本数（§5-3）。`(counts, lower, upper, mean)`。入り切らなければ合計が n より少ない。"""
    d = len(days)
    if d == 0 or n == 0:
        return [0] * d, 0, 0, 0.0
    mean = n / d
    soft_hi = math.ceil(mean * 1.5)
    lower = int(math.floor(mean / 2))
    uppers = [min(day.hard, soft_hi) for day in days]
    lowers = [min(int(math.floor(lower * day.part)), up) for day, up in zip(days, uppers)]
    total_w = sum(day.weight for day in days)
    targets = [n * day.weight / total_w for day in days]
    counts = [max(lo, min(up, int(math.floor(t)))) for lo, up, t in zip(lowers, uppers, targets)]

    def add_one(limit) -> bool:
        best = None
        for i, day in enumerate(days):
            if counts[i] < limit[i]:
                score = (targets[i] - counts[i], day.weight, -i)
                if best is None or score > best[0]:
                    best = (score, i)
        if best is None:
            return False
        counts[best[1]] += 1
        return True

    while sum(counts) < n:
        if add_one(uppers):
            continue
        # 柔らかい上限（平均の 1.5 倍）に当たった。固い上限（1 日の上限・間隔）まで広げる。
        if not add_one([day.hard for day in days]):
            break
    while sum(counts) > n:
        choices = ([i for i in range(d) if counts[i] > lowers[i]]
                   or [i for i in range(d) if counts[i] > 0])
        if not choices:
            break
        i = max(choices, key=lambda j: (counts[j] - targets[j], -days[j].weight, j))
        counts[i] -= 1
    # 「多い日もある」を必ず作る（§5-3 の 5）: 3 日以上で平均 2 本以上なのに全部同じなら、重みの最小の日から最大の日へ 1 本。
    if d >= 3 and n >= 2 * d and len(set(counts)) == 1:
        hi_i = max(range(d), key=lambda i: (days[i].weight, -i))
        lo_i = min(range(d), key=lambda i: (days[i].weight, i))
        if hi_i != lo_i and counts[lo_i] > 0 and counts[hi_i] < days[hi_i].hard:
            counts[hi_i] += 1
            counts[lo_i] -= 1
    upper = max([min(day.hard, soft_hi) for day in days] or [0])
    return counts, lower, max(upper, max(counts) if counts else 0), mean


def _split(k: int, segments: list, spacing) -> list:
    """1 日の k 本を区間に配る（区間の長さに比べて・区間の容量まで）。"""
    caps = [_capacity(seg, spacing) for seg in segments]
    lengths = [(b - a).total_seconds() + spacing.total_seconds() for a, b in segments]
    total = sum(lengths) or 1.0
    want = [k * length / total for length in lengths]
    out = [min(cap, int(math.floor(w))) for cap, w in zip(caps, want)]
    while sum(out) < k:
        choices = [i for i in range(len(out)) if out[i] < caps[i]]
        if not choices:
            break
        i = max(choices, key=lambda j: (want[j] - out[j], -j))
        out[i] += 1
    return out


def _times_in(seg, names, *, account, spacing, avoid) -> list:
    """区間 `[a, b]` に k 本を置く（§5-4）。隣どうしは必ず `spacing` 以上離れる。"""
    a, b = seg
    k = len(names)
    step = int(spacing.total_seconds() // 60)
    span = int((b - a).total_seconds() // 60)
    slack = span - (k - 1) * step
    seg_len = (slack + 1) / k
    out = []
    for i, name in enumerate(names):
        chosen = None
        for salt in range(PROJECT_RETRIES):
            u = item_value(name, account, salt)
            at = a + datetime.timedelta(minutes=int(math.floor((i + u) * seg_len)) + i * step)
            if chosen is None:
                chosen = at
            if all(abs(at - other) >= PROJECT_GAP for other in avoid):
                chosen = at
                break
        out.append(chosen)
    # 引き直しで並びが崩れないように（どの u でも並びは保たれる・念のため）。
    for i in range(1, len(out)):
        if out[i] < out[i - 1] + spacing:
            out[i] = out[i - 1] + spacing
    return out


def plan(items: list, *, account: str, account_cfg: dict, start, deadline, occupied=(), day_counts=None,
         avoid=(), anchors=None) -> Plan:
    """束の原稿を置く（純粋・同じ入力なら同じ答え）。

    - `items`: 置く原稿（根と返信）。根は名前の順に、前の日から詰める。
    - `start`／`deadline`: 置ける時間（`deadline` は出し切り日の夜の始まり）。
    - `occupied`: もう入っている根の時刻（時刻つきの原稿・ほかの束・置いたまま動かさない分・出た分）。
    - `day_counts`: 日ごとのもう入っている本数（1 日の上限に数える）。
    - `avoid`: 同じ project の別の口座の置いた時刻（10 分の内に重ねない）。
    - `anchors`: この束の外の返信先の時刻（名前 → 時刻）。
    """
    night = night_of(account_cfg)
    spacing = spacing_of(account_cfg)
    start = jst.to_jst(start)
    deadline = jst.to_jst(deadline)
    day_counts = dict(day_counts or {})
    roots = sorted((item for item in items if item.root), key=lambda it: it.name)
    days = _days(account=account, start=start, deadline=deadline, night=night, occupied=list(occupied),
                 day_counts=day_counts, daily_max=daily_max_of(account_cfg), spacing=spacing)
    counts, lower, upper, mean = _allocate(len(roots), days)
    times: dict = {}
    per_day: dict = {}
    queue = list(roots)
    avoid = [jst.to_jst(at) for at in avoid]
    for day, k in zip(days, counts):
        if k <= 0:
            continue
        take, queue = queue[:k], queue[k:]
        per_day[day.day] = len(take)
        split = _split(len(take), day.segments, spacing)
        cursor = 0
        for seg, n_seg in zip(day.segments, split):
            if n_seg <= 0:
                continue
            names = [item.name for item in take[cursor:cursor + n_seg]]
            cursor += n_seg
            for name, at in zip(names, _times_in(seg, names, account=account, spacing=spacing, avoid=avoid)):
                times[name] = at
    overflow = [item.name for item in queue]
    problem = None
    # 返信（§5-5）: 根と同じ日に根の 2〜20 分後・gap_days があれば根の日 + gap_days の開いている時間。本数に数えない。
    anchors = dict(anchors or {})
    in_batch = {item.name for item in items}
    remaining = sorted((item for item in items if not item.root), key=lambda it: it.name)
    progress = True
    while remaining and progress:
        progress = False
        later = []
        for item in remaining:
            if item.parent in overflow:
                overflow.append(item.name)
                progress = True
                continue
            if item.parent in times:
                base = times[item.parent]
            elif item.parent in in_batch:
                later.append(item)  # 返信先もこの束の返信で、まだ置いていない
                continue
            else:
                base = anchors.get(item.parent, start)
            progress = True
            at = _reply_time(item, jst.to_jst(base), account=account, night=night, start=start)
            if at is None or at >= deadline:
                overflow.append(item.name)
                if item.gap:
                    problem = GAP_UNREACHABLE
                continue
            times[item.name] = at
        remaining = later
    overflow.extend(item.name for item in remaining)
    return Plan(times=times, overflow=overflow, per_day=per_day, problem=problem,
                lower=lower, upper=upper, mean=mean)


def _reply_time(item, base, *, account, night, start):
    u = item_value(item.name, account)
    if item.gap:
        day = base.date() + datetime.timedelta(days=item.gap)
        ws, we = open_window(day, night)
        ws = max(ws, _ceil_minute(start))
        span = int((we - END_MARGIN - ws).total_seconds() // 60)
        if span < 0:
            return None
        return ws + datetime.timedelta(minutes=int(math.floor(u * (span + 1))))
    minutes = REPLY_MIN + int(math.floor(u * (REPLY_MAX - REPLY_MIN + 1)))
    at = base.replace(second=0, microsecond=0) + datetime.timedelta(minutes=minutes)
    at = max(at, _ceil_minute(start))
    # 根が夕方の終わりなら、返信も夜の始まりの手前に収める（根の 2 分後より前にはしない・監査 6.2.0 の軽い 2）。
    for day in (base.date(), base.date() - datetime.timedelta(days=1)):
        ws, we = open_window(day, night)
        if ws <= base < we:
            at = max(min(at, we - REPLY_MIN * _MINUTE), base.replace(second=0, microsecond=0) + REPLY_MIN * _MINUTE)
            break
    return at


def earliest_by(items, *, account, account_cfg, start, by: datetime.date, occupied=(), day_counts=None,
                avoid=(), anchors=None) -> tuple:
    """入る最も早い出し切り日と、1.5 倍の日が上限に当たらない最も早い日（§5-7）。見つからなければ None。"""
    night = night_of(account_cfg)
    fit = better = None
    for extra in range(1, SEARCH_DAYS + 1):
        day = by + datetime.timedelta(days=extra)
        deadline = deadline_for(day, account_cfg)
        found = plan(items, account=account, account_cfg=account_cfg, start=start, deadline=deadline,
                     occupied=occupied, day_counts=day_counts, avoid=avoid, anchors=anchors)
        if found.overflow:
            continue
        if fit is None:
            fit = day
        days = _days(account=account, start=jst.to_jst(start), deadline=deadline, night=night,
                     occupied=list(occupied), day_counts=dict(day_counts or {}),
                     daily_max=daily_max_of(account_cfg), spacing=spacing_of(account_cfg))
        roots = sum(1 for it in items if it.root)
        full = days[1:] if len(days) > 1 else days
        if full and math.ceil(roots / len(days) * 1.5) <= min(d.hard for d in full):
            better = day
            break
    return fit, better


# ---------------------------------------------------------------- 置いた控え（state/<口座>/autoset.json）

def path_for(account: str) -> str:
    from . import accounts
    return os.path.join(accounts.state_dir_for(account), FILE)


def _lock_path(account: str) -> str:
    from . import accounts
    return os.path.join(accounts.state_dir_for(account), LOCK)


# 置き切れない見込み（`autoset_tight`）を初めて見た時刻（束 → 時刻・監査 6.2.0 の軽い 6）。口座の回が `note_tight` で
# 書き、board の stuck の `since` が読む（読むたびの今にしない）。見込みが消えた束は落とす。
TIGHT_KEY = "tight"


def load(account: str) -> dict:
    """`{"items": {鍵: 行}, "log": [...], "tight": {束: 時刻}}`。無い・読めない・版が違えば空（置いていない扱い）。"""
    try:
        with open(path_for(account), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {"items": {}, "log": [], TIGHT_KEY: {}}
    except Exception:  # noqa: BLE001 — 口座の名前が読めないなど（置いていない扱い）
        return {"items": {}, "log": [], TIGHT_KEY: {}}
    if not isinstance(data, dict) or data.get("v") != VERSION or not isinstance(data.get("items"), dict):
        return {"items": {}, "log": [], TIGHT_KEY: {}}
    items = {str(k): dict(v) for k, v in data["items"].items() if isinstance(v, dict)}
    log = [row for row in data.get("log") or [] if isinstance(row, dict)]
    tight = data.get(TIGHT_KEY)
    tight = ({str(k): v for k, v in tight.items() if isinstance(v, str) and jst.parse(v) is not None}
             if isinstance(tight, dict) else {})
    return {"items": items, "log": log, TIGHT_KEY: tight}


@contextlib.contextmanager
def _locked(account: str):
    import fcntl
    lock = _lock_path(account)
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _save(account: str, data: dict) -> None:
    target = path_for(account)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temp = f"{target}.{uuid.uuid4().hex}.tmp"
    body = {"v": VERSION, "items": {k: data["items"][k] for k in sorted(data["items"])},
            "log": data.get("log", [])[-LOG_MAX:]}
    if data.get(TIGHT_KEY):
        body[TIGHT_KEY] = {k: data[TIGHT_KEY][k] for k in sorted(data[TIGHT_KEY])}
    try:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(temp, target)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def key_of(path: str) -> str | None:
    from . import approval_ledger
    return approval_ledger.rel_key(path)


def row_for(data: dict, path: str, sha) -> dict | None:
    """承認の指紋が同じ行だけ（承認し直した原稿の古い行は使わない）。"""
    key = key_of(path)
    row = (data.get("items") or {}).get(key) if key else None
    if row is None or not sha or row.get("sha") != sha:
        return None
    return row


def placement(data: dict, qf):
    """select の見る時刻。置いてあれば時刻、無ければ `Unplaced`（置き切れなかったら `overflow=True`）。"""
    row = row_for(data, qf.path, qf.front_matter.get("approved_sha"))
    if row is None or row.get("blocked"):
        return Unplaced(False)
    if row.get("overflow"):
        return Unplaced(True)
    at = jst.parse(row.get("placed_at")) if isinstance(row.get("placed_at"), str) else None
    return at if at is not None else Unplaced(False)


# ---------------------------------------------------------------- 口座の原稿から束を作る

def _open_autoset(files, account: str) -> list:
    out = []
    for qf in files:
        fm = qf.front_matter
        if qf.malformed or fm.get("account") != account or fm.get("post_id"):
            continue
        if fm.get("status") != "approved" or not is_autoset(fm) or static_problem(fm) is not None:
            continue
        key = key_of(qf.path)
        if key is None:
            continue
        out.append((qf, key, spec_of(fm)))
    return out


def _item_of(qf, key, spec) -> Item:
    from . import queuefile
    return Item(name=os.path.basename(qf.path), key=key, parent=queuefile.reply_to_file_of(qf.front_matter),
                gap=spec.gap)


def bundle_id(spec: Spec) -> str:
    return f"{spec.frm.isoformat() if spec.frm else ''}~{spec.by.isoformat()}"


def _fixed_roots(files, account, account_cfg, now) -> list:
    """時刻つきの承認済み（返信でない・まだ出ていない）の目安の時刻と、出た根の時刻（今日の前後 2 日）。"""
    from . import post_jitter, queuefile, select as select_mod
    out = []
    for qf in files:
        fm = qf.front_matter
        if qf.malformed or fm.get("account") != account or select_mod.is_reply(fm):
            continue
        if fm.get("status") == "posted":
            at = jst.parse(fm.get("posted_at")) if isinstance(fm.get("posted_at"), str) else None
            if at is not None and abs(at - now) <= datetime.timedelta(days=2):
                out.append(("posted", at))
            continue
        if fm.get("status") != "approved" or fm.get("post_id") or is_autoset(fm):
            continue
        try:
            at = queuefile.parse_publish_at(fm.get("publish_at"))
        except (TypeError, ValueError):
            continue
        if at.tzinfo is None or at < now - datetime.timedelta(days=1):
            continue
        out.append(("fixed", post_jitter.estimate(qf.path, at, account_name=account, account_cfg=account_cfg,
                                                   front_matter=fm)))
    return out


def _project_avoid(account: str, account_cfg: dict) -> list:
    """同じ project の別の口座の置いた時刻（読むだけ・読めなければ空）。"""
    project = (account_cfg or {}).get("project")
    if not project:
        return []
    from . import accounts
    out = []
    try:
        names = accounts.list_account_names()
    except Exception:  # noqa: BLE001
        return []
    for name in names:
        if name == account:
            continue
        try:
            cfg = accounts.load_account(name)
        except Exception:  # noqa: BLE001
            continue
        if cfg.get("project") != project:
            continue
        for row in load(name)["items"].values():
            at = jst.parse(row.get("placed_at")) if isinstance(row.get("placed_at"), str) else None
            if at is not None and not row.get("reply"):
                out.append(at)
    return out


def _context(files, account, account_cfg, now, data, *, exclude=frozenset(), extra_rows=None):
    """置くときに避ける時刻と日ごとの本数（時刻つき・出た根・置いたままにする根）。"""
    occupied, day_counts = [], {}
    for kind, at in _fixed_roots(files, account, account_cfg, now):
        occupied.append(at)
        day_counts[at.date()] = day_counts.get(at.date(), 0) + 1
    rows = dict(data["items"])
    rows.update(extra_rows or {})
    for key, row in rows.items():
        if key in exclude or row.get("reply") or row.get("overflow"):
            continue
        at = jst.parse(row.get("placed_at")) if isinstance(row.get("placed_at"), str) else None
        if at is None:
            continue
        occupied.append(at)
        day_counts[at.date()] = day_counts.get(at.date(), 0) + 1
    return occupied, day_counts


def _anchors(files, account) -> dict:
    """束の外の返信先（出た原稿は出た時刻・時刻つきは publish_at）。"""
    from . import queuefile
    out = {}
    for qf in files:
        fm = qf.front_matter
        if qf.malformed or fm.get("account") != account:
            continue
        raw = fm.get("posted_at") if fm.get("status") == "posted" else fm.get("publish_at")
        at = jst.parse(raw) if isinstance(raw, str) else None
        if at is None:
            try:
                at = queuefile.parse_publish_at(raw) if isinstance(raw, str) else None
            except ValueError:
                at = None
        if at is not None:
            out[os.path.basename(qf.path)] = jst.to_jst(at)
    return out


def _row(item: Item, at, *, sha, spec, now, replaced=0, overflow=False, blocked=None) -> dict:
    row = {"file": item.name, "placed_at": jst.iso(at) if at is not None else None, "overflow": bool(overflow),
           "reply": not item.root, "sha": sha, "from": spec.frm.isoformat() if spec.frm else None,
           "by": spec.by.isoformat(), "algo": ALGO, "placed_on": jst.iso(now), "replaced": replaced}
    if blocked:
        row["blocked"] = blocked
    return row


# select の見立て（監査 6.2.0 の危ない 1）。`ok` は時刻のほかに止める理由が無い・`wait` は返信が返信先の出るのを
# 待っている（枠を取らない返信なので行は残す・遅れには数えない）・それ以外の値は止めている理由（枠を取らせない）。
OK = "ok"
WAIT = "wait"


def select_view(files, account: str, account_cfg: dict, now) -> dict | None:
    """オートセットの原稿ごとに、select が時刻のほかの理由で止めているか（鍵 → `ok`／`wait`／止める理由）。

    select の 1 段目（`_validate_all`・時刻に依らない検査）をそのまま当て、2 段目のうち時刻の枠と関係の無い
    出さない期限（`not_after`）だけを足す。時刻・夜・最短の間隔・1 日の上限は「時刻の理由」なので数えない。
    読めなければ None（呼ぶ側は今までどおり全部を `ok` として扱う）。"""
    from . import queuefile, select as select_mod
    now = jst.to_jst(now)
    try:
        recent = select_mod.recent_posted_texts(files, account_name=account, media=account_cfg["media"], now=now)
        validated, rejections, _tm, _nr = select_mod._validate_all(
            files, account_name=account, account_cfg=account_cfg, recent_texts=recent)
    except Exception:  # noqa: BLE001 — 見立てが作れなくても置き方は止めない（今までどおり）
        return None
    out = {}
    for qf, *_rest in validated:
        if not is_autoset(qf.front_matter):
            continue
        key = key_of(qf.path)
        if key is None:
            continue
        out[key] = queuefile.NOT_AFTER_PASSED if queuefile.not_after_blocks(qf.front_matter, now) else OK
    by_path = {qf.path: qf for qf in files}
    for rej in rejections:
        qf = by_path.get(rej.file)
        if qf is None or qf.malformed or not is_autoset(qf.front_matter):
            continue
        key = key_of(qf.path)
        if key is None or key in out:
            continue
        waiting = select_mod.waiting_target(rej.reason) is not None
        out[key] = WAIT if waiting and select_mod.is_reply(qf.front_matter) else str(rej.reason)
    return out


def maintain(account: str, account_cfg: dict, files, *, now, force: bool = False, why: str | None = None) -> list:
    """置いていない原稿を置き、遅れた行を置き直す（口座の回・承認の確定・`--replace` が呼ぶ）。

    返り値は起きたことの行（`{"bundle", "why", "n", "moved", "overflow"}`・log と board 用）。承認は通らない
    （指紋は変わらない）。**出た分と置いたままの分は動かさない**。

    監査 6.2.0 の危ない 1: select が時刻のほかの理由で止めている原稿（`not_after` 切れ・重複本文・字数・返信先が
    決まらないなど）には枠を取らせない（行は `blocked` に理由だけを持つ）。遅れに数えるのは止められていない行
    だけで、置き直すのは時刻を過ぎた（遅れた）行と、その返信だけ。束の全部を置き直すのは `--replace`（force）。
    """
    from . import queuefile
    if account_problem(account_cfg) is not None:
        return []
    now = jst.to_jst(now)
    events = []
    with _locked(account):
        data = load(account)
        before = json.dumps(data["items"], sort_keys=True)
        open_items = _open_autoset(files, account)
        live = {key for _qf, key, _spec in open_items}
        # 文字として読めない（UTF-8 でない）原稿は、出たのか取り消したのか言えない。行も枠もそのまま残す。
        live |= {key_of(qf.path) for qf in files if queuefile.is_not_utf8(qf)}
        # 出た・取り消した・閉じた原稿の行は外す（ほかの行は動かさない）。
        data["items"] = {k: v for k, v in data["items"].items() if k in live}
        view = select_view(files, account, account_cfg, now) if open_items else None
        groups: dict = {}
        for qf, key, spec in open_items:
            groups.setdefault(bundle_id(spec), []).append((qf, key, spec))
        anchors = _anchors(files, account)
        avoid = _project_avoid(account, account_cfg)
        late_after = late_of(account_cfg)
        for bid, members in sorted(groups.items()):
            spec = members[0][2]
            deadline = deadline_for(spec.by, account_cfg)
            if now >= deadline:
                continue  # 出し切りを過ぎた束は置かない（select が autoset_deadline_passed で要確認に出す）
            begin = start_of(members[0][0].front_matter, account_cfg)
            start = max(now, begin) if begin is not None else now

            def state(key):
                return (view or {}).get(key, OK)

            # 止められている原稿は枠を取らない（行は理由だけ・止まりが解けたら次の回が「新しく」置く）。
            active = []
            for qf, key, s in members:
                reason = state(key)
                if reason not in (OK, WAIT):
                    old = data["items"].get(key)
                    if old is None or old.get("blocked") != reason or old.get("sha") != qf.front_matter.get("approved_sha"):
                        data["items"][key] = _row(_item_of(qf, key, s), None, sha=qf.front_matter.get("approved_sha"),
                                                  spec=s, now=now, blocked=reason)
                    continue
                active.append((qf, key, s))
            valid = {}
            for qf, key, _spec in active:
                row = data["items"].get(key)
                if (row is not None and row.get("sha") == qf.front_matter.get("approved_sha")
                        and not row.get("blocked")):
                    valid[key] = row
            late_keys = {key for key, row in valid.items()
                         if state(key) == OK and not row.get("overflow")
                         and (jst.parse(row.get("placed_at")) or now) + late_after < now}
            if force:
                todo_keys = {key for _qf, key, _s in active}
            else:
                todo_keys = {key for _qf, key, _s in active if key not in valid or valid[key].get("overflow")}
                todo_keys |= late_keys
            # 置き直す根の返信も一緒に動かす（根のあと・gap_days の日を保つ）。
            names = {key: os.path.basename(qf.path) for qf, key, _s in active}
            grew = True
            while grew:
                grew = False
                moving = {names[key] for key in todo_keys}
                for qf, key, _s in active:
                    if key not in todo_keys and _parent(qf) in moving:
                        todo_keys.add(key)
                        grew = True
            todo = [m for m in active if m[1] in todo_keys]
            if not todo:
                continue
            moved_keys = todo_keys & set(valid)
            occupied, day_counts = _context(files, account, account_cfg, now, data, exclude=todo_keys)
            items = [_item_of(qf, key, s) for qf, key, s in todo]
            found = plan(items, account=account, account_cfg=account_cfg, start=start, deadline=deadline,
                         occupied=occupied, day_counts=day_counts, avoid=avoid, anchors=anchors)
            moved = 0
            for (qf, key, s), item in zip(todo, items):
                old = valid.get(key)
                replaced = (old or {}).get("replaced", 0)
                at = found.times.get(item.name)
                if key in moved_keys and old is not None and old.get("placed_at") != (jst.iso(at) if at else None):
                    replaced += 1
                    moved += 1
                data["items"][key] = _row(item, at, sha=qf.front_matter.get("approved_sha"), spec=s, now=now,
                                          replaced=replaced, overflow=at is None)
            event = {"at": jst.iso(now), "bundle": bid,
                     "why": why or ("late" if late_keys else "force" if force else "new"),
                     "n": len(todo), "moved": moved, "overflow": len(found.overflow)}
            data["log"].append(event)
            events.append(event)
        if json.dumps(data["items"], sort_keys=True) != before or events:
            _save(account, data)
    return events


# ---------------------------------------------------------------- 承認の 1 段目の見込み

def projected_rows(prepared_items: list, view: dict) -> dict:
    """見込みの時刻を、置いた控えの行の形（`_context` の `extra_rows`）にする。同じ承認の次の束の見込みが、前の束の
    見込みを避けるために使う（監査 6.2.0 の軽い 8・確定の maintain は束を名の順に置き、前の束の行を避ける）。"""
    from . import queuefile
    out = {}
    for path, item_fm in prepared_items:
        at = (view.get("times") or {}).get(os.path.basename(path))
        if not at:
            continue
        out[key_of(path) or path] = {"placed_at": at, "overflow": False,
                                     "reply": queuefile.reply_to_file_of(item_fm) is not None}
    return out


def preview(prepared_items: list, *, account: str, account_cfg: dict, files, now, extra_rows=None) -> dict:
    """1 段目に見せる見込み（日ごとの本数・原稿ごとの見込みの時刻）と、置き切れないときの断り。

    `prepared_items` は `(path, front_matter)` の並び（同じ束）。今の控えの置いたままの分は避ける。
    `extra_rows` は同じ承認の先の束の見込み（`projected_rows`）。それも置いたままの分として避ける。
    返り値 `{"bundle", "from", "by", "count", "per_day", "times", "lower", "upper", "mean", "problem", "fix_by",
    "better_by", "text"}`。`problem` が None でなければ 1 本も承認しない。"""
    now = jst.to_jst(now)
    fm = prepared_items[0][1]
    spec = spec_of(fm)
    night = night_of(account_cfg)
    deadline = deadline_for(spec.by, account_cfg)
    begin = start_of(fm, account_cfg)
    start = max(now, begin) if begin is not None else now
    data = load(account)
    keys = {key_of(path) for path, _fm in prepared_items}
    occupied, day_counts = _context(files, account, account_cfg, now, data, exclude=keys, extra_rows=extra_rows)
    items = []
    for path, item_fm in prepared_items:
        from . import queuefile
        item_spec = spec_of(item_fm)
        items.append(Item(name=os.path.basename(path), key=key_of(path) or path,
                          parent=queuefile.reply_to_file_of(item_fm), gap=item_spec.gap))
    avoid = _project_avoid(account, account_cfg)
    anchors = _anchors(files, account)
    out = {"bundle": bundle_id(spec), "from": spec.frm.isoformat() if spec.frm else None,
           "by": spec.by.isoformat(), "count": sum(1 for it in items if it.root),
           "replies": sum(1 for it in items if not it.root),
           "per_day": {}, "times": {}, "problem": None, "fix_by": None, "better_by": None}
    if now >= deadline:
        out["problem"] = BY_INVALID
        out["text"] = (f"{BY_INVALID}: 出し切り日 {spec.by.isoformat()} はもう過ぎています（{queue_minute(deadline)} まで）。\n"
                       "なぜ: 承認は「その日まで」の約束なので、過ぎた期間では 1 本も置けません。\n"
                       "通る直し方: publish_by を今日より後の日付に書き換えて、もう一度 thth approve を打ちます。\n"
                       "より良くするには: 口座が止まる日を見込んで 1〜2 日の余りを持たせると、残りの日に置き直せます。")
        return out
    found = plan(items, account=account, account_cfg=account_cfg, start=start, deadline=deadline,
                 occupied=occupied, day_counts=day_counts, avoid=avoid, anchors=anchors)
    out.update({"per_day": {d.isoformat(): n for d, n in sorted(found.per_day.items())},
                "times": {name: jst.iso(at) for name, at in sorted(found.times.items())},
                "lower": found.lower, "upper": found.upper, "mean": round(found.mean, 1)})
    if found.problem == GAP_UNREACHABLE:
        out["problem"] = GAP_UNREACHABLE
        out["text"] = window_refusal_text(GAP_UNREACHABLE, out, account_cfg)
        return out
    if found.overflow:
        fit, better = earliest_by(items, account=account, account_cfg=account_cfg, start=start, by=spec.by,
                                  occupied=occupied, day_counts=day_counts, avoid=avoid, anchors=anchors)
        out["problem"] = WINDOW_TOO_SMALL
        out["fix_by"] = fit.isoformat() if fit else None
        out["better_by"] = better.isoformat() if better else None
        out["placeable"] = sum(1 for it in items if it.root and it.name in found.times)
        out["text"] = window_refusal_text(WINDOW_TOO_SMALL, out, account_cfg)
        return out
    out["text"] = summary_text(out, account_cfg, account=account)
    return out


def queue_minute(at) -> str:
    return jst.to_jst(at).strftime("%m/%d %H:%M")


def _md(day_iso) -> str:
    return day_iso[5:].replace("-", "/") if day_iso else "—"


def summary_text(view: dict, account_cfg, *, account: str) -> str:
    """1 段目の文（§2-1・問い 2 の推し: 日ごとの本数だけ。原稿ごとの時刻は --json と schedule）。"""
    start = _md(view["from"]) if view.get("from") else "承認を確定した時"
    per_day = "・".join(f"{_md(d)} {n} 本" for d, n in view["per_day"].items())
    replies = f"（ほかに返信 {view['replies']} 本は根のあとに置きます）" if view.get("replies") else ""
    return (f"{account} の {view['count']} 本{replies}を、{start} から {_md(view['by'])} までに出し切ります。\n"
            f"何日に何本・何時に出すかは THTH が決めます（平均 {view.get('mean', 0)} 本／日・"
            f"{view.get('lower', 0)}〜{view.get('upper', 0)} 本の間で日ごとに変わる）。\n"
            f"{_md(view['by'])} を過ぎた分は出しません。\n"
            f"置く見込み: {per_day or '（なし）'}（見込みです。止まった日があれば残りの日に置き直します・"
            "原稿ごとの見込みの時刻は --json と thth schedule）")


def window_refusal_text(code: str, view: dict, account_cfg) -> str:
    night = night_of(account_cfg)
    daily = daily_max_of(account_cfg)
    hours = spacing_of(account_cfg)
    interval = f"{hours.total_seconds() / 3600:g} 時間"
    if code == GAP_UNREACHABLE:
        return (f"{GAP_UNREACHABLE}: gap_days の答えが出し切り日 {_md(view['by'])} までに入りません。\n"
                "なぜ: 問いを置いた日から gap_days 日後の開いている時間が、出し切り日の後になります。\n"
                "通る直し方: publish_by を gap_days 日ぶん後ろへ延ばすか、gap_days を小さくしてください。\n"
                "より良くするには: 問いの原稿の名前を束の前のほうにすると、早い日に置かれて答えの日が入ります。")
    start = _md(view["from"]) if view.get("from") else "今"
    fix = (f"出し切り日を {_md(view['fix_by'])} 以降にする（publish_by: {view['fix_by']}）。"
           if view.get("fix_by") else "出し切り日を延ばす。")
    better = (f"{_md(view['better_by'])} にすると平均の 1.5 倍の日も上限に当たらず、少ない日と多い日を作れます。"
              if view.get("better_by") else "本数を減らすか期間を延ばすと、日ごとの本数に幅が出ます。")
    return (f"{WINDOW_TOO_SMALL}: {view['count']} 本を {start}〜{_md(view['by'])} に置けません。\n"
            f"なぜ: この口座は 1 日 {daily} 本まで（daily_max_posts）・最短の間隔 {interval}・夜 {night[0]}〜{night[1]} "
            f"なので、この期間に置けるのは {view.get('placeable', 0)} 本です。\n"
            f"通る直し方: {fix}または {view.get('placeable', 0)} 本までに減らす。\n"
            f"より良くするには: {better}")


# ---------------------------------------------------------------- 読むだけの口（board・morning・schedule）

def bundles(account: str, account_cfg: dict, files, *, now) -> list:
    """`thth autoset <口座>`・board の材料。束ごとに期間・日ごとの本数・出た数と残り・置き直しの記録・見立て。"""
    now = jst.to_jst(now)
    data = load(account)
    groups: dict = {}
    for qf in files:
        fm = qf.front_matter
        if qf.malformed or fm.get("account") != account or not is_autoset(fm) or static_problem(fm):
            continue
        if fm.get("status") not in ("approved", "posted"):
            continue
        spec = spec_of(fm)
        groups.setdefault(bundle_id(spec), []).append((qf, spec))
    out = []
    for bid, members in sorted(groups.items()):
        spec = members[0][1]
        deadline = deadline_for(spec.by, account_cfg)
        posted = [qf for qf, _s in members if qf.front_matter.get("status") == "posted" or qf.front_matter.get("post_id")]
        open_rows = [(qf, row_for(data, qf.path, qf.front_matter.get("approved_sha"))) for qf, _s in members
                     if qf not in posted]
        per_day: dict = {}
        for qf in posted:
            at = jst.parse(qf.front_matter.get("posted_at")) if isinstance(qf.front_matter.get("posted_at"), str) else None
            if at is not None:
                per_day[at.date().isoformat()] = per_day.get(at.date().isoformat(), 0) + 1
        overflow, unplaced, blocked = [], [], []
        for qf, row in open_rows:
            at = jst.parse(row.get("placed_at")) if row and isinstance(row.get("placed_at"), str) else None
            if row is None:
                unplaced.append(os.path.basename(qf.path))
            elif row.get("blocked"):
                blocked.append(os.path.basename(qf.path))  # select がほかの理由で止めている（枠を取らない）
            elif row.get("overflow") or at is None:
                overflow.append(os.path.basename(qf.path))
            elif not row.get("reply"):
                per_day[at.date().isoformat()] = per_day.get(at.date().isoformat(), 0) + 1
        out.append({"bundle": bid, "from": spec.frm.isoformat() if spec.frm else None, "by": spec.by.isoformat(),
                    "deadline": jst.iso(deadline), "passed": now >= deadline,
                    "posted": len(posted), "left": len(open_rows), "overflow": overflow, "unplaced": unplaced,
                    "blocked": blocked,
                    "per_day": dict(sorted(per_day.items())),
                    "open_files": sorted(os.path.basename(qf.path) for qf, _row in open_rows),
                    "log": [row for row in data["log"] if row.get("bundle") == bid][-10:]})
    return out


def tight_view(account: str, account_cfg: dict, files, *, now) -> list:
    """出し切り日までに置き切れない見込み（§8-4 の前もって）。束ごとに `{"bundle","by","files","n"}`。

    置いた控えで置き切れなかった（overflow）分と、今から置き直したら入り切らない分のどちらか多いほう。読むだけ。"""
    now = jst.to_jst(now)
    out = []
    data = load(account)
    for view in bundles(account, account_cfg, files, now=now):
        if view["passed"] or not view["left"]:
            continue
        names = list(view["overflow"])
        members = [qf for qf in files if os.path.basename(qf.path) in view["open_files"]
                   and os.path.basename(qf.path) not in view["blocked"]
                   and qf.front_matter.get("account") == account and is_autoset(qf.front_matter)
                   and bundle_id(spec_of(qf.front_matter)) == view["bundle"]]
        if members:
            spec = spec_of(members[0].front_matter)
            deadline = deadline_for(spec.by, account_cfg)
            begin = start_of(members[0].front_matter, account_cfg)
            start = max(now, begin) if begin is not None else now
            keys = {key_of(qf.path) for qf in members}
            occupied, day_counts = _context(files, account, account_cfg, now, data, exclude=keys)
            items = [Item(name=os.path.basename(qf.path), key=key_of(qf.path) or qf.path,
                          parent=_parent(qf), gap=spec_of(qf.front_matter).gap) for qf in members]
            found = plan(items, account=account, account_cfg=account_cfg, start=start, deadline=deadline,
                         occupied=occupied, day_counts=day_counts, anchors=_anchors(files, account))
            if len(found.overflow) > len(names):
                names = sorted(found.overflow)
        if names:
            out.append({"bundle": view["bundle"], "by": view["by"], "files": names, "n": len(names)})
    return out


def _parent(qf):
    from . import queuefile
    return queuefile.reply_to_file_of(qf.front_matter)


def passed_view(account: str, account_cfg: dict, files, *, now) -> list:
    """出し切り日を過ぎて出ていない承認済み（§8-4 の過ぎたら）。`{"file","by"}`。"""
    out = []
    for qf in files:
        fm = qf.front_matter
        if (qf.malformed or fm.get("account") != account or fm.get("status") != "approved" or fm.get("post_id")
                or not is_autoset(fm) or static_problem(fm)):
            continue
        if deadline_passed(fm, account_cfg, now):
            out.append({"file": os.path.basename(qf.path), "by": _raw(fm, BY_KEY)})
    out.sort(key=lambda r: (r["by"], r["file"]))
    return out


# 承認からこれだけたっても置いていなければ board の stuck に黄（監査 6.2.0 の軽い 5）。
UNPLACED_AFTER = datetime.timedelta(minutes=30)


def unplaced_view(account: str, account_cfg: dict, files, *, now) -> list:
    """承認から `UNPLACED_AFTER` たっても置いた控えに行が無い原稿（`{"file","since"}`・読むだけ）。

    select が時刻のほかの理由で止めている原稿（控えの `blocked`）と、出し切りを過ぎた原稿は数えない（ほかの知らせ
    が言う）。口座の回の置き方が例外で落ち続けると、ここに溜まる。"""
    if account_problem(account_cfg) is not None:
        return []
    now = jst.to_jst(now)
    data = load(account)
    out = []
    for qf, _key, _spec in _open_autoset(files, account):
        fm = qf.front_matter
        if deadline_passed(fm, account_cfg, now):
            continue
        row = (data.get("items") or {}).get(key_of(qf.path))
        if row is not None and row.get("sha") == fm.get("approved_sha"):
            continue  # 置いた・置き切れなかった・止められている（どれも行がある）
        at = jst.parse(fm.get("approved_at")) if isinstance(fm.get("approved_at"), str) else None
        if at is None or now - at < UNPLACED_AFTER:
            continue
        out.append({"file": os.path.basename(qf.path), "since": jst.iso(at)})
    out.sort(key=lambda r: (r["since"], r["file"]))
    return out


def _names(rows, key="file") -> str:
    names = [row[key] for row in rows]
    return "・".join(names[:3]) + (f" ほか {len(names) - 3} 本" if len(names) > 3 else "")


def _passed_since(passed, account_cfg, now) -> str:
    """過ぎた知らせの `since`: いちばん早い出し切りの時刻（読むたびに動かない）。読めなければ今。"""
    times = []
    for row in passed:
        try:
            times.append(deadline_for(_day(row["by"]), account_cfg))
        except (TypeError, ValueError, SpecError):
            continue
    return jst.iso(min(times) if times else jst.to_jst(now))


def _tight_since(account: str, tight: list, now) -> str:
    """見込みの知らせの `since`: 口座の回が控えた「初めて見た時刻」。控えがまだ無ければ、置き切れなかった行を
    置いた時刻（`placed_on`）。どちらも無いとき（口座の回より先に board が見た）だけ今。"""
    data = load(account)
    seen = [data[TIGHT_KEY][row["bundle"]] for row in tight if row["bundle"] in data[TIGHT_KEY]]
    if not seen:
        names = {name for row in tight for name in row["files"]}
        seen = [row["placed_on"] for row in data["items"].values()
                if row.get("overflow") and row.get("file") in names and isinstance(row.get("placed_on"), str)
                and jst.parse(row["placed_on"]) is not None]
    if not seen:
        return jst.iso(jst.to_jst(now))
    return jst.iso(min(jst.parse(at) for at in seen))


def note_tight(account: str, account_cfg: dict, files, *, now) -> None:
    """口座の回が置いたあとに呼ぶ: 置き切れない見込みの束を初めて見た時刻を控える（消えた束は落とす）。"""
    if account_problem(account_cfg) is not None:
        return
    now = jst.to_jst(now)
    bundles_now = sorted({row["bundle"] for row in tight_view(account, account_cfg, files, now=now)})
    with _locked(account):
        data = load(account)
        old = data[TIGHT_KEY]
        new = {bid: old.get(bid) or jst.iso(now) for bid in bundles_now}
        if new != old:
            data[TIGHT_KEY] = new
            _save(account, data)


def stuck_row(account: str, account_cfg: dict, files, *, now) -> dict | None:
    """board の `stuck`（`level: yellow`・止まりではない・口座は止めない）。過ぎた分が先、無ければ置き切れない見込み。"""
    passed = passed_view(account, account_cfg, files, now=now)
    if passed:
        return {"code": DEADLINE_PASSED, "since": _passed_since(passed, account_cfg, now),
                "what": (f"出し切り日を過ぎたオートセットの原稿 {len(passed)} 本を出していません（{_names(passed)}・"
                         f"出し切り日 {passed[0]['by']}）。承認は「その日まで」なので、過ぎた分は出しません"),
                "fix": ("延ばすなら原稿の publish_by を先の日付に書き換えて thth approve で承認し直す。"
                        f"もう出さないなら thth withdraw <原稿> --by <名前>"),
                "better": "口座が止まる日を見込んで、出し切り日に 1〜2 日の余りを持たせると、残りの日に置き直せます",
                "level": "yellow", "files": [row["file"] for row in passed]}
    tight = tight_view(account, account_cfg, files, now=now)
    if tight:
        n = sum(row["n"] for row in tight)
        return {"code": TIGHT, "since": _tight_since(account, tight, now),
                "what": (f"オートセットの {n} 本が出し切り日 {tight[0]['by']} までに置き切れない見込みです"
                         f"（{'・'.join(tight[0]['files'][:3])}{' ほか' if n > 3 else ''}）。口座の止まり・関門・夜で"
                         "置ける時間が減りました"),
                "fix": (f"出し切り日を延ばすなら publish_by を書き換えて thth approve で承認し直す。今の期間のまま"
                        f"置き直すなら thth autoset {account} --replace"),
                "better": "1 日の上限（daily_max_posts）か最短の間隔を見直すと、同じ期間に置ける本数が増えます",
                "level": "yellow", "files": [name for row in tight for name in row["files"]]}
    unplaced = unplaced_view(account, account_cfg, files, now=now)
    if unplaced:
        return {"code": UNPLACED, "since": unplaced[0]["since"],
                "what": (f"承認から {int(UNPLACED_AFTER.total_seconds() // 60)} 分たっても、オートセットの原稿 "
                         f"{len(unplaced)} 本の時刻を置いていません（{_names(unplaced)}）。口座の回の置き方が"
                         "続けて落ちているかもしれません"),
                "fix": (f"thth autoset {account} --replace で今すぐ置き直す。置けなければ口座の回の行"
                        "（journalctl -u thth-tick.service）の「オートセットの置き方に失敗しました」を見てください"),
                "better": "thth approve --confirm で確定すると、その場で置いて日ごとの本数を見せます",
                "level": "yellow", "files": [row["file"] for row in unplaced]}
    return None


def held_fix(reason: str, account: str) -> str | None:
    """morning の held の行に添える延ばし方（オートセットの理由だけ）。"""
    if reason == DEADLINE_PASSED:
        return ("延ばすなら publish_by を書き換えて thth approve で承認し直す・"
                "もう出さないなら thth withdraw <原稿> --by <名前>")
    if reason == TIGHT:
        return f"publish_by を延ばして承認し直すか、thth autoset {account} --replace で置き直す"
    return None


def schedule_times(account: str, account_cfg: dict, files, *, now) -> dict:
    """schedule の行の時刻（§6-4）。`{path: {"at", "kind", "replaced", "from", "by"}}`。読むだけ（書かない）。

    承認済みで置いた分は控えの時刻（`kind: placed`）。下書き・まだ置いていない承認済みは、読むたびに計算した見込み
    （`kind: projected`・書かない）。置き切れない分は時刻 None（`kind: overflow`）。"""
    if account_problem(account_cfg) is not None:
        return {}
    now = jst.to_jst(now)
    data = load(account)
    out = {}
    groups: dict = {}
    for qf in files:
        fm = qf.front_matter
        if (qf.malformed or fm.get("account") != account or fm.get("post_id") or not is_autoset(fm)
                or static_problem(fm) is not None or fm.get("status") not in ("draft", "approved")):
            continue
        spec = spec_of(fm)
        base = {"from": spec.frm.isoformat() if spec.frm else None, "by": spec.by.isoformat()}
        row = row_for(data, qf.path, fm.get("approved_sha")) if fm.get("status") == "approved" else None
        if row is not None and row.get("blocked"):
            out[qf.path] = dict(base, at=None, kind="blocked", replaced=row.get("replaced", 0))
            continue
        if row is not None and not row.get("overflow") and isinstance(row.get("placed_at"), str):
            out[qf.path] = dict(base, at=jst.parse(row["placed_at"]), kind="placed", replaced=row.get("replaced", 0))
            continue
        if row is not None and row.get("overflow"):
            out[qf.path] = dict(base, at=None, kind="overflow", replaced=row.get("replaced", 0))
            continue
        groups.setdefault(bundle_id(spec), []).append((qf, spec, base))
    anchors = _anchors(files, account)
    for _bid, members in sorted(groups.items()):
        spec = members[0][1]
        deadline = deadline_for(spec.by, account_cfg)
        begin = start_of(members[0][0].front_matter, account_cfg)
        start = max(now, begin) if begin is not None else now
        keys = {key_of(qf.path) for qf, _s, _b in members}
        occupied, day_counts = _context(files, account, account_cfg, now, data, exclude=keys)
        items = [Item(name=os.path.basename(qf.path), key=key_of(qf.path) or qf.path, parent=_parent(qf), gap=s.gap)
                 for qf, s, _b in members]
        found = (plan(items, account=account, account_cfg=account_cfg, start=start, deadline=deadline,
                      occupied=occupied, day_counts=day_counts, anchors=anchors)
                 if now < deadline else Plan({}, [it.name for it in items], {}))
        for (qf, _s, base), item in zip(members, items):
            at = found.times.get(item.name)
            out[qf.path] = dict(base, at=at, kind="projected" if at is not None else "overflow", replaced=0)
    return out
