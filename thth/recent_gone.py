"""出たばかりの自分の投稿が媒体から消えたことを、board と hub の知らせに出す（12/1 運用の頼み #10852）。

**見つかった形**: 12/1 染めと化学の Threads の 2 本（11/30 19:38・12/1 09:38 に出た）が Threads に
スパムとして消された。採取は約 1 時間後に `collect_gone.json` に「無い」の印を付けていたが、印は採取の
失敗に数えない（`thth/collect.py` の `note_gone`）ので誰にも届かず、masaru の画面の写しで分かった。

ここで扱うのは:
- THTH が出した自分の投稿（返信・スレッドの 2 段目以降は除く）の **数（insights）** の印が初めて付き、
  そのとき出てから `RECENT_HOURS` 時間以内だったもの。採取が `note()` で 1 回だけ記録する
  （同じ post_id は 2 度記録しない＝2 回目の採取で鳴らし直さない）。
- board は記録から `SHOW_DAYS` 日のあいだ `recent_gone` と `stuck`（level yellow）に出す。
  取り下げの記録（`thth retract`・`--already-gone` を含む）がある投稿は出さない。

48 時間を過ぎてから消えたもの・返信（conversation）の印は、今までどおり数えない。理由は API では取れない
ので、文は「消えた・媒体のお知らせを見て」までにする。値（鍵・本文）は記録に入れない。
"""
from __future__ import annotations

import datetime
import json
import os

from . import jst

STATE_FILE = "recent_gone.json"
# 出てからこの時間の内に「無い」になった投稿だけを、媒体に消された見込みとして知らせる。
RECENT_HOURS = 48
# board と hub に出す日数（記録した時刻から）。過ぎた記録は次に書く回に落とす。
SHOW_DAYS = 7
# 採取でまた数が読めて知らせを外したことを、board の `recent_back` に出す日数（外した時刻から・監査 6.3.0 の軽い 4）。
BACK_SHOW_DAYS = 1
CODE = "recent_post_gone"


def path_for(state_dir: str) -> str:
    return os.path.join(state_dir, STATE_FILE)


def read(state_dir: str) -> dict:
    """`{post_id: {"posted_at", "gone_at", "age_hours"}}`。無い・壊れていれば空（board を落とさない）。"""
    try:
        with open(path_for(state_dir), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    rows = data.get("gone") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return {}
    return {str(pid): dict(row) for pid, row in rows.items() if isinstance(row, dict)}


def is_recent(age_hours) -> bool:
    return age_hours is not None and 0 <= age_hours <= RECENT_HOURS


def note(state_dir: str, candidates: list, *, now, log=None) -> list:
    """採取が見つけた「出て間もなく無くなった」投稿を記録する。新しく記録した post_id を返す。

    `candidates` は `{"post_id", "posted_at", "age_hours"}` の並び。既に記録のある post_id は触らない
    （1 回だけ）。`SHOW_DAYS` を過ぎた記録はここで落とす。書けなくても採取は止めない。
    """
    rows = read(state_dir)
    keep = now - datetime.timedelta(days=SHOW_DAYS)
    changed = False
    for pid in [pid for pid, row in rows.items()
                if (jst.parse(row.get("gone_at")) or now) < keep and not _back_showing(row, now)]:
        del rows[pid]
        changed = True
    fresh = []
    for item in candidates:
        pid = str(item["post_id"])
        if not is_recent(item.get("age_hours")):
            continue
        if pid in rows:
            # また読めたあとにもう一度消えたときだけ記録し直す（`seen_at` は Webhook の届いた時刻）。
            back = jst.parse(rows[pid].get("back_at"))
            seen = item.get("seen_at", now)
            if back is None or seen is None or seen <= back:
                continue
        rows[pid] = {"posted_at": item.get("posted_at"), "gone_at": jst.iso(now),
                     "age_hours": round(float(item["age_hours"]), 1)}
        fresh.append(pid)
        changed = True
    if not changed:
        return fresh
    path = path_for(state_dir)
    tmp = path + ".tmp"
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"gone": dict(sorted(rows.items()))}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as e:
        if log:
            log(f"出て間もなく消えた投稿の記録を書けませんでした（採取は続けます）: {path}（{e.__class__.__name__}）")
        return []
    return fresh


def _back_showing(row: dict, now) -> bool:
    """採取で「また読めた」と外した記録が、board に残す `BACK_SHOW_DAYS` 日の内か。"""
    back = jst.parse(row.get("back_at"))
    return bool(row.get("back_seen")) and back is not None \
        and back >= now - datetime.timedelta(days=BACK_SHOW_DAYS)


