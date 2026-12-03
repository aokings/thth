"""出す 1 件を決める（発注 §3・設計 §3.3・受け入れ 5）。

条件は **順序が意味を持つ**。上から順に落として、残った中で publish_at 昇順、
同時刻ならファイル名順で先頭 1 件。post_id が入っていれば status を見る前に落とす
（approved に戻されても出ない・§3.5）。

条件 8b（外部レビュー §1・受け入れ 1〜4）: `approved_sha`（`thth approve` が書く・
`thth.approval.compute_approved_sha()`）がいまの内容と食い違えば「承認が古い」として
落とす（`approval_stale`）。承認したあとに本文・account・reply_to・topic・
publish_at のどれかを書き換えると、masaru が見た本文とは別物として扱われる。
"""
from __future__ import annotations

import dataclasses
import datetime
import os

from . import adapters as adapters_mod
from . import approval as approval_mod
from . import autoset as autoset_mod
from . import post_jitter
from . import postid as postid_mod
from . import queuefile
from . import tags as tags_mod


def _not_approved_reason(qf, account_name) -> str:
    """`not_approved` に手がかりを足す（4.4.1・承認の記録は VM の台帳）。

    - 承認のあと人が repo の status を書き換えた（裁定 ①）: 台帳の承認を重ねていない。
    - 原稿の account を書き換えた（裁定 ④）: 別の口座の台帳に承認がある。
    どちらでもなければ今までどおり `not_approved`。
    """
    from . import approval_ledger
    fm = qf.front_matter
    if fm.get(approval_ledger.REPO_STATUS_MARK):
        return ("not_approved: 承認のあと repo の status が書き換えられています"
                "（人の止めとして扱い出しません。出すなら status を戻すか、もう一度 thth approve）")
    if fm.get(approval_ledger.GATE_ABSENT_MARK):
        return ("not_approved: require_gate の口座では gate の番号の無い承認は使いません。"
                "番号をつけて承認し直してください（thth approve --approval <番号>）")
    if fm.get(approval_ledger.GATE_LEGACY_MARK):
        return ("not_approved: require_gate の口座では、台帳に記録の無い repo の承認は使いません"
                "（hub の番号を付けて thth approve --approval <番号> し直してください）")
    if fm.get("status") == "draft" and not fm.get("post_id"):
        try:
            other = approval_ledger.approved_under_other_account(qf.path, account_name)
        except Exception:  # noqa: BLE001 — 手がかりを探せなくても理由は not_approved のまま
            other = None
        if other:
            return (f"not_approved: account が承認のときと違います（承認は {other} の台帳にあります。"
                    "この account で出すなら、もう一度 thth approve）")
    return "not_approved"


@dataclasses.dataclass
class Rejection:
    file: str
    reason: str


@dataclasses.dataclass
class SelectResult:
    chosen: queuefile.QueueFile | None
    rejections: list
    type_mismatch: list
    needs_review: list
    section: str | None = None
    # `chosen` が `reply_to_file` を持つときだけ `{"file": 名前, "post_id": 解決した
    # post_id}`（設計 3.2.0 §2）。**解決できていない候補は chosen にならない**ので、
    # `reply_to_file` を持つ chosen には必ずこれが付く（`core._throw_chosen()` も
    # 付いていなければ出さない）。
    resolution: dict | None = None
    # 緊急の札（`urgent: true`）で静かな時間帯を越えて選んだとき True（`--now` で越えたときは False）。
    # `core._throw_chosen()` が sent の記録・runs・log に残す。
    crossed_quiet_hours: bool = False
    # 次に出せる時刻（6.2.0・`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md` §5-3）。口座の回が
    # `state/<口座>/next.json` の `post_at` に書き、毎分の見回り（`thth tick`）がその分に口座の回を起こす。
    # 落とした理由から一番早い時刻（時刻前なら出す目安・夜なら夜明け・間隔なら前の投稿 + 最短の間隔）。人の手が
    # 要る止まり（承認の照合の不一致など）だけなら None。**控えは「いつ起こすか」だけ**で、出してよいかは
    # 起きた回がロックの中で選び直して決める。
    next_at: datetime.datetime | None = None
    next_why: str | None = None


# --------------------------------------------------------------------------
# reply_to_file の解決（設計 3.2.0 §2）
# --------------------------------------------------------------------------

# 解決できない理由の前置き（静的）。後ろに `waiting_for <名前>`・`target_retracted`・
# `target_withdrawn`・`target_unreadable`・`target_missing` のどれかが付く。
UNRESOLVED = "reply_to_unresolved"
WAITING_FOR = "waiting_for"
TARGET_RETRACTED = "target_retracted"
TARGET_UNREADABLE = "target_unreadable"
TARGET_MISSING = "target_missing"
# 指した原稿が未公開のまま取り下げられた（`status: withdrawn`・3.3.0 の追加裁定）。
# post_id が無いので以前は「待ち」のまま出続けた——待っても出ないので待ちにしない。
TARGET_WITHDRAWN = "target_withdrawn"


def unresolved(detail: str) -> str:
    return f"{UNRESOLVED}: {detail}"


def waiting_target(reason) -> str | None:
    """理由が「指した原稿が出るのを待っている」なら、その原稿の名前。違えば None。

    4.0 S4 §9.4: 告知が記事の公開を待っている（`announces_unresolved: waiting_for <配信 id>`）も待ちで、
    配信 id を返す（held に数えない・board に「記事 dl_… の公開待ち」と名前が出る）。
    """
    prefix = unresolved(WAITING_FOR) + " "
    if isinstance(reason, str) and reason.startswith(prefix):
        return reason[len(prefix):]
    from . import announce
    return announce.waiting_target(reason)


@dataclasses.dataclass
class ReplyResolution:
    name: str | None          # reply_to_file の値（併用・名前の形の誤りでも入れる）
    post_id: str | None       # 解決した post_id（解決できなければ None）
    reason: str | None        # None なら解決・それ以外は断る理由（静的な符丁）


