"""リモートの読む道具（数字の報告・毎朝の一枚）の小さな形（THTH画面 第2 11/29）。

board と同じ壊れ方（`thth/remote_board.py`）。VM で測った `--json` の大きさ（11/29）:
analytics-report --project kopicha --window-days 7 は 625,301 字、morning kopicha は 341,995 字
（--counts-only でも 129,480 字）、morning asmon-kanto --counts-only は 64,076 字。どれも通り道の上限
（`server_passthrough.OUT_MAX` 60,000 字）で切れて JSON でなくなり、コネクタの画面（`mcp/ui/numbers.html`）と
AI のどちらも読めなかった（コネクタで morning kopicha --counts-only を呼ぶと truncated: true・output は文字）。

ここでは、
- 投稿ごと・返信ごと・糸ごとの明細の欄（`DROP`）を落とし、`compact.dropped` に落とした欄の名を書く。
- 残りの並びは先頭 `list_max` 件にして、切ったら隣に `<欄>_more` で残りの数を書く。
- morning は `sections` と `sections_by_name` が同じ中身なので `sections` を節の名だけにする。
- それでも `budget` 字を超えるときは、入れ子を浅くし（`depth` の深さの入れ物を落とし、落とした所に
  `_depth_cut` で数を書く。数そのものは浅い所にあるので、落ちるのは中央値の広がりから）、並びの上限を
  5→2→0 と下げる（`STEPS` の順。命令ごとに数の深さが違うので順を分ける）。なお超えれば、一番上の欄
  （`KEEP_TOP`）と口座の名前だけにして `compact.overflow` を立てる。一番上の欄そのものが大きければ
  `{schema, compact: {overflow, full}}` だけを返す。どこで切っても JSON の形を保つ。
- 全部の欄が要るときは VM で同じ命令を `--json` で打つ（`compact.full`）。

数は 1 つも作り直さない（落とす・切るだけ）。数を足した「残りの数」は並びの長さだけ。
"""
from __future__ import annotations

import json

SCHEMA = "thth.read.remote/1"
BUDGET = 30000
# (並びの上限, 入れ子の深さの上限)。深さは一番上を 0 と数え、上限の深さの入れ物（dict・list）を落とす。
# 数字の報告は数が浅い所（口座→投稿→期間→数）にあり、並びは「言えないこと」なので深さを先に削る。
# 朝の一枚は数が深い所（節→値→口座→値→返信→値→数）にあり、並びは本文の抜き書きなので並びを先に削る。
STEPS = {
    "analytics-report": ((5, None), (5, 6), (2, 6), (2, 5), (0, 5), (0, 4)),
    "morning": ((5, None), (2, None), (0, None), (0, 9), (0, 7)),
    "unanswered": ((20, None), (5, None), (0, None)),
}
STEPS["observe"] = STEPS["morning"]
# 並びの上限を下げても残す並び（欄の名 → 最低の件数。None は全部）。毎朝の一枚の目的（口座の行・次の一手）を
# 数だけにしない（受け入れ 6.0.2 の 2: list_max 0 で accounts・sections・next_steps が全部 [] になった）。
KEEP_LIST = {
    "morning": {"accounts": None, "sections": None, "steps": 10},
    "unanswered": {"replies": 5},
}
KEEP_LIST["observe"] = KEEP_LIST["morning"]
# 深さの上限で入れ物を落とすとき、中の数（数・真偽・短い文字）は残す命令（朝の一枚は数が深い所にある）。
COLLAPSE = {"morning", "observe"}
LIST_TOP = 5