def mark_back(state_dir: str, post_id: str, *, now, seen: bool = False) -> None:
    """消えた記録に「また読めた」と足す（board から外れる）。無ければ何もしない。書けなければ `OSError`。

    行は残す: 前に届いた Webhook の `delete` で、もう一度「消えた」と記録しないため（`note`）。
    `seen` は採取で数が読めて外した印（board の `recent_back` に 1 日出す）。人が `retract --restored` で
    戻したときは付けない（人がもう知っている）。
    """
    rows = read(state_dir)
    row = rows.get(str(post_id))
    if row is None or row.get("back_at"):
        return
    row["back_at"] = jst.iso(now)
    if seen:
        row["back_seen"] = True
    path = path_for(state_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"gone": dict(sorted(rows.items()))}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _hours(value) -> str:
    try:
        return f"{float(value):.0f}"
    except (TypeError, ValueError):
        return "?"


def message(account: str, post_id: str, row: dict) -> str:
    """前向きな知らせ（なぜ・通すには・もっと良く）を 1 行で。"""
    return (f"{post_id}（{row.get('posted_at') or '出た時刻不明'} に出た投稿）が、出て約 {_hours(row.get('age_hours'))} "
            f"時間で媒体から消えました。なぜ: 媒体がこの投稿を「無い」と答えました。自分で取り下げた記録が無く、"
            f"出て間もないので、媒体に消された（スパム・規約の判定など）見込みです。理由は API では取れません。"
            f"通すには: 媒体のアプリのお知らせとアカウントの状態を見て、判定が誤りなら媒体のアプリから異議を"
            f"出してください。審査を請求したら、結果が出るまで記録しないでください（記録すると採取が止まります）。"
            f"戻らないと決まったら thth retract {account} {post_id} --already-gone --reason … --by … で"
            f"記録すると、この知らせは消えます。もっと良く: 同じ時刻・同じ形の投稿が続いていないかを見てください"
            f"（口座の post_jitter_minutes で出す時刻を散らせます）")


def visible(account: str, state_dir: str, *, now, retracted_ids=()) -> list:
    """board に出す行（記録から `SHOW_DAYS` 日の内・取り下げの記録が無いもの）。古い順。読むだけ。"""
    retracted = {str(pid) for pid in retracted_ids if pid}
    keep = now - datetime.timedelta(days=SHOW_DAYS)
    out = []
    for pid, row in read(state_dir).items():
        gone_at = jst.parse(row.get("gone_at"))
        if gone_at is None or gone_at < keep or pid in retracted or row.get("back_at"):
            continue
        out.append({"post_id": pid, "posted_at": row.get("posted_at"), "gone_at": row.get("gone_at"),
                    "age_hours": row.get("age_hours"),
                    "show_until": jst.iso(gone_at + datetime.timedelta(days=SHOW_DAYS)),
                    "message": message(account, pid, row)})
    out.sort(key=lambda r: (r["gone_at"], r["post_id"]))
    return out


def back_message(post_id: str, row: dict) -> str:
    return (f"{post_id}（{row.get('posted_at') or '出た時刻不明'} に出た投稿・{row.get('gone_at')} に消えたと知らせた）の数が、"
            f"{row.get('back_at')} の採取でまた読めたので、知らせを外しました。API で読めても媒体のアプリで見えるとは"
            "限らないので、アプリで見えるか確かめてください。見えなければ媒体のアプリから異議を出せます")


def visible_back(state_dir: str, *, now, retracted_ids=()) -> list:
    """board に出す「また読めた」の行（外してから `BACK_SHOW_DAYS` 日の内）。古い順。読むだけ・`stuck` には入れない。"""
    retracted = {str(pid) for pid in retracted_ids if pid}
    out = [{"post_id": pid, "posted_at": row.get("posted_at"), "gone_at": row.get("gone_at"),
            "back_at": row.get("back_at"), "message": back_message(pid, row)}
           for pid, row in read(state_dir).items() if pid not in retracted and _back_showing(row, now)]
    out.sort(key=lambda r: (r["back_at"], r["post_id"]))
    return out


def stuck_row(account: str, items: list) -> dict | None:
    """hub が読む `stuck` の行（`level: yellow`・止まりではない）。無ければ None。"""
    if not items:
        return None
    ids = "・".join(item["post_id"] for item in items[:3]) + (f" ほか {len(items) - 3} 本" if len(items) > 3 else "")
    return {"code": CODE, "since": items[0]["gone_at"],
            "what": (f"出て {RECENT_HOURS} 時間以内の自分の投稿 {len(items)} 本が媒体から消えました（{ids}）。"
                     "媒体に消された見込みです（理由は API で取れません）"),
            "fix": ("媒体のアプリのお知らせとアカウントの状態を見て、誤りなら異議を出す（審査中は記録しない）。戻らないと決まったら "
                    f"thth retract {account} <post_id> --already-gone --reason … --by … で記録すると消えます"),
            "better": "同じ時刻・同じ形の投稿が続いていないかを見る（口座の post_jitter_minutes で時刻を散らせる）",
            "level": "yellow"}
