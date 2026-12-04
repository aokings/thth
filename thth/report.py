"""`thth queue` / `thth board`（発注 §3・受け入れ 4）。CLI と MCP の両方から呼ばれる。"""
from __future__ import annotations

import datetime
import os
import re

from . import accounts as accounts_mod
from . import approve_pending as approve_pending_mod
from . import bundle as bundle_mod
from . import collect as collect_mod
from . import core
from . import inflight as inflight_mod
from . import healthcheck as healthcheck_mod
from . import incident as incident_mod
from . import lock as lock_mod
from . import maintain as maintain_mod
from . import post_gate as post_gate_mod
from . import queue_unreadable as queue_unreadable_mod
from . import recent_gone as recent_gone_mod
from . import selfupdate as selfupdate_mod
from . import sent as sent_mod
from . import writeback as writeback_mod
from . import jst
from . import queuefile
from . import select as select_mod

STATUS_KEYS = ("draft", "approved", "posted", "withdrawn")


def _next_via_select_one(files, *, account_name: str, account_cfg: dict, now):
    """「次に出るのは何か・いつか」を `select.select_one()` に寄せて計算する
    （食い違い 7 の裁定・2026-09-09。以前は別ロジックで、同じ答えを 2 か所で
    計算するとずれるため一本化した）。**いま出せるか**（静かな時間帯・最短間隔・
    文字数・重複等）まで込みで判定する。選ばれなかった候補の理由
    （`quiet_hours`・`min_interval`・`future` 等）も併記して返す（他アカウントの
    ファイル由来の `account_mismatch` はノイズなので除く）。
    """
    last_at = core.last_post_at(files, account_name)
    recent_texts = select_mod.recent_posted_texts(
        files, account_name=account_name, media=account_cfg["media"], now=now)
    result = select_mod.select_one(
        files, account_name=account_name, account_cfg=account_cfg,
        now=now, last_post_at=last_at, recent_texts=recent_texts)

    next_file = None
    next_at = None
    next_topic = None
    if result.chosen is not None:
        next_file = os.path.basename(result.chosen.path)
        publish_at_raw = result.chosen.front_matter.get("publish_at")
        try:
            next_at = queuefile.parse_publish_at(publish_at_raw).isoformat()
        except (TypeError, ValueError):
            next_at = None
        next_topic = queuefile.normalize_topic(result.chosen.front_matter.get("topic"))

    # **いま出せるものが無くても「次に出るもの」を答える**（kopicha セッション指摘
    # 2026-09-10: 承認済み 28 本があっても `next_file` が常に null だった）。
    # `select_one()` は「**いま**出すもの」を選ぶので、予定時刻がまだ来ていない
    # ものは `future` で落ちる。だが人が「次に出るもの」と言うときに知りたいのは
    # **待機列の先頭**のほう。`future` で落ちたものは妥当性検査を通っている
    # （＝あとは時刻が来るだけ）ので、その中で publish_at が最も早いものを返す。
    if next_file is None:
        waiting = []
        future_paths = {rej.file for rej in result.rejections if rej.reason == "future"}
        for qf in files:
            if qf.path not in future_paths:
                continue
            try:
                at = queuefile.parse_publish_at(qf.front_matter.get("publish_at"))
            except (TypeError, ValueError):
                continue
            waiting.append((at, qf))
        if waiting:
            waiting.sort(key=lambda t: (t[0], os.path.basename(t[1].path)))
            at, qf = waiting[0]
            next_file = os.path.basename(qf.path)
            next_at = at.isoformat()
            next_topic = queuefile.normalize_topic(qf.front_matter.get("topic"))

    # `future`（＝時刻を待っているだけ）は理由として並べない。28 本の `future` に
    # 埋もれて `approval_stale` や `overdue` が見えなくなる（同指摘）。
    rejections = [
        {"file": os.path.basename(rej.file), "reason": rej.reason}
        for rej in result.rejections
        if rej.reason not in ("account_mismatch", "future")
    ]
    return next_file, next_at, next_topic, rejections


def queue_summary(account_name: str | None, now=None) -> dict:
    """draft/approved/posted/型外 を数え、次に出るものと時刻を返す（アカウント別）。

    `now` はテスト用の時刻注入（省略時は `jst.now_jst()`）。
    """
    names = [account_name] if account_name else accounts_mod.list_account_names()
    out: dict = {}
    for name in names:
        try:
            account_cfg = accounts_mod.load_account(name)
        except accounts_mod.AccountError as e:
            out[name] = {"error": str(e)}
            continue
        # 同期を伴わない読み手の照合先（外部レビュー第 5 巡 P2）。
        has_queue_repo = accounts_mod.repo_state(account_cfg) != accounts_mod.REPO_NONE
        files = (core.list_queue_files(
            account_cfg, tree_sha=writeback_mod.upstream_sha(account_cfg.get("repo_dir")))
            if has_queue_repo else [])
        counts = {k: 0 for k in STATUS_KEYS}
        type_mismatch = 0
        bundles = 0
        # 緊急の札（`urgent: true`・10/30）の付いた承認済みでまだ出ていない原稿（静かな時間帯でも出る）。
        urgent_files = []
        for qf in files:
            fm = qf.front_matter
            if qf.malformed:
                # 読める連投（`thth: 2`）は型外に数えない（報告 2026-09-25）。
                b = bundle_mod.readable_from_queuefile(qf)
                if b is None:
                    type_mismatch += 1
                    continue
                fm = b.front_matter
                if fm.get("account") != name:
                    continue
                bundles += 1
            elif fm.get("account") != name:
                continue
            status = fm.get("status")
            if status in counts:
                counts[status] += 1
            if (not qf.malformed and status == "approved" and not fm.get("post_id")
                    and queuefile.is_urgent(fm)):
                urgent_files.append(os.path.basename(qf.path))
        now_val = now if now is not None else jst.now_jst()
        next_file, next_at, next_topic, next_rejections = _next_via_select_one(
            files, account_name=name, account_cfg=account_cfg, now=now_val)
        # reply_to_file の指した原稿が出るのを待っている承認済み（設計 3.2.0 §2）。
        waiting_reply = sum(1 for rej in next_rejections
                            if select_mod.waiting_target(rej["reason"]))
        out[name] = {
            # list_queue_files と同じ場所を示す。空の queue でも新しい原稿の
            # 置き場を発見できるよう、次のファイルの有無に依存させない。
            "repo_dir": os.path.abspath(account_cfg["repo_dir"]) if has_queue_repo else None,
            "queue_dir": (os.path.abspath(os.path.join(
                account_cfg["repo_dir"], account_cfg["queue_dir"])) if has_queue_repo else None),
            "counts": counts,
            "type_mismatch": type_mismatch,
            "bundles": bundles,
            "next_file": next_file,
            "next_publish_at": next_at,
            "next_topic": next_topic,
            "next_rejections": next_rejections,
            "waiting_reply": waiting_reply,
            "urgent": sorted(urgent_files),
            # 承認していない原稿を、確定待ち（1 段目が済み確定が残る）と未依頼に分ける
            # （設計 3.7.0 §B3）。draft の数（counts）の内訳。
            "approval": approve_pending_mod.summary(approve_pending_mod.split(
                name, account_cfg, files, now_val)),
        }
    return out


# 指定した時刻をこれだけ過ぎても出ていなければ board に出す（masaru 受け入れ
# 条件 2026-09-10）。timer の刻みは 10 分なので、1 時間は「明らかにおかしい」。
OVERDUE_HOURS = 1.0


