"""リモートの board の小さな形（受け入れ 6.0.1 の気づき 1・THTH開発 第24 11/29 の頼み）。

main（33 口座）の `board --json` は 6 万字を超え、通り道の上限（`server_passthrough.OUT_MAX`）で切れて
JSON として読めなくなった。切れた答えは Worker が文字のまま渡すので、claude.ai の画面（`mcp/ui/queue.html`）は
「表示できる結果が不足しています」になり、AI の側も道具の上限を超えた。

ここでは board の答えを、画面の `ththRender` が読む欄と、AI が次の一手を決めるのに要る欄だけの形にする。
- 口座の行は `ROW_KEYS` の欄だけ。並びの長い欄（`unapproved_soon.paths`・`held_soon.items`・`needs_review`・
  `cannot_say`）は先頭 `LIST_MAX` 件にして、切ったら `<欄>_more` に残りの数を書く。
- 一番上は `TOP_KEYS` だけ（台帳の置き場・道具の版の細部・見張りの全体は落とす）。
- それでも `budget` 字を超えるときは、後ろの口座の行を `account` と `error` だけにし、なお超えれば行を落として
  `accounts_omitted` に数を書く。一番上の欄そのものが大きければ `{schema, compact: {overflow, full}}` だけを返す。
  どこで切っても JSON の形を保つ。
- 全部の欄が要るときは VM で `thth board --json` を打つ（`compact.full` に書く）。
"""
from __future__ import annotations

import json

SCHEMA = "thth.board.remote/1"
LIST_MAX = 5
BUDGET = 30000

# 画面（queue.html の draw）が読む欄と、AI が口座ごとに次の一手を決める欄。
ROW_KEYS = (
    "account", "project", "error", "stop_reason", "cannot_say",
    "last_post_at", "last_collected_at", "approved_waiting", "type_mismatch",
    "unapproved_soon", "held_soon", "held_count", "held_upcoming_count",
    "needs_review", "approval_stale_count", "awaiting_confirm_count", "confirm_due_count",
    "waiting_reply_count", "collect_pending", "inflight", "stuck", "publish_hold", "recent_gone",
    "recent_back",
    # 6.2.0: 出す直前の関門で待たせている予約と、次に用のある時刻の控え
    "gate_held", "next_wake",
    "token_state", "token_remaining_days", "inbox_state", "running", "repo_running",
    # 画面の行の時刻・印・id（board の行には今は無いが、画面が読む欄なので来れば通す）
    "status", "publish_at", "next_publish_at", "id", "file", "queue_dir", "next_file", "counts",
)
TOP_KEYS = ("schema", "generated_at", "running", "collecting", "tick")
FULL = "VM で thth board --json（全部の欄）"


def _cut(value, more_key, out):
    if isinstance(value, list) and len(value) > LIST_MAX:
        out[more_key] = len(value) - LIST_MAX
        return value[:LIST_MAX]
    return value


def _cell(cell, list_key):
    if not isinstance(cell, dict):
        return cell
    out = {k: v for k, v in cell.items() if k != list_key}
    if list_key in cell:
        out[list_key] = _cut(cell[list_key], list_key + "_more", out)
    return out


def _row(row):
    if not isinstance(row, dict):
        return None
    out = {}
    for key in ROW_KEYS:
        if key not in row or key == "recent_back" and not row[key]:   # ふだんは空（33 口座分の字を使わない）
            continue
        value = row[key]
        if key == "unapproved_soon":
            value = _cell(value, "paths")
        elif key == "held_soon":
            value = _cell(value, "items")
        elif key in ("needs_review", "cannot_say", "recent_gone", "recent_back", "gate_held"):
            value = _cut(value, key + "_more", out)
        out[key] = value
    return out


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def compact(board, budget: int = BUDGET) -> dict:
    """board の答え（dict）を小さな形に。board の形でなければそのまま返す（断りの `{"error": …}` など）。"""
    if not isinstance(board, dict) or not isinstance(board.get("accounts"), list):
        return board
    out = {k: board[k] for k in TOP_KEYS if k in board}
    out["schema"] = SCHEMA
    out["board_schema"] = board.get("schema")
    app = board.get("app")
    if isinstance(app, dict):
        out["app"] = {k: app[k] for k in ("head", "release_ref", "behind_cached_release", "lane_key_refusals") if k in app}
    rows = [r for r in (_row(row) for row in board["accounts"]) if r is not None]
    out["accounts"] = rows
    out["compact"] = {"list_max": LIST_MAX, "full": FULL}
    # 後ろの口座から、名前と止まりだけにする。
    i = len(rows)
    while _size(out) > budget and i > 0:
        i -= 1
        rows[i] = {k: rows[i][k] for k in ("account", "error") if k in rows[i]}
        out["compact"]["names_only_from"] = i
    # それでも超えれば、後ろの行を落として数を残す。
    while _size(out) > budget and rows:
        rows.pop()
        out["accounts_omitted"] = out.get("accounts_omitted", 0) + 1
    if _size(out) > budget:
        # 一番上の欄（running・落ちたレーンの行など）そのものが大きいとき。名と逃げ道だけ（監査 6.0.2 の軽い 2）。
        return {"schema": SCHEMA, "compact": {"overflow": True, "full": FULL}}
    return out


def compact_text(stdout: str, budget: int = BUDGET):
    """CLI の stdout（board --json）を小さな形の文字に。JSON として読めなければ None（呼び手は元のまま扱う）。"""
    try:
        board = json.loads(stdout)
    except ValueError:
        return None
    return json.dumps(compact(board, budget), ensure_ascii=False, separators=(",", ":"))
