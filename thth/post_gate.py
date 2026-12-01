"""予約の投稿を出す直前の関門（6.1.2・`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md` §6-2）。

**なぜ要るか。** 口座ごとの 10 分の timer は、1 回に 1 本（`max_per_run`）しか出さないので「10 分に 1 本」が
暗黙の速度制限になっていた。毎分の見回り（`thth tick`）で決めた分に出すようにすると、その歯止めが外れる。
予約の道（`core._throw_chosen`）は、`thth send`・遠くの道（`server_writes`）が通る安全装置の表
（`limits_policy`）のうち、**投稿の 1 日の上限（`post.daily`）と連投の柵（`post.burst`）**を見ていなかった。

**当たっても口座は止めない。** 持ち主が承認した予約なので、機械が歩幅を合わせる: その原稿だけを queue に
残して待たせる（`approved` のまま・指紋も変えない）。上限なら翌日 0 時（夜の口座は夜明け・6.2.0）、連投なら窓が空く時刻を
`state/<口座>/next.json` の `post_at` に書き、見回りがその分に起こす。`thth send` の道の `post.burst`
（当たれば口座を止める）とは扱いが違う——ここは予約の道の歩幅で、急な連投の暴走の止めではない。

夜（`post.quiet`）と最短の間隔（`post.interval`）は今までどおり選ぶ側（`select`）が見る。緊急の札で夜を越える
原稿も、この関門（上限と連投）には掛かる。返信は `core._throw_locked` の返信の窓（`reply.burst`・`reply.daily`）が
数えるので、ここでは見ない。はてなの口座は `hatena_publish` が `guard.check` を通している。

**切り替えやすく書く**（12/1 本線の合意・masaru 本人の答えではない）: 外すときは `ENABLED = False` の 1 行
（`tests/test_v620_wake.py` が両方の振る舞いを見る）。台帳や旗では外せない（安全装置に外しの旗を作らない・§8-3）。

待たせた原稿の控え: `state/<口座>/gate_held.json`（`{原稿名: {"reason", "next_at", "since"}}`）。board の
`gate_held` と、上限で翌日へ回ったときの `stuck`（`level: yellow`・止まりではない）が読む。runs には同じ原稿・
同じ理由で 1 日 1 行。
"""
from __future__ import annotations

import datetime
import json
import os

from . import jst

# 12/1 本線の合意（masaru 本人の答えではない）。覆ったら False にする。
ENABLED = True
# 関門で見る安全装置の表の行（`limits_policy`）。
RULES = ("post.daily", "post.burst")
STATE_FILE = "gate_held.json"
# 待たせた理由（next.json の `post_why`・runs の `error`・board の `gate_held`）。
DAILY = "daily_limit"
BURST = "burst"
CODE = "post_gate_daily_limit"
# 控えを残す日数（過ぎた控えは次に書く回に落とす）。
KEEP_DAYS = 2


def check(account: str, cfg: dict, *, now, urgent: bool = False) -> dict | None:
    """出してよければ None。待たせるなら `{"reason", "next_at", "rule", "used", "count"}`。

    1 日の上限の `next_at` は、実際に出られる時刻（6.2.0・監査 6.1.2 の軽い 6）: 翌日 0 時が口座の夜
    （`quiet_hours`）の中なら夜明け。緊急の札（`urgent`）の原稿は夜を越えるので 0 時のまま。

    数え方は `guard.check` と同じ材料（`state/<口座>/sent/`）・同じ行（台帳の数・慣らしの半分を当てた写し）。
    表が作れない（媒体の台帳が検査を通らない）ときは通す（今までの予約の道と同じ・`guard` の
    `invalid_media_traits` は `thth send` の道で断る）。
    """
    if not ENABLED:
        return None
    from . import principals
    if principals.uses_principal(cfg):
        return None
    from . import assess, guard, shared_app
    now = jst.to_jst(now)
    try:
        rules = [r for r in guard._rules_for("sns", "post", cfg=cfg) if r["id"] in RULES]
    except guard.GuardRefused:
        return None
    if not rules:
        return None
    ramps = shared_app.apply_ramp(rules, cfg, now.date())
    counts = guard.summary(account, cfg, now=now)
    events = guard._events_of(account)
    request = assess.Request(account=account, cfg=cfg, action="post", now=now, family="sns",
                             publish_at=None, scheduled_same_day=0, pending_replies=())
    materials = assess.Materials(
        loaders={"counts": counts, "events": lambda: events},
        fns={"burst_slot": lambda ahead: guard.burst_slot(account, cfg, now=now, pending=ahead)})
    result = shared_app.mark_ramp(assess.evaluate(rules, request, materials), ramps)
    if result["outcome"] in ("pass", "advise"):
        return None
    rule_id = result.get("rule")
    rule = next((r for r in rules if r["id"] == rule_id), None)
    if rule_id == "post.burst" and rule is not None:
        minutes = rule["window"]["minutes"]
        start = now - datetime.timedelta(minutes=minutes)
        inside = [at for action, at, _key in events
                  if assess.counts_as(action, rule["actions"]) and start < at <= now]
        next_at = assess.window_slot(inside, rule["count"], minutes, now)
        reason = BURST
    else:
        nxt = jst.parse(result.get("next_at")) if isinstance(result.get("next_at"), str) else None
        next_at = nxt or datetime.datetime.combine(now.date() + datetime.timedelta(days=1),
                                                   datetime.time(0, 0), tzinfo=jst.JST)
        next_at = _after_quiet(next_at, cfg, urgent=urgent)
        reason = DAILY
    return {"reason": reason, "next_at": next_at, "rule": rule_id,
            "used": result.get("used"), "count": result.get("count")}


