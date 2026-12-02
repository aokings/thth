"""`thth admin` の下の命令が括りを選ぶ所（監査 6.0.0 の 8・確かめ_監査6.0.0の8_adminと括り_2026-11-29.md）。

`admin` は名指しの印があっても名指し無しで通る（`cli.NO_NAME_COMMANDS`）。中で括りを選ばないと、
名指しの無い打ち方は黙って `main` の物だけを読む。admin の部品は括りをここで選ぶ:

- 一覧の命令は `walk()` で全部の括りを回す（名指しがあればその括りだけ）。
- 口座を名指しする命令は `of_account(name)` で口座の括りを引いて `enter_account(name)` で入る。
- project を名指しする命令は `of_project(project)`。

**main だけの今の答えは変えない**: 括りのフォルダ（`ws/<括り>/`）が無ければ `walk()` は main だけを回し、
`of_account` は main を返す。ほかの括りの行に印を付けるときは `mark()` で、main の行には何も足さない。

どの部品がどの選び方かは `PARTS` が正本（tests/test_admin_ws.py の柵が admin の部品の一覧と照らす）。
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import os

from . import accounts

# admin の下の部品（`admin_report.register` が足す物）の選び方。
#   walk    : 一覧・数えを全部の括りで。口座・project・id の名指しはその物の括りに入る
#   common  : 共通の根の物か決まった表だけ（括りの物に触らない）
#   named   : 引数で括りを名指しする（ws_admin）
#   later   : 審査の間は変えない（Meta の削除の受け口・確かめの 1）。main のまま
PARTS = {
    "relay": "common",            # 鍵は ~/.config・Worker の物（admin_log の置き場は確かめの 7・審査のあと）
    "deletion": "later",          # deletion sync: Meta の削除の受け口（審査員の道）
    "media_cleanup": "walk",      # media gc（口座の名指し）。cleanup-retry は Worker の物
    "budget_x": "walk",           # budget x は共通の台帳。budget x-posts は全部の括りで数える
    "watch_cli": "walk",          # watch set/show（口座の名指し）
    "report_inbox": "walk",       # reports の一覧・書き出しは全部の括り、id の名指しはその括り
    "plaza_cli": "walk",          # 広場の一覧は全部の括り、project・id・組の名指しはその括り
    "map_cli": "walk",            # map（project の名指し）
    "invites": "walk",            # 名前の空きを全部の括りで見る。招待の記録と作る口座は main（NO_ENTER）
    "permission_watch_cli": "walk",  # meta watch/ledger/keepalive（app は 1 つ・全部の括りの口座で見る）
    "appreview_cli": "walk",      # appreview check は meta watch と同じ物
    "ws_admin": "named",
    "admin_report": "walk",       # inventory・account・log・tokens・timers・diff（release は共通）
}

# 全部の括りを回すのは `thth admin …` の中だけ（`across()`・`admin_report.register` が全部の命令を包む）。
# 同じ部品を board・morning・observe（括りの中の命令）が呼ぶときは、今の括りだけ（名指しが無ければ main）。
_ACROSS: contextvars.ContextVar = contextvars.ContextVar("thth_admin_across", default=False)


@contextlib.contextmanager
def across():
    token = _ACROSS.set(True)
    try:
        yield
    finally:
        _ACROSS.reset(token)


# 口座・project の名指しで括りに入らない命令（招待の記録と作る口座は main・審査員の道。名前の空きだけ全部の括りで見る）。
NO_ENTER = (("invite",), ("draft",))


def _has_report(report_id) -> bool:
    from . import report_inbox
    try:
        report_inbox.show(report_id)
        return True
    except report_inbox.ReportError:
        return False


def _has_plaza(plaza_id) -> bool:
    from . import plaza
    records, _broken = plaza.load_all()
    return any(row.get("plaza_id") == plaza_id for row in records)


def _has_owner(owner) -> bool:
    from . import plaza
    return owner in plaza.owner_groups()


# id で 1 件を名指しする命令は、その id のある括りに入る（`locate`）。どこにも無ければ main（今の断りのまま）。
LOCATORS = (("report_id", _has_report), ("plaza_id", _has_plaza), ("owner", _has_owner))


def locate(probe) -> str:
    """`probe()` が真になる括り。名指しがあればその括り。どこにも無ければ main。"""
    one = named()
    if one is not None:
        return one
    for ws in walk():
        try:
            if probe():
                return ws
        except (OSError, ValueError, accounts.AccountError):
            continue
    return accounts.MAIN_WS


def _target_workspace(target, path) -> str | None:
    """命令の引数から入る括り。決まらなければ None（今のまま・一覧は部品が `walk()` で回す）。"""
    if path[:1] in [p[:1] for p in NO_ENTER]:
        return None
    account = getattr(target, "account", None)
    if isinstance(account, str) and accounts.name_is_safe(account):
        return of_account(account)
    project = getattr(target, "project", None)
    if isinstance(project, str) and accounts.name_is_safe(project):
        return of_project(project)
    projects = getattr(target, "projects", None)
    if isinstance(projects, list) and projects and all(isinstance(x, str) and accounts.name_is_safe(x) for x in projects):
        found = {of_project(x) for x in projects}
        if len(found) > 1:
            raise accounts.WorkspaceError("project_in_two_workspaces")
        return found.pop()
    for attr, probe in LOCATORS:
        value = getattr(target, attr, None)
        if isinstance(value, str) and value:
            return locate(lambda: probe(value))
    return None


def _call(func, args, kwargs, path):
    try:
        with across():
            if named() is None:
                ws = _target_workspace(args[0] if args else None, path)
                if ws is not None:
                    with accounts.use_workspace(ws):
                        return func(*args, **kwargs)
            return func(*args, **kwargs)
    except accounts.WorkspaceError as exc:
        # 監査 6.1.0 の軽い 7: 同じ名の口座・project が 2 つの括りにあると、括りを選べずに止まる。traceback でなく
        # 目録の断り（なぜ・通る直し方・より良く）で rc 2 にする（どちらの括りにも入っていない）。
        import sys
        from . import refusal, refusal_catalog
        code = str(exc)
        if refusal_catalog.get(code) is None:
            print(f"{code}（括りを選べませんでした。何もしていません。thth admin ws list で今の姿を確かめてください）",
                  file=sys.stderr)
            return 2
        return refusal.emit(args[0] if args else None, code)


def wrap_parser(parser, path=()) -> None:
    """argparse の木の `func` を全部包む: `across()` の中で打ち、口座・project の名指しがあればその括りに入る。"""
    import argparse
    func = parser._defaults.get("func")
    if func is not None and not getattr(func, "_admin_across", False):
        def wrapped(*args, _func=func, _path=tuple(path), **kwargs):
            return _call(_func, args, kwargs, _path)
        functools.update_wrapper(wrapped, func)
        wrapped._admin_across = True
        parser.set_defaults(func=wrapped)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                wrap_parser(child, (*path, name))


def named() -> str | None:
    """1 つの括りだけを見るならその名。名指し（`use_workspace` の中か `THTH_WS`）があればその括り。
    admin の外（`across()` の外）では、名指しが無くても今の括り（main）。None は「全部の括りを回す」。"""
    ctx = accounts._WS_CTX.get()
    if ctx:
        return ctx
    if os.environ.get(accounts.WS_ENV) or not _ACROSS.get():
        return accounts.current_workspace()
    return None


def workspaces() -> list[str]:
    """回す括り。名指しがあればそれだけ、無ければ全部（main が先）。"""
    one = named()
    if one is not None:
        return [one]
    rest = [ws for ws in accounts.list_workspace_dirs() if ws != accounts.MAIN_WS]
    return [accounts.MAIN_WS, *rest]


def walk():
    """`for ws in admin_ws.walk():` の中では、その括りに入っている。"""
    for ws in workspaces():
        with accounts.use_workspace(ws):
            yield ws


def _has_account(name: str) -> bool:
    from . import leave_gate
    if os.path.lexists(os.path.join(accounts.accounts_dir(), name + ".json")):
        return True
    try:
        return bool(leave_gate.stopped(name))
    except (OSError, ValueError, accounts.AccountError):
        return False


def of_account(name: str) -> str:
    """口座（台帳か停止の記録）のある括り。名指しがあればその括り。どこにも無ければ main（今の断りのまま）。"""
    one = named()
    if one is not None:
        return one
    if not isinstance(name, str) or not accounts.name_is_safe(name):
        return accounts.MAIN_WS
    found = []
    for ws in walk():
        if _has_account(name):
            found.append(ws)
    if len(found) > 1:
        raise accounts.WorkspaceError("account_in_two_workspaces")
    return found[0] if found else accounts.MAIN_WS


def enter_account(name: str):
    """口座の括りに入る（`with admin_ws.enter_account(name):`）。"""
    one = named()
    if one is not None:
        return contextlib.nullcontext(one)
    return accounts.use_workspace(of_account(name))


def of_project(project: str) -> str:
    """project の括り。名指しがあればその括り。どこにも無ければ main。"""
    one = named()
    if one is not None:
        return one
    try:
        return accounts.workspace_of_project(project) or accounts.MAIN_WS
    except accounts.WorkspaceError:
        return accounts.MAIN_WS


def enter_project(project: str):
    one = named()
    if one is not None:
        return contextlib.nullcontext(one)
    return accounts.use_workspace(of_project(project))


def mark(row: dict, ws: str) -> dict:
    """ほかの括りの行にだけ `workspace` を付ける（main の行の形は今のまま）。"""
    if ws != accounts.MAIN_WS and isinstance(row, dict):
        row = {**row, "workspace": ws}
    return row