def _overdue_from(qf, publish_at, name: str, account_cfg: dict):
    """時刻超過を数え始める時刻（揺らぎの目安が予定より後なら目安から・監査 6.1.1 の軽い 7）。"""
    from . import post_jitter
    return max(publish_at, post_jitter.estimate(qf.path, publish_at, account_name=name, account_cfg=account_cfg,
                                                front_matter=qf.front_matter))


def _needs_review_detail(files, *, account_name: str, account_cfg: dict, now,
                         held_out: list | None = None) -> list:
    """`select.select_one()` が拾った要確認（`approval_stale`・`stale`・`approved`
    なのに型外）を、board 向けにファイル名と理由の対で返す（外部レビュー再レビュー C）。

    board はいままで `approved_waiting: 1` としか出さず、「承認して待っている」の
    正常系と「承認が古くて（approval_stale）永久に出ない」の異常系を区別できなかった
    （黙って失敗する形）。`select_one()` は元々 `needs_review`（パスの一覧）と
    `rejections`（パスと理由の一覧）の両方を返しているので、ここで突き合わせるだけで
    board にも同じ情報を出せる。
    """
    last_at = core.last_post_at(files, account_name)
    recent_texts = select_mod.recent_posted_texts(
        files, account_name=account_name, media=account_cfg["media"], now=now)
    result = select_mod.select_one(
        files, account_name=account_name, account_cfg=account_cfg,
        now=now, last_post_at=last_at, recent_texts=recent_texts)
    reason_by_path = {rej.file: rej.reason for rej in result.rejections}
    out = [
        {"file": os.path.basename(path), "reason": reason_by_path.get(path, "needs_review")}
        for path in result.needs_review
    ]
    if held_out is not None:
        # 承認済みなのに出られない原稿（設計 3.3.0 A1）。同じ select の結果から。
        held_out.extend(select_mod.held_items(result, files, now))
    seen = set(result.needs_review)

    # **指定した時刻を過ぎたのに出ていないもの**（masaru 受け入れ条件 2026-09-10:
    # 「複数本数の投稿の日時指定が出来て…ればそれでOK」）。
    #
    # select の「いま出せるか」の関門（`quiet_hours`・`min_interval`・`max_per_run`・
    # timer が止まっている）は、**時間が経てば解決する**という理由で要確認に積んで
    # いない。それは正しいが、**時間が経っても解決しなかった場合に誰も気づかない**。
    # 指定した時刻は masaru の明示の指示なので、1 時間を過ぎても出ていなければ
    # 理由を添えて board に出す（理由が判らなければ `overdue`＝timer が止まって
    # いる・実行そのものが無い、など）。
    #
    # **reply_to_file の待ちは時刻超過に数えない**（設計 3.2.0 §2）。待っている
    # 原稿は select が要確認（`reply_to_unresolved: waiting_for <名前>`）に積んで
    # いるので、上の `seen` に入っていてここへは来ない。
    for qf in files:
        if qf.path in seen or qf.malformed:
            continue
        fm = qf.front_matter
        if (fm.get("account") != account_name or fm.get("status") != "approved"
                or fm.get("post_id")):
            continue
        raw = fm.get("publish_at")
        if not raw:
            continue
        try:
            publish_at = queuefile.parse_publish_at(raw)
        except ValueError:
            continue
        if now - _overdue_from(qf, publish_at, account_name, account_cfg) <= datetime.timedelta(hours=OVERDUE_HOURS):
            continue
        # **select が選ぶはずのものでも外さない。** board は投稿しないので、
        # 「次の実行で出るはず」は保証ではない。1 時間以上遅れているなら、その
        # 「はず」が 6 回以上外れているということ（timer の刻みは 10 分）。
        if reason_by_path.get(qf.path):
            reason = reason_by_path[qf.path]
        elif not account_cfg.get("production"):
            # いちばん多い理由をそのまま名指しする（台帳が本番になっていない）。
            reason = "rehearsal"
        else:
            reason = "overdue"
        out.append({"file": os.path.basename(qf.path), "reason": reason})
        seen.add(qf.path)
    return out


def waiting_items(needs_review: list) -> list:
    """要確認のうち reply_to_file の待ちだけを `{file, waiting_for}` で（設計 3.2.0 §2）。"""
    out = []
    for item in needs_review:
        target = select_mod.waiting_target(item.get("reason"))
        if target is not None:
            out.append({"file": item["file"], "waiting_for": target})
    return out


def schedule(account_name: str | None = None, *, now=None, days: int | None = None,
             stale: bool = False) -> list:
    """日付順に「いつ・何が出るか」を並べる（asmon 関東セッション指摘 2026-09-10）。

    > queue は future が 47 行並ぶだけで、日付順に時刻・トピック・書き出しを通しで
    > 見る手段がありません。

    読むだけ。`days` を渡すとその日数ぶんに絞る。`status` が `approved` のものと
    `draft` のものを両方出す——**連載を組むときに見たいのは「承認済みだけ」では
    なく「これから出る予定の全体」**だから。承認されていないものは `status` 欄で
    区別できる。
    """
    now = now if now is not None else jst.now_jst()
    names = [account_name] if account_name else accounts_mod.list_account_names()
    rows = []
    for name in names:
        try:
            account_cfg = accounts_mod.load_account(name)
        except accounts_mod.AccountError:
            continue
        rows.extend(_schedule_rows(name, account_cfg, now=now, days=days, stale=stale))
    rows.sort(key=lambda r: (r["publish_at"], r["account"], r["file"]))
    return rows


def _post_at_estimate(qf, publish_at, name: str, account_cfg: dict) -> str | None:
    """schedule の行の「出す目安」（`publish_at` と違うときだけ ISO の文字列・12/1）。"""
    from . import post_jitter
    at = post_jitter.estimate(qf.path, publish_at, account_name=name, account_cfg=account_cfg,
                              front_matter=qf.front_matter)
    return at.isoformat() if at != publish_at else None


def _approval_stale_paths(files, name: str, account_cfg: dict, *, now) -> set:
    """承認済みなのに select が `approval_stale` で落とす原稿のパス（読むだけ・承認済みが無ければ数えない）。

    妥当性の段は時刻を見ないので、publish_at が未来の原稿でもここで分かる。
    """
    if not any(qf.front_matter.get("status") == "approved" and not qf.malformed for qf in files):
        return set()
    try:
        result = select_mod.select_one(
            files, account_name=name, account_cfg=account_cfg, now=now,
            last_post_at=core.last_post_at(files, name),
            recent_texts=select_mod.recent_posted_texts(
                files, account_name=name, media=account_cfg["media"], now=now))
    except Exception:  # noqa: BLE001 — 一覧は読むだけ。数えられなければ今までどおり「済」と出す。
        return set()
    return {rej.file for rej in result.rejections if rej.reason == "approval_stale"}


