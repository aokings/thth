"""UTF-8 の文字として読めない原稿を board の `stuck` で名指しする（監査 6.3.0 のあと・12/3）。読むだけ。

読めない 1 本は `queuefile.parse_bytes` が型外にするので公開されない。ほかの原稿は進むため、止まりではなく黄色の知らせ。
"""
from __future__ import annotations

import datetime
import os

from . import jst, queuefile

CODE = "draft_not_utf8"


def _account_hint(path: str):
    """頭の `account:` が英数字で読めればその名前（知らせる口座を絞るためだけ。公開の判断には使わない）。"""
    try:
        with open(path, "rb") as f:
            qf = queuefile.parse_text(f.read().decode("utf-8", errors="replace"), path)
    except OSError:
        return None
    return qf.front_matter.get("account")


def mine(account: str, files) -> list:
    """この口座の読めない原稿。口座が読み取れない物はどの口座にも出す（知っている別の口座の物だけ外す）。"""
    out = []
    for qf in files:
        if not queuefile.is_not_utf8(qf):
            continue
        hint = _account_hint(qf.path)
        if hint and hint != account:
            from . import accounts
            try:
                if hint in accounts.list_account_names():
                    continue
            except Exception:  # noqa: BLE001 — 台帳の一覧が読めなければ外さない
                pass
        out.append(qf)
    return out


def stuck_row(account: str, files) -> dict | None:
    """読めない原稿があるときの `stuck`。`since` はいちばん古いファイルの時刻（読むたびに動かない）。"""
    found = mine(account, files)
    if not found:
        return None
    times = []
    for qf in found:
        try:
            times.append(os.stat(qf.path).st_mtime)
        except OSError:
            continue
    since = jst.iso(datetime.datetime.fromtimestamp(min(times), tz=jst.JST)) if times else None
    names = "・".join(os.path.basename(qf.path) for qf in found[:3])
    if len(found) > 3:
        names += f" ほか {len(found) - 3} 本"
    return {"code": CODE, "since": since,
            "what": f"UTF-8 でない原稿が {len(found)} 本あり、公開しません（{names}）。ほかの原稿は進みます",
            "fix": "UTF-8 で保存し直して commit・push してください（原稿でないファイルなら queue の外へ移してください）",
            "better": "push の前に thth lint に通すと、queue に入る前に分かります",
            "level": "yellow"}