# 明細の欄（1 件ずつの投稿・返信・糸・刻み）。数と中央値は残る。
DROP = {
    "analytics-report": ("by_post", "by_mark", "marks_by_post", "by_branch", "by_thread", "by_thread_strata", "evidence",
                         "measurement", "provenance"),
    # capabilities: 媒体×形式の静的な表（版が変わった日だけ出る）。リモートでは `thth capabilities` で読む。
    "morning": ("calls", "capabilities"),
    "unanswered": (),
}
DROP["observe"] = DROP["morning"]
KEEP_TOP = {
    "analytics-report": ("schema_version", "report_type", "generated_at", "period", "periods", "filters", "min_n",
                         "cannot_say", "limitations"),
    "morning": ("schema", "schema_version", "report_type", "invoked_as", "generated_at", "target", "target_kind",
                "accounts", "counts_only", "marked", "cannot_say", "limitations"),
    "unanswered": ("account", "n_total", "n_marked", "window", "summary", "cannot_say", "last_fetch_at",
                   "last_reply_collected_at", "collection_stale_hours"),
}
KEEP_TOP["observe"] = KEEP_TOP["morning"]
FULL = {
    "analytics-report": "VM で thth analytics-report --json（全部の欄）",
    "morning": "VM で thth morning <名> --json（全部の欄）",
    "observe": "VM で thth observe <名> --json（全部の欄）",
    "unanswered": "VM で thth unanswered <口座> --json（全部の欄）",
    "schedule": "VM で thth schedule --json（全部の欄）",
    "approvals": "VM で thth approvals <口座> --json（全部の欄・history と指紋の全桁）",
}


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _scalar(item):
    return item is None or isinstance(item, (bool, int, float)) or (isinstance(item, str) and len(item) <= 80)


def _prune(value, drop, list_max, dropped, depth=None, at=0, keep=None, collapse=False):
    keep = keep or {}
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in drop:
                dropped.add(key)
                continue
            if depth is not None and at + 1 >= depth and isinstance(item, (dict, list)):
                if collapse and isinstance(item, dict):
                    # 入れ物は落とすが、中の数（n・denominator など）は残す。`{value: {n…}, cannot_say}` の包みが
                    # 多いので、一段下の入れ物の数も残す。
                    inner = {}
                    for k, v in item.items():
                        if k in drop:
                            continue
                        if _scalar(v):
                            inner[k] = v
                        elif isinstance(v, dict) and any(_scalar(x) for x in v.values()):
                            sub = {kk: x for kk, x in v.items() if kk not in drop and _scalar(x)}
                            if len(sub) < len(v):
                                sub["_depth_cut"] = len(v) - len(sub)
                            inner[k] = sub
                    cut = sum(1 for k, v in item.items() if k not in inner and k not in drop)
                    if cut:
                        inner["_depth_cut"] = cut
                    out[key] = inner
                    continue
                # 元の答えに数でない `_depth_cut` の欄があっても落ちない（監査 6.0.3 の範囲の外の気づき）。
                before = out.get("_depth_cut")
                out["_depth_cut"] = (before if type(before) is int else 0) + 1
                continue
            if isinstance(item, list):
                floor = keep.get(key, 0)
                limit = len(item) if key in keep and floor is None else max(list_max, floor or 0)
                if len(item) > limit:
                    out[key + "_more"] = len(item) - limit
                    item = item[:limit]
            out[key] = _prune(item, drop, list_max, dropped, depth, at + 1, keep, collapse)
        return out
    if isinstance(value, list):
        return [_prune(item, drop, list_max, dropped, depth, at + 1, keep, collapse) for item in value
                if depth is None or at + 1 < depth or not isinstance(item, (dict, list))]
    return value


def _shape(payload, command):
    """その命令の答えの形か。違えば（断りの `{"error": …}` など）触らない。"""
    if not isinstance(payload, dict):
        return False
    if command == "analytics-report":
        return isinstance(payload.get("by_account"), dict) or payload.get("report_type") == "period_comparison"
    if command in ("morning", "observe"):
        return isinstance(payload.get("sections_by_name"), dict) or isinstance(payload.get("sections"), list)
    if command == "unanswered":
        return isinstance(payload.get("replies"), list) or "n_total" in payload
    return False