def _after_quiet(at, cfg: dict, *, urgent: bool):
    """`at` が口座の夜の中なら夜明け（選ぶ側 `select` と同じ計算）。緊急の札は夜を越える。"""
    from . import select as select_mod
    quiet = cfg.get("quiet_hours")
    if urgent or not quiet:
        return at
    try:
        if select_mod.in_quiet_hours(at, quiet):
            return select_mod.quiet_end(at, quiet)
    except (TypeError, ValueError, IndexError):
        return at
    return at


def message(name: str, found: dict) -> str:
    """runs と log の 1 行（前向きな断り: なぜ・通すには・もっと良く）。"""
    at = jst.iso(found["next_at"])
    if found["reason"] == DAILY:
        return (f"{name} は今日の投稿の上限（daily_max_posts {found.get('count')} 本）に達したので、{at} まで待たせます"
                "（口座は止めません・原稿は承認のまま queue に残ります）。なぜ: 予約の投稿にも 1 日の上限を掛けます。"
                f"通すには: 待てば {at} に出ます。今日のうちに出すなら thth account set <口座> daily_max_posts <本数> --by <名前>"
                " で上限を上げてください。もっと良く: 1 日の予約の本数を上限の内に組むと、翌日へ回りません")
    return (f"{name} は連投の柵（{found.get('count')} 本／窓）に当たったので、{at} まで待たせます"
            "（口座は止めません・原稿は承認のまま queue に残ります）。なぜ: 予約が同じ数分に重なりました。"
            "通すには: 窓が空けば出ます（待つだけ）。もっと良く: 予約の時刻を数分ずつ離して組むと待ちません")


def _path(state_dir: str) -> str:
    return os.path.join(state_dir, STATE_FILE)


def read(state_dir: str) -> dict:
    """`{原稿名: {"reason", "next_at", "since"}}`。無い・壊れていれば空（board を落とさない）。"""
    try:
        with open(_path(state_dir), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    rows = data.get("held") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return {}
    return {str(k): dict(v) for k, v in rows.items() if isinstance(v, dict)}


def note(state_dir: str, file_name: str, found: dict, *, now) -> bool:
    """待たせた原稿を控える。同じ原稿・同じ理由・同じ日なら書かない（runs にも 1 日 1 行）。新しく書けば True。"""
    rows = read(state_dir)
    keep = now - datetime.timedelta(days=KEEP_DAYS)
    rows = {k: v for k, v in rows.items() if (jst.parse(v.get("since")) or now) >= keep}
    before = rows.get(file_name)
    if (before is not None and before.get("reason") == found["reason"]
            and (jst.parse(before.get("since")) or now).date() == now.date()):
        if before.get("next_at") != jst.iso(found["next_at"]):
            before["next_at"] = jst.iso(found["next_at"])
            _write(state_dir, rows)
        return False
    rows[file_name] = {"reason": found["reason"], "next_at": jst.iso(found["next_at"]), "since": jst.iso(now)}
    _write(state_dir, rows)
    return True


def clear(state_dir: str, file_name: str) -> None:
    """出た原稿の控えを外す（無ければ何もしない）。"""
    rows = read(state_dir)
    if file_name in rows:
        del rows[file_name]
        _write(state_dir, rows)


def _write(state_dir: str, rows: dict) -> None:
    path = _path(state_dir)
    tmp = path + ".tmp"
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"held": dict(sorted(rows.items()))}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass  # 控えが書けなくても出す道は変えない（次の回がまた関門で待たせる）


def visible(state_dir: str, *, now) -> list:
    """board の `gate_held`（待ちの明ける時刻がまだ先の物）。古い順。読むだけ。"""
    out = []
    for name, row in read(state_dir).items():
        until = jst.parse(row.get("next_at"))
        if until is None or until <= now:
            continue
        out.append({"file": name, "reason": row.get("reason"), "next_at": row.get("next_at"),
                    "since": row.get("since")})
    out.sort(key=lambda r: (r["since"] or "", r["file"]))
    return out


def _hhmm(raw) -> str:
    """`2026-09-10 07:00` の形（読めなければ「翌日」）。"""
    at = jst.parse(raw) if isinstance(raw, str) else None
    return at.strftime("%Y-%m-%d %H:%M") if at is not None else "翌日"


def stuck_row(account: str, items: list) -> dict | None:
    """上限で翌日へ回った原稿があるときの `stuck`（`level: yellow`・止まりではない）。連投の待ちは出さない（数分で明ける）。"""
    daily = [item for item in items if item.get("reason") == DAILY]
    if not daily:
        return None
    names = "・".join(item["file"] for item in daily[:3]) + (f" ほか {len(daily) - 3} 本" if len(daily) > 3 else "")
    return {"code": CODE, "since": daily[0]["since"],
            "what": f"今日の投稿の上限に達したので、予約 {len(daily)} 本を {_hhmm(daily[0].get('next_at'))} へ回しました"
                    f"（{names}）",
            "fix": f"待てば {_hhmm(daily[0].get('next_at'))} に出ます。今日のうちに出すなら thth account set {account} daily_max_posts <本数> --by <名前>",
            "better": "1 日の予約の本数を上限の内に組むと、翌日へ回りません",
            "level": "yellow"}
