"""数と返信の収集（T3・T4）— **経過時間で取る**（masaru 裁定 2026-09-10）。

**なぜ経過時間なのか。** 表示回数は積み上がるので、**投稿どうしで「いまの数字」を
比べても意味がない**（古い投稿ほど大きくなるだけ）。比べていいのは**同じ経過時間の
数字**——投稿から 24 時間後の値どうし、のように。

設計 §4.5 は当初「採取は 1 日 1 回でよい」としていた。**取り消す。** 1 日 1 回だと、
07:00 の投稿と 20:00 の投稿で最初の採取時点の経過時間が 13 時間ずれ、そのまま
比べると「時刻の差」ではなく「経過時間の差」を測ってしまう。

**そして、逃すと取り返せない。** Threads の Insights は「読んだ時点の累計」しか
返さない。3 日後に初めて読んでも 24 時間後の値は**永久に復元できない**。差が
いちばん出る初速がそこにあるので、**出た瞬間から取り始める**しかない。

採取の刻み（`AGE_MARKS_HOURS`）を投稿からの経過時間で置き、口座の回（`thth run`）が
「まだ記録していない刻みを跨いだか」だけを見る。6.2.0 から、回は次の刻みの時刻（`next_at`・
`state/<口座>/next.json` の `collect_at`）を控え、毎分の見回り（`thth tick`）がその分に起こす
（「出て 1 時間の数」が 60〜62 分に読まれる・10 分おきの全件の見直しは保険で残す）。跨いでいれば 1 回読んで
1 行足す。**追記のみ・冪等**（同じ刻みを二度書かない）。

指標の対象窓は刻みから ceil(max(AGE_MARKS_HOURS)*1.25/24) 日（現在38日）を導く。
返信は collect_days（既定14日）と独立の REPLY_MARKS_HOURS を守る。
失敗は各窓内で未達刻みを再試行するが、正常時の720h追加は指標だけ1回。

置き場（設計 §4.4・§4.5・利用者 repo）:

- `data/sns/insights/posts/<post_id>.ndjson` — 1 回の採取 1 行
- `data/sns/replies/<post_id>.ndjson` — 1 返信 1 行（`id` で重複除去）
- `data/sns/insights/account/<account>-<YYYY-MM>.ndjson` — 1 日 1 行（前日ぶん）

**取れなかった指標は書かない。** 0 と混ぜると、あとから「0 だったのか取れなかったのか」
が判らなくなる（規約 12: 判らないものを判らないと言う）。

**投稿ごとの台帳の行は、採取時点の所有 account を自分自身に刻む**（外部レビュー
再判定 R3・2026-09-12）。`thth/measured.py` が過去、現在の原稿の account を
過去の所有として使い、原稿の account を書き換えると過去の台帳が黙って移し替え
られる欠陥があった。**過去の行は追記専用なので書き換えない**——`account` を
持たない古い行は「不明」として扱われる（`thth/measured.py` 参照）。
"""
from __future__ import annotations

import dataclasses
import datetime
import json
import math
import os
import re

from . import gitopts
from . import accounts as accounts_mod
from . import core
from .collection_context import followers as followers_context
from . import jst
from . import measured as measured_mod
from . import postid as postid_mod
from . import queuefile
from . import redact as redact_mod
from . import recent_gone as recent_gone_mod
from . import reply_follow as reply_follow_mod
from . import runs as runs_mod
from . import writeback
from .adapters import base as adapter_base

# 投稿からの経過時間の刻み（時間）。**比較の単位はここ。**
# 初速（1h・6h）と、落ち着いたあと（24h・72h・7d）。
AGE_MARKS_HOURS = [1, 6, 24, 72, 168, 720]
# 口座の回のわけ（6.2.0）: 全部（刻み・取り直し・言及・日次・Webhook）／Webhook で届いた分だけ台帳に写す。
MODE_FULL = "full"
MODE_WEBHOOK = "webhook"
MODE_DAILY_AGAIN = "daily_again"   # 口座の日次だけを、台帳にある過去の日まで読み直す（`--daily-again`）
# Replies retain their existing five marks and configurable collection window.
REPLY_MARKS_HOURS = [1, 6, 24, 72, 168]
# Webhook（Meta 計画 段 6）でコメントが届いている口座の巡回の刻み。届いた分は台帳に写るので、
# 巡回は取りこぼしの拾い直しだけ（1 日目と 7 日目）。届かなくなれば（`webhook.live` が偽）元の刻みに戻る。
WEBHOOK_REPLY_MARKS_HOURS = [24, 168]
# 1 回の採取で、Webhook の行の本文を読み直す上限（`webhook_fill`・読めなかった行は次の採取でまた試す）。
WEBHOOK_FILL_MAX = 20
# 1 回の採取で、読み直しに失敗してよい上限（読み直せた数とは別に数える・間隔は `webhook.note_fill_failure`）。
WEBHOOK_FILL_FAILS_MAX = 50

# **媒体が「無い」と答えた投稿の確かめ直しの間**（時間・11/29 kopicha-threads／kopicha-ig／music-research）。
# Meta の HTTP 400・code 100・subcode 33（消えた・期限の切れたストーリーズ・この鍵から見えない）は、
# 10 分後に取り直しても変わらない。毎回叩くと 24 時間で 500 回を越え、「採取は完全ではありません」が
# やり直しても埋まらない物のせいで鳴り続けた。1 回目の後は 24 時間、続けば 3 日・7 日ごとに 1 度だけ
# 確かめる（鍵が一時に見えなかっただけなら、次の確かめで戻る）。5xx・時間切れ・429 は今までどおり次の回。
_GONE_RETRY_HOURS = (24, 72, 168)
# Instagram のストーリーは 24 時間で媒体から消える。sent に `story: true` の印がある投稿は、これを
# 過ぎたら採取しない（11/29 kopicha-ig の 3 本。印の無い古い記録は「無い」の印で外れる）。
STORY_LIFETIME_HOURS = 24
# ストーリーは 24 時間の刻みに届く前に消えるので、数と返信の刻みを 1・6・22 時間にする（監査 6.0.2 の
# 軽い 4。6 時間が最後の数にならないよう、消える前にもう 1 度読む）。22 時間の数は 24 時間の比べには入らない。
# 返信は Webhook で届いている口座では今までの巡回のまま（巡回を減らす決めと逆にしない・監査 6.0.3 の軽い 4）。
STORY_MARKS_HOURS = [1, 6, 22]
GONE_STATE_FILE = "collect_gone.json"
# 確かめ直しの記録を残す長さ（日）。最後の確かめからこれより古い印は落とす（採取の窓より長く）。
_GONE_KEEP_DAYS = 60
# 1 回の一巡で、取りに行った投稿が**みな**新しく「無い」になり、その数がこれ以上なら、投稿が消えたのでなく
# 鍵から口座が見えていない疑いとして `errors` に 1 行積む（監査 6.0.2 の危ない 2・印は付ける）。
# 既知の「無い」（`_UNSURE` の付いていない印）の確かめ直しだけの回は積まない。
_GONE_ALL_MIN = 3
# 1 件も読めなかった回に付いた印の欄。口座が見えていなかったのかもしれないので、確かめ直して「無い」と答えた
# 同じ回に口座の投稿が 1 件でも読めるまで既知と見ない（確かめ直しもみな「無い」なら gone_all を続ける）。
_UNSURE = "unsure"


def forget_gone(state_dir: str, post_id: str, *, now) -> None:
    """媒体が復元した投稿の「無い」の印を落とす（次の採取の回から取りに行く）。"""
    gone = read_gone(state_dir)
    if gone.pop(str(post_id), None) is None:
        return
    failed: list = []
    write_gone(state_dir, gone, now=now, log=failed.append)
    if failed:
        raise OSError(failed[0])


def _is_gone(exc) -> bool:
    """媒体が「その投稿は無い」と答えた失敗か（やり直しても変わらない 400）。

    adapter が `PostGone` にしていればそれ。Threads の `insights()`・`conversation()` は
    `urllib.error.HTTPError` をそのまま上げるので、Graph の本文（code 100・subcode 33）を読む。
    **5xx・429・時間切れ・ほかの 400 は偽**（今までどおり次の回にやり直す）。
    """
    if isinstance(exc, adapter_base.PostGone):
        return True
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 400:
        from .meta import errors as meta_errors
        err = meta_errors.graph_error(exc)
        return err.get("code") == 100 and err.get("error_subcode") == 33
    return False


def gone_state_path(state_dir: str) -> str:
    return os.path.join(state_dir, GONE_STATE_FILE)


def read_gone(state_dir: str, *, log=None) -> dict:
    """`{post_id: {kind: {"first_at", "last_at", "tries", "next_at"}}}`。無い・壊れていれば空。

    壊れていても採取は止めない（空なら 1 回ずつ取りに行って印を付け直すだけ）。
    """
    path = gone_state_path(state_dir)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        if log:
            log(f"「無い」と答えた投稿の記録を読めないので空として扱います: {path}（{e.__class__.__name__}）")
        return {}
    gone = data.get("gone") if isinstance(data, dict) else None
    if not isinstance(gone, dict):
        return {}
    out = {}
    for pid, kinds in gone.items():
        if not isinstance(kinds, dict):
            continue
        rows = {k: dict(v) for k, v in kinds.items() if isinstance(v, dict)}
        if rows:
            out[str(pid)] = rows
    return out


def write_gone(state_dir: str, gone: dict, *, now, log=None) -> None:
    """tmp に書いて置き換え。最後の確かめが `_GONE_KEEP_DAYS` より古い印は落とす。"""
    keep = now - datetime.timedelta(days=_GONE_KEEP_DAYS)
    body = {}
    for pid, kinds in sorted(gone.items()):
        rows = {k: v for k, v in kinds.items()
                if (jst.parse(v.get("last_at")) or now) >= keep}
        if rows:
            body[pid] = rows
    path = gone_state_path(state_dir)
    tmp = path + ".tmp"
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"gone": body}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as e:
        if log:
            log(f"「無い」と答えた投稿の記録を書けませんでした（採取は続けます・次の回も取りに行きます）: "
                f"{path}（{e.__class__.__name__}）")


def gone_waiting(gone: dict, post_id: str, kind: str, now) -> bool:
    """この投稿のこの種類は、まだ確かめ直しの時刻が来ていないか（真なら取りに行かない）。"""
    mark = (gone.get(str(post_id)) or {}).get(kind)
    if not mark:
        return False
    next_at = jst.parse(mark.get("next_at"))
    return next_at is not None and now < next_at


def mark_gone(gone: dict, post_id: str, kind: str, now) -> dict:
    """「無い」と答えた印を付ける（続けば間を延ばす）。付けた印を返す。"""
    kinds = gone.setdefault(str(post_id), {})
    prev = kinds.get(kind) or {}
    raw_tries = prev.get("tries")
    # 数でない（手で触った・半端に壊れた）ときは 0 から（監査 6.0.2 の軽い 1: 例外で一巡を止めない）。
    tries = (raw_tries if isinstance(raw_tries, int) and not isinstance(raw_tries, bool) and raw_tries > 0
             else 0) + 1
    hours = _GONE_RETRY_HOURS[min(tries, len(_GONE_RETRY_HOURS)) - 1]
    mark = {"first_at": prev.get("first_at") or jst.iso(now), "last_at": jst.iso(now),
            "tries": tries, "next_at": jst.iso(now + datetime.timedelta(hours=hours))}
    kinds[kind] = mark
    return mark


def _gone_message(account_name: str, post_id: str, kind: str, mark: dict) -> str:
    """前向きな断り（なぜ・通すには・もっと良く）を 1 行で。"""
    what = {"insights": "数", "conversation": "返信"}.get(kind, kind)
    return (f"{post_id} の{what}は取りに行きません（{mark['next_at']} に 1 度だけ確かめ直します・"
            f"{mark['tries']} 回目）。なぜ: 媒体がこの投稿を「無い」と答えました（消えた・期限の切れた"
            f"ストーリーズ・この鍵から見えない、のどれか）。10 分後に取り直しても変わらないので、採取の失敗に"
            f"数えません。通すには: 投稿がまだ見えるなら何もしなくてよく、次の確かめで戻ります。"
            f"もっと良く: 媒体で消したのなら thth retract {account_name} {post_id} --already-gone で"
            f"記録すると、確かめにも行きません")


def metric_window_days():
    return math.ceil(max(AGE_MARKS_HOURS) * 1.25 / 24)


# 利用者から始まった会話の置き場（設計 v2 §4.2「採集と実測の媒体差」）。
# **WhatsApp の芽**——`inbox` を持つアダプタがあれば、`collect` がここへ追記する。
INBOX_DIR = ("data", "sns", "inbox")


def _git(repo_dir: str, args: list):
    import subprocess
    return subprocess.run(gitopts.git(repo_dir, *args), capture_output=True, text=True)


def _safe_post_id(post_id) -> bool:
    """`post_id` を台帳の鍵として使ってよいか（`thth/postid.py` へ移した判定）。

    **区切り文字はもう弾かない**（T3・2026-09-13）。Bluesky の `post_id` は
    AT URI（`at://…/app.bsky.feed.post/<rkey>`）で `/` を含むので、弾くと
    **Bluesky の投稿が 1 本も採取されない。** パスにするときに encode する
    （`postid.to_filename()`）ので、区切りが効いて外へ出ることは無い。

    **長すぎる `post_id` もここで弾く**（独立監査 1・P3-6・2026-09-13）。
    encode 後のファイル名が上限を越えると `open()` が `OSError` を上げ、
    **1 本の異常で採取が丸ごと落ちていた**（部分的な成功を許す設計に反する）。
    """
    return postid_mod.is_usable(post_id)


def _has_unpushed_commit(repo_dir: str) -> bool:
    """**自分が作った commit が未 push で残っているか。**

    `commit_and_push()` は add／commit／push の失敗を同じ `False` にまとめるので、
    **戻り値だけでは巻き戻してよいか分からない**（add で失敗していれば HEAD は
    動いていない）。**HEAD と upstream を見て決める。**
    """
    r = _git(repo_dir, ["rev-list", "--count", "@{u}..HEAD"])
    if r.returncode != 0:
        return False
    try:
        return int(r.stdout.strip()) > 0
    except ValueError:
        return False


# 採取の置き場が repo の `.gitignore` で無視されているとき（6.2.0・`docs/依頼_music-research_返信の置き場_2026-12-01.md`）。
# 符丁は目録 `thth/refusal_catalog_part_v620.py` に載せる（棚卸し `tools/count_refusals.py` が名の REFUSALS で拾う）。
IGNORED_REFUSALS = ("collect_dir_gitignored",)
IGNORED_CODE = IGNORED_REFUSALS[0]
IGNORED_STATE = "collect_ignored.json"
_DATA_KEYS = ("insights_posts", "insights_account", "replies", "inbox", "engagements")


def _ignored_rels(repo_dir: str, rels: list) -> set:
    """`rels`（repo の中の相対パス）のうち `.gitignore` で無視されている物。見られなければ空（今までどおり送る）。"""
    if not rels:
        return set()
    got = _git(repo_dir, ["check-ignore", "--", *rels])
    if got.returncode not in (0, 1):
        return set()
    return {line.strip() for line in got.stdout.splitlines() if line.strip()}