def _target_from_pool(qf, name: str, pool):
    """候補と同じ queue（同じディレクトリ）の `name` を、読んである一覧から探す。

    **一覧から探す**のは、`core.list_queue_files()` が同期を確かめた commit と
    照合した結果（`verified`）をそのまま使うため。型外なら束かどうかだけ読み直す
    （`QueueFile` は元の文字列を持たない）。
    """
    directory = os.path.dirname(os.path.abspath(qf.path))
    for other in pool:
        if (os.path.basename(other.path) == name
                and os.path.dirname(os.path.abspath(other.path)) == directory):
            if not other.malformed:
                return "ok", other
            kind, _ = queuefile.read_reply_target(qf.path, name)
            return ("bundle" if kind == "bundle" else "unreadable"), other
    return "missing", None


def resolve_reply_to_file(qf, *, account_name: str, pool=None,
                          require_verified: bool = True) -> ReplyResolution | None:
    """`reply_to_file` を解決する。持たない原稿は None（`reply_to` の道は従前どおり）。

    指した原稿の状態で決める（設計 §2 の表）:

    - `status: posted`・`post_id` が usable・`retracted_at` 無し → 解決
    - `post_id` がまだ無い → `reply_to_unresolved: waiting_for <名前>`（待つ）
    - `retracted_at` あり → `reply_to_unresolved: target_retracted`
    - `status: withdrawn`（未公開のまま取り下げ）→ `reply_to_unresolved: target_withdrawn`
      （待っても出ないので待ちにしない・3.3.0 の held に数える）
    - 型外・`post_id` が usable でない → `reply_to_unresolved: target_unreadable`
    - 無い（承認後に消された） → `reply_to_unresolved: target_missing`

    lint と同じ門（併用・名前の形・自己参照・account 違い・束）もここでもう一度
    見る——指した原稿は承認の指紋の外なので、承認のあとに account を書き換えられ
    たり、束に差し替えられたりしうる。

    `require_verified=True`（select）のとき、同期を確かめた commit と一致しない
    指した原稿は**信じない**（まだ出ていない扱いで待つ）。手元で `post_id:` を
    書き足しただけの原稿に、答えの返信先を向けさせないため。同じ run の中で
    THTH 自身が書き戻した直後もここに当たり、答えは次の run で出る。
    """
    fm = qf.front_matter
    name = queuefile.reply_to_file_of(fm)
    static = queuefile.reply_to_file_static_problem(qf.path, fm)
    if static is not None:
        return ReplyResolution(name, None, static)
    if name is None:
        return None
    if pool is None:
        kind, target = queuefile.read_reply_target(qf.path, name)
    else:
        kind, target = _target_from_pool(qf, name, pool)
    if kind == "missing":
        return ReplyResolution(name, None, unresolved(TARGET_MISSING))
    if kind == "bundle":
        return ReplyResolution(name, None, queuefile.REPLY_TO_FILE_BUNDLE)
    if kind != "ok":
        return ReplyResolution(name, None, unresolved(TARGET_UNREADABLE))
    if require_verified and not target.verified:
        return ReplyResolution(name, None, unresolved(f"{WAITING_FOR} {name}"))
    target_fm = target.front_matter
    problem = queuefile.reply_to_file_target_problem(target_fm, account=account_name)
    if problem is not None:
        return ReplyResolution(name, None, problem)
    if target_fm.get("retracted_at"):
        return ReplyResolution(name, None, unresolved(TARGET_RETRACTED))
    if target_fm.get("status") == "withdrawn":
        return ReplyResolution(name, None, unresolved(TARGET_WITHDRAWN))
    post_id = target_fm.get("post_id")
    if post_id:
        if target_fm.get("status") == "posted" and postid_mod.is_usable(post_id):
            return ReplyResolution(name, post_id, None)
        return ReplyResolution(name, None, unresolved(TARGET_UNREADABLE))
    return ReplyResolution(name, None, unresolved(f"{WAITING_FOR} {name}"))


# --------------------------------------------------------------------------
# 承認済みなのに出られない原稿（設計 3.3.0 A1）
# --------------------------------------------------------------------------

# `held` の理由の区分（**この 4 語だけ**を外へ出す・並びは通知の文面の順）。
# - approval_stale: 承認のあとで内容か指紋の計算が変わった（再承認で直る）
# - reply_to_unresolved: reply_to_file の指した原稿が取り下げ・読めない・消えた
#   （**待ち（waiting_for）は入れない**——相手が出れば出る・3.2.0 の「待ち」）
# - stale: publish_at から stale_days を過ぎた（もう出さない）
# - invalid: それ以外の要確認（型外・文字数・重複本文・未照合の中身 等）
# - announces_unresolved（4.0 S4 §9.4）: 告知の結ぶ記事が conflict・deleted・無い・読めない（待ちは入れない）
# - not_after_passed（4.5.6）: 出さない期限（`not_after`）を過ぎた（もう出さない・期限を延ばすなら再承認）
# - autoset_deadline_passed（6.2.0）: オートセットの出し切り日を過ぎた（もう出さない・延ばすなら再承認）
#   （置き切れない見込みの `autoset_tight` は数えない——前もっての知らせで、board の stuck に黄で出す）
HELD_CATEGORIES = ("approval_stale", "reply_to_unresolved", "stale", "invalid", "announces_unresolved",
                   "not_after_passed", "autoset_deadline_passed")
HELD_PREFIX = "approved_but_held"


def held_category(reason) -> str | None:
    """要確認の理由を `held` の区分に写す。**待ちは None**（数えない）。"""
    if not isinstance(reason, str):
        return "invalid"
    if waiting_target(reason) is not None:
        return None
    if reason == "approval_stale":
        return "approval_stale"
    if reason.startswith(UNRESOLVED):
        return "reply_to_unresolved"
    from . import announce
    if reason.startswith(announce.PREFIX):
        return "announces_unresolved"
    if reason == "stale":
        return "stale"
    if reason == queuefile.NOT_AFTER_PASSED:
        return "not_after_passed"
    if reason == autoset_mod.DEADLINE_PASSED:
        return "autoset_deadline_passed"
    if reason == autoset_mod.TIGHT:
        return None
    return "invalid"


