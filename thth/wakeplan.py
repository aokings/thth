"""次に用のある時刻の控え `state/<口座>/next.json`（6.1.2・`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md` §5-3）。

口座の回（`thth run <口座>`）が最後に必ず書き、毎分の見回り（`thth tick`）が読んで「この分に起こすか」を決める。

```
{"v": 1, "looked_at": "…", "repo_head": "<sha>",
 "post_at": "…秒つき" | null, "post_why": "future|quiet_hours|min_interval|rate_limited|reply_window|daily_limit|burst|stride|due|retry|none",
 "collect_at": "…" | null, "written_at": "…"}
```

- `looked_at`: 最後に全部を見た回（全件の見直し・`sweep`）の始まりの時刻。
- `repo_head`: 回の終わりに見た repo の上流の印（`git rev-parse @{u}`）。見回りが `git ls-remote` と比べる。
- `post_at`／`collect_at`: 次に出せる時刻・次に数字を取る時刻。**控えは「いつ起こすか」だけ**を決める。出してよいかは
  起きた回がロックの中で同期してから今までどおり判定する。早すぎれば空振り 1 回、遅すぎれば全件の見直しまで待つだけ。
- 書くときに、今より前の時刻は `RETRY` 後に寄せる（その回が扱えなかった用で、毎分起こし続けない）。

控えが無い・読めない・版が違えば、見回りはその口座を起こす（起きた回が書き直す）。
"""
from __future__ import annotations

import datetime
import json
import os

from . import accounts, jst

VERSION = 1
FILE = "next.json"
# その回で扱えなかった用（ロックが空かない・同期できない・出せる時刻なのに出なかった）を次に見るまでの間。
RETRY = datetime.timedelta(minutes=2)
# 全件の見直しの間隔（今の 10 分の timer と同じ・hub の脈の間隔を変えない）。
SWEEP = datetime.timedelta(minutes=10)

_KEEP = object()
TIME_KEYS = ("post_at", "collect_at")


def path(account: str) -> str:
    return os.path.join(accounts.state_dir_for(account), FILE)


def read(account: str) -> dict | None:
    """控え（時刻は datetime に直す）。無い・読めない・版が違えば None（見回りはその口座を起こす）。"""
    try:
        with open(path(account), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, accounts.AccountError):
        return None
    if not isinstance(data, dict) or data.get("v") != VERSION:
        return None
    out = dict(data)
    for key in TIME_KEYS + ("looked_at", "written_at"):
        raw = data.get(key)
        if raw is None:
            out[key] = None
            continue
        at = jst.parse(raw) if isinstance(raw, str) else None
        if at is None:
            return None
        out[key] = at
    return out


def write(account: str, *, now, post_at=_KEEP, post_why=_KEEP, collect_at=_KEEP, looked_at=_KEEP,
          repo_head=_KEEP) -> dict | None:
    """控えを書き直す。渡さなかった欄は前の控えのまま。書けなければ None（次の分にまた起きる）。

    `looked_at` は全件の見直しの回だけが渡す（その回の始まりの時刻）。"""
    now = jst.to_jst(now)
    before = read(account) or {}
    row = {
        "post_at": before.get("post_at") if post_at is _KEEP else post_at,
        "post_why": before.get("post_why") if post_why is _KEEP else post_why,
        "collect_at": before.get("collect_at") if collect_at is _KEEP else collect_at,
        "repo_head": before.get("repo_head") if repo_head is _KEEP else repo_head,
        "looked_at": before.get("looked_at") if looked_at is _KEEP else looked_at,
    }
    for key in TIME_KEYS:
        at = row[key]
        if at is not None and at <= now:
            row[key] = now + RETRY
            if key == "post_at" and row.get("post_why") not in (None, "retry"):
                row["post_why"] = "retry"
    data = {"v": VERSION,
            "looked_at": jst.iso(row["looked_at"]) if row["looked_at"] else None,
            "repo_head": row["repo_head"],
            "post_at": jst.iso(row["post_at"]) if row["post_at"] else None,
            "post_why": row["post_why"] or ("none" if row["post_at"] is None else None),
            "collect_at": jst.iso(row["collect_at"]) if row["collect_at"] else None,
            "written_at": jst.iso(now)}
    target = path(account)
    tmp = target + ".tmp"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, target)
    except OSError:
        return None
    return data
