"""止める向きの操作（revoke・withdraw・hold）の 1 段目: 何を・どこへ・いつ出る物を・どうするかを、何も書かずに返す。

12/2 の受入（docs/相談_画面の要否_Fable_Codex_2026-12-02.md）: 遠くの道の 1 段目は引数と確認の値だけで、本文も
出る時刻も無く、人が判断できなかった。`--dry-run` は、repo のロックの中・同期のあとで、書く手前までと同じ検めを
通し（`_revoke_one` などの `dry=True`）、本文の全文・宛先・出る時刻・確認の値（`confirm`）を返す。
`--confirm <値>` は、書く前にロックの中で同じ値を作り直し、違えば 1 本も書かない。
確認の値に入る物: 操作と引数・原稿の並びと中身・1 段目に見せた行（宛先・送る形の本文・状態・止め・はてなの記事）・
原稿ごとの通った／断った・オートセットの置いた時刻と SNS の添付の中身（この 2 つは取り消しには入れない。置き直されても
差し替わっても止められるように）。
見込みの時刻・目安・過ぎた印は読むたびに動くので入れない。
"""
from __future__ import annotations

import hashlib
import json
import os

from . import accounts as accounts_mod
from . import approval as approval_mod
from . import approval_ledger
from . import bundle as bundle_mod
from . import jst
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


DRIFTS = ("when", "past", "post_at_estimate", "autoset")   # 読むたびに動く欄（確認の値に入れない）


def _attached_files(posts) -> list:
    """SNS の添付で手元のファイルを指す欄（画像・動画・サムネイル・字幕）。URL の欄（link・quote など）は入れない。"""
    out = set()
    for fm in posts:
        for block, keys in (("media", ("file", "thumbnail_file")), ("attachments", ("thumbnail_file",)),
                            ("captions", ("file",))):
            for item in fm.get(block) if isinstance(fm.get(block), list) else []:
                out.update(item[k] for k in keys if isinstance(item, dict) and isinstance(item.get(k), str))
    return sorted(out)


def attached_shas(path: str, repo_dir: str) -> list:
    """`[[添付のファイル, 中身の sha256], …]`。読めなければ sha の代わりに例外の名（読めなくても止められる）。

    公開のときと同じ所（口座の repo_dir）を、公開のときと同じ開き方（symlink をたどらない・普通のファイルだけ）で
    読む。外へは取りに行かない（URL の形の値はパスとして断られる）。"""
    from . import media as media_mod
    try:
        _raw, fm, b, _qf = _read(path)
    except (OSError, ValueError):
        return []
    files = _attached_files([fm] + [p for p in (b.posts if b is not None else []) if isinstance(p, dict)])
    if not files:
        return []
    root = repo_dir
    try:
        root = accounts_mod.load_account(fm.get("account")).get("repo_dir") or repo_dir
    except Exception:  # noqa: BLE001 — 口座を読めなければ原稿の repo で読む
        pass
    try:
        root_fd = media_mod._open_dir(os.path.realpath(root))
    except Exception as exc:  # noqa: BLE001
        return [[name, exc.__class__.__name__] for name in files]
    out = []
    try:
        for name in files:
            try:
                fd = media_mod._open_file(root_fd, name)
                try:
                    digest = hashlib.sha256()
                    while data := os.read(fd, 1024 * 1024):
                        digest.update(data)
                finally:
                    os.close(fd)
                out.append([name, digest.hexdigest()])
            except Exception as exc:  # noqa: BLE001
                out.append([name, exc.__class__.__name__])
    finally:
        os.close(root_fd)
    return out


def planned_rows(paths) -> dict:
    """原稿のパス → schedule の行。queue の数えは重いので、1 段目はこれを 1 回だけ作って使い回す。"""
    approval_ledger._LOAD_CACHE.clear()
    return _schedule_rows(_fms(paths))