def compact(payload, command: str, budget: int = BUDGET):
    if command == "schedule":
        return compact_schedule(payload, budget)
    if command == "approvals":
        return compact_approvals(payload, budget)
    if command not in DROP or not _shape(payload, command):
        return payload
    body = dict(payload)
    if command in ("morning", "observe") and isinstance(body.get("sections"), list) and isinstance(body.get("sections_by_name"), dict):
        body["sections"] = [s.get("section") for s in body["sections"] if isinstance(s, dict)]
    for list_max, depth in STEPS[command]:
        dropped = set()
        out = _prune(body, set(DROP[command]), list_max, dropped, depth, keep=KEEP_LIST.get(command),
                     collapse=command in COLLAPSE)
        out["schema"] = SCHEMA
        out["source_schema"] = payload.get("schema", payload.get("schema_version"))
        out["compact"] = {"list_max": list_max, "dropped": sorted(dropped), "full": FULL[command]}
        if depth is not None:
            out["compact"]["depth"] = depth
        if _size(out) <= budget:
            return out
    out = {k: payload[k] for k in KEEP_TOP[command] if k in payload}
    for key in ("accounts", "cannot_say", "limitations"):
        if isinstance(out.get(key), list) and len(out[key]) > LIST_TOP:
            out[key + "_more"] = len(out[key]) - LIST_TOP
            out[key] = out[key][:LIST_TOP]
    if isinstance(payload.get("by_account"), dict):
        out["account_names"] = list(payload["by_account"])
    out["schema"] = SCHEMA
    out["source_schema"] = payload.get("schema", payload.get("schema_version"))
    out["compact"] = {"list_max": 0, "overflow": True, "full": FULL[command]}
    while _size(out) > budget and out.get("account_names"):
        out["account_names"].pop()
        out["account_names_omitted"] = out.get("account_names_omitted", 0) + 1
    if _size(out) > budget:
        # 一番上の欄（marked・periods・filters など）そのものが大きいとき。名と逃げ道だけ（監査 6.0.2 の軽い 2）。
        return {"schema": SCHEMA, "compact": {"overflow": True, "full": FULL[command]}}
    return out


# 予約の一覧の行で残す欄（画面と AI が「いつ・どの口座・何が止まっているか」を読む欄）。
SCHEDULE_KEYS = ("account", "file", "path", "publish_at", "status", "topic", "head", "past", "expired", "urgent",
                 "held_until", "held_reason", "waiting_for", "queued_for", "not_after", "reply_to_unresolved",
                 "post_at_estimate",
                 # 6.2.0（監査 6.2.0 の軽い 7）: オートセットの行（期間・置いた時刻か見込みか）。無いと見込みが決まった時刻と
                 # 同じ顔で出る。時刻つきの原稿には鍵ごと無い。
                 "autoset")
HEAD_MAX = 60


def compact_schedule(rows, budget: int = BUDGET):
    """schedule --json（行の並び）。行を `SCHEDULE_KEYS` にし、収まらなければ口座×状態の数と、まだ来ていない行を
    前から入るだけ残す（`items_more`）。並びでなければ（断りの `{"error": …}` など）触らない。"""
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return rows
    slim = []
    for row in rows:
        item = {k: row[k] for k in SCHEDULE_KEYS if row.get(k) not in (None, False)}
        if isinstance(item.get("head"), str) and len(item["head"]) > HEAD_MAX:
            item["head"] = item["head"][:HEAD_MAX] + "…"
        slim.append(item)
    out = {"schema": SCHEMA, "report_type": "schedule", "n": len(rows), "items": slim,
           "compact": {"dropped": ["repo", "reply_to", "reply_to_file"], "full": FULL["schedule"]}}
    if _size(out) <= budget:
        return out
    by_account = {}
    for row in rows:
        cell = by_account.setdefault(str(row.get("account")), {})
        key = str(row.get("status")) + ("_past" if row.get("past") else "")
        cell[key] = cell.get(key, 0) + 1
    ahead = [i for i, row in enumerate(rows) if not row.get("past")]
    order = ahead + [i for i in range(len(rows)) if rows[i].get("past")]
    out.update(by_account=by_account, items=[])
    out["compact"]["items_order"] = "まだ来ていない行を先に（元の順）"
    for i in order:
        out["items"].append(slim[i])
        if _size(out) > budget - 40:
            out["items"].pop()
            break
    out["items_more"] = len(rows) - len(out["items"])
    while _size(out) > budget and out["by_account"]:
        out["by_account"].popitem()
        out["by_account_omitted"] = out.get("by_account_omitted", 0) + 1
    if _size(out) > budget:
        return {"schema": SCHEMA, "compact": {"overflow": True, "full": FULL["schedule"]}}
    return out


