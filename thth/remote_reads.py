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
}
LIST_TOP = 5

# 明細の欄（1 件ずつの投稿・返信・糸・刻み）。数と中央値は残る。
DROP = {
    "analytics-report": ("by_post", "by_mark", "marks_by_post", "by_branch", "by_thread", "by_thread_strata", "evidence",
                         "measurement", "provenance"),
    "morning": ("calls",),
}
KEEP_TOP = {
    "analytics-report": ("schema_version", "report_type", "generated_at", "period", "periods", "filters", "min_n",
                         "cannot_say", "limitations"),
    "morning": ("schema", "schema_version", "report_type", "invoked_as", "generated_at", "target", "target_kind",
                "accounts", "counts_only", "marked", "cannot_say", "limitations"),
}
FULL = {
    "analytics-report": "VM で thth analytics-report --json（全部の欄）",
    "morning": "VM で thth morning <名> --json（全部の欄）",
}


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _prune(value, drop, list_max, dropped, depth=None, at=0):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in drop:
                dropped.add(key)
                continue
            if depth is not None and at + 1 >= depth and isinstance(item, (dict, list)):
                out["_depth_cut"] = out.get("_depth_cut", 0) + 1
                continue
            if isinstance(item, list) and len(item) > list_max:
                out[key + "_more"] = len(item) - list_max
                item = item[:list_max]
            out[key] = _prune(item, drop, list_max, dropped, depth, at + 1)
        return out
    if isinstance(value, list):
        return [_prune(item, drop, list_max, dropped, depth, at + 1) for item in value
                if depth is None or at + 1 < depth or not isinstance(item, (dict, list))]
    return value


def _shape(payload, command):
    """その命令の答えの形か。違えば（断りの `{"error": …}` など）触らない。"""
    if not isinstance(payload, dict):
        return False
    if command == "analytics-report":
        return isinstance(payload.get("by_account"), dict) or payload.get("report_type") == "period_comparison"
    if command == "morning":
        return isinstance(payload.get("sections_by_name"), dict) or isinstance(payload.get("sections"), list)
    return False


def compact(payload, command: str, budget: int = BUDGET):
    if command not in DROP or not _shape(payload, command):
        return payload
    body = dict(payload)
    if command == "morning" and isinstance(body.get("sections"), list) and isinstance(body.get("sections_by_name"), dict):
        body["sections"] = [s.get("section") for s in body["sections"] if isinstance(s, dict)]
    for list_max, depth in STEPS[command]:
        dropped = set()
        out = _prune(body, set(DROP[command]), list_max, dropped, depth)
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


def compact_text(stdout: str, command: str, budget: int = BUDGET):
    """CLI の stdout を小さな形の文字に。JSON として読めなければ None（呼び手は元のまま扱う）。"""
    try:
        payload = json.loads(stdout)
    except ValueError:
        return None
    return json.dumps(compact(payload, command, budget), ensure_ascii=False, separators=(",", ":"))