def held_items(result: SelectResult, files, now: datetime.datetime) -> list:
    """select の要確認から、承認済みなのに出られない原稿を `{file, reason, …}` で。

    `due` は publish_at を過ぎたか（壊れた publish_at は「いつまでも出ない」ので
    True）。**通知（`held`）に数えるのは `due` だけ**——時刻前の approval_stale は
    まだ出る時刻でないので黙る。ただし board と morning は `due` を問わず名前を
    出す（設計 A1・A2）。本文は持たない（名前と理由と時刻だけ）。
    """
    if now.tzinfo is None:
        # 時刻の無い now（古い呼び出し）は JST とみなす（publish_at は必ず +09:00）。
        now = now.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
    reason_by_path = {rej.file: rej.reason for rej in result.rejections}
    by_path = {qf.path: qf for qf in files}
    out, seen = [], set()
    for path in result.needs_review:
        if path in seen:
            continue
        seen.add(path)
        reason = reason_by_path.get(path, "needs_review")
        category = held_category(reason)
        if category is None:
            continue
        qf = by_path.get(path)
        raw = qf.front_matter.get("publish_at") if qf is not None else None
        # 条件 5 と同じ物差し: +09:00 の無い・壊れた publish_at は「時刻が読めない」。
        try:
            publish_at = (queuefile.parse_publish_at(raw)
                          if isinstance(raw, str) and "+09:00" in raw else None)
        except ValueError:
            publish_at = None
        due = publish_at is None or publish_at <= now
        row = {
            "file": os.path.basename(path), "reason": reason, "category": category,
            "publish_at": publish_at.isoformat() if publish_at else None,
            "due": due,
            "elapsed_hours": (round((now - publish_at).total_seconds() / 3600.0, 1)
                              if publish_at is not None and due else None),
        }
        if qf is not None and autoset_mod.is_autoset(qf.front_matter):
            # 6.2.0: オートセットの原稿は出し切り日と延ばし方を添える（morning の「出られない」の行）。
            row["publish_by"] = str(qf.front_matter.get("publish_by")).strip()
            fix = autoset_mod.held_fix(reason, qf.front_matter.get("account") or "")
            if fix:
                row["fix"] = fix
        out.append(row)
    out.sort(key=lambda row: (row["publish_at"] or "", row["file"]))
    return out


def held_reason_code(items) -> str | None:
    """`due` の held を静的な理由 1 つに（`approved_but_held: approval_stale 46`）。

    区分が混ざれば `HELD_CATEGORIES` の順に `, ` でつなぐ。0 本なら None。
    """
    counts = {}
    for row in items or []:
        if row.get("due") and row.get("category") in HELD_CATEGORIES:
            counts[row["category"]] = counts.get(row["category"], 0) + 1
    if not counts:
        return None
    parts = [f"{name} {counts[name]}" for name in HELD_CATEGORIES if name in counts]
    return f"{HELD_PREFIX}: " + ", ".join(parts)


def is_reply(front_matter) -> bool:
    """返信の原稿か（`reply_to` か `reply_to_file` を持つ・4.3）。

    timer はこれを `max_per_run` の外で返信の窓（`reply.burst`）に入るだけ出し、最短間隔を掛けない。
    3.25.0 の順番待ちの返信（`queued_for: burst`）も `reply_to` を持つのでここに入る。
    """
    from .burst_queue import is_queued
    fm = front_matter or {}
    if is_queued(fm):
        return True
    if fm.get("reply_to") is not None and str(fm["reply_to"]).strip():
        return True
    return queuefile.reply_to_file_of(fm) is not None


def _parse_hhmm(value: str) -> datetime.time:
    h, m = value.split(":")
    return datetime.time(int(h), int(m))


def quiet_end(now: datetime.datetime, quiet_hours) -> datetime.datetime:
    """静かな時間帯の中の `now` から、明ける時刻（次の `quiet_hours[1]`・6.2.0 の次の時刻）。"""
    end = _parse_hhmm(quiet_hours[1])
    at = now.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if at <= now:
        at += datetime.timedelta(days=1)
    return at


def in_quiet_hours(now: datetime.datetime, quiet_hours) -> bool:
    """`quiet_hours: [start, end]`。start > end なら日をまたぐ（例 22:00〜07:00）。

    `null`（None）または空配列は「静かな時間帯を設けない」の意味（設計 §3.6:
    頻度・時刻・本数は編集の判断であって基盤の礼儀ではない。台帳の `0`・`null`
    で外せる）。この場合は常に False を返す（=いつでも出してよい）。
    """
    if not quiet_hours:
        return False
    start = _parse_hhmm(quiet_hours[0])
    end = _parse_hhmm(quiet_hours[1])
    cur = datetime.time(now.hour, now.minute)
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end


def recent_posted_texts(files, *, account_name: str, media: str,
                         now: datetime.datetime, days: int = 30) -> set:
    """同一アカウントで直近 `days` 日に投稿済み（status: posted）の本文集合（§3.5）。"""
    out = set()
    cutoff = now - datetime.timedelta(days=days)
    for qf in files:
        if qf.malformed:
            continue
        fm = qf.front_matter
        if fm.get("account") != account_name or fm.get("status") != "posted":
            continue
        posted_at_raw = fm.get("posted_at")
        if not posted_at_raw:
            continue
        try:
            posted_at = queuefile.parse_publish_at(posted_at_raw)
        except ValueError:
            continue
        if posted_at < cutoff:
            continue
        section = queuefile.extract_section(qf.body, media, allow_empty=bool(fm.get("media") or fm.get("attachments")))
        if section:
            out.add(section.strip())
    if any(queuefile.is_not_utf8(qf) for qf in files):
        # 出したあとに読めなくなった原稿の本文は見えない。同じ本文を 2 度出さないよう、出した記録でも見る。
        from . import accounts, sent as sent_mod
        for row in sent_mod.records(accounts.state_dir_for(account_name)):
            at = sent_mod._parse_sent_at(row.get("sent_at"))
            text = row.get("text")
            if at is not None and at >= cutoff and isinstance(text, str) and text.strip():
                forms = [text]
                url = row.get("article_url")
                if isinstance(url, str) and url:
                    # 告知は `{article_url}` を 1 つ埋めて出す。原稿のままの本文とも照らす（同じ URL を手書きした本文も
                    # あるので、どの出現が埋めた所でも当たるように 1 か所ずつ戻す）。
                    from . import announce
                    at_url = text.find(url)
                    while at_url >= 0:
                        forms.append(text[:at_url] + announce.PLACEHOLDER + text[at_url + len(url):])
                        at_url = text.find(url, at_url + 1)
                out.update(form.strip() for form in forms)
                # Bluesky・Mastodon は topic のタグを末尾の行に足して出す。足す前の本文とも照らす
                # （記録に topic は無いので、末尾の 1 行がタグ 1 つならそれを外した形も重複と見る＝出さない側に倒す）。
                out.update(bare for bare in (tags_mod.without_appended(media, form) for form in forms) if bare)
    return out