# 承認の台帳の行で残す欄（設計_承認の画面 4-3）。history（出来事の全部）と指紋の全桁は落とす。
APPROVAL_KEYS = ("file", "state", "at", "by", "via", "gate", "revoked_reason", "withdrawn_reason")
HOLD_KEYS = ("file", "until", "reason", "by", "at")
SHA_HEAD = 12


def _bounded(out, key, rows, budget):
    """`rows` を前から入るだけ `out[key]` に入れ、入らなかった数を `<key>_more` に書く。"""
    out[key] = []
    for row in rows:
        out[key].append(row)
        if _size(out) > budget - 40:
            out[key].pop()
            break
    if len(out[key]) < len(rows):
        out[key + "_more"] = len(rows) - len(out[key])


def compact_approvals(payload, budget: int = BUDGET):
    """approvals --json（`{account, ok, ledger, items, holds, holds_problem}`）。1 口座で 64〜76 万字（11/29 VM）。
    行を `APPROVAL_KEYS` と指紋の頭にし、状態ごとの数を上に置いて、新しい順に入るだけ残す。止めの行も同じ。
    台帳の形でなければ（断りの `{ok: false, problem}` で行が無いなど）触らない。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list) or not payload["items"]:
        return payload
    items = [r for r in payload["items"] if isinstance(r, dict)]
    holds = [h for h in payload.get("holds") or [] if isinstance(h, dict)]
    slim = []
    for row in items:
        item = {k: row[k] for k in APPROVAL_KEYS if row.get(k) is not None}
        if isinstance(row.get("approved_sha"), str):
            item["approved_sha_head"] = row["approved_sha"][:SHA_HEAD]
        slim.append(item)
    slim.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
    hold_rows = sorted(({k: h[k] for k in HOLD_KEYS if h.get(k) is not None} for h in holds),
                       key=lambda r: str(r.get("at") or ""), reverse=True)
    counts = {}
    for row in items:
        counts[str(row.get("state"))] = counts.get(str(row.get("state")), 0) + 1
    out = {"schema": SCHEMA, "report_type": "approvals", "account": payload.get("account"),
           "ok": payload.get("ok"), "require_gate": payload.get("require_gate"), "n": len(items), "counts": counts, "holds_n": len(holds),
           "holds_problem": payload.get("holds_problem"),
           "compact": {"order": "新しい順（at）", "dropped": ["history", "approved_sha", "ledger"],
                       "full": FULL["approvals"]}}
    # 止めは行の半分まで、残りを承認の行に。
    _bounded(out, "holds", hold_rows, budget // 3 + _size(out))
    _bounded(out, "items", slim, budget)
    if _size(out) > budget:
        return {"schema": SCHEMA, "compact": {"overflow": True, "full": FULL["approvals"]}}
    return out


def compact_text(stdout: str, command: str, budget: int = BUDGET):
    """CLI の stdout を小さな形の文字に。JSON として読めなければ None（呼び手は元のまま扱う）。"""
    try:
        payload = json.loads(stdout)
    except ValueError:
        return None
    return json.dumps(compact(payload, command, budget), ensure_ascii=False, separators=(",", ":"))