def allow_target(dirs: list) -> str:
    """許す置き場（`.gitignore` に足す行の行き先）。1 つなら親（`data/sns/replies` → `data/sns`）、
    いくつかなら共通の親（`data/sns/insights/posts`・`data/sns/replies` → `data/sns`）。"""
    clean = [d.strip("/") for d in dirs if d and d.strip("/")]
    if not clean:
        return ""
    if len(clean) == 1:
        return os.path.dirname(clean[0]) or clean[0]
    common = os.path.commonpath(clean).replace(os.sep, "/")
    return common or clean[0].split("/", 1)[0]


def allow_lines(target: str) -> list:
    """`/*` で全部を無視する形の `.gitignore` で、`target`（例 `data/sns`）だけを許す行。

    `data/sns` → `!/data/`・`/data/*`・`!/data/sns/`（途中の置き場のほかの物は無視のまま）。"""
    parts = [p for p in target.strip("/").split("/") if p]
    lines = []
    for i in range(len(parts)):
        prefix = "/".join(parts[:i + 1])
        lines.append(f"!/{prefix}/")
        if i < len(parts) - 1:
            lines.append(f"/{prefix}/*")
    return lines


def ignored_message(account_name: str, dirs: list, rule: str | None) -> str:
    """前向きな断りの 1 行（なぜ・通すには・もっと良く・`docs/原則_前向きな断り.md`）。"""
    target = allow_target(dirs)
    lines = allow_lines(target)
    where = "・".join(dirs)
    return (f"{IGNORED_CODE}: {account_name} の採取の置き場 {where} が repo の .gitignore で無視されているので、"
            "採ったものを repo に載せられません"
            + (f"（当たった行 {rule}）" if rule else "")
            + "。採ったものは repo の作業木に残しました（消していません・投稿は止めていません）。"
            f"通すには: repo の .gitignore に {'  '.join(lines)} の {len(lines)} 行を足して commit・push してください"
            "（次の採取の回が、残っている分をまとめて載せます）。"
            f"もっと良く: 許すのは {target}/ だけにすると、ほかのデータは今までどおり手元に残せます"
            "（台帳の replies_dir は data/sns/replies のままがほかの project と揃います）。"
            "この知らせは置き場が許されるまで繰り返しません")


def _ignored_dirs(repo_dir: str, account_cfg: dict, account_name: str, ignored: set) -> list:
    """無視されたファイルが入っている採取の置き場（repo の中の相対パス）。"""
    dirs = accounts_mod.data_dirs(account_cfg, account_name)
    root = os.path.realpath(repo_dir)
    out = []
    for key in _DATA_KEYS:
        if key not in dirs:
            continue
        rel_dir = os.path.relpath(os.path.realpath(dirs[key]), root).replace(os.sep, "/")
        if rel_dir == os.pardir or rel_dir.startswith(os.pardir + "/"):
            continue
        if any(p == rel_dir or p.startswith(rel_dir + "/") for p in ignored) and rel_dir not in out:
            out.append(rel_dir)
    if not out:
        out = sorted({os.path.dirname(p) or p for p in ignored})
    return out


def _note_ignored(repo_dir: str, account_cfg: dict, account_name: str, ignored: set, *, log) -> None:
    """無視された置き場を 1 回だけ言う（同じ置き場のままなら黙る・`state/<口座>/collect_ignored.json`）。"""
    state_path = os.path.join(accounts_mod.state_dir_for(account_name), IGNORED_STATE)
    if not ignored:
        try:
            os.unlink(state_path)
        except OSError:
            pass
        return
    dirs = _ignored_dirs(repo_dir, account_cfg, account_name, ignored)
    try:
        with open(state_path, encoding="utf-8") as f:
            before = json.load(f).get("dirs")
    except (OSError, ValueError, AttributeError):
        before = None
    # 前に言った置き場の内なら黙る（回ごとに触る置き場が違っても繰り返さない）。新しい置き場が増えたら言い直す。
    if isinstance(before, list) and set(dirs) <= set(before):
        return
    if isinstance(before, list):
        dirs = sorted(set(dirs) | {d for d in before if isinstance(d, str)})
    rule = None
    probe = _git(repo_dir, ["check-ignore", "-v", "--", sorted(ignored)[0]])
    if probe.returncode == 0 and probe.stdout.strip():
        rule = probe.stdout.strip().split("\t", 1)[0]
    log(ignored_message(account_name, dirs, rule))
    try:
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({"dirs": dirs, "since": jst.iso()}, f, ensure_ascii=False)
    except OSError:
        pass  # 控えが書けなければ次の回もまた言う（黙って失うよりよい）


def _undo_local_commit(repo_dir: str) -> bool:
    """直前の commit を取り消して、中身を作業ツリーに戻す（`reset --soft`）。

    **収集は、未 push の commit を一度も残さない**（masaru 裁定 2026-09-11）。

    第 6 巡・第 7 巡の P1 は、どちらもここから出た。push に失敗すると
    `HEAD != @{u}` が残り、`sync_repo()` がそれを拒否して**採取も投稿も止まる**。
    第 6 巡ではそれを「自動で送り直す」機構で塞いだが、**その機構が第 7 巡の
    公開の穴を作った**（merge を見落として撤回を消す）。

    **足して固めるのをやめ、状態そのものを作らない形にする。** push できなければ
    commit を取り消す。中身はファイルに残るので、次の実行が commit し直す。
    未 push が存在しないので、投稿は止まらない。rebase もしないので、
    merge の穴も stage の問題も起きない。
    """
    return _git(repo_dir, ["reset", "--soft", "HEAD~1"]).returncode == 0


def pending_paths(repo_dir: str, account_cfg: dict) -> list:
    """**まだ送れていない収集ファイル**（作業ツリーで変わっているもの）。

    `thth board` がこれを出す。healthchecks を入れるまで、**採取が送れていない
    ことに気づく唯一の口**（masaru 指示 2026-09-11: 失敗時の通知）。
    """
    if not repo_dir or not os.path.isdir(repo_dir):
        return []
    status = _git(repo_dir, ["status", "--porcelain", "--", "data/sns"])
    if status.returncode != 0:
        return []
    out = []
    for line in status.stdout.splitlines():
        path = line[3:].strip()
        if path:
            out.append(path)
    return sorted(out)


def _pending_engagement_paths(repo_dir: str, account_cfg: dict, account_name: str) -> list:
    """絡みの台帳（`data/sns/engagements/*.ndjson`）のうち、未追跡か変更が
    あるものを絶対パスで返す（T9-1・照合「X Developer Agreement と自分の泉」
    検収 1）。

    `collect_once()` の `touched` は「今回の採取で触ったファイル」だけを
    数える。絡みの台帳（`thth/engagements.py::append()`）は**公開が確定した
    直後**に書かれ、それは `thth core.py` の queue 経由の投稿だけでなく
    `_send_locked`（同席送信）でも起きる——だが `_send_locked` は commit しない
    （`core.py:707,759-780`）。結果、絡みの行は VM の repo に未追跡のまま
    溜まり、**同期（`sync_repo`）は未追跡を見ないので止まらないが、git には
    一度も入らない**。

    ここで `git status --porcelain` を見て、採取自身が何も触らなくても
    絡みの台帳の変更を拾う（`writeback.pending_paths()` と同じ流儀だが、
    見る先を `data/sns` 全体ではなく **engagements だけ**に絞る——他の
    `data/sns` 配下の変更を二重に拾わないため）。
    """
    if not repo_dir or not os.path.isdir(repo_dir):
        return []
    dirs = accounts_mod.data_dirs(account_cfg, account_name)
    engagements_dir = dirs["engagements"]
    if not os.path.isdir(engagements_dir):
        return []
    rel_dir = os.path.relpath(os.path.realpath(engagements_dir), os.path.realpath(repo_dir))
    if rel_dir == os.pardir or rel_dir.startswith(os.pardir + os.sep):
        # engagements が repo の外を指す異常系（state 側の置き場と repo_dir が
        # 食い違っている）。git には触らない。
        return []
    # **`--untracked-files=all` が要る。** 既定の `git status --porcelain` は
    # 中身が丸ごと未追跡なディレクトリを `?? data/sns/engagements/`（末尾
    # スラッシュ付きの 1 行）にまとめて返し、個々のファイル名を出さない。
    # `engagements/` は採取が repo に初めて作る側なので、**最初の 1 回は
    # ほぼ必ずこの「ディレクトリごと未追跡」の形**になる——`.ndjson` で
    # 終わらない行として弾かれ、絶対に拾えなかった（この関数を書いた本人が
    # 変異テストで踏んだ）。
    status = _git(repo_dir, ["status", "--porcelain", "--untracked-files=all",
                              "--", rel_dir])
    if status.returncode != 0:
        return []
    out = []
    for line in status.stdout.splitlines():
        path = line[3:].strip()
        if path and path.endswith(".ndjson"):
            out.append(os.path.join(repo_dir, path))
    return sorted(out)


def _pending_collect_paths(repo_dir: str, account_cfg: dict, account_name: str) -> list:
    """**前の回に送れなかった採取の台帳**（実測・返信・受信箱の `.ndjson`）を絶対パスで返す。

    push に失敗すると `_undo_local_commit()` が `reset --soft` で commit を取り消し、
    中身は作業ツリーと index に残る（「次の実行が commit し直す」）。ところが
    commit は `--only` で**その回に触ったファイルだけ**を載せるので、次の回が
    同じファイルを触らなければ、**取り残しは二度と commit されなかった**
    （運用 2026-11-07: VM の asmon に 22:03 の 4 本が stage されたまま残った）。

    はてなの反応（`hatena_reactions.pending_paths`）と同じ形で、採取が書く置き場
    だけを `git status` で見て拾う。置き場は同じ repo の他の account と共有なので、
    他の account の取り残しも同じ commit に入る（repo の錠の中なので、書きかけは無い）。
    絡みの台帳は `_pending_engagement_paths()` が別に見る。
    """
    if not repo_dir or not os.path.isdir(repo_dir):
        return []
    dirs = accounts_mod.data_dirs(account_cfg, account_name)
    root = os.path.realpath(repo_dir)
    rels = []
    for key in ("insights_posts", "insights_account", "replies", "inbox"):
        rel_dir = os.path.relpath(os.path.realpath(dirs[key]), root)
        if rel_dir == os.pardir or rel_dir.startswith(os.pardir + os.sep):
            continue
        if os.path.isdir(dirs[key]):
            rels.append(rel_dir)
    if not rels:
        return []
    status = _git(repo_dir, ["status", "--porcelain", "--untracked-files=all", "--", *rels])
    if status.returncode != 0:
        return []
    out = []
    for line in status.stdout.splitlines():
        code, path = line[:2], line[3:].strip()
        # 消えたファイルは採取の取り残しではない（採取は消さない）。人の作業に触らない。
        if "D" in code or not path.endswith(".ndjson"):
            continue
        out.append(os.path.join(repo_dir, path))
    return sorted(out)


def _read_ndjson_strict(path: str) -> tuple:
    """`(行, 壊れているか)`。**壊れた行を黙って飛ばさない。**

    `_read_ndjson()` は壊れた行を無視する（**定期取得では、1 行の壊れで採取全体を
    止めない**ため）。**取り直しでは流用しない**——壊れた台帳に追記すると、
    **何が入っていたか分からないまま上に積む**ことになる（外部レビュー B・
    2026-09-12）。
    """
    out = []
    if not os.path.exists(path):
        return (out, False)
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                return (out, True)
    return (out, False)


def _read_ndjson(path: str) -> list:
    out = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def last_collected_at(account_cfg: dict, account_name: str):
    """**最後に採れた時刻**（JST の aware datetime）。1 度も採っていなければ `None`。

    監査 2 回目・P2-5。同席専用のアカウントは投稿の timer を持たないので、
    **採集が止まっていても board には何も出なかった**——「出したものを測る」と
    直したのに、測れていないことが見えないままだった。

    見るのは `collected_at` を持つ 3 つの台帳（実測・アカウント日次・返信）。
    台帳は**追記専用**なので、**各ファイルの最後の行だけ**を読む（投稿が増えても
    board が重くならない）。読めない行・読めない時刻は混ぜない（規約 12）。
    """
    dirs = accounts_mod.data_dirs(account_cfg, account_name)
    best = None
    for key in ("insights_posts", "insights_account", "replies"):
        d = dirs.get(key)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".ndjson"):
                continue
            行 = _last_line(os.path.join(d, name))
            if not isinstance(行, dict):
                continue
            at = jst.parse(行.get("collected_at"))
            if at is not None and (best is None or at > best):
                best = at
    return best


def _last_line(path: str):
    """ndjson の**最後の 1 行**を dict で返す（読めなければ None）。"""
    try:
        with open(path, encoding="utf-8") as f:
            最後 = None
            for line in f:
                line = line.strip()
                if line:
                    最後 = line
    except OSError:
        return None
    if 最後 is None:
        return None
    try:
        return json.loads(最後)
    except ValueError:
        return None


def _append_ndjson(path: str, rows: list) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _reply_fetches(path: str) -> list:
    """返信ファイルのうち、**取得を試みた記録**の行だけ（`kind: fetch`）。"""
    return [row for row in _read_ndjson(path) if row.get("kind") == "fetch"]


def _reply_rows(path: str) -> list:
    """返信ファイルのうち、**返信そのもの**の行だけ。

    `kind` を持たない古い行は返信として扱う（2026-09-10 以前に書いたもの）。
    """
    return [row for row in _read_ndjson(path) if row.get("kind") != "fetch"]


def reply_row_id(row):
    """返信 1 行の識別子。**`message_id` と `id` のどちらでも通す**（T3・2026-09-13）。

    Threads の `/conversation` は API の生の行をそのまま返すので鍵は **`id`**。
    Bluesky・Mastodon のアダプタは境界の `Message`（設計 v2 §4.2）の形で返すので
    鍵は **`message_id`**。ここが `id` 固定だったので、**Bluesky と Mastodon の
    返信は 1 行残らず「id 欠落」で捨てられていた**（`id_missing` にだけ数が載り、
    台帳には 1 件も入らない）。境界が `message_id` と決めた以上、直すのは読む側。

    **Threads の行は変えない**——返信の台帳（ndjson）は追記専用で、過去の行と
    同じ鍵で読めなくなると `thth replies` も `measured` も黙って壊れる。
    `message_id` を先に見るのは、両方持つ行（`Message` を dict に写したものに
    API の `id` が残っている場合）で境界の鍵を正とするため。
    """
    if not isinstance(row, dict):
        return None
    return row.get("message_id") or row.get("id")


def due_marks(age_hours: float, recorded: list, *, marks=None) -> list:
    """まだ記録していない刻みのうち、もう跨いだもの。"""
    done = set()
    for row in recorded:
        for mark in row.get("marks") or []:
            done.add(mark)
    return [m for m in (AGE_MARKS_HOURS if marks is None else marks) if age_hours >= m and m not in done]