def confirm_value(command: str, undo: bool, args: dict, paths, repo_dir: str, check, planned=None) -> str:
    """見せた中身の指紋（`repo_dir` のロックの中・同期のあとで呼ぶ）。`planned` は `planned_rows` の答え（1 段目が渡す）。

    1 段目の行（宛先・媒体・送る形の本文・はてなの記事の指紋）と、原稿ごとの通った・断ったも入る。1 段目で断って
    見せていない原稿が、2 段目で通るようになっていても書かない（監査 12/3 の M1）。"""
    approval_ledger._LOAD_CACHE.clear()
    rows = []
    if command == "revoke":
        planned = {}   # 取り消しの値は置いた時刻を見ない（下）ので、数えない
    elif planned is None:
        planned = _schedule_rows([(p, fm) for p, fm in _fms(paths) if fm.get("publish_by")])
    for path in paths:
        try:
            raw = hashlib.sha256(_read(path)[0].encode("utf-8")).hexdigest()
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raw = exc.__class__.__name__
        shown = {k: v for k, v in row(path, repo_dir).items() if k not in DRIFTS}
        rows.append([_key(path, repo_dir), raw, check(path, repo_dir) is None, shown,
                     # 取り消しには入れない: 置き直されるのはもうすぐ出る行で、止めたい時ほど弾かれる（監査 6.3.0 の軽い 2）。
                     None if command == "revoke"
                     else ((planned.get(path) or {}).get("autoset") or {}).get("placed_at"),
                     # 添付の中身も取り消しには入れない: 差し替わった原稿こそ止めたい。差し替わった添付は承認の指紋と
                     # 合わないので、取り消さなくても出ない（入れても守れる物が増えず、止めるのが 1 手遅れるだけ）。
                     None if command == "revoke" else attached_shas(path, repo_dir)])
    body = json.dumps(["thth-stop-2", command, undo, sorted(args.items()), sorted(rows, key=lambda r: r[0])],
                      ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:CONFIRM_LENGTH]


def _schedule_rows(path_fms) -> dict:
    """原稿のパス → schedule の行（置いた時刻・見込み・目安・時刻を過ぎた印）。読めない口座の分は無い。"""
    from . import jst, report
    out = {}
    for account in sorted({fm.get("account") for _p, fm in path_fms if isinstance(fm.get("account"), str)}):
        try:
            cfg = accounts_mod.load_account(account)
            rows = {r["path"]: r for r in report._schedule_rows(account, cfg, now=jst.now_jst())}
            root = accounts_mod.resolved_repo_dir(cfg)
        except Exception:  # noqa: BLE001 — 予定の一覧が作れなくても、原稿に書いた予定は見せる
            continue
        for path, fm in path_fms:
            if fm.get("account") == account:
                found = rows.get(approval_ledger.rel_key(path, root) or "")
                if found is not None:
                    out[path] = found
    return out


def _fms(paths) -> list:
    out = []
    for path in paths:
        try:
            out.append((path, _read(path)[1]))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
    return out


def _when(fm, planned) -> str:
    auto = (planned or {}).get("autoset")
    late = "（この時刻はもう過ぎています）" if (planned or {}).get("past") else ""
    by = fm.get("publish_by")
    if fm.get("status") == "withdrawn":
        return "閉じているので出ません"
    if by:
        start = fm.get("publish_from")
        period = (f"{start} から" if start else "承認を確定した時から") + f" {by} まで"
        if auto and auto.get("placed_at"):
            return f"{auto['placed_at']} に出る予定（THTH が {period}の間に置いた時刻。変わることがあります）{late}"
        seen = f"。いまの見込みは {planned['publish_at']} で、決まった時刻ではありません" if auto else ""
        return f"{period}に出し切る（日と時刻は THTH が置く・まだ置いていません{seen}）"
    at = fm.get("publish_at")
    if not at:
        return "出る時刻は書いてありません"
    about = (planned or {}).get("post_at_estimate")
    return ("" if fm.get("status") == "approved" else "承認されれば ") + f"{at} に出る予定" + (f"（目安は {about}）" if about else "") + late