def _schedule_rows(name: str, account_cfg: dict, *, now, days: int | None = None, stale: bool = False) -> list:
    """1 口座ぶんの `schedule()` の行（並べ替えない）。`unapproved_soon()` も同じ行を使う。

    `stale=True` のときだけ、行に `approval_stale` を足す（口座ごとに select を 1 回回すので、人が見る
    `thth schedule` と遠くの schedule だけ。board・止める操作の下見（ロックの中）の行の形と重さは変えない）。
    """
    files = core.list_queue_files(
        account_cfg, tree_sha=writeback_mod.upstream_sha(account_cfg.get("repo_dir")))
    media = account_cfg["media"]
    repo_dir = accounts_mod.resolved_repo_dir(account_cfg)
    rows = []
    # 6.2.0: オートセット（`publish_by`）の原稿の時刻（置いた控え・下書きは読むたびの見込み）。無ければ空。
    from . import autoset as autoset_mod
    auto_times = (autoset_mod.schedule_times(name, account_cfg, files, now=now)
                  if any(autoset_mod.is_autoset(qf.front_matter) for qf in files) else {})
    # 12/4（運用 第12 #11428）: 承認のあとに中身が変わった原稿を「済」と見せない。判定は queue と同じ select。
    stale_paths = _approval_stale_paths(files, name, account_cfg, now=now) if stale else None
    for qf in files:
        fm = qf.front_matter
        if qf.malformed or fm.get("account") != name or fm.get("post_id"):
            continue
        if fm.get("status") not in ("draft", "approved"):
            continue
        raw = fm.get("publish_at")
        auto = auto_times.get(qf.path)
        if auto is not None and not raw:
            if auto["at"] is None:
                continue  # 置き切れない（board の stuck・要確認に出る）
            raw = auto["at"].isoformat()
        if not raw:
            continue
        try:
            publish_at = queuefile.parse_publish_at(raw)
        except ValueError:
            continue
        if publish_at.tzinfo is None:
            # 時差の無い publish_at は select が `publish_at_invalid` で要確認に出す。ここで比べると
            # TypeError で一覧ごと落ちる（board に unapproved_soon を足して見つけた・11/06）。
            continue
        if days is not None and publish_at > now + datetime.timedelta(days=days):
            continue
        section = queuefile.extract_section(qf.body, media) or ""
        head = section.strip().split("\n", 1)[0]
        # reply_to_file（設計 3.2.0 §2）: 解決できていなければその理由（静的）。
        # 待ちの行は時刻超過に数えない（`morning._overdue_rows()`）。
        reply = select_mod.resolve_reply_to_file(qf, account_name=name, pool=files)
        # 4.5.6: 出さない期限。過ぎたもの（`expired`）は承認済みでも出ない（held・時刻超過とは別）。
        try:
            not_after = queuefile.parse_not_after(fm)
        except ValueError:
            not_after = None
        rows.append({
            "account": name,
            "file": os.path.basename(qf.path),
            "publish_at": publish_at.isoformat(),
            "status": fm.get("status"),
            "topic": queuefile.normalize_topic(fm.get("topic")),
            "reply_to": fm.get("reply_to") or None,
            "reply_to_file": reply.name if reply is not None else None,
            "reply_to_unresolved": reply.reason if reply is not None else None,
            "waiting_for": select_mod.waiting_target(reply.reason) if reply is not None else None,
            "past": publish_at <= now,
            "head": head[:60],
            # burst の順番待ちに並べた返信（3.25.0）。無ければ None。
            "queued_for": fm.get("queued_for") or None,
            "not_after": not_after.isoformat() if not_after is not None else None,
            # 読めない期限は「過ぎた」と言わない（select が not_after_invalid で要確認に出す）。
            "expired": not_after is not None and now > not_after,
            # 10/30: 緊急の札（静かな時間帯だけ越えて timer が出す）。
            "urgent": queuefile.is_urgent(fm),
            # 12/1: 出す目安（`publish_at` に口座の `post_jitter_minutes` のずれを足した時刻）。`publish_at` と
            # 同じなら None（揺らさない口座・夜・はてな・burst の順番待ち）。timer はこの時刻を過ぎた次の回で出す。
            "post_at_estimate": _post_at_estimate(qf, publish_at, name, account_cfg),
            # 11/06: repo の中の相対パス（hub が原稿を名指しする・足すだけ）。
            "path": (approve_pending_mod.rel_path(qf.path, repo_dir).replace(os.sep, "/")
                     if repo_dir else os.path.basename(qf.path)),
            # 11/25: `thth hold` で止めた期限（JST の日・その日の終わりまで）と理由。止めていなければ None。
            # 期限を過ぎても記録は見せる（数えの上で止めているかは `is_held()`）。
            "held_until": fm.get("held_until") or None,
            "held_reason": fm.get("held_reason") or None,
            # 12/4: 承認済みでも、承認のあとに中身が変わって出ない（select の `approval_stale`）。
            **({"approval_stale": qf.path in stale_paths} if stale_paths is not None else {}),
            # 6.2.0: オートセットで置いた行（`publish_at` は置いた時刻・見込みなら `placed_at` は None）。
            # 時刻つきの原稿には鍵ごと無い（今の読み手の形を変えない）。
            **({"autoset": {"from": auto["from"], "by": auto["by"],
                            "placed_at": auto["at"].isoformat() if auto["kind"] == "placed" else None,
                            "projected": auto["kind"] == "projected", "replaced": auto["replaced"]}}
               if auto is not None else {}),
        })
    return rows


# ---- 未承認で時刻が近い原稿（11/06・依頼 運用→開発「未承認で時刻が近い原稿を機械で知らせる」）----
#
# kopicha-threads の draft 6 本が未承認のまま publish_at を過ぎ、誰も気づかなかった（11/4〜11/5）。
# board（hub が読む）と `thth schedule --unapproved` が**同じ判定**で数える。判定は
# `is_unapproved_soon()` の 1 か所だけ。

UNAPPROVED_WINDOW = "-3d,+24h"
_WINDOW_RE = re.compile(r"-(\d{1,4})([dh]),\+(\d{1,4})([dh])\Z")


def parse_window(text: str) -> tuple:
    """`-3d,+24h` の形を `(過去へ, 先へ)` の timedelta の組に。形が違えば `ValueError`。"""
    match = _WINDOW_RE.match(text or "")
    if not match:
        raise ValueError(f"窓の形が違います: {text!r}（例 -3d,+24h。-Nd か -Nh、+Nd か +Nh）")
    def span(num, unit):
        return datetime.timedelta(days=int(num)) if unit == "d" else datetime.timedelta(hours=int(num))
    return span(match.group(1), match.group(2)), span(match.group(3), match.group(4))


def held_until_date(value):
    """`held_until`（`YYYY-MM-DD`）を日付に。形が違えば None（止めていないと見る・数えに戻す）。"""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        return None


def is_held(row: dict, *, now) -> bool:
    """`thth hold` で止めていて、期限の内か（11/25・判定はここだけ）。

    期限はその日の終わり（JST）まで。過ぎたら（読めない期限も）止めていないと見て、未承認の数えに戻す。
    """
    until = held_until_date(row.get("held_until"))
    if until is None:
        return False
    return jst.to_jst(now).date() <= until


def _open_draft(row: dict) -> bool:
    return row.get("status") == "draft" and not row.get("expired")


def _hold_end(row: dict):
    """止めの期限の終わり（期限の日の翌日 0:00 JST）。止めの記録が無い・読めなければ None。"""
    until = held_until_date(row.get("held_until"))
    if until is None:
        return None
    return datetime.datetime.combine(until + datetime.timedelta(days=1), datetime.time(0, 0), tzinfo=jst.JST)


