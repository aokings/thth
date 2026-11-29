"""レーンの鍵と媒体の控え（段 T2・設計 第2版 §2.2）。

置き場は鍵の表（`thth/lane_keys.py`）の隣の `ws/<括り>/private/lane-media.json`（main は根の `private/lane-media.json`）・0600。
形は `{"schema": "thth.lane-media/1", "keys": {鍵の sha256: {"medium": 媒体, "lane": レーンの名}}}`。

**鍵の行には欄を足さない**: 6.0.0 の読み手（`lane_keys.read`）は行の欄が 7 つちょうどでないと、その括りの表を
まるごと読めなくする。控えを別のファイルにすれば、古い版はこのファイルを知らずに無視するだけ（その括りの鍵は止まらない）。

控えは鍵を出すとき（`activity.issue_lane_key`・VM が対応表で「その媒体はその括りの物か」を確かめたあと）に 1 回だけ書き、
あとから変えない。引くときは鍵の行が生きているか（取り消していない・期限の内・同じレーン）でも判じる（取り消しのときに
このファイルを書き換えなくても、取り消した鍵の媒体は引けない）。控えの無い鍵（6.0.0 のうちに出した鍵・コネクタの鍵）は
`medium_of` が None を返す。THTH の命令は今のとおり通り、部品の通り道（段 T1）はこの None で断る。
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import re
from pathlib import Path

from . import accounts

SCHEMA = "thth.lane-media/1"
NAME = "lane-media.json"
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
MEDIUM = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")   # workspaces_map.MEDIUM_RE と同じ形
LANE = re.compile(r"[a-z0-9][a-z0-9-]{0,80}\Z")      # lane_keys.LANE と同じ形
ENTRY_FIELDS = frozenset(("medium", "lane"))


class LaneMediaError(ValueError):
    pass


def path_for(workspace) -> Path:
    """鍵の表（`lane_keys.path_for`）と同じ括りの `private/` の隣。"""
    return Path(accounts.workspace_dir(workspace)) / "private" / NAME


def _valid_entry(entry) -> bool:
    return (type(entry) is dict and set(entry) == ENTRY_FIELDS
            and isinstance(entry["medium"], str) and MEDIUM.fullmatch(entry["medium"]) is not None
            and isinstance(entry["lane"], str) and LANE.fullmatch(entry["lane"]) is not None)


def read(workspace) -> dict:
    """その括りの控え {sha256: {medium, lane}}（無ければ空）。形が違えば LaneMediaError。"""
    from .invites import _read_credentials
    try:
        raw = _read_credentials(path_for(workspace))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise LaneMediaError("lane_media_unreadable") from exc
    try:
        data = json.loads(raw)
    except ValueError:
        raise LaneMediaError("lane_media_unreadable") from None
    if type(data) is not dict or set(data) != {"schema", "keys"} or data["schema"] != SCHEMA \
            or type(data["keys"]) is not dict \
            or not all(isinstance(k, str) and HEX64.fullmatch(k) and _valid_entry(v) for k, v in data["keys"].items()):
        raise LaneMediaError("lane_media_unreadable")
    return data["keys"]


@contextlib.contextmanager
def _locked(workspace):
    from .invites import _locked_credentials
    path = path_for(workspace)
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    with _locked_credentials(path):
        yield path


def record(workspace, sha256, medium, lane, keep=()) -> None:
    """鍵の媒体とレーンの名を控える（一時ファイル → rename・0600）。

    `keep` は鍵の表に今ある hash（取り消した行も）。表に無い hash の控えはここで落とす（ファイルが増え続けない）。
    同じ hash の控えがもうあれば、同じ中身なら何もしない・違えば `credential_conflict`（控えはあとから変えない）。
    """
    from .invites import _replace_credentials
    entry = {"medium": medium, "lane": lane}
    if not isinstance(sha256, str) or not HEX64.fullmatch(sha256) or not _valid_entry(entry):
        raise LaneMediaError("invalid_action")
    with _locked(workspace) as path:
        rows = read(workspace)
        old = rows.get(sha256)
        if old is not None and old != entry:
            raise LaneMediaError("credential_conflict")
        kept = {k: v for k, v in rows.items() if k in set(keep) or k == sha256}
        kept[sha256] = entry
        if kept == rows:
            return
        data = {"schema": SCHEMA, "keys": dict(sorted(kept.items()))}
        _replace_credentials(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def _live(row, now) -> bool:
    from .report_http import _expiry
    if row["revoked"]:
        return False
    try:
        return _expiry(row["expires_at"]) > now
    except (ValueError, TypeError):
        return False


def lookup(sha256, workspace=None):
    """この鍵の {workspace, lane, medium}（部品の通り道・段 T1 が使う）。控えが無い・鍵が生きていなければ None。

    鍵の行（`lane_keys.read`）が生きていて、控えのレーンが行のレーンと同じときだけ返す。括りが None なら全部の括りを探す。
    読めない括りの表・控えは、その括りに無いのと同じ（ほかの括りは止めない）。
    """
    from . import lane_keys
    if not isinstance(sha256, str) or not HEX64.fullmatch(sha256):
        return None
    now = datetime.datetime.now(datetime.timezone.utc)
    candidates = [workspace] if workspace is not None else accounts.list_workspace_dirs()
    for ws in candidates:
        try:
            entry = read(ws).get(sha256)
            if entry is None:
                continue
            rows = [row for row in lane_keys.read(ws) if row["sha256"] == sha256]
        except (LaneMediaError, lane_keys.LaneKeysError, accounts.AccountError, OSError):
            continue
        for row in rows:
            if row["lane"] == entry["lane"] and _live(row, now):
                return {"workspace": ws, "lane": entry["lane"], "medium": entry["medium"]}
    return None


def medium_of(sha256, workspace=None):
    """この鍵の媒体。控えの無い鍵（前に出した鍵・コネクタの鍵）・取り消した鍵・期限切れの鍵は None。"""
    found = lookup(sha256, workspace)
    return None if found is None else found["medium"]