def select_one(files, *, account_name: str, account_cfg: dict,
                now: datetime.datetime, last_post_at: datetime.datetime | None,
                recent_texts: set, bypass_pace: bool = False, pool=None) -> SelectResult:
    """§3.3 の 11 条件。`bypass_pace=True` は `--now`（静かな時間帯・最短間隔だけ無視。
    承認 gate は無視しない・§3.7）。

    `pool` は `reply_to_file` の指した原稿を探す一覧（省略時は `files`）。
    `core._throw_locked()` は dry-run で一度選んだ原稿を候補から外すが、指した
    原稿の探し先からは外さない（外すと「指した原稿が無い」に化ける）。

    段を 2 つに割り、順序を固定する（外部レビュー第 3 巡 P2）:

    1. **妥当性**（`_validate_all()`）: 時刻に一切依存しない。**全ファイルについて
       必ず計算する**。型外・account 違い・post_id あり・status 違い・
       approval_stale・節が無い・文字数超過・トピック不正・重複本文・publish_at
       が壊れている、のどれかに当たれば、ここで理由付きで落とす（`needs_review`・
       `rejections` は時刻に関係なく確定する）。
    2. **出せるか**（`_apply_timing_gate()`）: 1 を通った候補にだけ、publish_at が
       未来か・静かな時間帯か・最短間隔内か・`stale_days` を超えているか、という
       「いま出すか」の関門を適用する。診断（1）には一切影響しない。

    以前は 1 段目のループの中に `publish_at > now` の `continue` が混ざっていて、
    未来に予約された承認は**妥当性検査（approval_stale 等）に一度も届かずに**
    落ちていた。承認後に本文を書き換えても、publish_at が未来である間は
    `approval_stale` が見えない——board の実行時刻によって「見える／見えない」が
    変わる事故だった（外部レビュー第 3 巡 P2）。段を分けて順序を固定することで、
    diagnostics が時刻の関門より先に必ず走るようにする。

    **1 の前に時刻を見る条件を足さないこと。** 1 段目（`_validate_all()`）に
    `now` を渡していないのは事故ではない——渡せば「時刻を見る条件」を書ける
    余地ができてしまい、同じ穴がまた開く。時刻に関わる判定は必ず 2 段目
    （`_apply_timing_gate()`）に書く。
    """
    from . import hatena_entry
    if hatena_entry.is_hatena(account_cfg):
        # はてなブログの配信原稿（設計 4.0 S1 §6.5）: `thth-hatena-entry-1` で照合する枝。
        validated, rejections, type_mismatch, needs_review = _validate_hatena(
            files, account_name=account_name, account_cfg=account_cfg)
    else:
        validated, rejections, type_mismatch, needs_review = _validate_all(
            files, account_name=account_name, account_cfg=account_cfg,
            recent_texts=recent_texts, pool=pool)

    if not validated:
        return SelectResult(None, rejections, type_mismatch, needs_review)

    return _apply_timing_gate(
        validated, rejections=rejections, type_mismatch=type_mismatch,
        needs_review=needs_review, account_cfg=account_cfg, now=now,
        last_post_at=last_post_at, bypass_pace=bypass_pace, account_name=account_name)


def _validate_hatena(files, *, account_name: str, account_cfg: dict):
    """はてなの口座の妥当性検査（設計 4.0 S1 §6.5 の照合まで）。時刻は見ない（`_validate_all` と同じ規律）。

    `approved_kind: hatena_entry` の原稿だけを `compute_hatena_entry_sha` で照合する
    （記事から変換し直した本文・口座の台帳の blog_id・配信の台帳の entry_id／readback_sha）。
    承認のあとに記事・口座の blog_id・台帳を変えれば `approval_stale`。配信の台帳の状態が
    合わない（conflict・unknown など）ものは `delivery_state_<状態>` で要確認に積む。
    """
    from . import hatena_entry
    rejections: list[Rejection] = []
    type_mismatch: list = []
    needs_review: list = []
    validated = []
    for qf in files:
        fm = qf.front_matter
        path = qf.path
        if fm.get("post_id"):
            rejections.append(Rejection(path, "post_id_present"))
            continue
        if qf.malformed:
            type_mismatch.append(path)
            continue
        if fm.get("account") != account_name:
            rejections.append(Rejection(path, "account_mismatch"))
            continue
        if fm.get("status") != "approved":
            rejections.append(Rejection(path, _not_approved_reason(qf, account_name)))
            continue
        publish_at_raw = fm.get("publish_at")
        try:
            if not publish_at_raw or "+09:00" not in publish_at_raw:
                raise ValueError
            publish_at = queuefile.parse_publish_at(publish_at_raw)
        except ValueError:
            type_mismatch.append(path)
            needs_review.append(path)
            rejections.append(Rejection(path, "publish_at_invalid"))
            continue
        # 4.5.6: 出さない期限の形（時刻に依らない誤りだけ。過ぎたかは 2 段目）。
        not_after_problem = queuefile.not_after_problem(fm)
        if not_after_problem is not None:
            rejections.append(Rejection(path, not_after_problem))
            needs_review.append(path)
            continue
        reason, _material = hatena_entry.select_problem(qf, account_cfg, account_name)
        if reason is not None:
            rejections.append(Rejection(path, reason))
            needs_review.append(path)
            continue
        if not qf.verified:
            rejections.append(Rejection(path, "unverified_content"))
            needs_review.append(path)
            continue
        validated.append((qf, publish_at, None, None))
    return validated, rejections, type_mismatch, needs_review