def is_held_soon(row: dict, *, now, window: tuple | None = None) -> bool:
    """`thth hold` で止めていて期限の内の draft（board の `held_soon` に数える）。

    **窓で切らない**（監査 5.31.0 L3）: 止めている間は publish_at が窓の外（3 日より前・24 時間より先）でも
    出す。止めていなければ未承認に上がっていたはずの物が、止めたまま黙って窓を抜けないように。
    """
    return _open_draft(row) and is_held(row, now=now)


def is_unapproved_soon(row: dict, *, now, window: tuple) -> bool:
    """`schedule()` の 1 行が「未承認で時刻が近い」か（判定はここだけ）。

    - 実効の status が `draft`（承認の台帳を重ねたあと。取り消し済みは draft・閉じた
      `withdrawn` と承認済みは入らない）
    - post_id が無い（`schedule()` が除いている）
    - publish_at が 今-過去へ 〜 今+先へ（両端を含む）
    - 出さない期限（not_after）を過ぎていない
    - `thth hold` で止めていて期限の内なら入らない（11/25・`held_soon` に数える）
    - **止めの期限が切れた原稿は、窓の基準を publish_at と期限の終わりの遅いほうにする**（監査 5.31.0 L3）。
      期限が切れてから「過去へ」の間（既定 3 日）は、publish_at が古くても未承認に数える
    """
    if not _open_draft(row) or is_held(row, now=now):
        return False
    try:
        anchor = datetime.datetime.fromisoformat(row["publish_at"])
    except (KeyError, TypeError, ValueError):
        return False
    end = _hold_end(row)
    if end is not None and end > anchor:
        anchor = end
    before, after = window
    return now - before <= anchor <= now + after


def unapproved_soon(account_name: str | None = None, *, now=None,
                    window_text: str = UNAPPROVED_WINDOW) -> dict:
    """口座ごとの `{"count", "first_at", "window", "paths", "rows"}`、数えられなければ `{"cannot_say": 理由}`。

    `rows` は `thth schedule --unapproved` が使う（board には出さない）。
    """
    from . import approval_ledger
    window = parse_window(window_text)
    # naive な now は UTC とみなす（`jst.to_jst` の決まり。publish_at は aware なので比べられるように）。
    now = jst.to_jst(now) if now is not None else jst.now_jst()
    names = [account_name] if account_name else accounts_mod.list_account_names()
    out = {}
    for name in names:
        out[name] = _unapproved_one(name, now=now, window=window, window_text=window_text,
                                    ledger=approval_ledger)
    return out


def _unapproved_one(name, *, now, window, window_text, ledger) -> dict:
    try:
        account_cfg = accounts_mod.load_account(name)
    except accounts_mod.AccountStopped as exc:
        from .stop_observation import reason
        return {"cannot_say": reason(exc)}
    except accounts_mod.AccountError as exc:
        return {"cannot_say": f"account_unreadable: {exc}"}
    # 予約投稿を使わない口座（`scheduled: false`・同席専用）は timer が原稿を出さないので、
    # 「未承認のまま時刻が来る」が起きない。repo の置き場が名だけでも数えられないとは言わない
    # （11/09 運用 #7293: headlesson-threads が毎回「数えられません」と出ていた）。
    state = accounts_mod.repo_state(account_cfg)
    if account_cfg.get("scheduled", True) is False:
        rows = []
    elif state == accounts_mod.REPO_BROKEN:
        return {"cannot_say": "repo_unavailable: 原稿の repo が読めません"}
    elif state == accounts_mod.REPO_NONE:
        rows = []  # 原稿の置き場を持たない口座（承認を待つ原稿が無い）
    else:
        # 台帳が読めないと、閉じた（withdrawn）・取り消した原稿を見分けられない。
        trouble = ledger.problem(name)
        if trouble:
            return {"cannot_say": f"approval_ledger_unreadable: {trouble}"}
        try:
            rows = _schedule_rows(name, account_cfg, now=now)
        except (OSError, ValueError, KeyError) as exc:
            return {"cannot_say": f"queue_unreadable: {exc.__class__.__name__}"}
    order = lambda r: (r["publish_at"], r["file"])  # noqa: E731
    hits = sorted((row for row in rows if is_unapproved_soon(row, now=now, window=window)), key=order)
    held = sorted((row for row in rows if is_held_soon(row, now=now, window=window)), key=order)
    return {"count": len(hits), "first_at": hits[0]["publish_at"] if hits else None,
            "window": window_text, "paths": [row["path"] for row in hits], "rows": hits,
            "held_rows": held}


def board_unapproved_cell(cell: dict) -> dict:
    """board に出す形（hub と約束した形・`rows` を外す）。"""
    if "cannot_say" in cell:
        return {"cannot_say": cell["cannot_say"]}
    return {k: cell[k] for k in ("count", "first_at", "window", "paths")}


def board_held_cell(cell: dict) -> dict:
    """board の `held_soon`（11/25・hub と決めた形）: `{"count", "until_min", "items": [{"path", "until", "reason"}]}`。

    `thth hold` で止めていて期限の内の draft（`is_held_soon()`・窓で切らない）。
    `unapproved_soon` の count には入らない（足すと止める前の数）。`until_min` は一番早い期限（無ければ None）。
    数えられなければ `unapproved_soon` と同じ `{"cannot_say": 理由}`。
    """
    if "cannot_say" in cell:
        return {"cannot_say": cell["cannot_say"]}
    rows = cell.get("held_rows") or []
    items = [{"path": row["path"], "until": row["held_until"], "reason": row.get("held_reason") or ""}
             for row in rows]
    return {"count": len(items), "until_min": min((i["until"] for i in items), default=None),
            "items": items}


def _thread_rows(account_name: str) -> list:
    """その account の**終わっていないスレッド連投**（読むだけ）。"""
    from . import threadrun as threadrun_mod
    out = []
    for row in threadrun_mod.open_runs(account_name):
        summary = threadrun_mod.summary(row)
        summary["stopped"] = threadrun_mod.is_stopped(row)
        summary["stop_reason"] = row.get("stop_reason")
        summary["unresolved_detail"] = [
            {"index": p["index"], "container_id": p.get("container_id"),
             "text_sha256": p.get("text_sha256"), "reply_to": p.get("reply_to"),
             "note": p.get("note"), "last_ok": p.get("last_ok")}
            for p in row["posts"]
            if p["state"] in (threadrun_mod.REQUESTED, threadrun_mod.UNRESOLVED)]
        summary["started_at"] = row.get("started_at")
        out.append(summary)
    return out


def _signature_state(check) -> str:
    """配布参照の署名を**確かめた結果**（監査 2 回目・P2-4）。

    `off`（確かめていない）／`verified`（確かめる設定で、署名では止まっていない）
    ／`unverified`（確かめられず、**取り込んでいない**）。

    **「確かめる設定か」と「確かめられたか」は別物。** 前は前者だけを見ていたので、
    `THTH_REQUIRE_SIGNED_RELEASE=1` で署名が確かめられずに配布を見送った回でも、
    board は「署名: 確認」と出していた——**いちばん人を呼ばなければならない回に、
    いちばん安心な語が出ていた。**
    """
    if not selfupdate_mod.require_signed_release():
        return "off"
    error = str((check or {}).get("error") or "")
    if check and not check.get("ok") and selfupdate_mod.SIGNATURE_ERROR in error:
        # **「無い」と「合わない」を言い分ける**（2.14.0 §5）。古い記録（理由の
        # 尾が無いもの）は従来どおり「確認できず」に倒す——読めない記録を
        # 「不正」と言い切らない。
        if error.endswith(selfupdate_mod.SIGNATURE_MISSING):
            return "missing"
        if error.endswith(selfupdate_mod.SIGNATURE_INVALID):
            return "invalid"
        return "unverified"
    return "verified"