def _with_bundle_posts(files: list, account_name: str, account_cfg: dict, *,
                        errors: list) -> list:
    """v1 のファイル一覧に、**v2 の段を 1 投稿 1 件として足す**（P2-7）。

    段ごとに `post_id` と `posted_at` を持つ**疑似 queue ファイル**にして、
    既存の収集ループにそのまま流す。**計測は投稿単位のまま**（設計 §9）で、
    束への紐付けは `thth/forms.py` の `bundle_outcome()` が行う。

    `errors` に読めなかった束を積む（監査 2026-09-11・掃討で検出）。
    以前は `problems`（media の節が無い等）が非空だと `continue` で黙って
    その束の全投稿を採取から落としていた。account の `media` を書き換えると
    （表記の修正など）旧 media の節が見つからなくなり、公開済みの投稿があっても
    `posts: 0`・`errors: []` で正常終了に見えてしまっていた。この冒頭コメントの
    規約 12「取れなかった指標は書かない。0 と混ぜると判らなくなる」がまさに
    ここで破れていたので、読めなかった事実を `errors` に残す。**他の束の採取は
    続ける**——1 件読めないことを全部読めないことにしない。
    """
    from . import bundle as bundle_mod
    from . import queuefile as queuefile_mod

    out = list(files)
    for qf in files:
        if not qf.malformed:
            continue
        try:
            with open(qf.path, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        if not bundle_mod.is_bundle_text(text):
            continue
        b = bundle_mod.parse_text(text, qf.path)
        if b.malformed or b.front_matter.get("account") != account_name:
            continue
        segments, problems = bundle_mod.load_segments(b, account_cfg["media"])
        if problems:
            errors.append(f"{qf.path}: bundle: " + "; ".join(problems))
            continue
        for i, post in enumerate(b.posts, start=1):
            post_id = bundle_mod.unquote(post.get("post_id"))
            if not post_id or not post.get("posted_at"):
                continue
            fm = dict(b.front_matter)
            fm.update({"post_id": post_id, "posted_at": post.get("posted_at"),
                        "reply_to": bundle_mod.unquote(post.get("reply_to")) or None,
                        "thread_index": str(i), "thread_run_id":
                            bundle_mod.unquote(post.get("run_id"))})
            # 段ごとの本文を「その投稿の本文」として持たせる。
            body = f"## {account_cfg['media']}\n\n{segments[i - 1]}\n" \
                if i <= len(segments) else qf.body
            out.append(queuefile_mod.QueueFile(
                path=f"{qf.path}#{i}", malformed=False, front_matter=fm,
                body=body, verified=qf.verified))
    return out


SENT_SOURCE = "sent"        # `state/<account>/sent/`（同席の様態・`thth send`）
QUEUE_SOURCE = "queue"      # 書き戻された front-matter（不在の様態）
_SENT_PATH_PREFIX = "sent://"


def _source_of(qf) -> str:
    """その疑似 queue ファイルの**出所**（設計 v2.0.1 §3・設計 v1 §3.2.2）。

    **数値は出所を連れて歩く。** `sent://` で始まる path は `_with_sent_posts()`
    が `state/<account>/sent/` から組み立てたもので、queue のファイルは実在する
    パスを持つ（`sent://` は path として現れない）。
    """
    return SENT_SOURCE if str(qf.path).startswith(_SENT_PATH_PREFIX) else QUEUE_SOURCE


def _with_sent_posts(files: list, account_name: str, account_cfg: dict, *,
                      errors: list | None = None) -> list:
    """`state/<account>/sent/` の記録を**疑似 queue ファイル**にして足す（v2.0.1 §2）。

    **なぜ要るか**（運用 2026-09-14）。`thth send`（同席の様態）は queue を通ら
    ないので、front-matter に `post_id`・`posted_at` が書き戻されない。
    `collect_once()` は queue の原稿だけを見ていたので、**同席専用の台帳
    （`repos/_none`・`scheduled: false`）では実測も返信も 1 件も採れなかった。**
    出した記録は `state/<account>/sent/<post_id>.json` にしか無い以上、
    **採取もそこを見るしかない**（`thth board`・`thth posts` が 2026-09-13 に
    先に直ったのと同じ筋・`thth/sent.py` の `records()` 参照）。

    作り方は `_with_bundle_posts()`（束の段）と同じ——既存の採集ループに
    そのまま流せる形にするだけで、**ループ側の振る舞いは変えない**。

    **queue 由来と `post_id` が重なれば queue を正**（同じ投稿を 2 回数えない）。
    queue 側には `topic`・`reply_to`・`form` があり、こちらには無い——**多い方を
    残す**。

    `topic`・`reply_to` は**書かない**（同席の送信には front-matter が無い。
    無いものを推定で埋めない・規約 12）。
    """
    from . import sent as sent_mod

    既知 = set()
    for qf in files:
        if qf.malformed:
            continue
        if qf.front_matter.get("account") != account_name:
            continue
        pid = qf.front_matter.get("post_id")
        if pid:
            既知.add(pid)

    out = list(files)
    # **読めなかった記録を黙って捨てない**（監査 2 回目・P3-7）。`post_id` の
    # 無い記録は飛ばす（名前からは作らない）が、飛ばしたことは `errors` に出す。
    for row in sent_mod.records(accounts_mod.state_dir_for(account_name),
                                 errors=errors):
        post_id = row.get("post_id")
        sent_at = row.get("sent_at")
        if not post_id or not sent_at:
            continue
        if post_id in 既知:
            continue
        既知.add(post_id)
        out.append(queuefile.QueueFile(
            path=f"{_SENT_PATH_PREFIX}{post_id}", malformed=False,
            front_matter={"thth": "1", "account": account_name, "status": "posted",
                           "post_id": post_id, "posted_at": sent_at,
                           "topic": None, "reply_to": None},
            # **本文はここまで**（設計 v2.0.1 §4）。行に入るのは `text_length` と
            # `has_link` だけで、本文そのものは repo にも outbox にも写さない。
            body=f"## {account_cfg.get('media')}\n\n{row.get('text') or ''}\n",
            verified=True))
    return out


def _sent_parents(account_name: str) -> dict:
    """`sent/` の記録が持つ返信先（`post_id` → `reply_to`）。疑似 queue ファイルの
    front-matter には写さない（実測の行の `reply_to` の意味を変えない）ので、枝の
    取り方を決めるためだけに別に読む。"""
    from . import sent as sent_mod
    return {str(row['post_id']): row['reply_to']
            for row in sent_mod.records(accounts_mod.state_dir_for(account_name))
            if row.get('post_id') and row.get('reply_to')}


def _root_of(row) -> str | None:
    value = row.get("root_post")
    if isinstance(value, dict):
        value = value.get("id")
    return str(value) if value else None


def _fetch_replies(adapter, account_cfg: dict, post_id: str, reply_to, owned) -> list:
    """1 本の投稿の返信を取る。根の投稿は会話全体（`conversation()`）。

    **Threads で自分の返信を採るときだけ** `branch_replies()`（直接付いた返信）を使う。
    `/conversation` は根でないと 0 件しか返さないため、絡みに行った先でこちらに付いた
    返事が台帳に入らなかった（要望 r20261007-4b57e1ee）。自分の根のスレッドの中の返信は、
    その根の会話で採れているので落とす（同じ返信を 2 つの台帳に入れない）。
    `owned` は自分の投稿の id の集合を返す関数（要るときだけ読む）。"""
    if getattr(adapter, "PAID_READS", False):
        # 他人の投稿の読み取りが有償の媒体（X）は採取（timer）から枝を読まない。読んだ
        # 中身を台帳に写すことにもなる（設計 2026-10-08 運用 1・3）。
        raise NotImplementedError("paid_read_not_automatic")
    branch = getattr(adapter, "branch_replies", None)
    if not reply_to or account_cfg.get("media") != "threads" or branch is None:
        return adapter.conversation(post_id)
    mine = owned()
    return [row for row in branch(post_id) if _root_of(row) not in mine]


def _owned_once(account_name: str, account_cfg: dict):
    cache = []

    def owned() -> set:
        if not cache:
            cache.append(owned_post_ids(account_name, account_cfg, errors=[]))
        return cache[0]
    return owned


# 返信の台帳に写さない欄（`threads.REPLY_EXTRA_FIELDS`・10/15 に要求へ足したもの）。
from .adapters.threads import REPLY_EXTRA_FIELDS as _REPLY_EXTRA_FIELDS  # noqa: E402
LEDGER_SKIP_FIELDS = frozenset(_REPLY_EXTRA_FIELDS)


def _save_replies(reply_path: str, post_id: str, replies: list, *, now,
                   age_hours, marks: list, trigger: str,
                   source: str = QUEUE_SOURCE) -> list:
    """取ってきた会話を台帳へ追記する。**定期取得と `--refresh` で共有する。**

    **重複除去を二重実装しない**（外部レビュー B・2026-09-12）。台帳の中だけでなく
    **取ってきた配列の中の重複も除く**——頁の境界で同じ返信が 2 度現れうるし、
    同じ応答が `R1,R1,R2` でも台帳が `R1,R1,R2` になっていた。

    **`marks` は呼び出し側が決める。** `--refresh` は `[]` を渡す——**臨時の取得で
    刻みを進めない。** 進めると「24h の数」に化ける。

    **識別子の無い行を、黙って成功件数に含めない。** 識別子は `message_id` か
    `id`（`reply_row_id()`・媒体で鍵の名前が違う）。**API の行が台帳の管理項目
    （`kind`・`post_id`・`collected_at`）を上書きしないように、後から置く。**

    戻り値は**新しく入れた返信の行**。
    """
    known = {reply_row_id(row) for row in _reply_rows(reply_path)}
    fresh, 欠落 = [], 0
    for row in replies:
        rid = reply_row_id(row)
        if not rid:
            欠落 += 1
            continue
        if rid in known:
            continue
        known.add(rid)
        # **管理項目を後に置く**——API の行に同名の値があっても上書きさせない。
        # 10/15 に Threads の返信の要求に足した欄（種類・引用・隠れ・認証など）は台帳に写さない
        # ——台帳の形は変えない（画面と `--json` で見せるだけ・点検 §B-4）。
        kept = {key: value for key, value in row.items() if key not in LEDGER_SKIP_FIELDS}
        fresh.append({**kept, "kind": "reply", "post_id": post_id,
                       "collected_at": jst.iso(now)})
    # **取れたことそのものを 1 行残す**（返信 0 件の成功と、取得の失敗を区別する
    # ため。これが無いと「0 件だった」を「まだ取っていない」と読んでしまい、
    # 毎回取りに行く／二度と取りに行かない、のどちらかになる）。
    _append_ndjson(reply_path, fresh + [{
        "kind": "fetch", "post_id": post_id, "collected_at": jst.iso(now),
        "age_hours": None if age_hours is None else round(age_hours, 2),
        "marks": marks, "trigger": trigger,
        # **どの記録を見て取りに行ったか**（設計 v2.0.1 §3）。`"queue"` は
        # 書き戻された front-matter、`"sent"` は `state/<account>/sent/`。
        # **無印は旧行**で、読み手は `queue` として扱う（`thth/replies.py`）。
        "source": source,
        "replies": len(replies), "id_missing": 欠落}])
    return fresh


from . import leave_gate


@leave_gate.leased
def collect_once(account_name: str, *, adapter, now=None, log=print, mode: str = MODE_FULL) -> dict:
    """1 アカウントぶんの採取（4.5.0: 間は X の全期間の読み取りを断る印を立てる）。

    `mode=MODE_WEBHOOK`（6.2.0・起こし札 `webhook` の回）は、Webhook で届いた分を台帳に写す段
    （返信・Threads の `delete`）だけを走らせる。刻み・取り直し・言及・日次は数字の時刻か全件の見直しの回。"""
    from . import x_archive
    with x_archive.unattended():
        if mode == MODE_DAILY_AGAIN:
            return _collect_daily_again(account_name, adapter=adapter, now=now, log=log)
        if mode == MODE_WEBHOOK:
            return _collect_webhook_only(account_name, adapter=adapter, now=now, log=log)
        return _collect_once(account_name, adapter=adapter, now=now, log=log)


def _collect_webhook_only(account_name: str, *, adapter, now=None, log=print) -> dict:
    """Webhook で届いた分だけを写す（`collect_once` の `MODE_WEBHOOK`）。"""
    now = now if now is not None else jst.now_jst()
    account_cfg = accounts_mod.load_account(account_name)
    from . import leave_gate
    adapter = leave_gate.bind(adapter, account_cfg)
    dirs = accounts_mod.data_dirs(account_cfg, account_name)
    errors: list = []
    owned = _owned_once(account_name, account_cfg)
    touched = _collect_webhook_replies(adapter, dirs["replies"], owned, now=now, errors=errors, log=log)
    _note_webhook_deletes(account_name, account_cfg, now=now, log=log)
    return {"touched": sorted(set(touched)), "posts": 0, "errors": errors, "inbox": None,
            "follow": None, "next_at": None}


def _note_webhook_deletes(account_name: str, account_cfg: dict, *, now, log) -> list:
    """Threads の Webhook の `delete`（自分の投稿が消えた）を、出て間もない投稿の消えた記録に写す（6.2.0・L10）。

    自分の投稿（`sent/` に記録がある）で、取り下げの記録が無く、出て `recent_gone.RECENT_HOURS` の内のものだけ。
    同じ投稿は 1 回だけ（`recent_gone.note` が既知の id を触らない）。数字の刻みで気づく今の道は正のまま残す
    （媒体が消したときにも `delete` が届くかは公式の頁に書かれていない・設計 §5-6）。新しく記録した id を返す。
    """
    if account_cfg.get("media") != "threads":
        return []
    from . import sent as sent_mod
    from . import webhook as webhook_mod
    try:
        rows = webhook_mod.rows_for(account_name)
    except Exception:  # noqa: BLE001 — 記録が読めなくても回の他は続ける
        return []
    keep = now - datetime.timedelta(days=recent_gone_mod.SHOW_DAYS)
    deleted: dict = {}          # post_id → 最後に届いた時刻（読めなければ None）
    for row in rows:
        if not isinstance(row, dict) or row.get("field") != "delete":
            continue
        value = row.get("value") if isinstance(row.get("value"), dict) else {}
        pid = value.get("id")
        received = jst.parse(row.get("received_at")) if isinstance(row.get("received_at"), str) else None
        if isinstance(pid, str) and pid and (received is None or received >= keep):
            if deleted.get(pid) is None or (received is not None and received > deleted[pid]):
                deleted[pid] = received
    if not deleted:
        return []
    state_dir = accounts_mod.state_dir_for(account_name)
    candidates = []
    for record in sent_mod.records(state_dir):
        pid = str(record.get("post_id") or "")
        if pid not in deleted or record.get("retracted_at") or record.get("reply_to"):
            continue
        # 復元されたあと（`retract --restored`）は、それより前の `delete` の知らせで消えたことにしない。
        restored = jst.parse(sent_mod.last_restored_at(record))
        if restored is not None and (deleted[pid] is None or deleted[pid] <= restored):
            continue
        posted = jst.parse(record.get("sent_at")) if isinstance(record.get("sent_at"), str) else None
        if posted is None:
            continue
        age = (now - posted).total_seconds() / 3600.0
        if recent_gone_mod.is_recent(age):
            candidates.append({"post_id": pid, "posted_at": record.get("sent_at"), "age_hours": age,
                               "seen_at": deleted[pid]})
    fresh = recent_gone_mod.note(state_dir, candidates, now=now, log=log) if candidates else []
    for pid in fresh:
        row = recent_gone_mod.read(state_dir).get(pid) or {}
        log(recent_gone_mod.message(account_name, pid, row))
    return fresh


def _next_mark_at(posted_at, age_hours: float, marks, recorded: list):
    """まだ記録していない刻みのうち、これから跨ぐ一番早いものの時刻（無ければ None・6.2.0 の `collect_at`）。"""
    done = {m for row in recorded for m in row.get("marks") or []}
    for mark in marks:
        if mark > age_hours and mark not in done:
            return posted_at + datetime.timedelta(hours=mark)
    return None


def _collect_once(account_name: str, *, adapter, now=None, log=print) -> dict:
    """1 アカウントぶんの採取。**書き込みと push は呼び出し側（`run_collect`）。**

    戻り値は `{"insight_files": [...], "reply_files": [...], "posts": n, "errors": [...]}`。
    どれか 1 本で失敗しても、ほかは続ける（採取は投稿と違い、部分的に成功して
    構わない——次の実行で埋まる）。
    """
    now = now if now is not None else jst.now_jst()
    account_cfg = accounts_mod.load_account(account_name)
    from . import leave_gate
    adapter = leave_gate.bind(adapter, account_cfg)
    repo_dir = account_cfg.get("repo_dir") or ""
    collect_days = int(account_cfg.get("collect_days", 14) or 14)

    tree_sha = writeback.upstream_sha(repo_dir)
    files = core.list_queue_files(account_cfg, tree_sha=tree_sha)

    # **置き場の解決は 1 か所**（設計 v2.0.1 §1・`accounts.data_dirs()`）。
    # repo があれば従来どおり `repo_dir/data/sns/…`、無ければ
    # `$THTH_ROOT/state/<account>/data/sns/…`（同席専用の台帳には原稿 repo が無い）。
    dirs = accounts_mod.data_dirs(account_cfg, account_name)
    insights_dir = dirs["insights_posts"]
    replies_dir = dirs["replies"]

    touched, errors, posts_seen = [], [], 0
    # **添付の記録は `sent/` にしかない**（設計 2.13.0 §5・第 10 段）。台帳の行に
    # 写すのは sha256・種類・alt の有無・媒体側 ID と、層別のための
    # `attachment_kinds` だけ——**元ファイルも alt の文字も本文も写さない。**
    # 記録が無い投稿（2.13.0 より前・他所から入った post_id）は**鍵を置かない**：
    # `null` も `none` も書かず、読み手には「不明」として届く（`--by
    # attachment_kind` の `unknown` 層）。「無かった」と「判らない」を混ぜない。
    from . import sent as sent_mod
    sent_index = {}
    # **X の自分の投稿の数字（Owned Reads）を読んでよい id**: THTH が出して `sent/` に
    # 記録があり、取り下げていないものだけ（masaru 10/12 決定 1・他人の投稿は読まない）。
    owned_sent_ids = set()
    sent_rows = sent_mod.records(accounts_mod.state_dir_for(account_name))
    # **取り下げた投稿は採らない**（11/29 kopicha-threads の 3 本）。`thth retract` は媒体から
    # 消したあとに印を付けるので、取りに行くと必ず 400（無い）になり、10 分ごとに失敗に数えていた。
    retracted_ids = set()
    story_ids = {str(row['post_id']) for row in sent_rows
                 if row.get('post_id') and row.get('story') is True}
    for row in sent_rows:
        if row.get('post_id') and row.get('retracted_at'):
            retracted_ids.add(str(row['post_id']))
        if row.get('post_id') and not row.get('retracted_at'):
            owned_sent_ids.add(str(row['post_id']))
        if isinstance(row.get('attachment_kinds'), list):
            sent_index[str(row['post_id'])] = {
                'attachment_kinds': list(row['attachment_kinds']),
                'media': row['media'] if isinstance(row.get('media'), list) else [],
            }
    parents = _sent_parents(account_name)
    owned = _owned_once(account_name, account_cfg)
    paid_reads = bool(getattr(adapter, "PAID_READS", False))
    # X の自分の投稿で刻みを跨いだもの（ループの後で 1 回にまとめて読む）。
    owned_due: list = []
    # **会話の続く投稿の取り直し**（4.4.0・`thth/reply_follow.py`）。刻みとは別に、候補を
    # ループで集めて、ループの後で新しい動きの順に上限の本数だけ取り直す。
    follow_cfg = reply_follow_mod.settings(account_cfg)
    # **Webhook でコメントが届いている口座は巡回を減らす**（Meta 計画 段 6 の条件 4）。刻みは
    # `WEBHOOK_REPLY_MARKS_HOURS`、会話の続く投稿の取り直しはしない（届いた分は台帳に写る）。
    reply_schedule = REPLY_MARKS_HOURS
    if getattr(adapter, "WEBHOOK_REPLIES", False) and getattr(adapter, "WEBHOOK_SLOWS_POLLING", True):
        try:
            from . import webhook as webhook_mod
            if webhook_mod.live(account_name, now=now):
                reply_schedule = WEBHOOK_REPLY_MARKS_HOURS
                follow_cfg = {**follow_cfg, "enabled": False}
        except Exception:   # noqa: BLE001 — 様子が読めなければ元の巡回（取りこぼさない側）
            reply_schedule = REPLY_MARKS_HOURS
    follow_due: list = []
    own_reply_at = reply_follow_mod.own_reply_times(sent_rows) if follow_cfg["enabled"] else {}
    follow_state_dir = accounts_mod.state_dir_for(account_name)
    follow_state = (reply_follow_mod.read_state(follow_state_dir, log=log)
                    if follow_cfg["enabled"] else {})
    # 媒体が「無い」と答えた投稿の印（`_GONE_RETRY_HOURS`）。変わったときだけ書く。
    gone = read_gone(follow_state_dir, log=log)
    # 古い印が残っていれば、この回で書き直して落とす（監査 6.0.2 の軽い 5: 書く回にしか掃除しなかった）。
    _keep = now - datetime.timedelta(days=_GONE_KEEP_DAYS)
    gone_changed = any((jst.parse(v.get("last_at")) or now) < _keep
                       for kinds in gone.values() for v in kinds.values())
    # この回で取りに行った数と、新しく「無い」になった数（`_GONE_ALL_MIN`）。
    gone_tally = {"tried": 0, "gone": 0, "read": 0}
    # この回で「無い」になった物のうち、既知と言い切れない物（初めて・前の印に `_UNSURE`）の印。
    gone_unsure: list = []
    # 出てすぐ「無い」になった自分の投稿（12/1 #10852・`thth/recent_gone.py`）。一巡のあとで記録する。
    recent_gone_found: list = []
    # 次の刻みの時刻（6.2.0・`next.json` の `collect_at`）。
    next_mark_at: list = [None]

    def note_gone(post_id, kind, *, recent=None):
        nonlocal gone_changed
        gone_tally["gone"] += 1
        before = (gone.get(str(post_id)) or {}).get(kind)
        mark = mark_gone(gone, post_id, kind, now)
        if before is None or before.get(_UNSURE):
            gone_unsure.append(mark)
        gone_changed = True
        log(_gone_message(account_name, str(post_id), kind, mark))
        # 数（insights）の印が初めて付き、出て 48 時間の内なら、媒体に消された見込みとして控える。
        if recent is not None and kind == "insights" and mark["tries"] == 1 \
                and recent_gone_mod.is_recent(recent.get("age_hours")):
            recent_gone_found.append({"post_id": str(post_id), **recent})

    def clear_gone(post_id, kind):
        nonlocal gone_changed
        gone_tally["read"] += 1
        kinds = gone.get(str(post_id))
        if kinds and kind in kinds:
            del kinds[kind]
            if not kinds:
                del gone[str(post_id)]
            gone_changed = True

    def consider_follow(*, post_id, posted_at, age_hours, reply_path, source, reply_to):
        if not follow_cfg["enabled"] or age_hours > collect_days * 24:
            return
        rows = _read_ndjson(reply_path)
        key = reply_follow_mod.candidate(
            now=now, posted_at=posted_at,
            reply_rows=[r for r in rows if r.get("kind") != "fetch"],
            fetch_rows=[r for r in rows if r.get("kind") == "fetch"],
            own_reply_at=own_reply_at.get(str(post_id)), cfg=follow_cfg,
            followed_at=follow_state.get(str(post_id)))
        if key is not None:
            follow_due.append((key, dict(post_id=post_id, age_hours=age_hours,
                                         reply_path=reply_path, source=source,
                                         reply_to=reply_to)))

    def write_insight(*, qf, fm, source, post_id, posted_at_raw, age_hours, marks,
                      insight_path, section, metrics):
        context = followers_context(account_name, dirs["insights_account"], now)
        # The API observation, not the planned front-matter topic, determines
        # actual tags. A failed read is unknown, never an empty tag list.
        observed_tags = None
        if account_cfg.get("media") in ("bluesky", "mastodon"):
            read_tags = getattr(adapter, "observed_tags", None)
            if callable(read_tags):
                try:
                    observed_tags = read_tags(post_id)
                except Exception as e:
                    errors.append(f"{post_id}: tags: {redact_mod.redact(str(e))}")
        _append_ndjson(insight_path, [{
            "post_id": post_id,
            # **同席の様態には原稿が無い**（設計 v2.0.1 §3）。`file` に
            # 偽の名前を置くと、`thth/measured.py` がそれを queue_dir の
            # 原稿として開こうとして「読めません」と言う——**無いものを
            # 「読めなかった」に化けさせない。**
            "file": None if source == SENT_SOURCE else os.path.basename(qf.path),
            # **どの記録から採ったか**（設計 v2.0.1 §3・設計 v1 §3.2.2）。
            # 無印の古い行は読み手が `queue` として扱う。
            "source": source,
            # **採取時点の所有 account を根拠として残す**（外部レビュー
            # 再判定 R3・2026-09-12）。以前は台帳の行に `account` が無く、
            # `thth/measured.py` が `file` から**現在の**原稿を開いて
            # その account を過去の所有として使っていた。原稿の account を
            # 書き換えると、過去の台帳が黙って新しい account の実測へ
            # 移し替えられてしまっていた。**採取した「いま」判っている
            # account をこの行自身に刻む**ことで、あとから原稿の account が
            # 変わっても、この行の所有は変わらない。過去に書いた行は
            # 追記専用の台帳なので書き換えない——`account` が無い行は
            # `thth/measured.py` 側で「不明」として扱う。
            "account": account_name,
            # **どの媒体で測った数か**（設計 v2 §2.1「媒体をまたいで比較
            # しない」）。台帳の `media` を書き換えても過去の行は動かない
            # ——`account` を行に刻んだのと同じ理由（R3・2026-09-12）。
            "medium": account_cfg.get("media"),
            # **トピックを一緒に残す**（masaru 指摘 2026-09-10）。asmon は
            # フォロワー 0 で `中学受験` を付けた投稿が 200〜574 views、
            # nigamilab のトピック無しは 1 view。
            # **訂正 2026-09-12**: この「1 view」は**経過が数時間の疎通確認投稿**で、同じ投稿が 9/12 時点で **112 views**。**400 倍の大半は経過時間だった。**トピックが効かないという意味ではなく、**この数字では判定できない。**
            # **届ける経路はフォロワー
            # ではなくトピック**なので、数と一緒に記録しないと後から
            # 突き合わせられない。front-matter から取るので API は増やさない。
            "topic": queuefile.normalize_topic(fm.get("topic")),
            **({"tags": observed_tags} if account_cfg.get("media") in
               ("bluesky", "mastodon") else {}),
            "reply_to": fm.get("reply_to") or None,
            "text_length": len(section) if section is not None else None,
            "has_link": ("http://" in (section or "")) or ("https://" in (section or "")),
            **sent_index.get(str(post_id), {}),
            "collected_at": jst.iso(now),
            "posted_at": posted_at_raw,
            "age_hours": round(age_hours, 2),
            "marks": marks,
            "metrics": metrics,
            "context": context,
            "context_reason": None if context is not None else "no_recent_daily_record",
        }])
        touched.append(insight_path)

    # **スレッド連投の段も拾う**（独立検収 2026-09-11・P2-7）。
    # v1 の `qf.malformed` 判定が `thth: 2` を落とすので、3 段公開しても
    # **収集対象は 0 件だった。** 出したものを測れないなら、出す意味が薄い。
    # **同席の様態（`thth send`）で出したものも採る**（設計 v2.0.1 §2・2026-09-14）。
    # queue を通らない投稿の記録は `state/<account>/sent/` にしか無い。
    for qf in _with_sent_posts(
            _with_bundle_posts(files, account_name, account_cfg, errors=errors),
            account_name, account_cfg, errors=errors):
        if qf.malformed:
            continue
        fm = qf.front_matter
        if fm.get("account") != account_name:
            continue
        source = _source_of(qf)
        post_id = fm.get("post_id")
        posted_at_raw = fm.get("posted_at")
        if not post_id or not posted_at_raw:
            continue
        if str(post_id) in retracted_ids or fm.get("retracted_at"):
            continue
        if not _safe_post_id(post_id):
            # **`post_id` をそのままパスにしない**（独立検収 B・2026-09-12）。
            errors.append(f"post_id がファイル名に使えません（空・`.`・`..`・NUL・長すぎる）: {post_id!r}")
            continue
        # **時刻の綴りは `jst.parse()` に一本化**（監査 2 回目・P3-10／P3-11）。
        # ここには `hasattr(jst, "parse")` の分岐があったが、`jst` に `parse` は
        # 無かったので**右の枝しか動いていなかった**——死んだ枝は「もう直した」
        # ように読めるぶん、素の `fromisoformat` より悪い。
        #
        # **時間帯の無い `posted_at` で全体を止めない**（独立検収 B）。
        # `fromisoformat` は通るのに引き算で落ち、他の正常な投稿まで採れなく
        # なっていた。読めないものは 1 本ぶんの `errors` にして次へ。
        posted_at = jst.parse(posted_at_raw)
        if posted_at is None:
            errors.append(f"{post_id}: posted_at を読めません（{posted_at_raw!r}）")
            continue
        age_hours = (now - posted_at).total_seconds() / 3600.0
        if age_hours < 0 or age_hours > max(collect_days, metric_window_days()) * 24:
            continue
        is_story = str(post_id) in story_ids
        if is_story and age_hours > STORY_LIFETIME_HOURS:
            continue
        insight_marks = STORY_MARKS_HOURS if is_story else None
        posts_seen += 1

        section = queuefile.extract_section(qf.body, account_cfg["media"])
        名 = postid_mod.to_filename(post_id)
        insight_path = os.path.join(insights_dir, f"{名}.ndjson")
        reply_path = os.path.join(replies_dir, f"{名}.ndjson")

        if paid_reads:
            # 他人の投稿の読み取りが有償の媒体（X）は、timer の採取で**返信を読まない**
            # （設計 2026-10-08 運用 1・3。読めないのは決まりなので誤りとして積まない
            # ——積むと 10 分ごとに運用の知らせが鳴る）。
            # **数は自分の投稿だけ読む**（masaru 10/12 決定 1）。自分の投稿の数字
            # （自分の投稿の数字・1 本 0.005 USD と見積もる・5.33.0）は他人の投稿の読み取りとは**別の段**で、
            # 「自動の経路は有償の他人の読み取りを叩かない」（設計 10/8）には当たらない。
            # 読むのは `sent/` に記録がある（THTH が出した・取り下げていない）id だけ。
            if str(post_id) not in owned_sent_ids:
                continue
            # X の取り直しは台帳で `reply_follow.enabled: true` を明示したときだけ（既定は外す）。
            consider_follow(post_id=post_id, posted_at=posted_at, age_hours=age_hours,
                            reply_path=reply_path, source=source,
                            reply_to=fm.get("reply_to") or parents.get(str(post_id)))
            marks = due_marks(age_hours, _read_ndjson(insight_path), marks=insight_marks) if age_hours <= metric_window_days() * 24 else []
            if marks:
                owned_due.append(dict(qf=qf, fm=fm, source=source, post_id=str(post_id),
                                      posted_at_raw=posted_at_raw, age_hours=age_hours,
                                      marks=marks, insight_path=insight_path, section=section))
            continue

        # 6.2.0: 次の刻みの時刻（`collect_at`）。跨いだのに取れなかった刻みは全件の見直し（10 分）が拾う。
        for _marks, _path in (((insight_marks or AGE_MARKS_HOURS)
                               if age_hours <= metric_window_days() * 24 else (), insight_path),
                              ((STORY_MARKS_HOURS if is_story and reply_schedule is REPLY_MARKS_HOURS
                                else reply_schedule) if age_hours <= collect_days * 24 else (), reply_path)):
            if _marks:
                _at = _next_mark_at(posted_at, age_hours, _marks,
                                    _read_ndjson(_path) if _path == insight_path else _reply_fetches(_path))
                if _at is not None and (next_mark_at[0] is None or _at < next_mark_at[0]):
                    next_mark_at[0] = _at

        # **数と返信で、済んだ刻みを別々に持つ**（外部レビュー第 6 巡 P2-3）。
        # 以前は insights の記録だけから刻みを計算していたので、**数が取れて返信が
        # 失敗すると、その刻みは「済んだ」ことになり、返信は二度と取りに行かなかった**。
        # 最後の刻み（168 時間）で失敗すると、その投稿の返信は永久に取れない。
        # 「部分的な成功は次の実行で埋まる」という約束に反していた。
        marks = due_marks(age_hours, _read_ndjson(insight_path), marks=insight_marks) if age_hours <= metric_window_days() * 24 else []
        reply_marks = due_marks(age_hours, _reply_fetches(reply_path),
                                marks=STORY_MARKS_HOURS if is_story and reply_schedule is REPLY_MARKS_HOURS else reply_schedule) if age_hours <= collect_days * 24 else []
        if not reply_marks:
            # 刻みで取る回は取り直さない（同じ回に 2 度読まない）。
            consider_follow(post_id=post_id, posted_at=posted_at, age_hours=age_hours,
                            reply_path=reply_path, source=source,
                            reply_to=fm.get("reply_to") or parents.get(str(post_id)))
        # 媒体が「無い」と答えた種類は、確かめ直しの時刻まで取りに行かない（刻みは済ませない）。
        if marks and gone_waiting(gone, post_id, "insights", now):
            marks = []
        if reply_marks and gone_waiting(gone, post_id, "conversation", now):
            reply_marks = []
        if not marks and not reply_marks:
            continue

        # --- 数
        metrics = None
        if marks:
            try:
                # **「取れなかった指標」と「そもそも媒体に無い指標」を分ける**
                # （設計 v2 §4.2）。`available` はその媒体が持っている指標の
                # 名前で、そこに無いものは実測の行に `null` を書く——
                # **捨てない・数える**（設計 v1 §3.2.2）。あとで
                # `account_report.comparable_views()` が「媒体に views が無い」
                # という理由で比較から外し、件数と理由を残す。
                # **`available` は必ず来る**（F3・2026-09-13）。旧い形を
                # `metrics_of()` が断るようになったので、`available is not None`
                # の枝は無くなった——**その枝が「埋めない」経路**で、
                # 「媒体に無い」と「取れなかった」が同じ形になっていた。
                gone_tally["tried"] += 1
                metrics, available = adapter_base.metrics_of(adapter.insights(post_id))
                for name in measured_mod.POST_METRIC_NAMES:
                    if name not in available:
                        metrics.setdefault(name, None)
            except Exception as e:  # 採取の失敗で投稿を止めない
                if _is_gone(e):
                    # 返信・スレッドの 2 段目以降は数えない（自分の投稿の根だけ）。
                    is_reply = bool(fm.get("reply_to") or parents.get(str(post_id)))
                    note_gone(post_id, "insights",
                              recent=None if is_reply else {"posted_at": posted_at_raw,
                                                            "age_hours": age_hours})
                else:
                    errors.append(f"{post_id}: insights: {redact_mod.redact(str(e))}")
                metrics = None
            else:
                clear_gone(post_id, "insights")
                # 審査で復元されるなどして、消えた投稿がまた読めた（board の知らせを外す）。
                back = recent_gone_mod.read(follow_state_dir).get(str(post_id))
                if back is not None and not back.get("back_at"):
                    try:
                        # 黙って消さない（監査 6.3.0 の軽い 4）: log に 1 行、board に 1 日だけ残す。
                        recent_gone_mod.mark_back(follow_state_dir, post_id, now=now, seen=True)
                        log(recent_gone_mod.back_message(str(post_id), {**back, "back_at": jst.iso(now)}))
                    except OSError as e:  # 採取は続ける（次の刻みでまた試す）
                        log(f"また読めた投稿の記録を書けませんでした: {post_id}（{e.__class__.__name__}）")
        if metrics is not None:
            write_insight(qf=qf, fm=fm, source=source, post_id=post_id,
                          posted_at_raw=posted_at_raw, age_hours=age_hours, marks=marks,
                          insight_path=insight_path, section=section, metrics=metrics)

        # --- 返信（`id` で重複除去して追記）
        if reply_marks:
            try:
                # **会話全体を取る**（設計 §5・2026-09-12 に実装の逸脱が発覚）。
                # `/replies` は**上位 1 階層だけ**なので、**返信への返信——
                # つまりうちの側の発言——が台帳に残らなかった。**
                gone_tally["tried"] += 1
                replies = _fetch_replies(adapter, account_cfg, post_id,
                                         fm.get("reply_to") or parents.get(str(post_id)), owned)
            except Exception as e:
                if _is_gone(e):
                    note_gone(post_id, "conversation")
                else:
                    errors.append(f"{post_id}: conversation: {redact_mod.redact(str(e))}")
                replies = None
            else:
                clear_gone(post_id, "conversation")
            if replies is not None:
                新しい = _save_replies(reply_path, post_id, replies, now=now,
                                        age_hours=age_hours, marks=reply_marks,
                                        trigger="marks", source=source)
                touched.append(reply_path)
                if 新しい:
                    log(f"返信 {len(新しい)} 件: {post_id}")

    if not gone_tally["read"]:
        # 同じ回に 1 件でも読めたときだけ、この回で「無い」と答えた印を既知にする（`mark_gone` の印に欄は無い）。
        # この回に確かめ直していない印は、あとで口座が読めても疑いのまま（その時の「無い」が本物かは分からない）。
        for mark in gone_unsure:
            mark[_UNSURE] = True
    if gone_changed:
        write_gone(follow_state_dir, gone, now=now, log=log)
    # 既知の「無い」の確かめ直しだけの回は疑わない（12/3 kopicha-ig: 前から無い 3 投稿の週 1 の確かめで鳴った）。
    gone_all = (gone_tally["gone"] >= _GONE_ALL_MIN and gone_tally["gone"] == gone_tally["tried"]
                and bool(gone_unsure))
    # みな「無い」の回は鍵の見え方の疑い（下の gone_all）なので、消された見込みとしては控えない。
    if recent_gone_found and not gone_all:
        for pid in recent_gone_mod.note(follow_state_dir, recent_gone_found, now=now, log=log):
            row = recent_gone_mod.read(follow_state_dir).get(pid) or {}
            log(recent_gone_mod.message(account_name, pid, row))
    if gone_all:
        errors.append(f"gone_all: 取りに行った {gone_tally['tried']} 件がみな「無い」と答えました。"
                      "なぜ: 投稿が一度に消えたより、鍵から口座が見えていない（ページの役が外れた・IG がページから"
                      "外れた）疑いが強いです。通すには: 鍵から口座が見えているかを見て、直ったら次の確かめで戻ります。"
                      "もっと良く: 本当に消したのなら thth retract <口座> <id> --already-gone で記録すると、この知らせは出ません")

    # --- 会話の続く投稿の取り直し（4.4.0）。**失敗は `errors` に積まない**——採取の
    # 終了コードも投稿の道も悪くしない。理由は log に残す（次の回が取り直す）。
    follow = _collect_follow(adapter, account_cfg, reply_follow_mod.pick(follow_due, follow_cfg),
                             now=now, owned=owned, paid_reads=paid_reads, log=log)
    touched.extend(follow["touched"])
    if follow["followed"]:
        follow_state.update({pid: now for pid in follow["followed"]})
        reply_follow_mod.write_state(follow_state_dir, follow_state, now=now,
                                     live_hours=follow_cfg["live_hours"], log=log)

    # --- X の自分の投稿の数字（Owned Reads）: 刻みを跨いだものを 100 本ずつ 1 回で
    if owned_due:
        _collect_owned(adapter, owned_due, now=now, errors=errors, write=write_insight,
                       account_name=account_name)

    # --- Webhook で届いたコメント（Meta 計画 段 6）: 自分の投稿へのものを返信の台帳に写す
    touched.extend(_collect_webhook_replies(adapter, replies_dir, owned, now=now, errors=errors, log=log))
    # --- Threads の Webhook の `delete`（6.2.0・L10）: 出て間もない自分の投稿が消えた記録
    _note_webhook_deletes(account_name, account_cfg, now=now, log=log)

    # --- 利用者から始まった会話（**WhatsApp の芽**・設計 v2 §4.2）
    inbox_touched, inbox_state = _collect_inbox(
        account_cfg, adapter, now=now, errors=errors, log=log, inbox_dir=dirs["inbox"])
    touched.extend(inbox_touched)
    # **board が読む**（`thth board` の `inbox=権限なし`・`--json` の `inbox_state`）。
    # 取りに行かない board に「最後の採取で inbox がどうだったか」を渡す唯一の口。
    write_inbox_state(account_name, inbox_state, now=now)

    # --- アカウント単位の日次（前日ぶん・`clicks` はここでしか取れない）
    account_path = _collect_account_daily(account_name, account_cfg, adapter,
                                           now=now, errors=errors,
                                           account_dir=dirs["insights_account"])
    if account_path:
        touched.append(account_path)
    touched.extend(_reread_account_daily(account_name, account_cfg, adapter, now=now, errors=errors,
                                         account_dir=dirs["insights_account"]))

    return {"touched": sorted(set(touched)), "posts": posts_seen, "errors": errors,
            "inbox": inbox_state, "next_at": jst.iso(next_mark_at[0]) if next_mark_at[0] else None,
            "follow": {k: follow[k] for k in ("requested", "fetched", "new_replies", "failed")}}


def _collect_webhook_replies(adapter, replies_dir: str, owned, *, now, errors: list, log) -> list:
    """Webhook（`feed`・`item: comment`）で届いたコメントのうち、**自分の投稿へのもの**を返信の台帳に写す。

    Meta 計画 段 6 の条件 4。行の形は `conversation()` と同じ（`via: webhook` が付く）で、`thth replies`・
    `unanswered`・`events` がそのまま読む。重複は返信の id で除く（巡回で同じコメントを採っていても 2 行にしない）。
    **取得の記録（`kind: fetch`）は書かない**——巡回の刻みと「最後に採った時刻」は巡回だけのもの。
    自分の投稿でないものは台帳に写さない（記録は `state/<口座>/inbox/` に残る）。
    本文の無い行（Threads・Worker は id と時刻だけを積む）は、写す分だけ `webhook_fill` で読み直す。読めなければ
    写さない（巡回が拾う）。**本文の無い行を台帳に入れない**——入れると巡回が同じ id を既知として飛ばす。
    読めなかった id は `state/<口座>/inbox/fill_failures.json` に残し、間隔を倍にして数回で打ち切る（消された返信を
    毎回読み直さない）。失敗は読み直しの上限（`WEBHOOK_FILL_MAX`）を食わないので、読める行が締め出されない。
    """
    if not getattr(adapter, "WEBHOOK_REPLIES", False):
        return []
    getter = getattr(adapter, "webhook_replies", None)
    if not callable(getter):
        return []
    try:
        rows = getter()
    except Exception as e:  # noqa: BLE001 — 記録が読めなくても採取の他は続ける
        errors.append(f"webhook: {redact_mod.redact(str(e))}")
        return []
    if not rows:
        return []
    mine = {str(pid) for pid in owned()}
    by_post: dict = {}
    for row in rows:
        root = row.get("root_post") if isinstance(row, dict) else None
        if isinstance(root, str) and root in mine and _safe_post_id(root):
            by_post.setdefault(root, []).append(row)
    touched = []
    from . import webhook as webhook_mod
    fill = getattr(adapter, "webhook_fill", None)
    account = getattr(adapter, "webhook_account", None)
    failures = _fill_failures(webhook_mod, account, log) if callable(fill) and account else {}
    fills_left, fails_left, failures_changed = WEBHOOK_FILL_MAX, WEBHOOK_FILL_FAILS_MAX, False
    for post_id, items in sorted(by_post.items()):
        path = os.path.join(replies_dir, f"{postid_mod.to_filename(post_id)}.ndjson")
        known = {reply_row_id(row) for row in _reply_rows(path)}
        fresh = []
        for row in items:
            rid = row.get("message_id")
            if not isinstance(rid, str) or not rid or rid in known:
                continue
            if "text" not in row:
                if (not callable(fill) or fills_left <= 0 or fails_left <= 0
                        or not webhook_mod.fill_due(failures, rid, now)):
                    continue
                try:
                    row = fill(row)
                except Exception as e:  # noqa: BLE001 — 消された返信もここに来る。採取の失敗に数えない
                    webhook_mod.note_fill_failure(failures, rid, now)
                    fails_left -= 1
                    failures_changed = True
                    log(f"Webhook の返信を読み直せません: {rid}（{redact_mod.redact(str(e))}）")
                    continue
                fills_left -= 1
                failures_changed = failures.pop(rid, None) is not None or failures_changed
            known.add(rid)
            fresh.append({**row, "kind": "reply", "post_id": post_id, "collected_at": jst.iso(now)})
        if fresh:
            _append_ndjson(path, fresh)
            touched.append(path)
            log(f"返信 {len(fresh)} 件（Webhook）: {post_id}")
    if failures_changed and account:
        try:
            webhook_mod.save_fill_failures(account, failures, now)
        except (OSError, ValueError) as e:  # 残せなくても次の採取でまた試すだけ
            log(f"Webhook の読み直しの記録を残せません: {redact_mod.redact(str(e))}")
    return touched


def _fill_failures(webhook_mod, account: str, log) -> dict:
    try:
        return webhook_mod.fill_failures(account)
    except (OSError, ValueError) as e:  # 読めなければ記録なしで続ける（採取の他を止めない）
        log(f"Webhook の読み直しの記録を読めません: {redact_mod.redact(str(e))}")
        return {}


def _collect_follow(adapter, account_cfg: dict, due: list, *, now, owned, paid_reads: bool,
                    log) -> dict:
    """会話の続く投稿を取り直す（4.4.0）。`--refresh` と同じ性質: `marks: []`・数は取らない。

    戻り値の `failed` は `[{"post_id", "reason"}]`。**ここで起きた失敗は採取の `errors` に
    入れない**（取り直しは刻みの補いで、取れなくても次の刻み・次の回で埋まる）。
    """
    out = {"requested": len(due), "fetched": 0, "new_replies": 0, "failed": [], "touched": [],
           "followed": []}
    for entry in due:
        pid, reply_path = str(entry["post_id"]), entry["reply_path"]
        try:
            _rows, broken = _read_ndjson_strict(reply_path)
            if broken:
                raise ValueError("台帳が壊れています")
            if paid_reads:
                # 台帳で明示したときだけここに来る（X）。1 回の本数を最小にして代金を抑える。
                limit = getattr(adapter, "CONVERSATION_MIN", None)
                replies = (adapter.conversation(pid, limit=limit) if limit
                           else adapter.conversation(pid))
            else:
                replies = _fetch_replies(adapter, account_cfg, pid, entry["reply_to"], owned)
            # **新しい返信が無ければ利用者の repo に何も書かない**（masaru 10/21）。書けば
            # 20 分おきに利用者の main へ「収集」の commit が積まれ、承認の target がずれる。
            # 取り直した時刻は VM の state（`reply_follow.json`）にだけ持つ。
            known = {reply_row_id(row) for row in _reply_rows(reply_path)}
            if any(reply_row_id(row) and reply_row_id(row) not in known for row in replies):
                新しい = _save_replies(reply_path, pid, replies, now=now,
                                       age_hours=entry["age_hours"], marks=[],
                                       trigger=reply_follow_mod.TRIGGER, source=entry["source"])
            else:
                新しい = []
        except Exception as e:  # 取り直しの失敗で採取も投稿も止めない
            reason = redact_mod.redact(str(e))
            out["failed"].append({"post_id": pid, "reason": reason})
            log(f"返信の取り直しができませんでした（次の回で取り直します）: {pid}: {reason}")
            continue
        out["fetched"] += 1
        out["followed"].append(pid)
        out["new_replies"] += len(新しい)
        if 新しい:
            out["touched"].append(reply_path)
            log(f"返信 {len(新しい)} 件（取り直し）: {pid}")
    return out


def _collect_owned(adapter, due: list, *, now, errors: list, write, account_name: str) -> None:
    """X の自分の投稿の数字を 1 回（100 本ずつ）読み、Threads と同じ刻みの行を足す。

    読めなかったら行を書かない（刻みは進まず、次の実行で読み直す）。応答に無かった
    投稿（X で消した等）は理由を 1 行にまとめて残す。本文・username は応答に無い
    （`tweet.fields` に text を入れていない）。記録が付くまで刻みは進まないので、
    窓（`metric_window_days()`）が切れるまで毎回この 1 行が出る——**記録の付け方を
    同じ行に書く**（関東 10/12 に X の画面で消した 1 本が 3 日で 400 回出ていた）。
    """
    read = getattr(adapter, "owned_metrics", None)
    if not callable(read):
        return  # 自分の投稿の数字の口を持たない有償の媒体（今は無い）。誤りとして積まない
    try:
        # 経過時間を渡す: 30 日の内の投稿だけ、非公開の数（リンクのクリック等）も頼む（監査 11/06 #3）。
        result = read([entry["post_id"] for entry in due], now=now,
                      ages={entry["post_id"]: entry["age_hours"] for entry in due})
    except Exception as e:  # 採取の失敗で投稿を止めない（予算の断りも含む）
        errors.append(f"X の自分の投稿の数字: {redact_mod.redact(str(e))}")
        return
    by_post = result.get("by_post") or {}
    for entry in due:
        found = by_post.get(entry["post_id"])
        if found is None:
            continue
        try:
            metrics, available = adapter_base.metrics_of(found)
        except Exception as e:
            errors.append(f"{entry['post_id']}: owned_metrics: {redact_mod.redact(str(e))}")
            continue
        for name in measured_mod.POST_METRIC_NAMES:
            if name not in available:
                metrics.setdefault(name, None)
        write(metrics=metrics, **entry)
    missing = [entry["post_id"] for entry in due if entry["post_id"] not in by_post]
    if missing:
        errors.append(f"X の自分の投稿の数字: 応答に無かった {len(missing)} 本"
                      f"（X で消した・自分の投稿でない等。rejected={result.get('rejected', 0)}"
                      f"・api_errors={result.get('api_errors', 0)}）: {', '.join(missing[:5])}。"
                      f"X の画面で消したなら thth retract {account_name} <post_id> --already-gone"
                      f" --reason … --by … で記録すると、次から読みに行かない")


_MONTH_RE = re.compile(r"^\d{4}-\d{2}")


# --- inbox の状態（board が読む・本番 P1 2026-09-14）--------------------------
#
# `_collect_inbox()` の結果を `$THTH_ROOT/state/<account>/inbox_state.json` に
# 1 つだけ置く（上書き・追記ではない）。形は
#   {"at": <JST ISO>, "state": "ok" | "permission_missing" | "failed" | "none",
#    "permission": <権限の綴り・permission_missing のときだけ>, "count": <件数>}
# `"none"` は「媒体が `inbox` を持たない」。**`thth board` はこれを読むだけ**
# （取りに行かない）。無ければ「判らない」（`inbox_state: null`）。

INBOX_STATE_FILE = "inbox_state.json"
INBOX_STATE_OK = "ok"
INBOX_STATE_PERMISSION_MISSING = "permission_missing"
INBOX_STATE_FAILED = "failed"
INBOX_STATE_NONE = "none"


def inbox_state_path(account_name: str) -> str:
    return os.path.join(accounts_mod.state_dir_for(account_name), INBOX_STATE_FILE)


def write_inbox_state(account_name: str, state: dict | None, *, now) -> None:
    """最後の採取で inbox がどうだったかを state に置く（**書けなくても採取は止めない**）。"""
    if not isinstance(state, dict):
        return
    path = inbox_state_path(account_name)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": jst.iso(now), **state}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def read_inbox_state(account_name: str) -> dict | None:
    """`inbox_state.json` を読む（無い・読めない・形違いは None＝判らない）。"""
    try:
        with open(inbox_state_path(account_name), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("state"), str):
        return None
    return data


def _inbox_month(row: dict, *, now) -> str:
    """その行を書く月（`<YYYY-MM>.ndjson`）。

    **届いた時刻の月**に置く（採った月ではない）。`timestamp` が無い・読めない
    ときだけ「いま」の月に落とす（行そのものには `timestamp` が残るので、
    あとから「置き場は推測だった」と分かる）。
    """
    stamp = row.get("timestamp")
    if isinstance(stamp, str) and _MONTH_RE.match(stamp):
        return stamp[:7]
    return jst.month_str(now)


def _inbox_known_ids(inbox_dir: str) -> set:
    """`data/sns/inbox/` **配下の全ファイル**に既にある `message_id`（P3-5）。

    月ごとのファイルだけを見ていたので、`timestamp` の無いメッセージ（置き場は
    「いま」の月に推測で決まる）が月をまたぐと 2 度書かれていた。**追記専用の
    台帳で同じ id が 2 行あると、数え直したときに 2 件になる。**
    """
    if not os.path.isdir(inbox_dir):
        return set()
    known: set = set()
    for name in sorted(os.listdir(inbox_dir)):
        if not name.endswith(".ndjson"):
            continue
        known |= {r.get("message_id") for r in _read_ndjson(
            os.path.join(inbox_dir, name))}
    known.discard(None)
    return known


def _collect_inbox(account_cfg: dict, adapter, *, now, errors: list, log,
                    inbox_dir: str) -> tuple:
    """`inbox` を持つアダプタから、利用者が始めた会話を採って追記する。

    戻りは `(touched, state)`。`state` は `write_inbox_state()` の形（`"state"` と
    `"permission"`・`"count"`）。**`PermissionMissing` は `errors` に積まない**
    （本番 P1 2026-09-14）——5 権限のトークンでは `inbox` が毎 run 「権限なし」
    で、それを失敗と呼ぶと `thth run` が 10 分ごとに「採取は完全ではありません」
    を出し続け、**本物の失敗が埋もれる**。権限が無いのは失敗ではなく状態なので
    `{"state": "permission_missing", "permission": …}` として残し、board が
    `inbox=権限なし` の 1 語で出す。**`AdapterError`（本物の失敗）は従来どおり
    `errors`。**

    **芽である**（設計 v2 §4.2）。v2-3 では偽の push 型アダプタでこの配管だけを
    通し、WhatsApp の実装は §7-9 の後。ここでやることは 3 つだけ:

    1. `capabilities()` に `inbox` があるアダプタだけに聞く（無い媒体は呼ばない）。
    2. `data/sns/inbox/<YYYY-MM>.ndjson` に**追記**する。
    3. **`message_id` で重複を除く**（冪等——同じ実行を 2 度走らせても増えない）。
       除く相手は `data/sns/inbox/` **配下の全ファイル**であって、その月の
       ファイルだけではない（独立監査 1・P3-5・2026-09-13）。`timestamp` の
       無いメッセージは「いま」の月に落とすので、**月をまたいだ次の実行で
       同じ `message_id` がもう 1 度書かれていた**（月末 23:00 に採り、
       翌月 01:00 に採ると 2 行）。冪等は「同じ実行を 2 度」だけでなく
       **「日をまたいで何度でも」**でなければ意味が無い。

    **`reply_deadline` はそのまま行に残す**（24 時間の会話窓・設計 v2 §4.1）。
    承認の待ち時間に上限が要るので、**期限を落とすと門が使えなくなる。**
    """
    try:
        capabilities = adapter.capabilities()
    except Exception:
        capabilities = set()
    if "inbox" not in (capabilities or set()):
        return [], {"state": INBOX_STATE_NONE}

    try:
        messages = adapter.inbox()
    except adapter_base.PermissionMissing as e:
        # **状態であって失敗ではない**——`errors` に積まない（`thth run` の
        # 「採取は完全ではありません」を毎 run 出さない）。黙りもしない: log に
        # 1 行、state に 1 つ、board に 1 語。
        log(f"inbox: 権限なし（{redact_mod.redact(str(e))}）")
        return [], {"state": INBOX_STATE_PERMISSION_MISSING,
                    "permission": e.permission,
                    "skipped": INBOX_STATE_PERMISSION_MISSING}
    except Exception as e:
        errors.append(f"inbox: {redact_mod.redact(str(e))}")
        return [], {"state": INBOX_STATE_FAILED}
    if not isinstance(messages, list):
        # **形が違うものを件数として数えない**（`_rows()` と同じ流儀）。
        errors.append(f"inbox: 一覧が配列ではありません（{type(messages).__name__}）")
        return [], {"state": INBOX_STATE_FAILED}

    touched, 欠落 = [], 0
    by_month: dict = {}
    for message in messages:
        row = (dataclasses.asdict(message)
               if dataclasses.is_dataclass(message) and not isinstance(message, type)
               else message)
        if not isinstance(row, dict):
            欠落 += 1
            continue
        if not row.get("message_id"):
            # **id の無い行を、黙って成功件数に含めない**（`_save_replies()` と同じ）。
            欠落 += 1
            continue
        by_month.setdefault(_inbox_month(row, now=now), []).append(row)

    if 欠落:
        errors.append(f"inbox: message_id の無い行が {欠落} 件ありました（書いていません）")

    # **既に書いた `message_id` を、月をまたいで数え上げる**（P3-5）。
    known = _inbox_known_ids(inbox_dir)

    for month, rows in sorted(by_month.items()):
        path = os.path.join(inbox_dir, f"{month}.ndjson")
        fresh = []
        for row in rows:
            mid = row.get("message_id")
            if mid in known:
                continue
            known.add(mid)
            # **管理項目は後に置く**——媒体の行に同名の値があっても上書きさせない。
            fresh.append({**row, "kind": "inbox", "collected_at": jst.iso(now)})
        if not fresh:
            continue
        _append_ndjson(path, fresh)
        touched.append(path)
        log(f"問い合わせ {len(fresh)} 件: {month}")
    return touched, {"state": INBOX_STATE_OK, "count": len(messages)}


def _collect_account_daily(account_name, account_cfg, adapter, *, now, errors,
                            account_dir: str) -> str | None:
    """**前日の閉じた 1 日**を 1 行だけ記録する（外部レビュー §4-a）。

    当日ぶんを取ると、そのあとに起きた反応が記録に入らない。閉じた日だけ取る。

    **持たない媒体では呼ばない**（capability `account_insights`・T3・2026-09-13）。
    以前はここが媒体を問わず `adapter.account_insights()` を呼んでいたので
    （T0 の残件）、Bluesky・Mastodon では毎回 `AttributeError` を捕まえて
    `errors` に `account_insights: …` を積み、**採取が「1 本でも失敗したか」で
    非ゼロ終了し続けた**。「そもそも媒体に無い」を「失敗」と呼ばない
    ——`insights` の `available` で views を扱ったのと同じ筋（設計 v2 §4.2）。
    """
    try:
        capabilities = adapter.capabilities()
    except Exception:   # noqa: BLE001 — 能力を答えられない実装は「持たない」扱い
        capabilities = set()
    if "account_insights" not in (capabilities or set()):
        return None

    # 最初に読むのは、その媒体の 1 日が締まってから（`DAILY_READ_DAYS`・facebook は 2 日後）。
    target = (jst.to_jst(now) - datetime.timedelta(days=_daily_read_days(adapter)[0])).date()
    path = _daily_path(account_dir, account_name, target)
    if any(row.get("date") == target.isoformat() for row in _read_ndjson(path)):
        return None
    row = _read_account_day(account_name, account_cfg, adapter, target, now=now, errors=errors)
    if row is None:
        return None
    _append_ndjson(path, [row])
    return path


# Meta の insights は since・until で 90 日まで。それより古い日は読み直さない（端は余らせる）。
DAILY_AGAIN_MAX_DAYS = 88


def _daily_read_days(adapter) -> tuple:
    """日次を読む回（その日から何日後か）。1 つ目が最初の読み、あとは読み直し。名乗らない媒体は翌日に 1 回。"""
    return tuple(getattr(adapter, "DAILY_READ_DAYS", None) or (1,))


def _daily_path(account_dir, account_name, day) -> str:
    return os.path.join(account_dir, f"{account_name}-{day.strftime('%Y-%m')}.ndjson")


def latest_daily_rows(rows) -> list:
    """同じ日付の行が複数あれば、**後から足した行**（読み直し・`reread`）だけを返す。元の行は台帳に残る。"""
    out, at = [], {}
    for row in rows:
        day = row.get("date") if isinstance(row, dict) else None
        if isinstance(day, str) and day in at:
            out[at[day]] = row
            continue
        if isinstance(day, str):
            at[day] = len(out)
        out.append(row)
    return out


def _reread_account_daily(account_name, account_cfg, adapter, *, now, errors, account_dir,
                          back_days: int | None = None) -> list:
    """台帳にある日を読み直し、`reread: true` の行を**足す**（前の行は消さない・12/12）。

    媒体の数は翌日の 0 時台にはまだ締まっていない（facebook の 1 日は日本時間 16〜17 時に終わり、そのとき
    読むと 0 が残った）。`DAILY_READ_DAYS` の回を過ぎていて、その回より前にしか読んでいない日だけを読む。
    途中で失敗したら、そこまでを残して止める（次の採取が続きを読む）。
    """
    days = _daily_read_days(adapter)
    if len(days) < 2:
        return []
    today = jst.to_jst(now).date()
    touched = []
    for back in range(back_days or days[-1], days[0] - 1, -1):
        day = today - datetime.timedelta(days=back)
        path = _daily_path(account_dir, account_name, day)
        rows = [r for r in _read_ndjson(path) if r.get("date") == day.isoformat()]
        if not rows:
            continue
        last = rows[-1]
        seen = jst.parse(last.get("collected_at")) if isinstance(last.get("collected_at"), str) else None
        due = day + datetime.timedelta(days=max(d for d in days if d <= back))
        if seen is not None and jst.to_jst(seen).date() >= due:
            continue
        before = len(errors)
        row = _read_account_day(account_name, account_cfg, adapter, day, now=now, errors=errors)
        if row is None:
            if len(errors) > before:
                break
            continue
        # 前に取れて今回取れなかった数は、前の行の数を残す（0 や欠けで上書きしない）。
        old = last.get("metrics") if isinstance(last.get("metrics"), dict) else {}
        kept = {k: v for k, v in old.items() if k not in row["metrics"]}
        # その日の数でなく**読んだ時点の数**（Threads・Instagram のフォロワー）は、初めに読んだ値のまま。
        kept.update({k: old[k] for k in getattr(adapter, "DAILY_POINT_IN_TIME", ()) or () if k in old})
        row["metrics"] = {**row["metrics"], **kept}
        row["reread"] = True
        row["replaces"] = last.get("collected_at")
        _append_ndjson(path, [row])
        touched.append(path)
    return sorted(set(touched))


def _collect_daily_again(account_name, *, adapter, now, log) -> dict:
    """`thth collect <口座> --daily-again`: 口座の日次だけを、読み直せる所まで読み直す。"""
    from . import leave_gate
    now = now if now is not None else jst.now_jst()
    account_cfg = accounts_mod.load_account(account_name)
    adapter = leave_gate.bind(adapter, account_cfg)
    errors: list = []
    touched: list = []
    if len(_daily_read_days(adapter)) < 2:
        log(f"{account_name}: この媒体の日次は読み直しません（読み直す媒体は facebook・instagram・threads）")
    else:
        touched = _reread_account_daily(
            account_name, account_cfg, adapter, now=now, errors=errors, back_days=DAILY_AGAIN_MAX_DAYS,
            account_dir=accounts_mod.data_dirs(account_cfg, account_name)["insights_account"])
    return {"touched": touched, "posts": 0, "errors": errors, "inbox": None, "next_at": None, "follow": None}


def _read_account_day(account_name, account_cfg, adapter, target, *, now, errors) -> dict | None:
    """`target` の 1 日を媒体に訊いて台帳の 1 行を作る（書かない）。読めなければ None。"""
    day = target.isoformat()
    start = datetime.datetime.combine(target, datetime.time(0, 0), tzinfo=jst.JST)
    end = start + datetime.timedelta(days=1)
    token = accounts_mod.load_token(account_cfg) or {}
    user_id = token.get("user_id") or account_cfg.get("user_id")
    if not user_id:
        return None
    try:
        metrics = adapter.account_insights(
            user_id, since=str(int(start.timestamp())), until=str(int(end.timestamp())))
    except Exception as e:
        errors.append(f"account_insights: {redact_mod.redact(str(e))}")
        return None
    # 取れなかった指標の名前（facebook・Meta 計画 段 1）。指標と混ぜず行に別に持つ——
    # **0 で埋めない**（投稿の数の `unavailable` と同じ作法）。Threads は返さない。
    unavailable = None
    if isinstance(metrics, dict) and isinstance(metrics.get("unavailable"), dict):
        metrics = dict(metrics)
        unavailable = metrics.pop("unavailable")
    if not metrics:
        if unavailable:
            errors.append("account_insights: 指標が 1 つも取れませんでした（unavailable: "
                          + ",".join(sorted(unavailable)) + "）")
        return None
    row = {"account": account_name, "date": day, "collected_at": jst.iso(now), "metrics": metrics}
    if unavailable:
        row["unavailable"] = unavailable
    return row


# **誰がこの採取を始めたか**（`runs` の `trigger`・引継ぎ 2026-09-15 §3-D）。
TRIGGER_MANUAL = "manual"   # 人が `thth collect` を手で打った
TRIGGER_RUN = "run"         # `thth run`（口座の回・見回りか古い timer が起こす）の中から


def run_collect(account_name: str, *, adapter=None, now=None, log=print,
                 trigger: str | None = None, wait=0, mode: str = MODE_FULL,
                 record_idle: bool = True, report: dict | None = None) -> int:
    """`thth collect <account>`／`thth run` から呼ぶ入口。**runs に 1 行残す。**

    中身は `_collect_entry()`。ここはその周りの薄い包みで、**採取を 1 度走らせた
    という事実を `state/<account>/runs-YYYY-MM.ndjson` に残す**のが仕事
    （引継ぎ 2026-09-15 §3-D）。それまで採取は runs に何も残しておらず、
    **手で打った `thth collect` も timer 経由の採取も、後から見分けられない
    どころか、走ったこと自体が台帳に無かった**（`thth run` の投稿の行はあるが、
    採取が走ったかはそこからは読めない）。`thth maintain` が
    `action: "maintain"` を毎回書くのと同じ扱いにする。

    `trigger` は `TRIGGER_MANUAL`（手で打った）か `TRIGGER_RUN`（`thth run` の
    中から）。**省略は `None`＝「名乗っていない」**——道具の中から直に呼ばれた
    場合で、`"manual"` と読み替えない（判らないことを判った形で残す）。
    """
    now = now if now is not None else jst.now_jst()
    info: dict = {"mode": mode}
    rc = _collect_entry(account_name, adapter=adapter, now=now, log=log, info=info,
                        wait=wait)
    # 6.2.0（L13）: 何もしなかった採取（触ったファイルが無く・失敗も無い）は runs に書かない。全件の見直しの回
    # （`record_idle`）は今までどおり 1 行（「この刻みで採取が走った」ことそのものが見たい情報）。
    idle = rc == 0 and not info.get("touched") and not info.get("skipped") and not info.get("errors")
    if record_idle or not idle:
        _record_collect_run(account_name, rc=rc, trigger=trigger, now=now, info=info)
    if report is not None:
        report.update({k: info.get(k) for k in ("next_at", "skipped", "touched", "posts")})
    # Meta 計画 段 4（D-5）: この口座を結んだ広告の口座を読む（読むだけ・失敗で採取を失敗にしない）。
    if info.get("skipped") != "no_account":
        try:
            from .ads import watch as ads_watch
            ads_watch.collect_linked(account_name, now=now, log=log)
        except Exception:  # noqa: BLE001 — 広告の読みで口座の採取を落とさない
            pass
    return rc


def _record_collect_run(account_name: str, *, rc: int, trigger, now, info: dict) -> None:
    """採取 1 回を `runs` に 1 行（`action: "collect"`・設計 §4.6）。

    **毎回書く**——「この刻みで採取が走った」ことそのものが見たい情報だから
    （走らなかった刻みを後から見分けられる）。**台帳を引けなかったときだけ
    書かない**（`state/<その名前>/` を作ってしまうと、打ち間違えた名前の
    置き場が board の目の前に残る）。**記録の失敗で採取を失敗にしない。**
    """
    if info.get("skipped") == "no_account":
        return
    try:
        state_dir = accounts_mod.state_dir_for(account_name)
    except accounts_mod.AccountError:
        return
    try:
        runs_mod.append_run(state_dir, {
            "account": account_name,
            "run_id": "collect-" + jst.iso(now),
            "mode": "collect",
            "action": "collect",
            "file": None,
            "post_id": None,
            # **見に行った投稿の本数**（`None` は「そこまで行かなかった」——
            # token が無い・repo を同期できない・ロックが空かなかった）。
            # **0 と混ぜない**（`_append_run()` の `collected` と同じ物差し）。
            "collected": info.get("posts"),
            "refreshed": False,
            "quota": None,
            "status": "ok" if rc == 0 else "error",
            "error": redact_mod.redact("・".join(info["errors"])[:220])
                     if info.get("errors") else (info.get("skipped") if rc else None),
            "trigger": trigger,
        }, jst.month_str(now))
    except OSError:
        # **記録が書けなくても採取は成功のまま**（台帳は git に載る側で、
        # runs は state 側。片方が書けないことで他方を巻き戻さない）。
        pass


def _note(info: dict, result: dict) -> None:
    """`collect_once()` の結果のうち、runs に残す要点だけを写す（本文は写さない）。"""
    info["posts"] = result.get("posts")
    info["next_at"] = jst.parse(result["next_at"]) if isinstance(result.get("next_at"), str) else None
    info["touched"] = len(result.get("touched") or [])
    info["errors"] = list(result.get("errors") or [])


def _collect_entry(account_name: str, *, adapter, now, log, info: dict, wait=0) -> int:
    """採取の本体（ロック・同期・push まで）。`info` に結果の要点を書き残す。

    **投稿と同じ clone ロックを取る**（同じ作業ツリーに書くので）。同期できなければ
    採取しない（fail-closed。書いたものが push できない状態を作らない）。

    採取は**部分的な成功を許す**——1 本の投稿で失敗しても他は続け、次の実行で
    埋まる。投稿と違って取り返しがつくため。終了コードは「1 本でも失敗したか」。
    """
    from . import lock as lock_mod

    try:
        account_cfg = accounts_mod.load_account(account_name)
    except accounts_mod.AccountError as e:
        log(str(e))
        info["skipped"] = "no_account"
        return 2
    repo_dir = account_cfg.get("repo_dir")

    if adapter is None:
        token = accounts_mod.load_token(account_cfg)
        if token is None:
            log(f"token が無いので採取しません: {account_name}")
            info["skipped"] = "no_token"
            return 2
        adapter = core._default_adapter_factory(account_cfg, token)

    # **「持たない」と「使えない」を分ける**（監査 2 回目・P2-1）。
    # `repo_dir` が一時的に見えないだけ（mount が落ちた・clone を移した・`.git` を
    # 退避した・権限が変わった）で state に転ぶと、書いたものが版管理にも
    # `thth board` の「未送信」にも出ない。**断れば人は直しに行ける。**
    状態 = accounts_mod.repo_state(account_cfg)
    if 状態 == accounts_mod.REPO_BROKEN:
        log(f"repo を同期できないので採取しません: "
            f"{accounts_mod.repo_problem(account_cfg)}")
        info["skipped"] = "repo_broken"
        return 2

    # **repo を持たないなら git を一切呼ばない**（設計 v2.0.1 §1・2026-09-14）。
    # 以前はここで `return 0` していた——「送信専用アカウントは採るものが無い」
    # という前提だったが、**`thth send` で出した投稿こそ採るものだった。**
    # 置き場は `$THTH_ROOT/state/<account>/data/sns/…`（`accounts.data_dirs()`）で、
    # 版管理の相手がいないので、同期も commit も push もしない。**ただしロックは
    # 取る**（監査 2 回目・P2-2）——同じ account の採取が 2 本走れば、追記専用の
    # 台帳に同じ行が 2 度入る。
    if 状態 == accounts_mod.REPO_NONE:
        account_lock = lock_mod.AccountLock(
            accounts_mod.account_lock_path_for(account_name))
        try:
            lock_mod.acquire(account_lock, wait)
        except lock_mod.LockBusy:
            # **`wait` 秒まで待って、空かなければ見送る**（repo 付きと同じ作法。次の実行で採る）。
            log(f"別の実行が使っているので採取を見送ります: {account_name}")
            info["skipped"] = "locked"
            return 0
        try:
            result = collect_once(account_name, adapter=adapter, now=now, log=log,
                                  mode=info.get("mode") or MODE_FULL)
        finally:
            account_lock.release()
        _note(info, result)
        if result["touched"]:
            log(f"採取しました: {len(result['touched'])} ファイル"
                f"（投稿 {result['posts']} 本を見ました・repo が無いので state に"
                f"置きました。git には載せません）")
        for problem in result.get("errors") or []:
            log(f"採れなかったもの: {problem}")
        return 1 if result["errors"] else 0

    repo_lock = lock_mod.AccountLock(accounts_mod.repo_lock_path_for(repo_dir))
    try:
        lock_mod.acquire(repo_lock, wait)
    except lock_mod.LockBusy:
        log(f"repo を別の実行が使っているので採取を見送ります: {repo_dir}")
        info["skipped"] = "locked"
        return 0  # 次の実行（10 分後）で採る

    try:
        synced, sync_err, _sha = writeback.sync_repo(repo_dir)
        if not synced:
            log(f"repo を同期できないので採取しません: {sync_err}")
            info["skipped"] = "not_synced"
            return 2

        # sparse-checkout の定義の外に置き場があれば採らない・書かない（4.2.2・設計 S6 §17・はてなの反応と同じ形）。
        # 見るのは SNS の採取が書く置き場だけ（はてなの反応の置き場は `hatena_reactions` が見る）。
        dirs = accounts_mod.data_dirs(account_cfg, account_name)
        outside = writeback.sparse_outside_dirs(
            repo_dir, [dirs[key] for key in ("insights_posts", "insights_account", "replies", "inbox",
                                             "engagements")])
        if outside:
            log(f"採取しません: {outside}")
            info["skipped"] = "sparse_outside"
            return 1

        result = collect_once(account_name, adapter=adapter, now=now, log=log,
                              mode=info.get("mode") or MODE_FULL)
        _note(info, result)

        # T9-1: 絡みの台帳（`_send_locked` が書いた行も含む）は `collect_once()`
        # の `touched` に一度も現れない。採取で他に何も触らなくても、絡みの
        # 台帳に未追跡・変更があれば同じ commit に含める。
        engagement_paths = _pending_engagement_paths(repo_dir, account_cfg, account_name)
        # 前の回に push できず取り消した分も同じ commit に入れる（運用 2026-11-07）。
        leftovers = _pending_collect_paths(repo_dir, account_cfg, account_name)
        all_touched = sorted({os.path.realpath(p) for p in
                              [*result["touched"], *engagement_paths, *leftovers]})

        rel = [os.path.relpath(os.path.realpath(p), os.path.realpath(repo_dir)) for p in all_touched]
        # 6.2.0: 置き場が repo の .gitignore で無視されていれば、push の失敗を毎回出さず、前向きな断りを 1 回だけ出す
        # （`docs/依頼_music-research_返信の置き場_2026-12-01.md`）。無視されていない分は今までどおり載せる。
        ignored = _ignored_rels(repo_dir, rel)
        if rel:
            # 載せる物がある回だけ控えを動かす（何も採らなかった回で控えを消すと、次の回にまた言ってしまう）。
            _note_ignored(repo_dir, account_cfg, account_name, ignored, log=log)
        if ignored:
            info["ignored"] = sorted(ignored)
            rel = [r for r in rel if r not in ignored]
        if rel:
            pushed, push_err = writeback.commit_and_push(
                repo_dir, rel_path=rel,
                message=f"収集: {len(rel)} ファイル（{account_name}）")
            if not pushed:
                # **未 push の commit を残さない。** 残すと `HEAD != @{u}` になり、
                # 次回以降の同期検査が投稿ごと止める（第 6 巡 P1-1）。中身は
                # ファイルに残るので、次の実行が commit し直す。
                undone = _undo_local_commit(repo_dir)
                log(f"採取したものを push できませんでした: {push_err}")
                log("送れていない採取はファイルに残しました"
                    + ("（commit は取り消したので投稿は止まりません）。"
                       if undone else
                       "。**commit を取り消せませんでした。投稿が止まる可能性があります。**")
                    + " `thth board` の 未送信 に出ます。次の実行で送り直します。")
                info["skipped"] = "not_pushed"
                return 1
            log(f"採取しました: {len(rel)} ファイル（投稿 {result['posts']} 本を見ました）")
        # **採れなかった理由を、どこにも出さずに捨てていた**（運用セッション指摘
        # 2026-09-12）。`errors` を集めて終了コードにはしていたが、**中身を
        # log に出していなかった。** そのため「返信の 1h と 6h がなぜ失敗したか」が
        # 後から追えなくなった（journal にも残っていない）。
        # **失敗の理由は、失敗した回にしか書けない。**
        for problem in result.get("errors") or []:
            log(f"採れなかったもの: {problem}")
    finally:
        repo_lock.release()

    for err in result["errors"]:
        log("採取の失敗: " + err)
    return 1 if result["errors"] else 0


def owned_post_ids(account_name: str, account_cfg: dict, *, errors: list) -> set:
    """この account が出した投稿の `post_id`（**採集と同じ母集団・年齢の窓は掛けない**）。

    返信の台帳（`data/sns/replies/<post_id>.ndjson`）は、同じ repo を持つ
    account（threads／bluesky／mastodon の 3 口座など）の間で**置き場を共有する**。
    ファイル名は post_id だけで account を持たず、古い行は `account`・`medium` も
    持たない——読み手が置き場の全ファイルを読むと、他 account の返信まで
    自分のものとして返していた（3.1.1・`thth replies kopicha-bluesky` が
    Threads の返信 32 行を返した実測）。読み手はここで母集団を絞る。

    母集団は `collect_once()`・`_refresh_targets()` と同じ（queue の
    `front_matter.account == name`・束の段・`sent/`）。**読むだけ**なので照合先
    （`tree_sha`）は取らない——所有の判定に要るのは front-matter の account と
    post_id だけで、git を呼ばない。読めなかった束・記録は `errors` に積む。
    """
    files = []
    if account_cfg.get("repo_dir") and account_cfg.get("queue_dir"):
        files = core.list_queue_files(account_cfg, tree_sha=None)
    out = set()
    for qf in _with_sent_posts(
            _with_bundle_posts(files, account_name, account_cfg, errors=errors),
            account_name, account_cfg, errors=errors):
        if qf.malformed or qf.front_matter.get("account") != account_name:
            continue
        pid = qf.front_matter.get("post_id")
        if pid:
            out.add(str(pid))
    return out

def _queue_parents(account_name: str, account_cfg: dict, *, errors: list) -> dict:
    """queue（束の段を含む）の原稿が持つ返信先（`post_id` → `reply_to`）。"""
    files = []
    if account_cfg.get("repo_dir") and account_cfg.get("queue_dir"):
        files = core.list_queue_files(account_cfg, tree_sha=None)
    out = {}
    for qf in _with_bundle_posts(files, account_name, account_cfg, errors=errors):
        fm = qf.front_matter
        if qf.malformed or fm.get("account") != account_name:
            continue
        if fm.get("post_id") and fm.get("reply_to"):
            out[str(fm["post_id"])] = fm["reply_to"]
    return out


# --- 臨時の取り直し（masaru 指示 2026-09-12・外部レビュー B）------------------

def _refresh_targets(account_name: str, account_cfg: dict, *, now, errors: list,
                      post_id: str | None) -> tuple:
    """取り直す対象を選ぶ。**定期取得と同じ選び方**（別の母集団を作らない）。

    戻り値は `(対象, 断り)`。対象は `(post_id, 経過時間, 出所)` の組
    （出所は `"queue"` か `"sent"`・設計 v2.0.1 §3）。**`--post` が対象外なら
    理由を返し、別 account や全投稿へ落とさない。**
    """
    repo_dir = account_cfg.get("repo_dir") or ""
    collect_days = int(account_cfg.get("collect_days", 14) or 14)
    files = core.list_queue_files(account_cfg,
                                   tree_sha=writeback.upstream_sha(repo_dir))
    対象 = []
    # **定期取得と同じ母集団**——`sent/`（同席の様態）もここに入る（v2.0.1 §2）。
    for qf in _with_sent_posts(
            _with_bundle_posts(files, account_name, account_cfg, errors=errors),
            account_name, account_cfg, errors=errors):
        if qf.malformed:
            continue
        fm = qf.front_matter
        if fm.get("account") != account_name:
            continue
        pid, posted_at_raw = fm.get("post_id"), fm.get("posted_at")
        if not pid or not posted_at_raw:
            continue
        # **`post_id` をそのままパスにしない**（独立検収 B・2026-09-12）。
        # `../../../脱出` のような値で、**取った会話が repo の外に落ちていた**
        # ——版管理からも `thth replies` の読み口からも消えるのに、
        # **表示は「取れた 1 本」で成功に見えた。**
        if not _safe_post_id(pid):
            errors.append(f"post_id がファイル名に使えません（空・`.`・`..`・NUL・長すぎる）: {pid!r}")
            continue
        # **定期取得と同じ読み方**（`jst.parse()`・監査 2 回目・P3-11）。
        # ここだけ素の `fromisoformat` だったので、**媒体が `Z` で返した
        # `posted_at` は `--refresh` の母集団から落ちていた。**
        #
        # **時間帯の無い `posted_at` で全体を止めない**（独立検収 B・2026-09-12）。
        # `fromisoformat` は通るのに、引き算で `TypeError` が**外まで抜けて、
        # 他の正常な投稿も一切取り直せなかった。**
        posted_at = jst.parse(posted_at_raw)
        if posted_at is None:
            errors.append(f"{pid}: posted_at を読めません（{posted_at_raw!r}）")
            continue
        age = (now - posted_at).total_seconds() / 3600.0
        if age < 0 or age > collect_days * 24:
            continue
        対象.append((pid, age, _source_of(qf)))
    if post_id is None:
        return (対象, None)
    見つけた = [t for t in 対象 if t[0] == post_id]
    if 見つけた:
        return (見つけた, None)
    return ([], f"{post_id} は、この account の収集対象ではありません"
                 f"（別 account・対象期間外・未公開・未知のいずれか）。"
                 f"**別の投稿では代用しません**")


def refresh_replies(account_name: str, *, adapter=None, now=None, log=print,
                     post_id: str | None = None, wait=0) -> dict:
    """**刻みを待たずに会話を取り直す**（`thth replies <account> --refresh`）。

    **定期取得と何が違うか**——対象の選び方・保存・重複除去は**同じものを使う**。
    違うのは 3 つだけ。

    1. **刻みを見ない**（`due_marks` を通さない）。いつでも取りに行く。
    2. **刻みを進めない**（`marks: []` で記録する）。臨時の取得を「24h の数」に
       化けさせない。
    3. **`insights` を取らない。** 投稿・返信の送信も、承認も、トークン更新もしない。

    **API 成功・保存成功・push 成功を分けて返す**（外部レビュー B）。
    """
    from . import lock as lock_mod

    now = now if now is not None else jst.now_jst()
    out = {"account": account_name, "requested": 0, "fetched": 0, "new_replies": 0,
            "failed": [], "skipped": None, "saved": False,
            "remote": "unknown", "checked_at": jst.iso(now), "errors": []}
    try:
        account_cfg = accounts_mod.load_account(account_name)
    except accounts_mod.AccountError as e:
        out["errors"].append(str(e))
        out["skipped"] = "account_error"
        return out
    repo_dir = account_cfg.get("repo_dir")
    # **repo が無くても取り直せる**（設計 v2.0.1 §1・2026-09-14）。以前はここで
    # `no_repo` として見送っていたので、**同席専用の account の返信は
    # `--refresh` でも取れなかった。** 置き場は `accounts.data_dirs()` が決め、
    # git は repo があるときだけ触る。
    #
    # **「持たない」と「使えない」を分ける**（監査 2 回目・P2-1）。使えないなら
    # 取り直さない（`not_synced`）——黙って state に転ばせない。
    状態 = accounts_mod.repo_state(account_cfg)
    if 状態 == accounts_mod.REPO_BROKEN:
        out["skipped"] = "not_synced"
        out["errors"].append(f"repo を同期できないので取り直しません: "
                              f"{accounts_mod.repo_problem(account_cfg)}")
        return out
    repo_backed = 状態 == accounts_mod.REPO_OK

    if adapter is None:
        token = accounts_mod.load_token(account_cfg)
        if token is None:
            out["skipped"] = "no_token"
            out["errors"].append(f"token が無いので取り直せません: {account_name}")
            return out
        adapter = core._default_adapter_factory(account_cfg, token)

    # **repo が無くてもロックは取る**（監査 2 回目・P2-2）。同じ account の
    # 取り直しが 2 本走れば、追記専用の台帳に同じ返信の行が 2 度入る——
    # **ロックが守っていたのは repo ではなく台帳**だった。busy は見送り（repo 付きと
    # 同じ作法）。
    repo_lock = lock_mod.AccountLock(
        accounts_mod.repo_lock_path_for(repo_dir) if repo_backed
        else accounts_mod.account_lock_path_for(account_name))
    try:
        lock_mod.acquire(repo_lock, wait)
    except lock_mod.LockBusy:
        # **待たない。** 投稿を塞ぐより見送る（定期取得と同じ扱い）。
        out["skipped"] = "locked"
        log(f"別の実行が使っているので取り直しを見送ります: "
            f"{repo_dir if repo_backed else account_name}。--wait <秒> で空くのを待てます")
        return out

    replies_dir = accounts_mod.data_dirs(account_cfg, account_name)["replies"]
    touched = []
    try:
        if repo_backed:
            synced, sync_err, _sha = writeback.sync_repo(repo_dir)
            if not synced:
                out["skipped"] = "not_synced"
                out["errors"].append(f"repo を同期できないので取り直しません: {sync_err}")
                return out

        対象, 断り = _refresh_targets(account_name, account_cfg, now=now,
                                      errors=out["errors"], post_id=post_id)
        if 断り:
            out["skipped"] = "out_of_scope"
            out["errors"].append(断り)
            return out
        out["requested"] = len(対象)
        if not 対象:
            # **「取るものが無い」と「送れなかった」を同じにしない**
            # （独立検収 B・2026-09-12）。
            out["remote"] = "nothing_to_send"

        parents = _sent_parents(account_name)
        parents.update(_queue_parents(account_name, account_cfg, errors=[]))
        owned = _owned_once(account_name, account_cfg)
        for pid, age, 出所 in 対象:
            reply_path = os.path.join(replies_dir,
                                       f"{postid_mod.to_filename(pid)}.ndjson")
            # **壊れた台帳には追記しない**（その対象の失敗にする）。
            _rows, broken = _read_ndjson_strict(reply_path)
            if broken:
                out["failed"].append({"post_id": pid, "reason": "台帳が壊れています"})
                continue
            try:
                replies = _fetch_replies(adapter, account_cfg, pid, parents.get(str(pid)), owned)
            except Exception as e:
                out["failed"].append({"post_id": pid,
                                       "reason": redact_mod.redact(str(e))})
                continue
            try:
                新しい = _save_replies(reply_path, pid, replies, now=now,
                                       age_hours=age, marks=[], trigger="refresh",
                                       source=出所)
            except OSError as e:
                # **保存できないことを、その投稿の失敗にする**（独立検収 B・
                # 2026-09-12）。以前は `PermissionError` が外まで抜けて、
                # **2 本目以降が一切取れず、`failed` にも 1 件も入らなかった。**
                # API の失敗は 1 本で済むのに、保存の失敗だけ全体が落ちていた。
                out["failed"].append({"post_id": pid,
                                       "reason": f"保存できません: "
                                                  f"{redact_mod.redact(str(e))}"})
                continue
            touched.append(reply_path)
            out["fetched"] += 1
            out["new_replies"] += len(新しい)

        if touched and not repo_backed:
            # **repo が無ければ書いて終わり**（設計 v2.0.1 §1）。state は VM の
            # ローカルで、版管理の相手がいない。「送れていない」とは言わない
            # ——送る先が無いことを失敗と呼ばない。
            out["saved"] = True
            out["remote"] = "local_only"
        elif touched:
            rel = [os.path.relpath(os.path.realpath(p), os.path.realpath(repo_dir))
                   for p in touched]
            out["saved"] = True
            pushed, push_err = writeback.commit_and_push(
                repo_dir, rel_path=rel,
                message=f"返信の取り直し: {len(rel)} ファイル（{account_name}）")
            if pushed:
                out["remote"] = "synced"
            else:
                out["remote"] = "not_synced"
                # **未 push の commit を一度も残さない**（masaru 裁定 2026-09-11・
                # 第 6/7 巡 P1。独立検収 B・2026-09-12 で**この入口だけ抜けて
                # いた**のが見つかった）。
                #
                # `commit_and_push` は add／commit／push の失敗を同じ False に
                # まとめるので、**「commit があるか」を自分で見てから**取り消す。
                # add／commit が失敗していれば HEAD は動いていないので、何もしない。
                #
                # **残すと `HEAD != @{u}` になり、`sync_repo()` がそれを拒否して
                # 投稿も採取も止まる。** 臨時の取り直しが 1 回失敗しただけで、
                # 以後 10 分ごとの timer が何もしなくなる。
                if _has_unpushed_commit(repo_dir):
                    undone = _undo_local_commit(repo_dir)
                    out["errors"].append(
                        f"保存はできましたが送れていません: {push_err}"
                        + ("（commit は取り消したので投稿は止まりません。"
                            "中身はファイルに残っています）"
                            if undone else
                            "。**commit を取り消せませんでした。"
                            "投稿が止まる可能性があります。**"))
                else:
                    out["errors"].append(
                        f"保存はできましたが送れていません: {push_err}"
                        f"（commit は作られていません）")
    finally:
        repo_lock.release()
    return out