def _validate_all(files, *, account_name: str, account_cfg: dict, recent_texts: set,
                  pool=None):
    """妥当性検査（時刻に一切依存しない・全ファイルについて必ず計算する）。

    `now` を引数に取らない。ここに時刻を見る条件を足すと、1 段目で候補が
    落ちて 2 段目（時刻の関門）に届かなくなる——それが今回の穴の形そのもの
    なので、この関数のシグネチャで物理的に塞ぐ。

    **`approved` なのに内容起因で落ちたものは、理由が何であれ `needs_review` に
    積む**（外部レビュー第 4 巡 P2）。以前は `approval_stale` と
    `publish_at_invalid` だけを積んでいたので、条件が重なると board から診断が
    消えた——「8 日前の承認済み」と「同じ本文を昨日投稿済み」が重なると、
    `duplicate_text` で先に落ちて `stale`（要確認）まで届かず、board は
    `approved_waiting: 1`・要確認 0 件、つまり**何も問題が無いように見えた**。
    条件の並び順が board の見え方を変えてしまう形そのものを潰す: 承認済みなのに
    出ないものは、落ちた理由に関係なく必ず人に見える。**時間が経てば解決する
    理由（`future`・`quiet_hours`・`min_interval`）だけが要確認に積まれない**
    （それらは 2 段目・`_apply_timing_gate()` にある）。

    戻り値: `(validated, rejections, type_mismatch, needs_review)`。
    `validated` は `(qf, publish_at, section, resolution)` のリスト（publish_at は
    まだ「未来かどうか」を判定していない・型として妥当なだけ。`resolution` は
    `reply_to_file` を解決したときだけ `{"file", "post_id"}`・それ以外は None）。
    """
    pool = files if pool is None else pool
    rejections: list[Rejection] = []
    type_mismatch: list = []
    needs_review: list = []
    validated = []

    media = account_cfg["media"]
    hashtags_allowed = bool(account_cfg.get("hashtags", True))
    autoset_data = None  # オートセットの置いた控え（初めて要るときに 1 回だけ読む）

    for qf in files:
        fm = qf.front_matter
        path = qf.path

        # 1. post_id が入っている → 落とす（status より先に見る）
        if fm.get("post_id"):
            rejections.append(Rejection(path, "post_id_present"))
            continue

        # 2. thth: が無い・front-matter が壊れている → 型外（失敗に数えない）
        if qf.malformed:
            type_mismatch.append(path)
            continue

        # 3. account が対象と違う
        if fm.get("account") != account_name:
            rejections.append(Rejection(path, "account_mismatch"))
            continue

        # 4. status != approved
        if fm.get("status") != "approved":
            rejections.append(Rejection(path, _not_approved_reason(qf, account_name)))
            continue

        # 5. publish_at の型（+09:00 無し／壊れた文字列）。「未来かどうか」は
        # ここでは見ない（時刻の関門は 2 段目・`_apply_timing_gate()`）。
        # `rejections` にも積む（`type_mismatch`・`needs_review` だけだと board が
        # 「なぜ要確認か」を機械可読な理由付きで拾えない・外部レビュー再レビュー C）。
        # 5'. オートセット（6.2.0・`publish_by`）: 時刻は THTH が置いた控え（`autoset.json`）から取る（下の 9c）。
        # 書き方の誤り（publish_at と両方・日付の形・gap_days）と口座の誤り（はてな・揺らぎがオフ）はここで言う。
        # 出し切りを過ぎたかは時刻に依るので 2 段目（`_timing_gate()`）。
        is_autoset = autoset_mod.touches(fm)
        if is_autoset:
            autoset_problem = autoset_mod.static_problem(fm) or autoset_mod.account_problem(account_cfg)
            if autoset_problem is not None:
                rejections.append(Rejection(path, autoset_problem))
                needs_review.append(path)
                continue
            publish_at = None
        else:
            publish_at_raw = fm.get("publish_at")
            if not publish_at_raw or "+09:00" not in publish_at_raw:
                type_mismatch.append(path)
                needs_review.append(path)  # approved なのに型外
                rejections.append(Rejection(path, "publish_at_invalid"))
                continue
            try:
                publish_at = queuefile.parse_publish_at(publish_at_raw)
            except ValueError:
                type_mismatch.append(path)
                needs_review.append(path)
                rejections.append(Rejection(path, "publish_at_invalid"))
                continue

        # 5b. 出さない期限（`not_after`・4.5.6）の形と、publish_at より前でないか。時刻に依らない
        # 誤りだけをここで言う（**過ぎたかどうかは 2 段目**・`_apply_timing_gate()`）。
        not_after_problem = queuefile.not_after_problem(fm)
        if not_after_problem is not None:
            rejections.append(Rejection(path, not_after_problem))
            needs_review.append(path)
            continue

        # 5c. 緊急の札（`urgent:`・10/30）が真偽値でない。lint も断るが、承認のあとで書き換えた原稿を
        # 黙って「札なし」として扱わない（人に見せる）。
        urgent_problem = queuefile.urgent_problem(fm)
        if urgent_problem is not None:
            rejections.append(Rejection(path, urgent_problem))
            needs_review.append(path)
            continue

        # 6. 媒体の節が無い／文字数超過
        section = queuefile.extract_section(qf.body, media, allow_empty=bool(fm.get("media") or fm.get("attachments")))
        if section is None:
            rejections.append(Rejection(path, "no_section"))
            needs_review.append(path)
            continue

        # 6b. 承認を「見た本文」に結び付ける（外部レビュー §1・受け入れ 1〜4）。
        # `status: approved` だけでは、承認したあとに本文・account・reply_to・
        # topic・publish_at を書き換えても検知できない。approved_sha が無い・
        # いまの内容と食い違う場合は「承認が古い」として落とし、needs_review にも
        # 入れる（黙って出さない・黙って通さない）。post_id を書く THTH 自身の
        # 書き戻し（status: posted にする）はこの検査より前（条件 1）で候補から
        # 落ちているので、ここで詰まることはない。**publish_at が未来でもここまで
        # 必ず届く**（時刻の関門より前・外部レビュー第 3 巡 P2）。
        # 任意項目（`location_id`・`share_to_instagram`・設計 v2 §4.3）も指紋に
        # 入る——承認したあとに場所や共有を足す・変えると、ここで落ちる。
        from . import media as media_mod
        try:
            manifest = media_mod.manifest_for(fm, account_cfg)
        except media_mod.MediaError as exc:
            rejections.append(Rejection(path, "approval_stale" if fm.get('approved_sha') else str(exc)))
            needs_review.append(path)
            continue
        approved_sha = fm.get("approved_sha")
        # はてなの配信原稿の承認（`approved_kind`・設計 4.0 S1 §6.5）は SNS の指紋では照合しない。
        # SNS の口座の原稿に書いてあれば承認が古い（別の種類の承認を流用させない）。
        if fm.get("approved_kind"):
            rejections.append(Rejection(path, "approval_stale"))
            needs_review.append(path)
            continue
        if is_autoset:
            # オートセットの指紋（`thth-autoset-1`）。置いた時刻は入らない——置き直しても approval_stale にならない。
            expected_sha = approval_mod.compute_autoset_sha(
                section=approval_mod.effective_section(section, account_cfg, fm.get("topic")), account=account_name,
                reply_to=approval_mod.reply_to_for_fingerprint(fm), topic=fm.get("topic"),
                media_manifest=manifest, **approval_mod.autoset_fields(fm), **approval_mod.publish_options(fm))
        else:
            expected_sha = approval_mod.compute_approved_sha(
                section=approval_mod.effective_section(section, account_cfg, fm.get("topic")), account=account_name,
                reply_to=approval_mod.reply_to_for_fingerprint(fm),
                topic=fm.get("topic"), publish_at=publish_at,
                media_manifest=manifest, **approval_mod.publish_options(fm))
        if not approved_sha or approved_sha != expected_sha:
            rejections.append(Rejection(path, "approval_stale"))
            needs_review.append(path)
            continue

        from . import media_delivery
        media_error=media_delivery.error_for(account_cfg,manifest)
        if media_error:
            rejections.append(Rejection(path, media_error))
            needs_review.append(path)
            continue

        # 6c-2. 本文に制御文字が混じっていれば公開しない（セキュリティ監査
        # 2026-09-16・B-2「連投指紋の境界の曖昧さ」）。承認時（`thth approve` →
        # `lint`）に混ざっていなくても、承認後の改竄で本文に紛れ込むことがある
        # ——承認と本文が一致するかを見る 6b のすぐ後、公開直前にもう一度見る。
        # ハッシュの定義（`compute_approved_sha()`）は変えない。
        control = queuefile.find_control_char(section)
        if control is not None:
            pos, cp = control
            rejections.append(Rejection(path, f"control_char(位置{pos}・U+{cp:04X})"))
            needs_review.append(path)
            continue

        # 6d. Instagram 共有は台帳に `instagram_linked: true` が要る（v2.1-B）。
        # lint も断るが、**承認のあとで台帳から外した**ときは lint を通らない
        # ——公開の側を変える指示を、台帳の前提が消えたまま出さない。
        if (approval_mod.is_true(fm.get("share_to_instagram"))
                and not approval_mod.is_true(account_cfg.get("instagram_linked"))):
            rejections.append(Rejection(path, "instagram_not_linked"))
            needs_review.append(path)
            continue

        # 6e. X のコミュニティ（3.19.0）。lint と同じ門（X だけ・数字の形・返信と同時に
        # 使わない）——承認のあとで台帳の媒体が変わった・lint を通さずに書いた原稿を出さない。
        from . import lint as lint_mod
        if lint_mod.community_id_errors(fm, account_cfg):
            rejections.append(Rejection(path, "community_id_invalid"))
            needs_review.append(path)
            continue

        # 6c. 読んだ中身が、同期を確認した commit の中身と一致するか（外部レビュー
        # 第 4 巡 P1・`core.list_queue_files()` が `writeback.matches_synced_commit()`
        # で立てる）。`sync_repo()` が確かめるのは **commit の一致**であって、
        # **これから読むファイルの一致**ではない——remote で承認を撤回して正常に
        # pull できたあと（`HEAD == @{u}` も成立）でも、作業ツリーに撤回前の
        # 承認済みファイルが残っていれば、それが選ばれて公開される（実際に再現した）。
        # 復元された古いファイルは `approved_sha` が自分の中身と整合しているので
        # 6b では捕まらない。未 commit・staged・追跡外・無視・HEAD に無い、の
        # どれであっても同じ理由で落とす。**何も消さない**——候補から外して
        # board に出すだけ。
        #
        # 6b（承認の古さ）より **後** に置くのは、承認したあとに手元で書き換えた
        # 場合に「承認が古い」という具体的な理由のほうを出したいから（どちらも
        # 落とすことに変わりはなく、要確認にも必ず積まれる）。
        if not qf.verified:
            rejections.append(Rejection(path, "unverified_content"))
            needs_review.append(path)
            continue

        # **上限は媒体の既定を台帳で上書きできる**（設計 v2 §4.2「台帳と登録」）。
        # Mastodon はインスタンスごとに上限が違うので、`MEDIA_LIMITS` の既定
        # （mastodon 500）を account ごとに `char_limit` で差し替える。
        limit = queuefile.limit_for(media, account_cfg)
        # **数え方も媒体ごと**（`limit_for()` と対・引継ぎ 2026-09-15 §3-D）。
        # Bluesky の 300 は grapheme——Threads の数え方で測ると、絵文字の多い
        # 本文が「超えている」と落ちていた。
        topic = queuefile.normalize_topic(fm.get("topic"))
        # 4.0 S4 §9.2: `{article_url}` は公開した URL（まだなら仮の URL）に置き換えて数える。
        from . import announce
        effective = tags_mod.prepared(media, announce.counted_text(section, fm, account_cfg), topic,
                                      hashtags=hashtags_allowed)
        n = queuefile.count_for(media, effective)
        if n > limit:
            rejections.append(Rejection(path, f"too_long({n})"))
            needs_review.append(path)
            continue

        # 7. hashtags: false なのに `#` 語がある
        if not hashtags_allowed and queuefile.has_hashtag(section):
            rejections.append(Rejection(path, "hashtag"))
            needs_review.append(path)
            continue

        # 7b. topic（`topic_tag`）が検査に落ちる（T2c・設計 §2.2・masaru 裁定
        # 2026-09-09: 全アカウントで使う）。省略・空はスキップ（許す）。条件 6・7 と
        # 同じ流儀: 切り詰めない・勝手に外さない。落として理由を runs に残す
        # （core._is_error_reason() が `topic_` 始まりを実エラーとして拾う）。
        #
        # **topic を持たない媒体では検査しない**（設計 v2 §4.2）。1 つの queue
        # ファイルを Threads と Bluesky の 2 account が拾う形（設計 v1 §8-16）で、
        # Threads 用に書いた `topic` が Bluesky 側で `topic_too_long` を出すと、
        # **同じ原稿が媒体によって落ちる**。**topic を使う媒体だけが検査する**
        # ——使わない媒体は黙って無視する（`base.Post.topic` の但し書きと同じ）。
        if "topic" in adapters_mod.capabilities_for(media):
            topic = queuefile.normalize_topic(fm.get("topic"))
            if topic is not None:
                topic_err = queuefile.topic_error(topic)
                if topic_err is not None:
                    rejections.append(Rejection(path, topic_err))
                    needs_review.append(path)
                    continue

        tag_issues = [e for e in tags_mod.errors(media, section, topic, account_cfg)
                      if not e.startswith("warning:")]
        if tag_issues:
            rejections.append(Rejection(path, tag_issues[0]))
            needs_review.append(path)
            continue

        # 8. 直近 30 日の投稿済み本文と完全一致
        if section.strip() in recent_texts:
            rejections.append(Rejection(path, "duplicate_text"))
            needs_review.append(path)
            continue

        # 9. reply_to_file（設計 3.2.0 §2）。**解決できない候補は 1 文字も出さない**
        # ——`reply_to` 無しで送る（root に落とす）分岐はここにも core にも無い。
        # 待ち（`waiting_for`）も要確認に積む（名前と待ち先が board に出る・§2）。
        # 指した原稿の front-matter だけで決まり時刻に依存しないのでこの段に置く。
        # 本文・指紋などの直せる誤りを先に言うため、この段の最後に置く。
        resolution = None
        reply = resolve_reply_to_file(qf, account_name=account_name, pool=pool)
        if reply is not None:
            if reply.reason is not None:
                rejections.append(Rejection(path, reply.reason))
                needs_review.append(path)
                continue
            resolution = {"file": reply.name, "post_id": reply.post_id}

        # 9b. 告知（4.0 S4 §9.4）。結ぶ記事が `published` になるまで待つ（`waiting_for`・held に数えない）。
        # conflict・deleted・無い・読めないは held（`announces_unresolved`）。解決したら置き換える URL を持つ。
        from . import announce
        told = announce.resolve(fm, account_cfg)
        if told is not None:
            if told.reason is not None:
                rejections.append(Rejection(path, told.reason))
                needs_review.append(path)
                continue
            if announce.too_long_after_fill(section, told.url, account_cfg, fm.get("topic")):
                # 仮の URL で数えて通った本文が、本物の URL では上限を越える（監査 低-4）。held で人に見せる。
                rejections.append(Rejection(path, announce.unresolved(announce.TOO_LONG_AFTER_FILL)))
                needs_review.append(path)
                continue
            resolution = dict(resolution or {}, announces=told.delivery, article_url=told.url,
                              article=told.article)

        # 9c. オートセットの置いた時刻（控え `state/<口座>/autoset.json` の、承認の指紋が同じ行）。置いていなければ
        # `autoset.Unplaced` を時刻の代わりに渡す（2 段目が出し切りを先に見てから、置いていない／置き切れないを言う）。
        if is_autoset:
            if autoset_data is None:
                autoset_data = autoset_mod.load(account_name)
            publish_at = autoset_mod.placement(autoset_data, qf)

        validated.append((qf, publish_at, section, resolution))

    return validated, rejections, type_mismatch, needs_review