def _deliveries_cells(name, account_cfg) -> dict:
    """はてなの口座の配信の数（4.0 S5）: 正本を直した配信・衝突の配信。SNS の口座は空（鍵を足さない）。"""
    from . import deliveries as deliveries_mod, hatena_entry
    if not hatena_entry.is_hatena(account_cfg):
        return {}
    try:
        records, broken = deliveries_mod.list_for(name)
        behind, cannot = [], ["delivery_unreadable"] if broken else []
        for record in records:
            source = hatena_entry.source_status(record, account_cfg)
            if source is not None and source.get("error") and "source_unreadable" not in cannot:
                cannot.append("source_unreadable")
            if source is not None and source.get("behind"):
                behind.append({"delivery": record["delivery"], "article": record.get("article")})
        return {"deliveries_behind_count": len(behind), "deliveries_behind": behind,
                "deliveries_conflict_count": sum(1 for r in records if r["state"] == "conflict"),
                "deliveries_cannot_say": cannot, **_hatena_collect_cells(name), **_bookmark_batch_cell(name)}
    except Exception:  # noqa: BLE001 — 1 つの欄で板を落とさない
        return {"deliveries_behind_count": None, "deliveries_behind": [], "deliveries_conflict_count": None,
                "deliveries_cannot_say": ["deliveries_unreadable"], **_hatena_collect_cells(name),
                **_bookmark_batch_cell(name)}


def _bookmark_batch_cell(name) -> dict:
    """止まったブックマークのまとめ・照合を待つ結果不明（監査 低-6）。無ければ None。読むだけ。"""
    from . import bookmark_batch
    try:
        return {"bookmark_batch": bookmark_batch.attention(name)}
    except Exception:  # noqa: BLE001 — 1 つの欄で板を落とさない
        return {"bookmark_batch": None}


def _hatena_collect_cells(name) -> dict:
    """4.0 S6 §6.1: 最後の反応の採取（runs の `hatena_collect` の行）の時刻と、採れなかったものの数。"""
    from . import hatena_reactions
    try:
        row = hatena_reactions.last_run(name)
    except Exception:  # noqa: BLE001
        row = None
    if row is None:
        return {"hatena_collect_last_at": None, "hatena_collect_errors_n": None}
    error = row.get("error")
    # 項目の数（runs の `n`・監査 低-2）。`n` の無い古い行だけ `error` の区切りで数える。
    n = row.get("n")
    if isinstance(n, int) and not isinstance(n, bool):
        errors_n = n
    else:
        errors_n = 0 if row.get("status") == "ok" or not error else len(str(error).split("・"))
    at = str(row.get("run_id") or "")[len(hatena_reactions.ACTION) + 1:] or None
    return {"hatena_collect_last_at": at, "hatena_collect_errors_n": errors_n}


def _guard_stop_cell(name, account_cfg) -> dict:
    """安全装置の止め（段 4・§7.4）: 止めた行（`rule`）と戻す命令。止まっていなければ鍵を足さない（板の形を変えない）。"""
    from . import guard
    try:
        row = guard.stopped(name)
        scope, who = "account", name
        if row is None and account_cfg.get("principal"):
            from . import principals
            row = principals.stopped(account_cfg["principal"])
            scope, who = "principal", account_cfg["principal"]
    except Exception:  # noqa: BLE001 — 1 つの欄で板を落とさない
        return {}
    if not isinstance(row, dict):
        return {}
    command = (f"thth principal resume {who} --by <名前>" if scope == "principal"
               else f"thth account resume {who} --by <名前>")
    return {"guard_stop": {"scope": scope, "name": who, "reason": row.get("reason"),
                           "rule": row.get("rule") if isinstance(row.get("rule"), str) else None,
                           "stopped_at": row.get("stopped_at"), "resume": command}}


def _publish_hold(name):
    from . import publish_hold
    row = publish_hold.held(name)
    if row is None:
        return None
    return {"reason": row.get("reason"), "held_at": row.get("held_at"),
            "message": publish_hold.message(name, row)}


BOARD_SCHEMA = "thth.board/1"


