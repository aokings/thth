"""起こし札 `state/_wake/<口座>.<わけ>`（6.2.0・`docs/設計_起こし方とレガシーの片づけ_2026-12-01.md` §5-1）。

「この口座を今見て」の合図。空のファイル 1 つで、毎分の見回り（`thth tick`）が読んで消し、その口座の回を起こす。
置き場は共通の根（括りをまたぐ: 口座の名前は全体で 1 つ・`accounts.workspace_of_account`）。

置く所は少なく保つ（入口を増やしても札を置き忘れない・ロックを core に置いたのと同じ考え）:

- 常駐（`thth worker`）が Webhook の行を口座に落としたとき（`webhook`）
- 承認の台帳を書いたとき（`approval_ledger.record`・`write`）。承認・取り消し・thth.me の予約と猶予はみなここを通る
- 管理している repo に commit したとき（`writeback.commit_local`・`write`）。原稿を置く・返信の順番待ちはこの道
- 止めた口座を戻したとき（`guard.resume`・`publish_hold.clear`・`resume`）

**口座の回の中では置かない**（`suppressed()`）。回が自分で書いた commit で自分や同じ repo の口座を起こし直さない
（同じ repo の口座は見回りが repo の先頭の変化で 2 分の内に起こす）。

読めない札（名前の形が違う・知らないわけ）は `state/_wake_bad/` へ退ける。置き場に残すと見回りが毎分読み続ける。
札を置けなくても書く道は止めない（見回りの全件の見直しが 10 分の内に拾う）。
"""
from __future__ import annotations

import contextlib
import contextvars
import os

from . import accounts

DIR = "_wake"
BAD_DIR = "_wake_bad"
WEBHOOK = "webhook"
WRITE = "write"
RESUME = "resume"
MANUAL = "manual"
WHYS = (WEBHOOK, WRITE, RESUME, MANUAL)

_SUPPRESS = contextvars.ContextVar("thth_wake_suppress", default=False)


def home() -> str:
    return os.path.join(accounts.common_root(), "state", DIR)


def bad_home() -> str:
    return os.path.join(accounts.common_root(), "state", BAD_DIR)


@contextlib.contextmanager
def suppressed():
    """この中では札を置かない（口座の回の中）。"""
    token = _SUPPRESS.set(True)
    try:
        yield
    finally:
        _SUPPRESS.reset(token)


def put(account: str, why: str) -> bool:
    """札を置く。置けたら True。**落ちない**（書く道を止めない）。"""
    if _SUPPRESS.get() or why not in WHYS or not accounts.name_is_safe(account):
        return False
    try:
        d = home()
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(d, f"{account}.{why}"), os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        return True
    except OSError:
        return False


def put_for_repo(repo_dir, why: str) -> int:
    """その repo を使う口座（今の括りの台帳）に札を置く。置いた数。落ちない。"""
    if _SUPPRESS.get() or not isinstance(repo_dir, str) or not repo_dir:
        return 0
    try:
        target = os.path.realpath(repo_dir)
        names = accounts.list_account_names()
    except (OSError, accounts.AccountError):
        return 0
    count = 0
    for name in names:
        try:
            cfg = accounts.load_account(name)
            mine = cfg.get("repo_dir")
            if isinstance(mine, str) and mine and os.path.realpath(accounts.resolved_repo_dir(cfg)) == target:
                count += put(name, why)
        except Exception:  # noqa: BLE001 — 読めない台帳は飛ばす（札は合図だけ）
            continue
    return count


def parse(name: str):
    """札の名前 → `(口座, わけ)`。読めなければ None。"""
    if "." not in name:
        return None
    account, why = name.rsplit(".", 1)
    if why not in WHYS or not accounts.name_is_safe(account):
        return None
    return account, why


def peek() -> dict:
    """置き場の札を読む（消さない・`thth tick --dry-run`）。`{口座: {わけ, …}}`。"""
    out: dict = {}
    try:
        names = sorted(os.listdir(home()))
    except OSError:
        return out
    for name in names:
        got = parse(name)
        if got is not None:
            out.setdefault(got[0], set()).add(got[1])
    return out


def take() -> dict:
    """札を読んで消す。`{口座: {わけ, …}}`。読めない札は `_wake_bad/` へ退ける（落ちない）。"""
    out: dict = {}
    d = home()
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for name in names:
        full = os.path.join(d, name)
        got = parse(name)
        if got is None:
            try:
                os.makedirs(bad_home(), mode=0o700, exist_ok=True)
                os.replace(full, os.path.join(bad_home(), name))
            except OSError:
                pass
            continue
        try:
            os.unlink(full)
        except FileNotFoundError:
            continue
        except OSError:
            pass
        out.setdefault(got[0], set()).add(got[1])
    return out