def _apply_timing_gate(validated, *, rejections: list, type_mismatch: list,
                        needs_review: list, account_cfg: dict,
                        now: datetime.datetime,
                        last_post_at: datetime.datetime | None,
                        bypass_pace: bool, account_name: str | None = None) -> SelectResult:
    """「いま出せるか」だけを決める（診断にはもう影響しない）。

    `_validate_all()` を通った候補（`validated`）にだけ適用する。ここで落ちても
    `needs_review`／`rejections` には（`stale` と `not_after_passed` を除いて）積まない——妥当性の
    診断は 1 段目で確定済みで、ここは純粋にタイミングの話だから。
    """
    next_at, next_why = _next_time(validated, account_cfg=account_cfg, now=now, last_post_at=last_post_at,
                                   bypass_pace=bypass_pace, account_name=account_name)
    result = _timing_gate(validated, rejections=rejections, type_mismatch=type_mismatch,
                          needs_review=needs_review, account_cfg=account_cfg, now=now,
                          last_post_at=last_post_at, bypass_pace=bypass_pace, account_name=account_name)
    if result.chosen is not None:
        next_at, next_why = now, "due"
    result.next_at, result.next_why = next_at, next_why
    return result


def _due_at(qf, publish_at, *, account_cfg, bypass_pace, account_name):
    """出す目安（秒つき・`post_jitter.due_at`）。`--now` は `publish_at` そのもの。"""
    if bypass_pace:
        return publish_at
    return post_jitter.due_at(
        qf.path, publish_at, account_name=account_name or qf.front_matter.get("account") or "",
        account_cfg=account_cfg, front_matter=qf.front_matter)