def board_summary(now=None) -> dict:
    """アカウント・最終投稿・approved 待ち・inflight・型外・要確認の骨（設計 §4.6・
    外部レビュー再レビュー C で `needs_review`／`approval_stale_count` を追加）。"""
    accounts_out = []
    now = now if now is not None else jst.now_jst()
    meta_view, meta_stuck = _meta_watch(now)
    for name in accounts_mod.list_account_names():
        try:
            account_cfg = accounts_mod.load_account(name)
        except accounts_mod.AccountStopped as e:
            from .stop_observation import reason
            code=reason(e)
            accounts_out.append({'account':name,'error':code,'stop_reason':code,'cannot_say':[code],
                                 'unapproved_soon':{'cannot_say':code},'held_soon':{'cannot_say':code}})
            continue
        except accounts_mod.AccountError as e:
            accounts_out.append({"account": name, "error": str(e),
                                 "unapproved_soon": {"cannot_say": f"account_unreadable: {e}"},
                                 "held_soon": {"cannot_say": f"account_unreadable: {e}"}})
            continue
        # 同期を伴わない読み手の照合先（外部レビュー第 5 巡 P2）。
        files = core.list_queue_files(
            account_cfg, tree_sha=writeback_mod.upstream_sha(account_cfg.get("repo_dir")))
        last_at = core.last_post_at(files, name)
        approved_waiting = sum(
            1 for qf in files
            if not qf.malformed and qf.front_matter.get("account") == name
            and qf.front_matter.get("status") == "approved"
            and not qf.front_matter.get("post_id")
        )
        type_mismatch = sum(1 for qf in files if qf.malformed
                            and bundle_mod.readable_from_queuefile(qf) is None)
        state_dir = accounts_mod.state_dir_for(name)
        inflight = inflight_mod.read(state_dir)
        notification_status = healthcheck_mod.read_status(state_dir)
        inflight_diagnostic = (healthcheck_mod.diagnostic(
            name, "fail", state_dir=state_dir) if inflight else None)
        # **取り下げ済み**の数（`thth retract`・設計 v2 §4.3）。queue の
        # front-matter と `sent/` の両方から（同じ post_id は 1 つに数える）。
        retracted_ids = {
            qf.front_matter.get("post_id") for qf in files
            if not qf.malformed and qf.front_matter.get("retracted_at")
            and qf.front_matter.get("post_id")}
        retracted_ids |= {row["post_id"] for row in sent_mod.retracted_records(state_dir)}
        # **いま run が走っているか**（引継ぎ 2026-09-13「小さいもの」）。
        # board は inflight しか見ていなかったので、**「実行中で待っている」と
        # 「止まっている」が同じ顔**だった（inflight が書かれるのは公開の直前
        # だけで、select・同期・書き戻しの間は空）。読み取りだけ——
        # **ロックを試しに取らない**（`AccountLock.holder_pid()` の docstring）。
        running_pid = lock_mod.AccountLock.holder_pid(
            accounts_mod.account_lock_path_for(name))
        # **採取の最中も見える口**（引継ぎ 2026-09-15 §3-D）。`collect` は repo を
        # 持つアカウントでは **repo のロックしか握らない**ので、上の
        # `running_pid`（account のロック）には出ない——10 分ごとの採取が走って
        # いても board は「止まっている」と同じ顔をしていた。
        #
        # **repo のロックは collect 専用ではない**（`approve`・`revoke`・
        # スレッド連投の 1 段も握る）。だから言えるのは「この repo で何かが
        # 走っている」まで。`thth run` は repo と account の両方を握るので、
        # **account のロックも握られていれば run**、repo だけなら採取の側、と
        # 読み分ける（`running` に出ているものは `collecting` から外す）。
        repo_dir_for_lock = account_cfg.get("repo_dir")
        repo_running_pid = None
        if isinstance(repo_dir_for_lock, str) and repo_dir_for_lock:
            repo_running_pid = lock_mod.AccountLock.holder_pid(
                accounts_mod.repo_lock_path_for(repo_dir_for_lock))
        # **同席の様態（`thth send`）で出したものも「最後に出したもの」に数える**
        # （運用の報告 2026-09-13: 実際に 2 媒体へ出したのに board の
        # `last_post` が `(なし)` のままだった）。
        #
        # 原因は `core.last_post_at()` が **queue の front-matter だけ**を見て
        # いること。`send` は queue を通らないので書き戻す front-matter が無く、
        # `state/<account>/sent/<post_id>.json` が唯一の記録になる
        # （`core._send_locked()`）。**出した事実がそこにしか無いなら、board も
        # そこを見るしかない。**
        #
        # **`select` の間合い（`min_interval_hours`）には混ぜない**。あちらが
        # 見る `core.last_post_at()` はそのまま——同席の送信は masaru がその場で
        # 決めるもので、不在の様態の間合いを消費させる筋のものではない。ここは
        # **board の表示だけ**を直す。
        sent_at, sent_row = sent_mod.latest_sent(state_dir)
        last_post_at = last_at
        last_post_source = "queue" if last_at is not None else None
        if sent_at is not None and (last_at is None or sent_at > last_at):
            last_post_at = sent_at
            last_post_source = "sent"
        collected_at = collect_mod.last_collected_at(account_cfg, name)
        inbox_state = collect_mod.read_inbox_state(name)
        held = []
        needs_review = _needs_review_detail(
            files, account_name=name, account_cfg=account_cfg, now=now, held_out=held)
        token_row = maintain_mod.inspect(name, now=now)
        approval_stale_count = sum(1 for item in needs_review if item["reason"] == "approval_stale")
        waiting = waiting_items(needs_review)
        approval = approve_pending_mod.summary(approve_pending_mod.split(name, account_cfg, files, now))
        soon_cell = unapproved_soon(name, now=now)[name]
        # 出て 48 時間の内に媒体から消えた自分の投稿（12/1 #10852・`thth/recent_gone.py`）。読むだけ。
        recent_gone = recent_gone_mod.visible(name, state_dir, now=now, retracted_ids=retracted_ids)
        # 6.1.2: 出す直前の関門（1 日の上限・連投の柵）で待たせている予約。読むだけ。
        gate_held = post_gate_mod.visible(state_dir, now=now)
        accounts_out.append({
            "account": name,
            "project": account_cfg.get("project"),
            "last_post_at": last_post_at.isoformat() if last_post_at else None,
            # **どちらの記録から言っているか**（鍵の追加だけ・意味は変えない）。
            # `"queue"` は書き戻された front-matter（不在の様態）、`"sent"` は
            # `state/<account>/sent/`（同席の様態）、`None` は「出した記録が
            # 無い」。混ぜた 1 つの値だけを出すと、読み手が素性を確かめられない。
            "last_post_source": last_post_source,
            "last_sent_at": sent_at.isoformat() if sent_at else None,
            # **最後に採れたのはいつか**（監査 2 回目・P2-5）。同席専用の
            # アカウントは投稿の timer を持たないので、**採集が止まっていても
            # 画面には何も出なかった**。`None` は「1 度も採っていない」。
            "last_collected_at": (collected_at.isoformat() if collected_at else None),
            # **最後の採取で inbox（言及）がどうだったか**（本番 P1 2026-09-14）。
            # `"permission_missing"` は「トークンに権限が乗っていないので叩いて
            # いない」——失敗ではなく状態。`None` は記録が無い（判らない）。
            # 読むだけ（`collect.read_inbox_state()`・取りに行かない）。
            "inbox_state": inbox_state.get("state") if inbox_state else None,
            "inbox_permission": inbox_state.get("permission") if inbox_state else None,
            "last_sent_post_id": sent_row.get("post_id") if sent_row else None,
            "approved_waiting": approved_waiting,
            "type_mismatch": type_mismatch,
            "retracted_count": len(retracted_ids),
            "inflight": inflight.get("file") if inflight else None,
            # 媒体がアカウント側の断りを返して止めた自動の投稿（3.19.2・`publish_hold`）。
            # 理由の符丁と時刻だけ（無ければ None）。戻すのは `thth account resume`。
            "publish_hold": _publish_hold(name),
            # endpoint は check の秘密なので board は env を読まない。最後の run が
            # 安全な状態ファイルへ残した「設定有無・配送結果」だけを表示する。
            "incident_notifications": incident_mod.summary(account_cfg, state_dir),
            # 今も解けていない止まり（無ければ None・hub が読む）。読むだけ。本物の止まりが先で、
            # 無ければ権限の不使用の見張りの知らせ（`permission_watch`・行に `level` が足してある）。
            # どちらも無ければ、出たばかりの投稿が消えた知らせ（`level: yellow`・止まりではない）。
            # 監査 6.2.0 の軽い 6: stuck は 1 枠なので、重い行を載せ、ほかの行は符丁と 1 文を `what` に添える
            # （hub が読む形・キーと型は変えない・permission_watch の「ほか N 件」と同じ作り）。
            "stuck": _one_stuck(incident_mod.stuck(name, state_dir), meta_stuck.get(name),
                                recent_gone_mod.stuck_row(name, recent_gone),
                                post_gate_mod.stuck_row(name, gate_held),
                                # 6.2.0: オートセットの出し切り日を過ぎた／置き切れない見込み（`level: yellow`・止まりではない）。
                                _autoset_stuck(name, account_cfg, files, now),
                                # UTF-8 でない原稿（その 1 本だけ出さない・`level: yellow`・止まりではない）。
                                queue_unreadable_mod.stuck_row(name, files)),
            # 6.1.2: 関門で待たせている予約（`{"file","reason","next_at","since"}`・止まりではない）。
            "gate_held": gate_held,
            # 6.1.2: 次に用のある時刻の控え（`state/<口座>/next.json`・見回りが読む）。無ければ None。
            "next_wake": _next_wake(name),
            # 出て 48 時間の内に媒体から消えた自分の投稿（記録から 7 日・取り下げの記録があれば出ない）。
            "recent_gone": recent_gone,
            # その知らせを、採取でまた数が読めて外した記録（1 日だけ・`stuck` には入れない・監査 6.3.0 の軽い 4）。
            "recent_back": recent_gone_mod.visible_back(state_dir, now=now, retracted_ids=retracted_ids),
            "inflight_started": (inflight_diagnostic.since
                                  if inflight_diagnostic else None),
            "inflight_reason": (inflight_diagnostic.reason
                                 if inflight_diagnostic else None),
            "inflight_reason_code": (inflight_diagnostic.reason_code
                                      if inflight_diagnostic else None),
            "inflight_next_action": (inflight_diagnostic.next_action
                                      if inflight_diagnostic else None),
            "inflight_next_action_code": (inflight_diagnostic.next_action_code
                                           if inflight_diagnostic else None),
            # hub が `stuck` を読むと宣言した環境（5.12.4）は、死活通知が無くても届く道がある。
            "notification_configured": incident_mod.hub_reads_stuck() or (
                notification_status.get("endpoint_configured")
                if notification_status else None),
            "notification_delivery": (
                notification_status.get("delivery") if notification_status else None),
            "notification_last_attempt_at": (
                notification_status.get("last_attempt_at") if notification_status else None),
            "notification_last_state": (
                notification_status.get("last_state") if notification_status else None),
            "notification_category": (
                notification_status.get("category") if notification_status else None),
            # 指紋の 5 項目のどれが食い違って inflight が残ったか（外部レビュー
            # 第 3 巡・持ち越し項目 C）。`core._throw_chosen()` が
            # `text_mismatch_before_writeback`・`text_mismatch_after_rebase` の
            # ときに inflight へ書く。それ以外（曖昧な失敗等）の inflight では
            # None のまま——board を見た人が「なぜ止まっているか」をファイルを
            # 開かずに区別できるように。
            "inflight_mismatch_fields": inflight.get("mismatch_fields") if inflight else None,
            "needs_review": needs_review,
            "approval_stale_count": approval_stale_count,
            # reply_to_file の待ち（設計 3.2.0 §2・§4）。**時刻超過とは別に数える**
            # ——待っている原稿の名前と待ち先。要確認（needs_review）にも同じ行がある。
            "waiting_reply_count": len(waiting),
            "waiting_items": waiting,
            # 承認済みなのに出られない原稿（設計 3.3.0 A1・A2）。`held_count` は
            # publish_at を過ぎた本数（`thth run` が `held` に数える本数）、
            # `held_upcoming_count` は時刻前（まだ知らせない）の本数。名前は
            # `needs_review` と `thth morning` の `held_items`。
            "held_count": sum(1 for row in held if row["due"]),
            "held_upcoming_count": sum(1 for row in held if not row["due"]),
            "held_reason_code": select_mod.held_reason_code(held),
            # 4.0 S5 §3.4・§5.5: 正本を直したのに更新していない配信と、衝突の配信の数（はてなの口座だけ・
            # 読むだけ・媒体は呼ばない）。読めなければ `deliveries_cannot_say`。足すだけ。
            **_deliveries_cells(name, account_cfg),
            **_guard_stop_cell(name, account_cfg),
            # 承認の確定待ち（設計 3.7.0 §B3）。not_approved を 1 段目が済んだもの
            # （awaiting_confirm）と、まだのもの（not_requested）に分ける。
            "awaiting_confirm_count": approval["awaiting_confirm"],
            "not_requested_count": approval["not_requested"],
            "awaiting_confirm_earliest_publish_at": approval["awaiting_confirm_earliest_publish_at"],
            "confirm_due_count": approval["confirm_due"],
            # repo と upstream の差（設計 3.7.0 §B1・fetch しない）。`thth account` と
            # 同じ `writeback.sync_state()`——`behind_only` は次の run が取り込むもので、
            # account でも「投稿できません」に入れない（食い違わない）。
            "repo_sync": writeback_mod.sync_state(account_cfg.get("repo_dir")),
            # **スレッド連投の進行状態**（独立検収 2026-09-11・P1-1）。
            # 「どこまで出たか」ではなく**確認できた段・要求中の段・未着手の段**
            # を分けて出す。**停止の確認**もここに出る。
            "threads": _thread_rows(name),
            # トークンの状態（`thth maintain` と同じ判定・読むだけで何も更新しない）。
            # 60 日の時限は投稿の可否と無関係に進むので、board に常に出す。
            # 値（access_token）には触れない——残り日数と状態だけ。
            "token_state": token_row["state"],
            "token_remaining_days": token_row["remaining_days"],
            # **「判らない」（null）と「期限を持たない」を混ぜない**
            # （設計 v2 §4.2）。`token_remaining_days: null` だけでは
            # 「読めなかった」と「期限が無い媒体」の区別が付かない。
            "token_no_expiry": bool(token_row.get("no_expiry")),
            # **まだ送れていない採取**（masaru 指示 2026-09-11: 失敗時の通知）。
            # push に失敗すると commit を取り消してファイルに残すので、
            # 未 push の commit は残らない（＝投稿は止まらない）。代わりに
            # **送れていないことに気づく口がここになる**。
            "collect_pending": len(collect_mod.pending_paths(
                account_cfg.get("repo_dir"), account_cfg)),
            # **見つかったときだけ True**。False は「走っていない」の証明では
            # ない（`holder_pid()` の但し書き）。`collect` は repo のロックしか
            # 握らないので、**採取の最中はここに出ない**。
            "running": running_pid is not None,
            "running_pid": running_pid,
            # **repo のロックを誰かが握っているか**。`running` と同じ但し書き
            # （見つかったときだけ True・False は「走っていない」の証明ではない）。
            "repo_running": repo_running_pid is not None,
            "repo_running_pid": repo_running_pid,
            # 未承認（draft）で publish_at が 今-3d〜今+24h の原稿（11/06・hub と約束した形・
            # `{"count","first_at","window","paths"}` か `{"cannot_say": 理由}`）。count は 0 でも出す。
            "unapproved_soon": board_unapproved_cell(soon_cell),
            # 11/25: `thth hold` で理由と期限を付けて止めた分（同じ窓・期限の内）。unapproved_soon の
            # count からは外れている。形は `board_held_cell()`。期限を過ぎたら unapproved_soon に戻る。
            "held_soon": board_held_cell(soon_cell),
        })
    # 「動いているのに古い」を見える形にする（設計 §3.2・2026-09-10 に VM が
    # 4 巡分古いまま 10 分ごとに回っていたのを見つけた）。**取りに行かない**
    # （直前の `thth run` が fetch している）。
    #
    # **board は取りに行かない。だから「いま」を言えない**（外部レビュー F3 残件・
    # P2・2026-09-12）。**保存済みの記録から言えるのは「その時刻に確認した参照との
    # 比較」まで。** 記録が更新も削除もできない状態だと古い `ok: true` が残り、
    # 別プロセスの board が「追いついています」と出していた。**無効化の仕組みを
    # これ以上増やすのではなく、出力契約を変える**（外部レビューの指示）。
    #
    # **鍵の名前も変える**（規約 5）。`behind_release` のままだと、古い読み手が
    # 「remote に対する現在の遅れ」として読み続ける。
    #
    # **比較の基準は「最後に記録できた取得試行のときの配布参照」**（外部レビュー
    # F5・P2）。**表示する SHA と比較する SHA が別物だった**——表示は記録された
    # SHA、比較は**いまの** `origin/release`。記録の更新に失敗すると両者がずれ、
    # **実際は別の commit にいるのに「一致しています」と出た。** 基準を記録側へ
    # 揃えたので、**機械の読み手も同じ基準を確認できるように、その SHA を出す。**
    #
    # ここまでに直した読み違いも残しておく:
    # - `None` は「遅れていない」ではなく**「判らない」**（F2）
    # - `0` は「配ったもので動いている」ではない。**先にいても 0 になる**（F1）
    # **1 枚の画面は、1 組の SHA で作る**（外部レビュー F5 残件・P2・2026-09-12）。
    # 記録と `HEAD` を**ここで 1 度だけ読み**、以後この 2 値だけを使う。数える側で
    # 読み直すと、**その間に自己更新が終わったとき、表示と計数が別の SHA を指す。**
    app = release_summary()
    # **常駐（worker）の版**（設計 3.12.0 §6-1）。release で timer の process は新しくなるが、
    # 常駐は起動したときの版のまま動く。記録した版とディスクの版を並べる（記録が無ければ None）。
    try:
        from . import worker_version
        app["worker"] = worker_version.status()
    except Exception:
        app["worker"] = None
    # 検めに落ちているレーンの鍵（worker が残す・監査 6.0.1 の軽い 1）。記録が無ければ None。
    try:
        from . import worker_version
        # 括りを名指しして読む board（レーンの鍵の通り道は THTH_WS を付ける）は、その括りの行だけ。
        # 名指しの無い board（VM の上の管理者）は全部の括りの行（監査 6.0.2 の危ない 1）。
        named = accounts_mod._WS_CTX.get() or os.environ.get(accounts_mod.WS_ENV)
        app["lane_key_refusals"] = worker_version.lane_refusals(accounts_mod.current_workspace() if named else None)
    except Exception:
        app["lane_key_refusals"] = None
    # **走っているものの一覧**（`--json` の読み手用）。アカウントの実行ロックを
    # 握っているものの名前と、自己更新（`_app.lock`）が走っていれば `"_app"`。
    running = [row["account"] for row in accounts_out if row.get("running")]
    app_pid = lock_mod.AccountLock.holder_pid(accounts_mod.app_lock_path())
    if app_pid is not None:
        running.append("_app")
    # **採取の側**（repo のロックだけを握っているもの）。`running` に出ている
    # ものは除く——`thth run` は両方握るので、二重に数えると「run と collect が
    # 同時に走っている」と読めてしまう。
    collecting = [row["account"] for row in accounts_out
                  if row.get("repo_running") and not row.get("running")]
    # `schema`（4.0 の柱 1）: 出力の約束の版。hub は `accounts[]` の鍵を名前で読んでいる
    # （`account`・`project`・`last_post_at`・`approved_waiting`・`held_count` 等）。足すだけで、
    # 既存の鍵は変えない（`tests/test_v40_contract_json.py` が縛る）。
    return {"schema": BOARD_SCHEMA,
            "accounts": accounts_out, "generated_at": jst.iso(),
            "running": running,
            "collecting": collecting,
            # **どこの台帳を読んで、この一覧を作ったか**（設計 v2 §3・v2-2a）。
            # 「外」と「repo の中（互換）」で並ぶ顔ぶれが変わる。**画面が誰の
            # 台帳を読んだのかを言わないと、移行のさなかに何が正か判らない。**
            "accounts_dir": accounts_mod.accounts_dir_info(),
            "app": app,
            # 権限の不使用の見張りの全体（`permission_watch`・足すだけ）。
            "meta_watch": meta_view,
            # 6.1.2: 最後の毎分の見回り（`thth tick`・`state/_tick/last.json`）。走っていなければ None。
            "tick": _tick_cell()}


