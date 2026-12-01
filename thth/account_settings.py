"""口座の設定を読む・変える（設計 3.12.0 段 3）。

変えられるのは **安全装置の数値だけ**（3.12.0 の `approval` は 3.13.0 で無くなった）:

| 名前 | 台帳の項目 | 締める向き |
|---|---|---|
| `daily_max_posts` | 同じ | 下げる |
| `daily_max_retracts` | 同じ | 下げる |
| `burst_count` | `burst.count` | 下げる |
| `burst_minutes` | `burst.minutes` | 上げる（数える窓が広いほど止まりやすい） |
| `hold_minutes` | 同じ | 上げる |
| `min_interval_hours` | 同じ | 上げる |
| `x_daily_reads` | 同じ（X の口座だけ・既定 60） | 下げる（JST の 1 日に読む他人の投稿の本数・有償） |
| `daily_max_reactions` | 同じ（既定 50・3.15.0） | 下げる（再投稿・いいね・取り消しの合計。公開の枠とは別） |
| `x_archive_daily_reads` | 同じ（X の口座だけ・既定 0・4.5.0） | 下げる（JST の 1 日に全期間の検索で読む本数・材料集め・有償。`x_daily_reads` とは別に数える） |

口は 3 つ。**どこから変えたかで許す向きが違う**（主セッションの裁定 2026-09-26）:

- 運営者の CLI `thth account set <口座> <名前> <値> --by <名前>`: どちらの向きも。
- `https://thth.me/activity`（持ち主が口座の secret で確かめる）: どちらの向きも。
- MCP の `thth_settings`（LLM）: **締める向きだけ**。緩める変更は
  `settings_loosen_requires_owner` で断る——暴走した LLM が自分で安全装置を外せないように。

`scheduled: false` の口座（timer に載っていない・招待の口座は作ったときこれ）では、`hold_minutes`
を 1 以上にすると「刻んでも出ない」ので `schedule_unavailable` で断る（裁定 (b)）。
運営者の CLI だけが `thth account set <口座> scheduled true --by <名前>` で timer に載せる印を
立てられる（10/15・点検 §B-21。unit は運営者が `thth systemd <口座>` で置く）。

運営者の CLI だけが `thth account set <口座> stock_daily_min <本数> --by <名前>` で、`thth events` の
`schedule_thin`（1 日の本数の在庫）の物差しを決め打ちにできる（4.5.4。`-` か `0` で外して直近 7 日の
平均に戻す）。安全装置ではないので `KEYS` には入れない（MCP・遠くの道からは変えない）。

変更は台帳を原子的に書き換え、変更ログに `settings_set`（値の前後）で残す。秘密は無い。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import accounts, admin_log, secrets_fs

KEYS = ("daily_max_posts", "daily_max_retracts", "burst_count", "burst_minutes",
        "hold_minutes", "min_interval_hours", "x_daily_reads", "daily_max_reactions",
        "x_archive_daily_reads")
# X の口座だけが持つ項目（有償の読み取りの 1 日の本数・設計 2026-10-08・全期間は 4.5.0）。
X_ONLY_KEYS = frozenset(("x_daily_reads", "x_archive_daily_reads"))
# 数値が大きいほど締まる項目（それ以外の数値は小さいほど締まる）。
TIGHTER_WHEN_LARGER = frozenset(("burst_minutes", "hold_minutes", "min_interval_hours"))
MIN_INTERVAL_MAX = 168
REASONS = frozenset(("invalid_setting", "settings_loosen_requires_owner", "schedule_unavailable",
                     "ledger_unavailable", "settings_unavailable", "invalid_handle",
                     "handle_locked_by_token", "invalid_user_id", "user_id_locked_by_token",
                     "invalid_username", "invalid_post_jitter", "invalid_quiet_hours"))


class SettingsError(ValueError):
    """静的な符丁だけを持つ断り。"""


def scheduled(cfg) -> bool:
    """timer に載っているか（台帳に無ければ載っている・`core` と同じ読み）。"""
    return cfg.get("scheduled", True) is not False


def current(cfg) -> dict:
    """いま効いている値（台帳に無い項目は既定）。"""
    limits = accounts.guard_limits(cfg)
    hours = cfg.get("min_interval_hours")
    extra = {}
    if (cfg or {}).get("media") == "x":
        from . import budget_x
        reads = cfg.get(budget_x.DAILY_READS_KEY)
        extra["x_daily_reads"] = (reads if type(reads) is int and 0 <= reads <= budget_x.MAX_DAILY_READS
                                  else budget_x.DEFAULT_DAILY_READS)
        archive = cfg.get(budget_x.ARCHIVE_DAILY_READS_KEY)
        extra["x_archive_daily_reads"] = (archive if type(archive) is int
                                          and 0 <= archive <= budget_x.MAX_ARCHIVE_DAILY_READS
                                          else budget_x.DEFAULT_ARCHIVE_DAILY_READS)
    return {
        "daily_max_posts": limits["daily_max_posts"],
        "daily_max_retracts": limits["daily_max_retracts"],
        "burst_count": limits["burst"]["count"],
        "burst_minutes": limits["burst"]["minutes"],
        "hold_minutes": limits["hold_minutes"],
        "min_interval_hours": hours if isinstance(hours, (int, float)) and not isinstance(hours, bool) else 0,
        "daily_max_reactions": limits["daily_max_reactions"],
        **extra,
    }


def parse(key, value):
    """文字列（CLI・MCP・/activity の form）か数を、その項目の値にする。受け取れなければ断る。"""
    if key not in KEYS:
        raise SettingsError("invalid_setting")
    if isinstance(value, bool):
        raise SettingsError("invalid_setting")
    if isinstance(value, str):
        text = value.strip()
        if key == "min_interval_hours" and "." in text:
            try:
                number = float(text)
            except ValueError:
                raise SettingsError("invalid_setting") from None
            if number.is_integer():
                number = int(number)
        elif text.isdigit() and len(text) <= 6:
            number = int(text)
        else:
            raise SettingsError("invalid_setting")
    elif isinstance(value, (int, float)):
        number = value
    else:
        raise SettingsError("invalid_setting")
    if key == "min_interval_hours":
        if not 0 <= number <= MIN_INTERVAL_MAX or number != number:
            raise SettingsError("invalid_setting")
        return number
    if type(number) is not int:
        raise SettingsError("invalid_setting")
    if key == "burst_count":
        ok = 1 <= number <= accounts.BURST_COUNT_MAX
    elif key == "burst_minutes":
        ok = 1 <= number <= accounts.BURST_MINUTES_MAX
    elif key == "x_daily_reads":
        from . import budget_x
        ok = 0 <= number <= budget_x.MAX_DAILY_READS
    elif key == "x_archive_daily_reads":
        from . import budget_x
        ok = 0 <= number <= budget_x.MAX_ARCHIVE_DAILY_READS
    else:
        ok = accounts.valid_guard_value(key, number)
    if not ok:
        raise SettingsError("invalid_setting")
    return number


def tightens(key, before, after) -> bool:
    """`before` → `after` が締める向き（か同じ）か。"""
    if key in TIGHTER_WHEN_LARGER:
        return after >= before
    return after <= before


def _ledger_path(account) -> Path:
    return Path(accounts.accounts_dir()) / (account + ".json")


def change(account, key, value, *, by, via="cli", tighten_only=False) -> dict:
    """1 項目を変える。戻り値は `{account, key, before, after, changed}`。"""
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    after = parse(key, value)
    cfg = accounts.load_account(account)
    if key in X_ONLY_KEYS and cfg.get("media") != "x":
        # X の口座でなければ意味の無い項目（黙って台帳に置かない）。
        raise SettingsError("invalid_setting")
    before = current(cfg)[key]
    if key == "hold_minutes" and after > 0 and not scheduled(cfg):
        # 刻んでも timer が拾わない（黙って出ない）。裁定 (b)。
        raise SettingsError("schedule_unavailable")
    if tighten_only and not tightens(key, before, after):
        raise SettingsError("settings_loosen_requires_owner")
    if before == after:
        return {"account": account, "key": key, "before": before, "after": after, "changed": False}
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    if key in ("burst_count", "burst_minutes"):
        burst = dict(accounts.guard_limits(raw)["burst"])
        burst["count" if key == "burst_count" else "minutes"] = after
        raw["burst"] = burst
    else:
        raw[key] = after
    # 段 3: 今の鍵（別名）で書いたら、その鍵が指す行の `limits` を外す（`limits` が勝つので、残すと変更が効かない）。
    from . import limits_config
    limits_config.drop_aliased(raw, "account", "burst" if key in ("burst_count", "burst_minutes") else key,
                               cfg.get("media"))
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        # 書いた台帳が読めない形なら元に戻す（通常は parse が先に断っている）。
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError("invalid_setting") from None
    admin_log.append("settings_set", account, cfg, by=by, via=via, diff={key: [before, after]})
    return {"account": account, "key": key, "before": before, "after": after, "changed": True}


HANDLE_RE = re.compile(r"[A-Za-z0-9._-]{1,253}")


SCHEDULED_VALUES = {"true": True, "false": False}


def change_scheduled(account, value, *, by) -> dict:
    """台帳の `scheduled`（timer に載せるか）を変える（**運営者の CLI だけ**・10/15・点検 §B-21）。

    招待の口座は `scheduled: false` で作られ、予約と猶予が `schedule_unavailable` で断られる。
    それまでは ssh で JSON を手で書き換えるしかなかった。`true` にしても timer の unit は
    置かれないので、置き方（`thth systemd <口座>`）を表示で言う。`false` に戻すときは、
    猶予（`hold_minutes`）が 1 以上なら断る（刻んだ原稿が黙って出なくなる・裁定 (b)）。
    MCP・遠くの道（`thth.me`）からは変えられない（`KEYS` に無いので `change()` が断る）。
    """
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    key = str(value or "").strip().lower()
    if key not in SCHEDULED_VALUES:
        raise SettingsError("invalid_setting")
    after = SCHEDULED_VALUES[key]
    cfg = accounts.load_account(account)
    before = scheduled(cfg)
    if before == after:
        return {"account": account, "key": "scheduled", "before": before, "after": after, "changed": False}
    if not after and current(cfg)["hold_minutes"] > 0:
        raise SettingsError("schedule_unavailable")
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    raw["scheduled"] = after
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError("ledger_unavailable") from None
    admin_log.append("settings_set", account, cfg, by=by, via="cli", diff={"scheduled": [before, after]})
    return {"account": account, "key": "scheduled", "before": before, "after": after, "changed": True}


INSTAGRAM_LINKED_KEY = "instagram_linked"


def change_instagram_linked(account, value, *, by) -> dict:
    """台帳の `instagram_linked`（Threads の投稿を IG のストーリーズにも出せるか）を変える（**運営者の CLI だけ**・11/23）。

    `send --share-to-instagram` と原稿の `share_to_instagram:` はこの印が無いと断る。それまでは ssh で JSON を
    手で書き換えるしかなかった（11/23 運用が kopicha-threads で手で直した）。Threads の口座だけ。
    MCP・遠くの道（`thth.me`）からは変えられない（`KEYS` に無いので `change()` が断る）。
    """
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    key = str(value or "").strip().lower()
    if key not in SCHEDULED_VALUES:
        raise SettingsError("invalid_setting")
    after = SCHEDULED_VALUES[key]
    cfg = accounts.load_account(account)
    if cfg.get("media") != "threads":
        raise SettingsError("invalid_setting")
    before = cfg.get(INSTAGRAM_LINKED_KEY) is True
    if before == after:
        return {"account": account, "key": INSTAGRAM_LINKED_KEY, "before": before, "after": after, "changed": False}
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    raw[INSTAGRAM_LINKED_KEY] = after
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError("ledger_unavailable") from None
    admin_log.append("settings_set", account, cfg, by=by, via="cli", diff={INSTAGRAM_LINKED_KEY: [before, after]})
    return {"account": account, "key": INSTAGRAM_LINKED_KEY, "before": before, "after": after, "changed": True}


STOCK_DAILY_MIN_KEY = "stock_daily_min"
STOCK_DAILY_MIN_MAX = 100


def change_stock_daily_min(account, value, *, by) -> dict:
    """台帳の `stock_daily_min`（`schedule_thin` の物差しの決め打ち・4.5.4）を置く・外す（運営者の CLI だけ）。

    窓口がわざと 1 日の本数を減らしたとき、直近 7 日の平均が追いつくまで鳴り続けないように。
    値は 1〜`STOCK_DAILY_MIN_MAX` の整数。`-` か `0` で外す（平均に戻る）。
    """
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    text = str(value if value is not None else "").strip()
    if text in ("-", "0"):
        after = None
    elif text.isdigit() and len(text) <= 3 and 1 <= int(text) <= STOCK_DAILY_MIN_MAX:
        after = int(text)
    else:
        raise SettingsError("invalid_setting")
    cfg = accounts.load_account(account)
    from . import events_cli
    before = events_cli.thin_fixed(cfg)
    if before == after and (after is not None or STOCK_DAILY_MIN_KEY not in cfg):
        return {"account": account, "key": STOCK_DAILY_MIN_KEY, "before": before, "after": after,
                "changed": False}
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    if after is None:
        raw.pop(STOCK_DAILY_MIN_KEY, None)
    else:
        raw[STOCK_DAILY_MIN_KEY] = after
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError("ledger_unavailable") from None
    admin_log.append("settings_set", account, cfg, by=by, via="cli",
                     diff={STOCK_DAILY_MIN_KEY: [before, after]})
    return {"account": account, "key": STOCK_DAILY_MIN_KEY, "before": before, "after": after, "changed": True}


def _write_field(account, cfg, key, before, after, *, by, reason) -> dict:
    """台帳の 1 項目を原子的に書き、読み直して検査し、変更ログに残す（`after` が None なら外す）。"""
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    if after is None and key != "quiet_hours":
        raw.pop(key, None)
    else:
        raw[key] = after
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError(reason) from None
    admin_log.append("settings_set", account, cfg, by=by, via="cli", diff={key: [before, after]})
    return {"account": account, "key": key, "before": before, "after": after, "changed": True}


def post_jitter_minutes(cfg) -> int:
    from . import post_jitter
    return post_jitter.minutes(cfg)


def change_post_jitter(account, value, *, by) -> dict:
    """台帳の `post_jitter_minutes`（予約の時刻を散らす幅・0〜60 分）を置く（**運営者の CLI だけ**・12/1）。

    12/1 染めと化学の Threads で予約が毎回 :38 に出てスパムとして消された件から。原稿ごとに −N〜+N 分ずらした
    「出す目安」で timer が出す（`thth/post_jitter.py`）。`0` か `-` で外す（今のまま）。安全装置ではないので
    `KEYS` に入れない（MCP・遠くの道からは変えない）。
    """
    from . import post_jitter
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    text = str(value if value is not None else "").strip()
    if text == "-":
        after = None
    elif text.isdigit() and len(text) <= 3 and post_jitter.valid(int(text)):
        after = int(text) or None
    else:
        raise SettingsError("invalid_post_jitter")
    cfg = accounts.load_account(account)
    before = cfg.get(post_jitter.KEY)
    if (before or None) == after and (after is not None or post_jitter.KEY not in cfg):
        return {"account": account, "key": post_jitter.KEY, "before": before, "after": before, "changed": False}
    return _write_field(account, cfg, post_jitter.KEY, before, after, by=by, reason="invalid_post_jitter")


_HHMM_RE = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def parse_quiet_hours(value):
    """`22:00,06:00`・`22:00-06:00`・`["22:00","06:00"]`・2 つの語の list を `["22:00","06:00"]` に。
    `-`（か `null`・`none`）は None（静かな時間帯を設けない・既存の読み）。受け取れなければ断る。"""
    if isinstance(value, (list, tuple)):
        parts = [str(x).strip() for x in value]
    else:
        text = str(value if value is not None else "").strip()
        if text.lower() in ("-", "null", "none"):
            return None
        if text.startswith("["):
            try:
                loaded = json.loads(text)
            except ValueError:
                raise SettingsError("invalid_quiet_hours") from None
            if not isinstance(loaded, list):
                raise SettingsError("invalid_quiet_hours")
            parts = [str(x).strip() for x in loaded]
        else:
            parts = [x.strip() for x in re.split(r"[,\s]+|(?<=\d)-(?=\d)", text) if x.strip()]
    if len(parts) != 2 or not all(_HHMM_RE.fullmatch(x) for x in parts) or parts[0] == parts[1]:
        raise SettingsError("invalid_quiet_hours")
    return parts


def change_quiet_hours(account, value, *, by) -> dict:
    """台帳の `quiet_hours`（静かな時間帯）を変える（**運営者の CLI だけ**・12/1 運用の頼み）。

    形は既存の `["22:00","06:00"]` のまま（始まりが後ろなら日をまたぐ）。`-` で外す（`null`・設けない）。
    それまでは台帳を手で直していた。MCP・遠くの道からは変えない（`KEYS` に無い）。
    """
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    after = parse_quiet_hours(value)
    cfg = accounts.load_account(account)
    before = cfg.get("quiet_hours")
    if (list(before) if isinstance(before, (list, tuple)) and before else None) == after:
        return {"account": account, "key": "quiet_hours", "before": before, "after": before, "changed": False}
    return _write_field(account, cfg, "quiet_hours", before, after, by=by, reason="invalid_quiet_hours")


def change_handle(account, value, *, by) -> dict:
    """台帳の `handle` を直す（**運営者の CLI だけ・トークンが無いときだけ**・10/15）。

    `thth account add` の Threads は `--handle` を省くと project 名が入る。外れていると
    `thth auth` が取り違え防止で「保存しませんでした」と断り、直す口が無かった
    （music-research-threads を ssh で JSON を手で書き換えて直した）。

    **トークンがあれば断る**（`handle_locked_by_token`）。handle は取り違え防止の
    照合の片側で、トークンのあとに書き換えられると、別のアカウントのトークンに
    この口座の queue を出させる道になる。認可のあとに変えたいなら、トークンを
    外してから認可し直す。MCP・遠くの道（`thth.me`）からは変えられない
    （`KEYS` に無いので `change()` が断る）。
    """
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    after = str(value or "").strip().lstrip("@")
    if not HANDLE_RE.fullmatch(after):
        raise SettingsError("invalid_handle")
    cfg = accounts.load_account(account)
    before = cfg.get("handle")
    if before == after:
        return {"account": account, "key": "handle", "before": before, "after": after, "changed": False}
    try:
        token = accounts.load_token(cfg, refresh_x=False)
    except (OSError, ValueError):
        token = True  # 読めないトークンも「在る」として扱う（外して認可し直すまで変えない）
    if token is not None:
        raise SettingsError("handle_locked_by_token")
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    raw["handle"] = after
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError("invalid_handle") from None
    admin_log.append("settings_set", account, cfg, by=by, via="cli", diff={"handle": [before, after]})
    return {"account": account, "key": "handle", "before": before, "after": after, "changed": True}


USER_ID_RE = re.compile(r"[A-Za-z0-9:._-]{1,128}")


def change_user_id(account, value, *, by) -> dict:
    """台帳の `user_id` を直す（**運営者の CLI だけ・トークンが無いときだけ**・監査 5.32.0 軽い 1・5.32.1）。

    `thth token set` は台帳の user_id があれば、トークンの番号と照合する。違えば断りの文がこの命令を
    勧めるが、以前は `account set` が user_id を受けず、JSON を手で書くしか無かった。

    handle と同じく、**トークンがあれば断る**（`user_id_locked_by_token`）。番号は照合の片側で、鍵の
    あとに書き換えられると別の口座の鍵を通す道になる。`-` で外す（次の `thth token set` が書き直す）。
    MCP・遠くの道からは変えられない（`KEYS` に無い）。
    """
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    text = str(value or "").strip()
    after = "" if text == "-" else text
    if after and not USER_ID_RE.fullmatch(after):
        raise SettingsError("invalid_user_id")
    cfg = accounts.load_account(account)
    before = cfg.get("user_id")
    if str(before or "") == after:
        return {"account": account, "key": "user_id", "before": before, "after": before, "changed": False}
    try:
        token = accounts.load_token(cfg, refresh_x=False)
    except (OSError, ValueError):
        token = True  # 読めないトークンも「在る」として扱う
    if token is not None:
        raise SettingsError("user_id_locked_by_token")
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    raw["user_id"] = after
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError("invalid_user_id") from None
    admin_log.append("settings_set", account, cfg, by=by, via="cli", diff={"user_id": [before, after]})
    return {"account": account, "key": "user_id", "before": before, "after": after, "changed": True}


USERNAME_RE = re.compile(r"[A-Za-z0-9._]{1,64}")


def change_username(account, value, *, by) -> dict:
    """台帳の `username`（カードの名札に出す名前）を置く・外す（**運営者の CLI だけ**・運用 #9880・11/29）。

    IG の台帳の handle は数字の利用者の id のことがあり、ストーリーのカードの名札は `username` を先に読む
    （`story._label`）。以前は `account set` が username を受けず、JSON を手で書いた（11/26 kopicha-ig）。

    名札に出すだけで、取り違え防止の照合には使わない（照合は handle と user_id）ので、**トークンがあっても
    変えられる**。数字だけの名前は名札に使われないので断る。`-` で外す。MCP・遠くの道からは変えられない
    （`KEYS` に無いので `change()` が断る）。
    """
    admin_log.actor(by)
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    text = str(value or "").strip().lstrip("@")
    after = None if text == "-" else text
    if after is not None and (not USERNAME_RE.fullmatch(after) or after.isdigit()):
        raise SettingsError("invalid_username")
    cfg = accounts.load_account(account)
    before = cfg.get("username") or None
    if before == after:
        return {"account": account, "key": "username", "before": before, "after": after, "changed": False}
    path = _ledger_path(account)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SettingsError("ledger_unavailable") from exc
    if not isinstance(raw, dict):
        raise SettingsError("ledger_unavailable")
    original = json.loads(json.dumps(raw))
    if after is None:
        raw.pop("username", None)
    else:
        raw["username"] = after
    secrets_fs.atomic_write_json(str(path), raw)
    try:
        accounts.load_account(account)
    except accounts.AccountError:
        secrets_fs.atomic_write_json(str(path), original)
        raise SettingsError("invalid_username") from None
    admin_log.append("settings_set", account, cfg, by=by, via="cli", diff={"username": [before, after]})
    return {"account": account, "key": "username", "before": before, "after": after, "changed": True}


def status(account, *, now=None, table=False) -> dict:
    """安全装置の数値・止まっているか・今日の公開数/削除数（読むだけ）。

    `ignored` は台帳に残っているが読まない古い項目（3.12.0 の `approval` など）の名前。
    `table`（手元の CLI だけ・段 3）: 柵の表の行ごとの数・出所・確かさ（`limits_table`）と、台帳に明示された
    今の鍵（`legacy_keys`・別名・非推奨の 1 行）を足す。MCP・遠くの道の答えは今の形のまま。
    """
    from . import guard, jst
    if not accounts.name_is_safe(account):
        raise SettingsError("invalid_setting")
    cfg = accounts.load_account(account)
    now = jst.to_jst(now) if now is not None else jst.now_jst()
    counts = guard.summary(account, cfg, now=now)
    halted = guard.stopped(account)
    stopped = None
    if halted is not None:
        stopped = {"reason": halted.get("reason"), "stopped_at": halted.get("stopped_at")}
    # 媒体の断りで止めた自動の投稿（3.19.2）。それまでは手元の道の人向けの表示だけが言い、
    # thth.me の道と MCP では止まっていても「動いています」と出た（10/15 調べ 食い違い 13）。足すだけ。
    from . import publish_hold
    held = publish_hold.held(account)
    hold = None
    if held is not None:
        hold = {"reason": held.get("reason"), "held_at": held.get("held_at"),
                "message": publish_hold.message(account, held)}
    extra = {}
    if table:
        from . import limits_config, limits_view
        try:
            extra["limits_table"] = limits_view.account_table(account, cfg, now=now)
        except ValueError:
            extra["limits_table"] = None   # 媒体の台帳が検査を通らない（thth media check）
        extra["legacy_keys"] = limits_config.legacy_keys("account", cfg)
    return {
        **extra,
        "account": account,
        "settings": current(cfg),
        "scheduled": scheduled(cfg),
        "quiet_hours": cfg.get("quiet_hours"),
        # 12/1: 予約の時刻を散らす幅（分・0 は揺らさない）。足すだけ。
        "post_jitter_minutes": post_jitter_minutes(cfg),
        "stopped": stopped,
        "publish_hold": hold,
        "ignored": [key for key in accounts.IGNORED_FIELDS if key in cfg],
        "today": {"date": now.date().isoformat(), "posts": counts["posts_today"],
                  "retracts": counts["retracts_today"],
                  "reactions": guard.reactions_today(account, now=now)},
    }


# --------------------------------------------------------------------------
# CLI（`thth account set|resume|status`）
# --------------------------------------------------------------------------

def _fail(reason, *, json_output=False):
    # 1 行目と今の鍵はそのまま、目録の 3 つを足す（段 B・`thth/refusal.py`）。
    from . import refusal
    return refusal.emit(None, refusal.code_of(reason), line=reason, payload={"error": reason}, rc=2, both=True,
                        as_json=json_output, dump=lambda value: print(json.dumps(value, ensure_ascii=False)))


def _pairs(rest):
    """`<名前> <値>`・`burst <件数> <分>` を (名前, 値) の list に。"""
    if len(rest) == 3 and rest[0] == "burst":
        return [("burst_count", rest[1]), ("burst_minutes", rest[2])]
    if len(rest) == 3 and rest[0] == "quiet_hours":
        return [("quiet_hours", [rest[1], rest[2]])]
    if len(rest) == 2:
        return [(rest[0], rest[1])]
    raise SettingsError("invalid_setting")


def _set_rule(args, rest) -> int:
    """新しい名前（柵の表の行の id・段 3）: `thth account set <口座> <行の id> <値…>|- [--reason <理由>]`。"""
    from . import limits_config
    rule_id, words = rest[0], rest[1:]
    json_output = getattr(args, "json", False)
    try:
        row = limits_config.change("account", args.name, rule_id, words, by=args.by, via="cli",
                                   reason=getattr(args, "reason", None))
    except limits_config.LimitsError as exc:
        return _fail(limits_config.message(exc.code, exc.key, "account"), json_output=json_output)
    except accounts.AccountError:
        return _fail("ledger_unavailable", json_output=json_output)
    except (OSError, TypeError, ValueError, admin_log.AdminLogError):
        return _fail("settings_unavailable", json_output=json_output)
    if json_output:
        print(json.dumps(row, ensure_ascii=False))
        return 0
    show_rule_change(row, "account")
    return 0


def show_rule_change(row, holder) -> None:
    """行の id で変えたときの人向けの表示（口座・主体で共有）。"""
    def shown(value):
        if isinstance(value, dict):
            return f"{value['minutes']} 分に {value['count']}"
        return "既定" if value is None else str(value)
    name = row[holder]
    if row["changed"]:
        print(f"{name}: {row['key']} {shown(row['before'])} → {shown(row['after'])}"
              f"（{'台帳の limits' if row.get('via') == 'limits' else '明示を外して既定／今の鍵'}）")
    else:
        print(f"{name}: {row['key']} は既に {shown(row['after'])} です（変えていません）")
    if row.get("floor_raised"):
        print(f"  最低線を持ち主が上げています（理由: {row.get('floor_reason')}）。変更ログに残しました")


def cmd_set(args) -> int:
    rest = list(getattr(args, "rest", None) or [])
    try:
        admin_log.actor(getattr(args, "by", None))
    except ValueError as exc:
        return _fail(str(exc))
    if not args.name:
        return _fail("invalid_setting: thth account set <口座> <名前> <値> --by <名前>")
    from . import limits_config
    if rest and limits_config.holder_of(rest[0]) is not None or (rest and "." in rest[0]):
        return _set_rule(args, rest)
    try:
        pairs = _pairs(rest)
        results = [change_handle(args.name, value, by=args.by) if key == "handle"
                   else change_user_id(args.name, value, by=args.by) if key == "user_id"
                   else change_username(args.name, value, by=args.by) if key == "username"
                   else change_scheduled(args.name, value, by=args.by) if key == "scheduled"
                   else change_stock_daily_min(args.name, value, by=args.by) if key == STOCK_DAILY_MIN_KEY
                   else change_instagram_linked(args.name, value, by=args.by) if key == INSTAGRAM_LINKED_KEY
                   else change_post_jitter(args.name, value, by=args.by) if key == "post_jitter_minutes"
                   else change_quiet_hours(args.name, value, by=args.by) if key == "quiet_hours"
                   else change(args.name, key, value, by=args.by, via="cli") for key, value in pairs]
    except SettingsError as exc:
        reason = str(exc) if str(exc) in REASONS else "invalid_setting"
        if reason == "invalid_setting":
            reason += (f": 名前は {'・'.join(KEYS)}・handle・user_id（- で外す）・username（名札・- で外す）・scheduled（true／false）・"
                       f"{STOCK_DAILY_MIN_KEY}（1 日の本数・- で外す）・"
                       f"{INSTAGRAM_LINKED_KEY}（true／false・Threads の口座だけ）・"
                       "post_jitter_minutes（予約の時刻を散らす幅 0〜60 分・- で外す）・"
                       "quiet_hours（22:00,06:00・- で外す）"
                       "（burst は `burst <件数> <分>` でも）・柵の行の id（"
                       + "・".join(limits_config.ACCOUNT_ROWS) + "）")
        elif reason == "invalid_handle":
            reason += ": handle は英数字と `.`・`_`・`-` だけ（先頭の @ は外す）"
        elif reason == "schedule_unavailable" and any(k == "scheduled" for k, _ in pairs):
            reason += (f": {args.name} は猶予（hold_minutes）が 1 以上なので timer から外しません。"
                       f"先に thth account set {args.name} hold_minutes 0 --by <名前>")
        elif reason == "invalid_post_jitter":
            reason += (": post_jitter_minutes は 0〜60 の整数の分です（0 か - で揺らさない）。"
                       "なぜ: 予約が毎回同じ分に出ると機械的に見えるので、原稿ごとに ±N 分散らします。"
                       f"例 thth account set {args.name} post_jitter_minutes 15 --by <名前>")
        elif reason == "invalid_quiet_hours":
            reason += (": quiet_hours は 始まり,終わり の 2 つの HH:MM（同じ時刻は不可・始まりが後ろなら日をまたぐ）か - です。"
                       f"例 thth account set {args.name} quiet_hours 22:00,06:00 --by <名前>")
        elif reason == "invalid_username":
            reason += ": username は英数字と `.`・`_` だけ（64 字まで・数字だけは名札に使えない・先頭の @ は外す・- で外す）"
        elif reason == "invalid_user_id":
            reason += ": user_id は英数字と `:`・`.`・`_`・`-` だけ（128 字まで・- で外す）"
        elif reason == "user_id_locked_by_token":
            reason += (f": {args.name} にはトークンがあるので user_id を変えません（取り違え防止の照合の片側の"
                       f"ため）。変えるなら thth token revoke {args.name} --by <名前> で外してから直し、入れ直す")
        elif reason == "handle_locked_by_token":
            reason += (f": {args.name} にはトークンがあるので handle を変えません（取り違え防止の"
                       "照合の片側のため）。変えるなら、トークンを外してから handle を直し、認可し直す")
        return _fail(reason, json_output=getattr(args, "json", False))
    except accounts.AccountError:
        return _fail("ledger_unavailable", json_output=getattr(args, "json", False))
    except (OSError, TypeError, admin_log.AdminLogError):
        return _fail("settings_unavailable", json_output=getattr(args, "json", False))
    if getattr(args, "json", False):
        print(json.dumps(results if len(results) > 1 else results[0], ensure_ascii=False))
        return 0
    return show_changes(results)


def show_changes(results) -> int:
    """`thth account set` の人向けの表示（手元の道と遠くの道が共有・`--json` の行を受ける）。"""
    for row in results:
        if row["changed"]:
            print(f"{row['account']}: {row['key']} {row['before']} → {row['after']}")
        else:
            print(f"{row['account']}: {row['key']} は既に {row['after']} です（変えていません）")
        if row["key"] == "scheduled" and row["after"] is True:
            name = row["account"]
            print(f"  timer を置くまで予約は出ません（VM・管理者）: thth systemd {name} | sudo tee "
                  f"/etc/systemd/system/thth@{name}.timer && sudo systemctl daemon-reload && "
                  f"sudo systemctl enable --now thth@{name}.timer")
        elif row["key"] == "scheduled" and row["changed"]:
            name = row["account"]
            print(f"  timer を外す（VM・管理者）: sudo systemctl disable --now thth@{name}.timer。"
                  f"採集は thth systemd {name} --collect-only の timer で")
    return 0


def cmd_resume(args) -> int:
    """安全装置の止め（`guard`）と、媒体の断りで止めた自動の投稿（`publish_hold`・3.19.2）を
    戻す。どちらも人の口からだけ（MCP には出さない）。"""
    from . import guard, publish_hold
    try:
        admin_log.actor(getattr(args, "by", None))
    except ValueError as exc:
        return _fail(str(exc))
    if not args.name or not accounts.name_is_safe(args.name) or getattr(args, "rest", None):
        return _fail("invalid_request: thth account resume <口座> --by <名前>")
    try:
        accounts.load_account(args.name)
        resumed = guard.resume(args.name, by=args.by, via="cli")
    except accounts.AccountError:
        return _fail("ledger_unavailable")
    except (OSError, ValueError):
        return _fail("guard_state_unavailable")
    try:
        publish_resumed = publish_hold.release(args.name, by=args.by, via="cli")
    except (OSError, ValueError):
        return _fail("publish_hold_unavailable")
    if getattr(args, "json", False):
        print(json.dumps({"account": args.name, "resumed": resumed,
                          "publish_resumed": publish_resumed}, ensure_ascii=False))
        return 0
    if resumed:
        print(f"{args.name}: 止めた印を外しました。公開・削除・予約を再び受け付けます")
    if publish_resumed:
        print(f"{args.name}: 媒体の断りで止めていた自動の投稿を再開します。次の run から投げます"
              "（まだ断られたら 1 回でまた止まります）")
    if not resumed and not publish_resumed:
        print(f"{args.name}: 止まっていません（何も変えていません）")
    return 0


REASON_WORDS = {"burst": "急な連投（burst）で止めた", "owner": "持ち主が止めた",
                "guard_state_unreadable": "止めた印が読めない（止まっている側に倒している）"}


def cmd_status(args) -> int:
    if not args.name or getattr(args, "rest", None):
        return _fail("invalid_request: thth account status <口座>")
    try:
        row = status(args.name, table=True)
    except SettingsError as exc:
        return _fail(str(exc))
    except accounts.AccountError:
        return _fail("ledger_unavailable")
    except (OSError, ValueError, TypeError):
        return _fail("settings_unavailable")
    if getattr(args, "json", False):
        print(json.dumps(row, ensure_ascii=False))
        return 0
    # 媒体の断りで止めた自動の投稿（3.19.2）は `status()` の `publish_hold` に入っている（10/15 から
    # thth.me の道・MCP も同じ）。
    return show_status(row)


def show_status(row, *, publish_hold_line=None) -> int:
    """`thth account status` の人向けの表示（手元の道と遠くの道が共有・`--json` の形を受ける）。"""
    s = row["settings"]
    if publish_hold_line is None and isinstance(row.get("publish_hold"), dict):
        publish_hold_line = row["publish_hold"].get("message") or "自動の投稿を止めています"
    print(f"{row['account']}")
    # どの道に掛かるかを言う（10/15: 掛かっていない道があるのに守られていると読まれた）。
    print("  安全装置の掛かる所: thth send と thth retract（VM の CLI・thth.me・MCP）と thth.me の予約。"
          "timer が出す予約の原稿と retract --already-gone（DELETE を呼ばない）には掛からない（数には入る）")
    print(f"  1 日の公開の上限（daily_max_posts）: {s['daily_max_posts']}")
    print(f"  1 日の削除の上限（daily_max_retracts）: {s['daily_max_retracts']}")
    print(f"  急な連投で止める（burst）: {s['burst_minutes']} 分に {s['burst_count']} 件を超えたら")
    print(f"  取り消しの猶予（hold_minutes）: {s['hold_minutes']} 分")
    print(f"  最短間隔（min_interval_hours）: {s['min_interval_hours']} 時間（返信には掛けない）")
    if "daily_max_reactions" in s:
        print(f"  1 日の反応の上限（daily_max_reactions）: {s['daily_max_reactions']}（再投稿・いいね・取り消し。公開の枠とは別）")
    if "x_daily_reads" in s:
        print(f"  1 日（JST）に読む他人の X の投稿の上限（x_daily_reads）: {s['x_daily_reads']} 本（有償・1 本 約 0.005 USD）")
    if "x_archive_daily_reads" in s:
        print(f"  1 日（JST）に全期間の検索で読む本数の上限（x_archive_daily_reads）: {s['x_archive_daily_reads']} 本"
              "（材料集め・有償・1 本 約 0.005 USD・0 は読まない）")
    if "quiet_hours" in row:
        quiet = row.get("quiet_hours")
        print(f"  静かな時間帯（quiet_hours）: {'〜'.join(quiet) if quiet else '設けない'}")
    if "post_jitter_minutes" in row:
        jitter = row.get("post_jitter_minutes") or 0
        print(f"  予約の時刻の揺らぎ（post_jitter_minutes）: "
              + (f"±{jitter} 分（原稿ごとに決まる・夜へは押し出さない）" if jitter else "揺らさない"))
    print(f"  予約の timer（scheduled）: {'載っている' if row['scheduled'] else '載っていない（予約と猶予は使えない）'}")
    reacted = row['today'].get('reactions')
    print(f"  今日（{row['today']['date']}）: 公開 {row['today']['posts']} 件・削除 {row['today']['retracts']} 件"
          + (f"・反応 {reacted} 件" if reacted is not None else ""))
    for key in row["ignored"]:
        print(f"  古い項目 {key}（無視）")
    if row.get("limits_table") is not None or "legacy_keys" in row:
        from . import limits_view
        if row.get("limits_table") is None:
            print("  上限と連投の柵: 媒体の台帳が検査を通らないので表を出せません（thth media check）")
            table_lines = limits_view.lines([], legacy=row.get("legacy_keys") or (),
                                            set_hint=f"thth account set {row['account']} <行の id> <値> --by <名前>")[1:]
        else:
            table_lines = limits_view.lines(row["limits_table"], legacy=row.get("legacy_keys") or (),
                                            set_hint=f"thth account set {row['account']} <行の id> <値> --by <名前>")
        for line in table_lines:
            print(line)
    if row["stopped"]:
        reason = row["stopped"]["reason"]
        print(f"  → **止まっています**: {REASON_WORDS.get(reason, reason)}"
              f"（{row['stopped'].get('stopped_at') or '時刻不明'}）。"
              f"戻すのは持ち主: https://thth.me/activity か thth account resume {row['account']} --by <名前>")
    if publish_hold_line:
        print(f"  → **{publish_hold_line}**")
    if not row["stopped"] and not publish_hold_line:
        print("  → 動いています")
    return 0


# --------------------------------------------------------------------------
# MCP（`thth_settings`・`thth_account_status`）。資格の範囲は server_writes.current が確かめる。
# 止まった口座を戻す道は**ここに無い**（resume は CLI と /activity だけ）。
# --------------------------------------------------------------------------

def _service_error(reason):
    from .report_service import ReportServiceError
    return ReportServiceError(reason if reason in REASONS else "invalid_setting")


def mcp_settings(context, request) -> dict:
    """読む（key を省く）か、1 項目を**締める向きだけ**変える（key と value）。"""
    from . import server_writes
    from .report_service import ReportServiceError
    if type(request) is not dict or set(request) - {"operation", "account", "key", "value"}:
        raise ReportServiceError("invalid_request")
    account = request.get("account")
    if not isinstance(account, str):
        raise ReportServiceError("invalid_scope")
    key, value = request.get("key"), request.get("value")
    if key is None and value is None:
        cfg = server_writes.current(context, account)
        return {"account": account, "settings": current(cfg), "scheduled": scheduled(cfg),
                "keys": list(KEYS), "loosen": "https://thth.me/activity"}
    if not isinstance(key, str) or not isinstance(value, str):
        raise ReportServiceError("invalid_request")
    server_writes.current(context, account, write=True)
    try:
        row = change(account, key, value, by=context.actor, via="mcp", tighten_only=True)
    except SettingsError as exc:
        raise _service_error(str(exc)) from None
    return row


def mcp_status(context, request) -> dict:
    from . import server_writes
    from .report_service import ReportServiceError
    if type(request) is not dict or set(request) - {"operation", "account"}:
        raise ReportServiceError("invalid_request")
    account = request.get("account")
    if not isinstance(account, str):
        raise ReportServiceError("invalid_scope")
    server_writes.current(context, account)
    try:
        return status(account)
    except SettingsError as exc:
        raise _service_error(str(exc)) from None