def _next_time(validated, *, account_cfg, now, last_post_at, bypass_pace, account_name):
    """妥当性を通った候補のうち、一番早く出せる時刻とその理由（6.2.0）。無ければ `(None, None)`。

    候補ごとに: 出す目安（時刻前）→ 夜なら明ける時刻（緊急の札は越える）→ 投稿なら前の投稿 + 最短の間隔
    → それがまた夜なら明ける時刻。`not_after` を過ぎた物と `stale` は人の手が要るので数えない。
    """
    from . import hatena_entry
    stale_days = account_cfg.get("stale_days", 7)
    quiet = account_cfg.get("quiet_hours")
    honors_urgent = not hatena_entry.is_hatena(account_cfg)
    best = (None, None)
    for qf, publish_at, _section, _resolution in validated:
        if queuefile.not_after_blocks(qf.front_matter, now):
            continue
        if autoset_mod.is_autoset(qf.front_matter):
            # オートセット: 出し切りを過ぎた・置いていない分は起こさない（置くのは口座の回の全件の見直し）。
            if (isinstance(publish_at, autoset_mod.Unplaced)
                    or autoset_mod.deadline_passed(qf.front_matter, account_cfg, now)):
                continue
        elif now - publish_at > datetime.timedelta(days=stale_days):
            continue
        due = _due_at(qf, publish_at, account_cfg=account_cfg, bypass_pace=bypass_pace,
                      account_name=account_name)
        at, why = (due, "future") if due > now else (now, "due")
        urgent = honors_urgent and queuefile.is_urgent(qf.front_matter)
        for _ in range(2):
            if not bypass_pace and not urgent and quiet and in_quiet_hours(at, quiet):
                at, why = quiet_end(at, quiet), "quiet_hours"
            if not bypass_pace and last_post_at is not None and not is_reply(qf.front_matter):
                until = last_post_at + datetime.timedelta(hours=account_cfg.get("min_interval_hours") or 0)
                if until > at:
                    at, why = until, "min_interval"
                    continue
            break
        if best[0] is None or at < best[0]:
            best = (at, why)
    return best