def _one_stuck(*rows):
    """stuck の 1 枠: 先の（重い）行を載せ、あとの行は「ほかにも: 符丁（1 文目）」を `what` に添える。無ければ None。

    添えるのは文だけ（キーと型は先の行のまま）。hub は先の行の `level` で鳴らし、人は `what` で隠れた知らせを読める。
    先の行が本物の止まり（`level` が yellow でない）なら今までどおりそのまま（止まりの行の文は変えない・M5 の柵）。"""
    found = [row for row in rows if isinstance(row, dict)]
    if not found:
        return None
    head = found[0]
    if len(found) == 1 or head.get("level") != "yellow" or not isinstance(head.get("what"), str):
        return head
    notes = []
    for row in found[1:]:
        what = row.get("what") if isinstance(row.get("what"), str) else ""
        first = what.split("。", 1)[0]
        notes.append(f"{row.get('code')}（{first}）" if first else str(row.get("code")))
    return {**head, "what": head["what"].rstrip("。") + "。ほかにも: " + "・".join(notes)}


def _autoset_stuck(name, account_cfg, files, now):
    """board の `stuck` のオートセットの行（読むだけ・読めなければ None で board を落とさない）。"""
    from . import autoset as autoset_mod
    if not any(autoset_mod.is_autoset(qf.front_matter) for qf in files):
        return None
    try:
        return autoset_mod.stuck_row(name, account_cfg, files, now=now)
    except Exception:  # noqa: BLE001
        return None


