"""止める向きの操作（revoke・withdraw・hold）の 1 段目: 何を・どこへ・いつ出る物を・どうするかを、何も書かずに返す。

12/2 の受入（docs/相談_画面の要否_Fable_Codex_2026-12-02.md）: 遠くの道の 1 段目は引数と確認の値だけで、本文も
出る時刻も無く、人が判断できなかった。`--dry-run` は、repo のロックの中・同期のあとで、書く手前までと同じ検めを
通し（`_revoke_one` などの `dry=True`）、本文の全文・宛先・出る時刻・確認の値（`confirm`）を返す。
`--confirm <値>` は、書く前にロックの中で同じ値を作り直し、違えば 1 本も書かない。
確認の値に入る物: 操作と引数・原稿の並び・原稿のファイルの中身・実効の状態・止めの行。見込みの時刻は動くので入れない。
"""
from __future__ import annotations

import hashlib
import json
import os

from . import accounts as accounts_mod
from . import approval as approval_mod
from . import approval_ledger
from . import bundle as bundle_mod
from . import queuefile

CONFIRM_LENGTH = 32
EFFECTS = {
    ("revoke", False): "承認を取り消し、下書き（draft）に戻します。予定の時刻が来ても出ません。本文は変えません。"
                       "出し直すには承認し直します。もう公開された投稿は消えません。",
    ("withdraw", False): "出さないと決めた下書きとして閉じます。予約にも未承認の数えにも出なくなります。本文は変えません。"
                         "withdraw の undo で戻せます。",
    ("withdraw", True): "閉じた原稿を、閉じる前の状態に戻します。それだけでは出ません（出すには承認が要ります）。",
    ("hold", False): "下書きのまま、期限の日の終わり（日本時間）まで未承認の数えから外します。本文は変えません。"
                     "hold の undo か承認で解けます。",
    ("hold", True): "止めを外し、未承認の数えに戻します。それだけでは出ません（出すには承認が要ります）。",
}


def _key(path, repo_dir):
    return approval_ledger.rel_key(path, repo_dir) or path


def _read(path):
    """(生の文字, front-matter, 束か None, 単品か None)。読めなければ例外。"""
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    if bundle_mod.is_bundle_text(raw):
        b = bundle_mod.parse_text(raw, path)
        return raw, b.front_matter, b, None
    qf = queuefile.parse(path)
    return raw, qf.front_matter, None, qf


def confirm_value(command: str, undo: bool, args: dict, paths, repo_dir: str) -> str:
    """見せた中身の指紋（`repo_dir` のロックの中・同期のあとで呼ぶ）。"""
    approval_ledger._LOAD_CACHE.clear()
    rows = []
    for path in paths:
        try:
            raw, fm, _b, _q = _read(path)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            rows.append([_key(path, repo_dir), "unreadable", exc.__class__.__name__])
            continue
        rows.append([_key(path, repo_dir), hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                     *(str(fm.get(k)) for k in ("account", "status", "held_until", "held_reason"))])
    body = json.dumps(["thth-stop-1", command, undo, sorted(args.items()), sorted(rows)], ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:CONFIRM_LENGTH]


def _when(fm) -> str:
    by = fm.get("publish_by")
    if by:
        start = fm.get("publish_from")
        return (f"{start} から" if start else "承認を確定した時から") + f" {by} までに出し切る（日と時刻は THTH が置く）"
    at = fm.get("publish_at")
    return f"{at} に出る予定" if at else "出る時刻は書いてありません"


def row(path: str, repo_dir: str) -> dict:
    """1 本の中身（本文は全文。送る形にできなければ原稿のままの本文を `text_is_raw` で）。"""
    try:
        raw, fm, b, qf = _read(path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {"file": _key(path, repo_dir), "cannot_say": f"原稿を読めません（{exc.__class__.__name__}）"}
    out = {"file": _key(path, repo_dir), "rel": _key(path, repo_dir), "account": fm.get("account"), "media": None,
           "status": fm.get("status"), "publish_at": fm.get("publish_at"), "when": _when(fm)}
    cfg = None
    try:
        cfg = accounts_mod.load_account(fm.get("account"))
        out["media"] = cfg.get("media")
    except Exception:  # noqa: BLE001 — 口座を読めなくても本文は見せる
        pass
    for key in ("topic", "reply_to", "reply_to_file", "not_after", "media", "attachments", "publish_from", "publish_by",
                "held_until", "held_reason"):
        value = fm.get(key)
        if value not in (None, "", []):
            out["attached_media" if key == "media" else key] = value
    text = None
    if b is not None:
        out["kind"] = "bundle"
        try:
            segments, problems = bundle_mod.load_segments(b, out["media"])
            if segments and not problems:
                out["segments"] = bundle_mod.effective_segments(segments, cfg, fm.get("topic"))
                text = "\n\n".join(out["segments"])
        except Exception:  # noqa: BLE001 — 送る形にできなければ原稿のまま
            out.pop("segments", None)
        out["posted_segments"] = sum(1 for p in b.posts if p.get("post_id"))
    elif cfg is not None:
        try:
            section = queuefile.extract_section(qf.body, out["media"], allow_empty=bool(fm.get("media") or fm.get("attachments")))
            if section is not None:
                text = approval_mod.effective_section(section, cfg, fm.get("topic"))
        except Exception:  # noqa: BLE001
            text = None
    if text is None:
        text = (b.body if b is not None else qf.body) or raw
        out["text_is_raw"] = True
    out["text"] = text
    return out


def payload(command: str, undo: bool, args: dict, by_repo: dict, checked: list, refused: list, confirm, account) -> dict:
    """1 段目の答え。`checked` は (path, repo_dir)、`refused` は (path, 理由)。"""
    ok = [row(path, repo_dir) for path, repo_dir in checked]
    accounts = {r.get("account") for r in ok if r.get("account")}
    return {"status": "confirm_required" if ok else "refused", "command": command, "dry_run": True, "undo": undo,
            "not_until_confirmed": True, "effect": EFFECTS[(command, undo)],
            "account": account or (accounts.pop() if len(accounts) == 1 else None), "count": len(ok),
            **{k: v for k, v in args.items() if k != "only_account"},
            "files": ok, "refused": [{"file": os.path.basename(p), "reason": r} for p, r in refused],
            **({"confirm": confirm,
                "next": "宛先・出る時刻・本文の全文・何が起きるか（effect）を持ち主に見せ、そうすると言われたら同じ引数に confirm を付けて呼ぶ"
                        f"（CLI は --confirm {confirm}） / show it all to the person, then call again with confirm"} if ok and confirm else {})}


def show(body: dict, as_json: bool, print_json) -> int:
    if as_json:
        print_json(body)
    else:
        print(f"まだ何もしていません（下見です）: {body['count']} 本。{body['effect']}")
        for r in body["files"]:
            print(f"\n=== {r['file']}")
            print(f"  口座 : {r.get('account')}（{r.get('media') or '媒体は読めません'}）")
            print(f"  予定 : {r.get('when') or r.get('cannot_say')}")
            print(f"  状態 : {r.get('status')}")
            if r.get("text") is not None:
                print(r["text"])
        for r in body["refused"]:
            print(f"できません: {r['reason']}")
        if body.get("confirm"):
            print(f"\nこの中身で行うなら、同じ命令に --confirm {body['confirm']} を付けてください")
    return 0 if body["files"] else 1