def _timing_gate(validated, *, rejections: list, type_mismatch: list,
                 needs_review: list, account_cfg: dict,
                 now: datetime.datetime,
                 last_post_at: datetime.datetime | None,
                 bypass_pace: bool, account_name: str | None = None) -> SelectResult:
    stale_days = account_cfg.get("stale_days", 7)
    survivors = []

    for qf, publish_at, section, resolution in validated:
        # 8c. 出さない期限（`not_after`・4.5.6）を過ぎた → もう出さない。原稿は書き換えない（approved の
        # まま）。`stale` と同じく要確認に積み、held（`not_after_passed`）として board・morning・通知に出す。
        # 口座は止めない（この候補を外すだけで、ほかの原稿は下の関門へ進む）。
        if queuefile.not_after_blocks(qf.front_matter, now):
            rejections.append(Rejection(qf.path, queuefile.NOT_AFTER_PASSED))
            needs_review.append(qf.path)
            continue

        # 8d. オートセット（6.2.0）: 出し切り（出し切り日の夜の始まり）を過ぎた → もう出さない（masaru 12/1
        # 「出さないでOK」）。承認済みのまま要確認に積み、held（`autoset_deadline_passed`）として board・morning に出す。
        # 口座は止めない。置いていない（`autoset_unplaced`・口座の回が置く）・置き切れなかった（`autoset_tight`・
        # 要確認）はここで言う（出し切りを先に見るので、過ぎた分は過ぎたと言う）。`stale` の数えは掛けない。
        is_autoset = autoset_mod.is_autoset(qf.front_matter)
        if is_autoset:
            if autoset_mod.deadline_passed(qf.front_matter, account_cfg, now):
                rejections.append(Rejection(qf.path, autoset_mod.DEADLINE_PASSED))
                needs_review.append(qf.path)
                continue
            if isinstance(publish_at, autoset_mod.Unplaced):
                if publish_at.overflow:
                    rejections.append(Rejection(qf.path, autoset_mod.TIGHT))
                    needs_review.append(qf.path)
                else:
                    rejections.append(Rejection(qf.path, autoset_mod.UNPLACED))
                continue

        # 9. 出す目安の時刻が未来 → 出せる時刻ではない（診断には影響しない）。目安は `publish_at` に
        # 口座の `post_jitter_minutes` のずれを足した時刻（12/1・`thth/post_jitter.py`）。幅が無い口座・はてな・
        # burst の順番待ちは `publish_at` そのもの。`publish_at` も承認の照合も書き換えない。`--now`（bypass_pace）
        # は揺らしも外す（手で今すぐ試す道）。下の `stale` と `not_after` は `publish_at` のまま。
        due_at = _due_at(qf, publish_at, account_cfg=account_cfg, bypass_pace=bypass_pace,
                         account_name=account_name)
        if due_at > now:
            rejections.append(Rejection(qf.path, "future"))
            continue

        # 10. publish_at から stale_days 超 → 時刻に依存するのでここに置くが、
        # 要確認としては出す（現行どおり）。
        if not is_autoset and now - publish_at > datetime.timedelta(days=stale_days):
            rejections.append(Rejection(qf.path, "stale"))
            needs_review.append(qf.path)
            continue

        survivors.append((qf, publish_at, section, resolution))

    if not survivors:
        return SelectResult(None, rejections, type_mismatch, needs_review)

    # 11. 静かな時間帯 → 妥当性を通った候補（survivors）を落とす（出せる時刻
    # ではない、というだけ。妥当性の診断はすでに確定しているので変えない）。
    # **緊急の札（`urgent: true`・10/30 masaru）の付いた原稿だけは残す**——越えるのは静かな
    # 時間帯だけで、下の最短間隔（12）も、core の本数・停止の印も今までどおり掛かる。札は承認の
    # 指紋に入っているので（`approval._OPTION_ORDER`）、ここに届く札は承認した札。はてなの配信
    # 原稿は指紋が別（札を含まない）なので札を見ない。
    crossed_quiet = False
    if not bypass_pace and in_quiet_hours(now, account_cfg["quiet_hours"]):
        from . import hatena_entry
        honors_urgent = not hatena_entry.is_hatena(account_cfg)
        urgent = [item for item in survivors
                  if honors_urgent and queuefile.is_urgent(item[0].front_matter)]
        for qf, *_rest in survivors:
            if not (honors_urgent and queuefile.is_urgent(qf.front_matter)):
                rejections.append(Rejection(qf.path, "quiet_hours"))
        if not urgent:
            return SelectResult(None, rejections, type_mismatch, needs_review)
        survivors = urgent
        crossed_quiet = True

    # 12. 前回投稿から min_interval_hours 未満 → 同じく妥当性を通った候補を全部落とす
    if not bypass_pace and last_post_at is not None:
        min_interval = datetime.timedelta(hours=account_cfg["min_interval_hours"])
        if now - last_post_at < min_interval:
            # 返信（`reply_to`・`reply_to_file`・3.25.0 の順番待ち `queued_for: burst` を含む）には掛けない——
            # 返信には最短間隔を掛けない裁定 (a) を timer にも（4.3・設計「返信の扱い（4.3）」の 2）。
            # 投稿は今までどおり全部落とす。
            waiting = [item for item in survivors if is_reply(item[0].front_matter)]
            for qf, *_rest in survivors:
                if not is_reply(qf.front_matter):
                    rejections.append(Rejection(qf.path, "min_interval"))
            if not waiting:
                return SelectResult(None, rejections, type_mismatch, needs_review)
            survivors = waiting

    survivors.sort(key=lambda t: (t[1], os.path.basename(t[0].path)))
    chosen_qf, _chosen_publish_at, chosen_section, chosen_resolution = survivors[0]
    return SelectResult(chosen_qf, rejections, type_mismatch, needs_review,
                        section=chosen_section, resolution=chosen_resolution,
                        crossed_quiet_hours=crossed_quiet)