def _next_wake(name):
    """board の `next_wake`: 控えの次の投稿・採取の時刻とわけ。読めなければ None（board を落とさない）。"""
    try:
        from . import wakeplan
        plan = wakeplan.read(name)
    except Exception:  # noqa: BLE001
        return None
    if plan is None:
        return None
    return {"post_at": jst.iso(plan["post_at"]) if plan.get("post_at") else None,
            "post_why": plan.get("post_why"),
            "collect_at": jst.iso(plan["collect_at"]) if plan.get("collect_at") else None,
            "looked_at": jst.iso(plan["looked_at"]) if plan.get("looked_at") else None}


def _tick_cell():
    try:
        from . import tick
        last = tick.last()
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(last, dict):
        return None
    return {k: last.get(k) for k in ("at", "started_at", "woke", "repo_failures") if k in last}


def _meta_watch(now):
    """board の `meta_watch` と、口座ごとの `stuck` の行。読めなければ言えないと言う（board を落とさない）。"""
    from . import permission_watch
    try:
        view = permission_watch.build(now=now)
        return permission_watch.board_cell(view), permission_watch.stuck_rows(view)
    except Exception:  # noqa: BLE001 — 見張りの読みで board を落とさない
        return {"cannot_say": "unavailable"}, {}


def release_summary():
    """One shared cached release observation for board and administrator reports."""
    check = selfupdate_mod.release_check()
    basis = (check or {}).get("release")
    head_sha = selfupdate_mod.head()
    behind = selfupdate_mod.behind_release(base=basis, head_sha=head_sha)
    ahead = selfupdate_mod.ahead_of_release(base=basis, head_sha=head_sha)
    return {"head": head_sha,
                    "release_ref": selfupdate_mod.RELEASE_REF,
                    "release_check": check,
                    "behind_cached_release": behind,
                    "ahead_cached_release": ahead,
                    "comparison_basis": "recorded_release",
                    # **署名を確かめているか**（セキュリティ監査 2026-09-14・P2-5）。
                    # 既定は off（いまの release は無署名なので、無条件に入れると
                    # 次の配布で VM が止まる）。**確かめていないことを黙らない。**
                    "signature_checked": selfupdate_mod.require_signed_release(),
                    # **確かめた結果**（監査 2 回目・P2-4）。`signature_checked` は
                    # 「確かめる設定か」でしかなく、**確かめられなかった回まで
                    # 「署名: 確認」と出していた**。3 値で言い分ける:
                    #   `off`        — 確かめていない（既定）
                    #   `verified`   — 確かめる設定で、最後の取得は署名で止まっていない
                    #   `unverified` — 確かめられず、**取り込んでいない**
                    "signature_state": _signature_state(check),
                    # 確かめた鍵の指紋（公開鍵の指紋・記録に残っていれば）。
                    "signature_key": (check or {}).get("signature_key"),
                    "comparison_ref_sha": basis,
                    # **board は取りに行かないので、常に未確認。**
                    "remote_current_verified": False}
