"""`thth account <name>`: 1 アカウントの状態を一枚で述べる（masaru 指摘 2026-09-10）。

**なぜ要るか。** 2026-09-10 の本番切り替えのとき、統括は「このアカウントはいま
投稿できる状態か」を答えるために、その場限りのスクリプトを書いて ssh で
つなぎ合わせた——台帳・clone の有無・upstream・sparse-checkout・queue_dir の
有無・トークン・timer・`production`・inflight。**その問いに答える口が無かった。**
masaru に「アカウント別の台帳が欲しそう」と指摘されて作った。

**方針は他と同じ「確認できたものだけを通す」。** 「たぶん大丈夫」を言わない。
判らないものは **判らないと言う**（例: この機械に systemd が無ければ timer の
状態は「判りません」であって「無効」ではない）。最後に **投稿できる状態かどうか
の 1 行**を出す——これがこの口の存在理由。

秘密は扱わない。トークンは残り日数と状態だけ（`thth.maintain` と同じ判定）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from . import gitopts
from . import accounts as accounts_mod
from . import adapters as adapters_mod
from . import bundle as bundle_mod
from . import postid as postid_mod
from . import core
from . import inflight as inflight_mod
from . import jst
from . import jst as jst_mod
from . import maintain as maintain_mod
from . import queuefile
from . import topics as topics_mod
from . import redact as redact_mod
from . import select as select_mod
from . import sent as sent_mod
from . import writeback as writeback_mod
from .adapters import base as adapter_base

# 「投稿できる」と言うために確認できていなければならないこと。**ここに並ぶのは
# すべて「確認できた」形**（「〜でない」を数え上げない・規約 12）。
READY_CHECKS = ["ledger", "token", "repo", "queue_dir", "production", "no_inflight"]


LEDGER_SOURCE = "ledger"          # 台帳（保存済みの行）
API_SOURCE = "api_observed"        # API（実行時点で叩いた値）
DRAFT_TOPIC = "draft_front_matter"  # 原稿由来の記録値
API_TOPIC = "api_topic_tag"         # API 観測値（**付与の主体は未確認**）

# 24 時間の刻みとして扱ってよい実経過の幅。**刻みの名前だけで揃えない。**
# `thth run` は 10 分ごとなので、刻みを跨いだ直後に採れば 24.0〜24.2h に入る。
# ここを広く取ると「1 日の値」と「3 日の値」が同じ中央値に混ざる。
AGE_BAND_HOURS = {24: (24.0, 30.0)}


def _git(repo_dir: str, args: list):
    return subprocess.run(gitopts.git(repo_dir, *args), capture_output=True, text=True)


def _repo_state(account_cfg: dict) -> dict:
    """clone の状態。**存在・git・upstream・一致・queue_dir を別々に述べる。**"""
    repo_dir = account_cfg.get("repo_dir") or ""
    out = {
        "repo_dir": repo_dir,
        "exists": bool(repo_dir) and os.path.isdir(repo_dir),
        "is_git": False,
        "branch": None,
        "upstream": None,
        "synced": False,       # HEAD == @{u}（＝いま照合先にできる commit がある）
        "head": None,
        "sparse": None,
        "queue_dir": None,
        "queue_dir_exists": False,
    }
    # queue_dir は repo が無くても**どこを見ているか**を述べる（「None がありません」と
    # 言わない。人が直すべき場所を毎回示す）。
    out["queue_dir"] = os.path.join(repo_dir, account_cfg.get("queue_dir") or "")
    out["queue_dir_exists"] = os.path.isdir(out["queue_dir"])
    if not out["exists"]:
        return out

    if _git(repo_dir, ["rev-parse", "--git-dir"]).returncode != 0:
        return out
    out["is_git"] = True

    branch = _git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch.returncode == 0:
        out["branch"] = branch.stdout.strip()
    upstream = _git(repo_dir, ["rev-parse", "--abbrev-ref", "@{u}"])
    if upstream.returncode == 0:
        out["upstream"] = upstream.stdout.strip()

    sha = writeback_mod.upstream_sha(repo_dir)
    out["synced"] = sha is not None
    out["head"] = sha or (_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip() or None)

    sparse = _git(repo_dir, ["sparse-checkout", "list"])
    if sparse.returncode == 0 and sparse.stdout.strip():
        out["sparse"] = sparse.stdout.split()
    return out


def timer_units(account_name: str) -> tuple[str, str]:
    """口座を起こす timer（6.1.2 から全口座で共通: 毎分の見回りと毎日の手入れ）。

    口座ごとの `thth@<口座>.timer`・`thth-collect@<口座>.timer` はやめた（設計 起こし方 L1・L16）。
    名前の引数は呼ぶ側の形を変えないために残す。"""
    del account_name
    return ("thth-tick.timer", "thth-maintain.timer")


# 見回りが回さない口座（`scheduled: false`）の timer の行の値（6.2.0・監査 6.1.2 の軽い 1）。
NOT_DRIVEN = {"enabled": "disabled", "active": "inactive"}


def _timer_state(account_name: str, account_cfg: dict | None = None) -> dict:
    """この口座を起こす timer の状態。**この機械に systemd が無ければ「判らない」。**

    6.2.0（監査 6.1.2 の軽い 1）: 行の意味は口座ごと。見回り（`thth-tick.timer`）は予約で出す口座（`scheduled: true`）
    だけを回すので、`scheduled: false` の口座は見回りが動いていても `enabled=disabled active=inactive`（この口座は
    回らない）と言う。キーと値の型は変えない（hub の在庫の見張り `hub/stock.py` の `TIMER_RE` が読む）。"""
    unit = timer_units(account_name)[0]
    out = {"unit": unit, "known": False, "enabled": None, "active": None}
    if account_cfg is not None and not account_cfg.get("scheduled", True):
        return {**out, "known": True, **NOT_DRIVEN}
    if shutil.which("systemctl") is None:
        return out
    enabled = subprocess.run(["systemctl", "is-enabled", unit], capture_output=True, text=True)
    active = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
    # is-enabled は無効・不在でも非ゼロを返すが、標準出力に理由が出る。
    if not enabled.stdout.strip() and not active.stdout.strip():
        return out
    out["known"] = True
    out["enabled"] = enabled.stdout.strip() or None
    out["active"] = active.stdout.strip() or None
    return out


REMOTE_TIMEOUT_SECONDS = 8.0
REMOTE_LIMIT = 25


def fetch_posts(account_cfg: dict, token: dict | None, *,
                 limit: int = REMOTE_LIMIT) -> tuple:
    """その媒体で**実際に出ている**直近の投稿 `(rows, エラー文)`。**切り詰めない。**

    1 行の形は境界のもの（`Adapter.recent_posts()` の docstring）:
    `post_id`・`timestamp`・`url`・`text`・`topic`。

    **以前ここが `graph.threads.net` の URL を直に組み立てていた**（設計 v2 §4.2 が
    数えた「Threads 固有になっている 6 箇所」に入っていなかった 7 つめ）。
    `access_token` を**クエリに載せて**おり、Mastodon の `.token` も鍵が
    `access_token` なので、媒体を見ずに通すと**宛先違いに秘密が出る**。当座は
    `media != "threads"` を名指しで弾いていたが、それは**媒体を足すたびにここを
    見直す**形——F2（2026-09-13）で `Adapter.recent_posts()` を境界に足し、
    **宛先を媒体が決める**ようにした。ここに残るのは 3 つだけ:

    1. **能力で塞ぐ**（媒体名で分岐しない）。持たない媒体には**聞きに行かない**
       ——アダプタを組み立てもしない（`.token` を渡す先を増やさない）。
    2. **トークンが在るかは媒体が決める**（`TOKEN_KEYS`・Bluesky は
       `identifier` と `app_password`）。
    3. **「0 件」とは言わない**（規約 12）——引けないことを引けないと言う。
    """
    media = account_cfg.get("media")
    if "recent_posts" not in adapters_mod.capabilities_for(media):
        return None, (f"{media} には直近の投稿を引く口がありません"
                       f"（引けるのは recent_posts を持つ媒体だけ）")
    adapter_cls = adapters_mod.adapter_class(media)
    if not adapter_cls.has_token(token):
        return None, "token が無いので引けません"

    try:
        adapter = adapters_mod.make_adapter(account_cfg, token)
        rows = adapter.recent_posts(limit=limit)
    except Exception as e:                      # 引けないことは投稿の可否と無関係
        return None, "引けませんでした: " + redact_mod.redact(str(e))
    if not isinstance(rows, list):
        return None, "応答の形が想定と違います"
    return rows, ""


def recent_stories(account_name: str, *, limit: int = REMOTE_LIMIT) -> dict:
    """`thth posts <account> --stories`: 自分の口座の 24 時間以内のストーリーズ（Instagram だけ・読むだけ）。

    「0 件」と「引けない」を混ぜない（引けないときは `error`）。
    """
    try:
        account_cfg = accounts_mod.load_account(account_name)
    except accounts_mod.AccountError as e:
        return {"account": account_name, "error": str(e), "stories": []}
    adapter_cls = adapters_mod.adapter_class(account_cfg.get("media"))
    if not callable(getattr(adapter_cls, "recent_stories", None)):
        return {"account": account_name, "stories": [],
                "error": f"{account_cfg.get('media')} にはストーリーズを読む口がありません（Instagram の口座だけ）"}
    try:
        # 監査 5.28.1 L5: 鍵が壊れている・口座が止まっているときも、例外でなく「引けません」の 1 行で返す。
        token = accounts_mod.load_token(account_cfg)
        if not adapter_cls.has_token(token):
            return {"account": account_name, "stories": [], "error": "token が無いので引けません"}
        rows = adapters_mod.make_adapter(account_cfg, token).recent_stories(limit=limit)
    except Exception as e:                      # noqa: BLE001 — 引けないことを引けないと言う
        return {"account": account_name, "stories": [], "error": "引けませんでした: " + redact_mod.redact(str(e))}
    return {"account": account_name, "stories": rows}


def recent_posts(account_name: str, *, limit: int = REMOTE_LIMIT) -> dict:
    """`thth posts <account>`: 実際の投稿を一覧する（手で出した分も含む）。

    queue の `post_id` と突き合わせて、1 本ごとに **THTH 経由か外で出したか**を
    付ける。手で投稿していた時期からの移行で要る（nigamilab セッション指摘）。

    **突合の相手は queue だけではない**（運用の報告 2026-09-13）。`thth send`
    （同席の様態）で出した 1 本を、この口が「**外で出したもの**」と表示していた
    ——`state/<account>/sent/<post_id>.json` に記録があるのに。同席の様態は
    queue も書き戻しも通らないので、front-matter だけを見ると**自分が出した
    ものを他人が出したものとして数える**。`masaru-threads` のような同席専用の
    アカウントでは、出したものが 1 本残らず「通していないもの」になる。
    """
    try:
        account_cfg = accounts_mod.load_account(account_name)
    except accounts_mod.AccountError as e:
        return {"account": account_name, "error": str(e), "posts": []}

    tree_sha = writeback_mod.upstream_sha(account_cfg.get("repo_dir"))
    files = core.list_queue_files(account_cfg, tree_sha=tree_sha)
    by_post_id = {}
    # **取り下げ済み**（`thth retract`・設計 v2 §4.3）。媒体からは消えているので
    # 一覧には出ないが、**記録は消していない**——queue の front-matter と
    # `sent/` の `retracted_at` から拾って、別枠で出す。
    retracted = {}
    for qf in files:
        if qf.malformed:
            continue
        post_id = qf.front_matter.get("post_id")
        if post_id:
            by_post_id[post_id] = os.path.basename(qf.path)
            if qf.front_matter.get("retracted_at"):
                retracted[post_id] = {
                    "id": post_id, "post_id": post_id, "file": os.path.basename(qf.path),
                    "retracted_at": qf.front_matter.get("retracted_at"),
                    "retracted_by": qf.front_matter.get("retracted_by"),
                    "retract_reason": qf.front_matter.get("retract_reason")}
    # 同席の様態（`thth send`）の記録。**queue に無いことは「通していない」の
    # 証明ではない。**
    state_dir = accounts_mod.state_dir_for(account_name)
    sent_ids = sent_mod.post_ids(state_dir)
    for row in sent_mod.retracted_records(state_dir):
        retracted.setdefault(row["post_id"], {
            "id": row["post_id"], "post_id": row["post_id"], "file": None,
            "retracted_at": row.get("retracted_at"),
            "retracted_by": row.get("retracted_by"),
            "retract_reason": row.get("retract_reason")})

    rows, err = fetch_posts(account_cfg, accounts_mod.load_token(account_cfg),
                             limit=limit)
    if rows is None:
        return {"account": account_name, "error": err, "posts": [],
                "retracted": sorted(retracted.values(),
                                    key=lambda r: r.get("retracted_at") or "")}

    # **外に出す鍵の綴りは変えない**（`thth posts --json` は masaru のセッションが
    # 読んでいる）。境界の `post_id`・`url` をここで `id`・`permalink` に写す。
    # 3.18.0（JSON の欄の名前の統一）: 同じ値を `post_id` にも載せる。`id` は非推奨で残す（4.0 で外す候補）。
    posts = []
    for row in rows:
        post_id = row.get("post_id")
        posts.append({
            "id": post_id,
            "post_id": post_id,
            "timestamp": row.get("timestamp"),
            "permalink": row.get("url"),
            "text": row.get("text"),
            "topic": row.get("topic"),
            "via_thth": post_id in by_post_id or post_id in sent_ids,
            "file": by_post_id.get(post_id),
            # **どちらの記録で「THTH を通した」と言えるか**（鍵の追加だけ）。
            # `"queue"` は queue の front-matter（不在の様態・`file` が付く）、
            # `"sent"` は `state/<account>/sent/`（同席の様態・`file` は無い）。
            # 通していないものは `None`。
            "source": ("queue" if post_id in by_post_id
                       else ("sent" if post_id in sent_ids else None)),
            # 取り下げの記録があるのに媒体にまだ見えている（消えるまでの間・
            # 取り下げの失敗）。**記録の側を正とは言わない**——印だけ付ける。
            "retracted": post_id in retracted,
        })
    return {"account": account_name, "error": None, "posts": posts,
            "retracted": sorted(retracted.values(),
                                key=lambda r: r.get("retracted_at") or "")}


def measured_views_by_account() -> dict:
    """実測（24 時間の刻み）を `{account: {トピック: [views, ...]}}` で返す。

    **アカウントを跨いで合算しない**（設計 §2 の表・§12.3・masaru 指示 2026-09-11）。

    以前は全アカウントの views を 1 つの辞書に混ぜていた。**読者も目的も違う
    アカウントの数字を足すと、比較の母集団が壊れる**——nigamilab の `コーヒー` の
    数字が kopicha の判断材料に混ざっていた。トピックの**観測**は共有できるが、
    **数字は account・投稿の単位で保つ。**
    """
    out: dict = {}
    for name in accounts_mod.list_account_names():
        try:
            account_cfg = accounts_mod.load_account(name)
        except accounts_mod.AccountError:
            continue
        out[name] = _measured_observations_by_topic(
            account_cfg, name, account_cfg.get("media"))
    return out


NO_VIEWS_REASON = "媒体に views が無い"


def _views_reason(観測: dict) -> str:
    """`views` が数でないとき、**なぜ**かを言い分ける（設計 v2 §4.2・T-B4）。

    - **媒体に views が無い**（Bluesky・Mastodon）——採り方の問題ではないので、
      次に採れば入るものではない。**捨てずに数える**（設計 v1 §3.2.2）。
    - **採れていない**（Threads で views が欠けた行）——次の刻みで入りうる。

    この 2 つを 1 つの理由にまとめると、`--advise` の `not_compared_reasons` を
    見た人が「そのうち埋まる」と読む。媒体の能力は `REGISTRY` から引く
    （観測の `medium` は `thth/collect.py` が行に刻む）。
    """
    medium = 観測.get("medium")
    if isinstance(medium, str) and medium in adapters_mod.REGISTRY \
            and "views" not in adapters_mod.capabilities_for(medium):
        return f"{NO_VIEWS_REASON}（{medium}）"
    return "views が数ではありません"


def comparable_views(観測: list, *, source: str = LEDGER_SOURCE,
                      topic_source: str = DRAFT_TOPIC, mark: int = 24) -> tuple:
    """**出所と時間条件が揃った数値だけ**を返す（masaru 裁定 2026-09-12）。

    戻り値は `(使った観測, 使わなかった観測)`。**使わなかったものは捨てない**
    ——`理由` を添えて返す。**「数が少ない」と「揃わなかった」を混ぜない。**

    **名前を分けるだけでは足りない**というのがこの口の理由。別名にしても、
    集計の手前で混ぜられる。**混ぜられない形にする。**
    """
    lo, hi = AGE_BAND_HOURS.get(mark, (None, None))
    使う, 使わない = [], []
    for o in 観測 or []:
        if not isinstance(o, dict):
            使わない.append({"観測": o, "理由": "観測の形ではありません"})
            continue
        age = o.get("age_hours")
        if o.get("source") != source:
            理由 = f"出所が違います（{o.get('source')}）"
        elif o.get("topic_source") != topic_source:
            理由 = f"トピックの由来が違います（{o.get('topic_source')}）"
        elif o.get("mark") != mark:
            理由 = f"刻みが違います（{o.get('mark')}）"
        elif not isinstance(age, (int, float)):
            理由 = "実経過時間が記録されていません"
        elif lo is not None and not (lo <= age <= hi):
            # **刻みの名前で揃えたつもりにならない。**
            理由 = f"実経過 {age}h が {mark}h の帯（{lo}〜{hi}h）の外です"
        elif not isinstance(o.get("views"), int):
            理由 = _views_reason(o)
        else:
            使う.append(o)
            continue
        使わない.append({**o, "理由": 理由})
    return 使う, 使わない


def topic_plan(account_name: str, *, now=None) -> dict:
    """**これから出す本数が、どのトピックにぶら下がっているか**（masaru 指摘 2026-09-10）。

    > とにかくトピックが threads 新参者にとってはとても重要だと考えています

    フォロワーが 0 でも `中学受験` で 202〜574 views 取れている一方、
    トピック無し・弱いトピックは 1 view。**新参者にとってトピックは唯一の入口**

    **訂正 2026-09-12**: この「1 view」は**経過が数時間の疎通確認投稿**で、同じ投稿が 9/12 時点で **112 views**。**400 倍の大半は経過時間だった。**トピックが効かないという意味ではなく、**この数字では判定できない。**
    なので、「何本がどのトピックに賭かっているか」と「そのトピックを確かめたか」を
    1 枚で出す。読むだけ。

    `checked` は `thth.topics`（下調べの記録）から。`views_median` は
    `data/sns/insights/posts/*.ndjson`（実測）から——**同じ経過時間で比べる**ため、
    24 時間の刻みを満たした行だけを使う。
    """
    now = now if now is not None else jst_mod.now_jst()
    try:
        account_cfg = accounts_mod.load_account(account_name)
    except accounts_mod.AccountError as e:
        return {"account": account_name, "error": str(e), "topics": []}

    repo_dir = account_cfg.get("repo_dir") or ""
    files = core.list_queue_files(
        account_cfg, tree_sha=writeback_mod.upstream_sha(repo_dir))

    measured = _measured_observations_by_topic(account_cfg, account_name,
                                                account_cfg.get("media"))
    rows: dict = {}
    for qf in files:
        if qf.malformed or qf.front_matter.get("account") != account_name:
            continue
        status = qf.front_matter.get("status")
        if status not in ("draft", "approved", "posted"):
            continue
        topic = queuefile.normalize_topic(qf.front_matter.get("topic")) or "(トピック無し)"
        row = rows.setdefault(topic, {"topic": topic, "draft": 0, "approved": 0, "posted": 0})
        row[status] += 1

    out = []
    for topic, row in rows.items():
        check = topics_mod.latest(topic, account=account_name)
        # **揃ったものだけで数える。揃わなかったものは理由ごと残す。**
        使う, 使わない = comparable_views(measured.get(topic, []))
        seen = sorted(o["views"] for o in 使う)
        row.update({
            "planned": row["draft"] + row["approved"],
            "verdict": check.get("verdict", "unknown"),
            "audience": check.get("audience") or None,
            # 自 account の判断が無い語では、観測を書いた人（`topics.latest()`）
            "audience_observer": check.get("audience_observer"),
            "checked_at": check.get("checked_at"),
            "checked_by": check.get("by"),
            "views_median_24h": seen[len(seen) // 2] if seen else None,
            "measured_posts": len(seen),
            # **比較に使わなかったもの**（「無かった」と混ぜない）。
            "not_compared": [{"post_id": o.get("post_id"), "理由": o.get("理由")}
                              for o in 使わない],
            "comparison_basis": {"source": LEDGER_SOURCE,
                                  "topic_source": DRAFT_TOPIC,
                                  "mark": 24,
                                  "age_band_hours": AGE_BAND_HOURS[24]},
        })
        out.append(row)
    # **賭かっている本数が多く、かつ確かめていないもの**を先頭に置く。
    out.sort(key=lambda r: (r["verdict"] != "unknown", -r["planned"], r["topic"]))
    return {"account": account_name, "error": None, "topics": out}


# **数値は「出所」と「時間条件」を連れて歩く**（設計 §3.2.2・masaru 裁定
# 2026-09-12）。**`views` だけを配列に積むと、何と比べてよいか分からなくなる。**
#
# `24 in marks` は**「24 時間ちょうどに採った」ではない。** 行には実際の
# `age_hours` があり、`6.16h で 42` のように**刻みの名前と実経過時間はずれる。**
# 出所が同じでも、**実経過時間が違う値を並べて中央値を出すのは比較になっていない。**


def _measured_observations_by_topic(account_cfg: dict, account_name: str,
                                     default_medium: str | None = None) -> dict:
    """実測を topic ごとに集める。**数値だけでなく、出所と時間条件も返す。**

    `default_medium` は**行に `medium` が無いとき**（設計 v2 §4.2 より前に
    採った行）に当てる媒体。台帳の `media` を渡す——**推定ではなく、いま判って
    いる唯一の手がかり**で、views を持つ媒体なら扱いは従来どおり変わらない。

    **改名した**（`_measured_views_by_topic` → これ・2026-09-12）。返すものが
    `int` の配列から観測の記録に変わったので、**古い読み手を黙って通さない**
    （規約 5）。

    戻り値は `{topic: [観測, ...]}`。観測は
    `{views, age_hours, collected_at, mark, source, topic_source, post_id}`。
    """
    out: dict = {}
    見た投稿: set = set()
    # **置き場の解決は 1 か所**（設計 v2.0.1 §1）。repo が無い account
    # （同席専用）では `$THTH_ROOT/state/<account>/data/sns/…` を読む。
    base = accounts_mod.data_dirs(account_cfg, account_name)["insights_posts"]
    if not os.path.isdir(base):
        return out
    for name in sorted(os.listdir(base)):
        if not name.endswith(".ndjson"):
            continue
        best = None
        others = set()
        try:
            with open(os.path.join(base, name), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    # **その行が誰のものかを見る**（独立検収 A・2026-09-12）。
                    # `measured.py` は外部レビュー M3/R3 で**まさにこの穴を閉じて
                    # いる**のに、同じ台帳を読むここには選別が無かった。
                    # **repo を共有した瞬間に、他 account の数が自分の分母に入る。**
                    # **`account` の無い古い行**（R3 以前）も、`measured.py` では
                    # 「不明」なのにここでは自分のものとして数えていた。
                    この行の主 = row.get("account")
                    if この行の主 is not None and この行の主 != account_name:
                        others.add(この行の主)
                        continue
                    if この行の主 is None:
                        # **不明を自分のものにしない。**
                        continue
                    if 24 in (row.get("marks") or []):
                        best = row
        except (OSError, ValueError):
            continue
        if best is None:
            continue
        views = (best.get("metrics") or {}).get("views")
        medium = best.get("medium") or default_medium
        if not isinstance(views, int):
            # **媒体に views が無いなら、捨てずに数える**（設計 v2 §4.2・T-B4・
            # 設計 v1 §3.2.2）。ここで `continue` すると、Bluesky・Mastodon の
            # 投稿は `--advise` の分母からも `not_compared` からも消え、
            # **「実測がまだ無い」と見分けが付かなくなる。**
            #
            # 一方、views を持つ媒体で欠けているだけの行は従来どおり落とす
            # ——それは「次の刻みで入りうる」話で、比較の理由としては別物。
            if not (isinstance(medium, str) and medium in adapters_mod.REGISTRY
                    and "views" not in adapters_mod.capabilities_for(medium)):
                continue
            views = None
        # **同じ投稿を 2 本として数えない**（独立検収 A・2026-09-12）。
        # 台帳は `<post_id>.ndjson` 固定だが、取り込み直しや改名で
        # `p1.ndjson` と `p1-copy.ndjson` が同居すると 1 投稿が 2 本になる。
        pid = best.get("post_id") or postid_mod.from_filename(name[:-len(".ndjson")])
        if pid in 見た投稿:
            continue
        見た投稿.add(pid)
        out.setdefault(best.get("topic") or "(トピック無し)", []).append({
            "views": views,
            # **どの媒体の数か**（設計 v2 §2.1「媒体をまたいで比較しない」）。
            # 古い行には無いので、そのときは台帳の `media` を当てる。
            "medium": medium,
            # **刻みの名前と、実際にいつ採ったかは別。**
            "mark": 24,
            "age_hours": best.get("age_hours"),
            "collected_at": best.get("collected_at"),
            "post_id": pid,
            "source": LEDGER_SOURCE,
            "topic_source": DRAFT_TOPIC,
        })
    return out


def topic_performance(account_name: str, *, limit: int = REMOTE_LIMIT) -> dict:
    """**トピック別に、実際にどれだけ見られたか**（masaru 指摘 2026-09-10）。

    > いかに合ったトピックに刺さるポストを落とすか、です。

    その 2 つを分けて見るための口。**合っているか**＝トピックごとの中央値、
    **刺さったか**＝同じトピックの中での散らばり（最小〜最大）。

    実測の裏付け（2026-09-10）: asmon はフォロワー 0 で `中学受験` を付けた投稿が
    202〜574 views、nigamilab のトピック無しは 1 view（****訂正 2026-09-12**: この「1 view」は**経過が数時間の疎通確認投稿**で、同じ投稿が 9/12 時点で **112 views**。**400 倍の大半は経過時間だった。**トピックが効かないという意味ではなく、**この数字では判定できない。****）。
    **届ける経路はフォロワー
    ではなくトピック**。だからトピックは「付けるかどうか」ではなく
    「どれを付けるか」の問題になる。

    読み取りだけ（`threads_basic` ＋ `threads_manage_insights`）。投稿ごとに
    1 回ずつ数を読むので、`limit` 本ぶんの呼び出しが走る（手で叩く口なので可）。
    """
    try:
        account_cfg = accounts_mod.load_account(account_name)
    except accounts_mod.AccountError as e:
        return {"account": account_name, "error": str(e), "topics": []}
    token = accounts_mod.load_token(account_cfg)
    rows, err = fetch_posts(account_cfg, token, limit=limit)
    if rows is None:
        return {"account": account_name, "error": err, "topics": []}

    adapter = core._default_adapter_factory(account_cfg, token)
    by_topic: dict = {}
    for row in rows:
        post_id = row.get("post_id")
        if not post_id:
            continue
        try:
            # `insights()` は `{"metrics", "available"}` を返す（設計 v2 §4.2）。
            metrics, _available = adapter_base.metrics_of(adapter.insights(post_id))
        except Exception as e:
            metrics = {"error": redact_mod.redact(str(e))}
        views = metrics.get("views")
        topic = row.get("topic") or "(トピック無し)"
        by_topic.setdefault(topic, []).append({
            "id": post_id, "post_id": post_id, "timestamp": row.get("timestamp"),
            # **この数は「打った瞬間の値」**（設計 §3.2.2）。台帳の刻みの値では
            # ない。**時点を書かないと、受け取る側が台帳の数字と混ぜる**
            # （2026-09-12 に kopicha セッションが実際に混ぜた）。
            "observed_at": jst.iso(),
            "source": API_SOURCE,
            "topic_source": API_TOPIC,
            "views": views, "likes": metrics.get("likes"),
            "replies": metrics.get("replies"),
            "head": (row.get("text") or "").strip().split("\n", 1)[0][:40],
        })

    topics = []
    for topic, posts in by_topic.items():
        seen = sorted(p["views"] for p in posts if isinstance(p["views"], int))
        topics.append({
            "topic": topic,
            "posts": len(posts),
            "views_median": seen[len(seen) // 2] if seen else None,
            "views_min": seen[0] if seen else None,
            "views_max": seen[-1] if seen else None,
            "likes_total": sum(p["likes"] for p in posts if isinstance(p["likes"], int)),
            "items": sorted(posts, key=lambda p: (p["views"] is None, -(p["views"] or 0))),
        })
    topics.sort(key=lambda t: (t["views_median"] is None, -(t["views_median"] or 0)))
    return {"account": account_name, "error": None, "topics": topics,
            # **この口が返す数の素性**（設計 §3.2.2）。台帳の数と混ぜない。
            "source": API_SOURCE, "topic_source": API_TOPIC,
            "observed_at": jst.iso()}


def _remote_posts(account_cfg: dict, token: dict | None, known_post_ids: set) -> dict:
    """媒体側の**実際の**直近の投稿を引く（masaru 指摘 2026-09-10）。

    > thth通してないものもひいてきたら加わると良いですね

    THTH は自分が出した投稿しか知らない。masaru が携帯の Threads アプリから
    出した投稿・THTH を作る前の投稿は、queue のどこにも無い。そのため
    「最後に投稿したのはいつか」も「同じ本文を最近出していないか」も、
    **THTH の中だけを見ていると嘘になる**。ここで実物を引いて突き合わせる。

    読み取りだけ（`threads_basic`）。投稿・返信・削除は呼ばない。トークンが無い・
    網に届かない場合は **「判りません」** を返す（「0 件」と言わない・規約 12）。
    """
    out = {"known": False, "count": None, "latest": None, "outside": [], "message": ""}
    rows, err = fetch_posts(account_cfg, token)
    if rows is None:
        out["message"] = err
        return out

    out["known"] = True
    out["count"] = len(rows)
    if rows:
        out["latest"] = rows[0].get("timestamp")
    # **THTH の queue に post_id が無いもの＝THTH を通していない投稿。**
    out["outside"] = [
        {"id": row.get("post_id"), "post_id": row.get("post_id"),
         "timestamp": row.get("timestamp"), "permalink": row.get("url")}
        for row in rows
        if row.get("post_id") and row["post_id"] not in known_post_ids
    ]
    return out


def account_detail(account_name: str, *, now=None, remote: bool = True) -> dict:
    """1 アカウントの全体像。`thth account <name> [--json]` が使う。"""
    now = now if now is not None else jst.now_jst()
    try:
        account_cfg = accounts_mod.load_account(account_name)
    except accounts_mod.AccountError as e:
        return {"account": account_name, "error": str(e),
                "ready": False, "blockers": ["ledger: " + str(e)]}

    repo = _repo_state(account_cfg)
    token = maintain_mod.inspect(account_name, now=now)
    state_dir = accounts_mod.state_dir_for(account_name)
    pending = inflight_mod.read(state_dir)

    tree_sha = writeback_mod.upstream_sha(account_cfg.get("repo_dir"))
    files = core.list_queue_files(account_cfg, tree_sha=tree_sha)
    counts = {"draft": 0, "approved": 0, "posted": 0, "型外": 0}
    for qf in files:
        fm = qf.front_matter
        if qf.malformed:
            # 読める連投（`thth: 2`）は型外に数えない（報告 2026-09-25）。
            b = bundle_mod.readable_from_queuefile(qf)
            if b is None:
                counts["型外"] += 1
                continue
            fm = b.front_matter
        if fm.get("account") != account_name:
            continue
        status = fm.get("status")
        if status in counts:
            counts[status] += 1

    # **queue と `sent/` の両方**（運用の報告 2026-09-13）。同席の様態で出した
    # ものは queue に残らないので、front-matter だけで数えると `thth account` の
    # 「うち THTH を通していないもの N 件」に自分の投稿が並ぶ。
    known_post_ids = {qf.front_matter.get("post_id") for qf in files
                       if not qf.malformed and qf.front_matter.get("post_id")}
    known_post_ids |= sent_mod.post_ids(state_dir)
    remote_state = ({"known": False, "count": None, "latest": None, "outside": [],
                     "message": "--no-remote が指定されました"} if not remote
                    else _remote_posts(account_cfg, accounts_mod.load_token(account_cfg),
                                       known_post_ids))

    last_at = core.last_post_at(files, account_name)
    recent = select_mod.recent_posted_texts(
        files, account_name=account_name, media=account_cfg["media"], now=now)
    result = select_mod.select_one(
        files, account_name=account_name, account_cfg=account_cfg, now=now,
        last_post_at=last_at, recent_texts=recent)

    # **予約投稿を使うアカウントかどうか**（台帳 `scheduled`・既定 true）。
    # `masaru-threads` は同席専用（queue も timer も持たない・設計 §3.7）。
    # これを区別しないと、正常な同席専用アカウントを「投稿できません」と
    # 言ってしまう（作った直後に実際に言った）。**使わない仕組みが無いことを
    # 欠陥として数えない。**
    scheduled = account_cfg.get("scheduled", True)

    # **run を止めるもの**と**run が自分で直すもの**を分ける（設計 3.7.0 §B1）。
    # repo が upstream より遅れているだけ（ahead 0）なら、次の `thth run` の
    # `sync_repo()` が取り込む——「投稿できません」に入れない。判定は board と同じ
    # `writeback.sync_state()`（board の `repo_sync` と食い違わない）。
    sync = writeback_mod.sync_state(account_cfg.get("repo_dir")) if repo["is_git"] else None
    self_healing = []
    held = []
    blockers = []
    if token["state"] in maintain_mod.ATTENTION_STATES:
        blockers.append(f"token: {token['state']}（{token['message']}）")
    if pending is not None:
        blockers.append(f"inflight: {pending.get('file')} が残っています（人が確認するまで止まります）")
    if scheduled:
        if not repo["exists"]:
            blockers.append(f"repo: {repo['repo_dir']} がありません")
        elif not repo["is_git"]:
            blockers.append(f"repo: {repo['repo_dir']} は git repo ではありません")
        elif not repo["synced"] and sync and sync["state"] == writeback_mod.SYNC_BEHIND_ONLY:
            self_healing.append(f"repo: upstream より {sync['behind']} commit 遅れています"
                                f"——次の run が取り込みます（遅れ {sync['behind']} commit）")
        elif not repo["synced"]:
            blockers.append("repo: HEAD が upstream と一致していません"
                            "（push していない commit があるか、upstream が無い）")
        if not repo["queue_dir_exists"]:
            blockers.append(f"queue: {repo['queue_dir']} がありません（作って push してください）")
        if not account_cfg.get("production"):
            blockers.append("台帳: production: false（リハーサル。出しません）")
        # 承認済みなのに出られない原稿（held・board の `held_count` と同じ数え方）。
        # **「投稿できません」には入れない**（裁定 09-24）——その原稿が出られないだけで、
        # account は他の原稿を出せる。別の段（`held`）に本数と名前を出す。遅れているだけの
        # repo では中身を照合できない（`unverified_content`）が、それは次の run が取り込めば
        # 解ける——上の「自分で直すもの」に含める。
        behind_only = bool(sync and sync["state"] == writeback_mod.SYNC_BEHIND_ONLY)
        held = [row for row in select_mod.held_items(result, files, now) if row["due"]
                and not (behind_only and row["reason"] == "unverified_content")]

    return {
        "account": account_name,
        "project": account_cfg.get("project"),
        "media": account_cfg.get("media"),
        # 他の答えと同じ名前（10/15 調べ_JSONの欄 §5 1-7）。media は残す。
        "medium": account_cfg.get("media"),
        "handle": account_cfg.get("handle"),
        "production": bool(account_cfg.get("production")),
        "scheduled": bool(scheduled),
        "設定": {
            "publish_at を上書きしうるもの": {
                "min_interval_hours": account_cfg.get("min_interval_hours"),
                "quiet_hours": account_cfg.get("quiet_hours"),
                "max_per_run": account_cfg.get("max_per_run"),
            },
            "stale_days": account_cfg.get("stale_days"),
            "hashtags": account_cfg.get("hashtags"),
            "collect_days": account_cfg.get("collect_days"),
        },
        "repo": repo,
        "token": {k: token[k] for k in ("state", "remaining_days", "obtained_at", "message")},
        "timer": _timer_state(account_name, account_cfg),
        "queue": {
            "counts": counts,
            "next_file": os.path.basename(result.chosen.path) if result.chosen else None,
            "needs_review": [os.path.basename(p) for p in result.needs_review],
            "last_post_at": last_at.isoformat() if last_at else None,
        },
        # Threads 側の実物（THTH を通していない投稿を含む）。
        "remote": remote_state,
        "inflight": pending.get("file") if pending else None,
        "repo_sync": sync,
        "ready": not blockers,
        "blockers": blockers,
        # run が自分で直すもの（設計 3.7.0 §B1）。「投稿できません」には入れない。
        "self_healing": self_healing,
        # 出られない原稿（held・裁定 09-24）。account 全体は止めない——別の段。
        "held": {"n": len(held), "files": [row["file"] for row in held],
                 "reason_code": select_mod.held_reason_code(held)},
    }


def render(detail: dict) -> str:
    """人が読む形。**最後の 1 行が結論**（投稿できるか・できないなら何が足りないか）。"""
    if detail.get("error") and "repo" not in detail:
        return f"{detail['account']}: {detail['error']}\n"

    repo, token, timer, queue = detail["repo"], detail["token"], detail["timer"], detail["queue"]
    over = detail["設定"]["publish_at を上書きしうるもの"]
    head = [
        f"{detail['account']}（{detail['project']} / {detail['media']} / @{detail['handle']}）",
        f"  本番        : {'はい' if detail['production'] else 'いいえ（リハーサル）'}",
    ]
    if not detail.get("scheduled", True):
        # 同席専用。**使わない仕組みの状態を並べない**（無いことが欠陥に見える）。
        lines = head + [
            "  様態        : 同席専用（queue も timer も持たない・設計 §3.7）",
            f"  token       : {token['state']}"
            + (f"（残り {token['remaining_days']:.1f} 日）" if token["remaining_days"] is not None else ""),
            f"  inflight    : {detail['inflight'] or 'なし'}",
        ]
        return _append_remote_and_verdict(lines, detail)
    lines = head + [
        f"  repo        : {repo['repo_dir']}",
        f"                git={repo['is_git']} branch={repo['branch']} upstream={repo['upstream']} "
        f"同期={'済' if repo['synced'] else '未'}",
        f"  queue       : {repo['queue_dir']}（{'あり' if repo['queue_dir_exists'] else 'なし'}）",
        f"                draft={queue['counts']['draft']} approved={queue['counts']['approved']} "
        f"posted={queue['counts']['posted']} 型外={queue['counts']['型外']}",
        f"                次に出るもの={queue['next_file']} 要確認={queue['needs_review'] or 'なし'}",
        f"  token       : {token['state']}"
        + (f"（残り {token['remaining_days']:.1f} 日）" if token["remaining_days"] is not None else ""),
        f"  timer       : {timer['unit']} "
        + (f"enabled={timer['enabled']} active={timer['active']}" if timer["known"]
           else "（この機械では判りません）"),
        f"  指定を上書きしうる設定: min_interval={over['min_interval_hours']}h "
        f"quiet={over['quiet_hours']} max_per_run={over['max_per_run']}",
        f"  inflight    : {detail['inflight'] or 'なし'}",
    ]
    return _append_remote_and_verdict(lines, detail)


def _append_remote_and_verdict(lines: list, detail: dict) -> str:
    remote = detail.get("remote") or {}
    # **「Threads 側」と書かない**（F2・2026-09-13）。この行は媒体を問わず出るのに
    # 見出しだけ Threads で固定されていたので、Bluesky の画面が「Threads 側 :
    # 判りません」と言っていた——**引けない理由が媒体違いに見える。**
    見出し = f"  {detail.get('media') or '媒体'} 側".ljust(14)
    if remote.get("known"):
        outside = remote["outside"]
        lines.append(f"{見出し}: 直近 {remote['count']} 件（最新 {remote['latest']}）")
        if outside:
            lines.append(f"{' ' * 14}  うち **THTH を通していないもの {len(outside)} 件**"
                         f"（最新 {outside[0]['timestamp']}）")
        else:
            lines.append(f"{' ' * 14}  すべて THTH 経由です")
    else:
        lines.append(f"{見出し}: 判りません（{remote.get('message', '')}）")
    if detail["ready"] and not detail.get("scheduled", True):
        lines.append("  → **同席の送信ができます**（このアカウントは予約投稿を使いません）")
    elif detail["ready"]:
        lines.append("  → **投稿できます**")
    else:
        lines.append("  → **投稿できません**（run を止めるもの）:")
        lines.extend(f"       - {b}" for b in detail["blockers"])
    held = detail.get("held") or {}
    if held.get("n"):
        # 出られない原稿（裁定 09-24）。account は他の原稿を出せるので結論とは分けて言う。
        lines.append(f"  → 出られない原稿（held）{held['n']} 本: {'・'.join(held['files'])}"
                     f"（{held['reason_code']}・thth board の要確認で理由）")
    if detail.get("self_healing"):
        # 止めるものではない（設計 3.7.0 §B1）。結論の行とは分けて言う。
        lines.append("  → run が自分で直すもの:")
        lines.extend(f"       - {item}" for item in detail["self_healing"])
    return "\n".join(lines) + "\n"