def row(path: str, repo_dir: str, planned=None) -> dict:
    """1 本の中身（本文は全文。送る形にできなければ原稿のままの本文を `text_is_raw` で）。"""
    try:
        raw, fm, b, qf = _read(path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {"file": _key(path, repo_dir), "cannot_say": f"原稿を読めません（{exc.__class__.__name__}）"}
    out = {"file": _key(path, repo_dir), "rel": _key(path, repo_dir), "account": fm.get("account"), "media": None,
           "status": fm.get("status"), "publish_at": fm.get("publish_at"), "when": _when(fm, planned),
           "past": bool((planned or {}).get("past"))}
    for key in ("post_at_estimate", "autoset"):
        if (planned or {}).get(key):
            out[key] = planned[key]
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
    from . import hatena_entry
    if cfg is not None and b is None and hatena_entry.is_hatena(cfg):
        # はてな（WordPress なども）の本文は記事のファイル。原稿の節は使わない（監査 12/3 の D1）。
        out["kind"] = hatena_entry.KIND
        for key in ("op", "title", "article", "article_source", "delivery"):
            if fm.get(key):
                out[key] = fm[key]
        try:
            m = hatena_entry.material(fm, cfg, fm.get("account"))
        except Exception as exc:  # noqa: BLE001 — 記事を送る形にできなくても止められる（記事のファイルの中身は指紋に入れる）
            code = getattr(exc, "code", exc.__class__.__name__)
            out["cannot_say"] = f"記事の本文を送る形にできませんでした（{code}）。本文は見せられていません"
            try:
                with open(hatena_entry.repo_file(cfg.get("repo_dir"), fm.get("article_source")), "rb") as f:
                    out["article_sha256"] = hashlib.sha256(f.read()).hexdigest()
            except Exception:  # noqa: BLE001
                pass
            return out
        for key in ("op", "form", "title", "categories", "blog_id", "entry_id", "delivery"):
            out[key] = m.get(key)
        out["images"] = [r.get("path") for r in m["images"]]
        out["material_sha"] = m["approved_sha"]
        out["text"] = m["body"]
        if m["op"] == "delete":
            out["text_note"] = "記事を消す予約です（送る本文はありません）"
        return out
    if b is not None:
        out["kind"] = "bundle"
        try:
            segments, problems = bundle_mod.load_segments(b, out["media"])
            if segments and not problems:
                out["segments"] = bundle_mod.effective_segments(segments, cfg, fm.get("topic"))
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
    if out.get("segments"):
        return out   # 束は段ごとの全文（`text` に二重に入れない）
    if text is None:
        text = (b.body if b is not None else qf.body) or raw
        out["text_is_raw"] = True
    out["text"] = text
    return out


def _replaced_holds(ok: list, args: dict) -> str:
    """止め直し（もう止めてある原稿を止める）なら、置き換える前の期限と理由を行に足し、effect に添える文を返す。"""
    held = [r for r in ok if r.get("held_until")]
    if not held:
        return ""
    from . import report
    now = jst.now_jst()
    live, over = [], []
    for r in held:
        r["previous"] = {"until": r["held_until"], "reason": r.get("held_reason") or ""}
        (live if report.is_held(r, now=now) else over).append(r)
    return (_replaced_text(f"もう止めてある {len(live)} 本は、今の期限と理由を", "今の止め", live, args)
            + _replaced_text(f"止めの期限が切れている {len(over)} 本は（今は止まっていません）、前の期限と理由を",
                             "前の止め", over, args))


def _replaced_text(head: str, label: str, held: list, args: dict) -> str:
    if not held:
        return ""
    shown = "、".join(f"{r['file']} は {r['held_until']} まで（{r.get('held_reason') or '理由なし'}）" for r in held[:5])
    more = f" ほか {len(held) - 5} 本（files の previous）" if len(held) > 5 else ""
    return f"{head} {args.get('until')} まで（{args.get('reason')}）に置き換えます。{label}: {shown}{more}。"


def payload(command: str, undo: bool, args: dict, checked: list, refused: list, confirm, account,
            planned=None) -> dict:
    """1 段目の答え。`checked` は (path, repo_dir)、`refused` は (path, 理由)、`planned` は `planned_rows` の答え。"""
    planned = planned or {}
    ok = [row(path, repo_dir, planned.get(path)) for path, repo_dir in checked]
    effect = EFFECTS[(command, undo)] + (_replaced_holds(ok, args) if command == "hold" and not undo else "")
    accounts = {r.get("account") for r in ok if r.get("account")}
    return {"status": "confirm_required" if ok else "refused", "command": command, "dry_run": True, "undo": undo,
            "not_until_confirmed": True, "effect": effect,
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
            if r.get("title"):
                print(f"  題   : {r['title']}（{r.get('op')}）")
            if r.get("cannot_say"):
                print(f"  {r['cannot_say']}")
            for i, segment in enumerate(r.get("segments") or [], 1):
                print(f"--- {i} 段目\n{segment}")
            if r.get("text") is not None:
                print(r["text"])
        for r in body["refused"]:
            print(f"できません: {r['reason']}")
        if body.get("confirm"):
            print(f"\nこの中身で行うなら、同じ命令に --confirm {body['confirm']} を付けてください")
    return 0 if body["files"] else 1
