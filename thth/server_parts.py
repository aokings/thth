"""段 T1: 部品の通り道（VM の受け口・操作 `part_command`）。

設計: docs/設計_THTHアカウント（括り）_共通の層_叩き台_第2版_2026-11-29.md §2.3・§7。段取り: docs/段取り_T1_部品の通り道_2026-11-29.md。

レーンの鍵で、VM の hub（と、関門ができたら h2d）を打つ。THTH の命令の通り道（`server_passthrough` の `ws_command`）の隣。

- 開くのは、括り・レーン・**媒体の控え**（段 T2・`lane_media.lookup`）がそろった鍵だけ。口座の鍵・招待の鍵は
  無い口と同じ（`unsupported_operation`）。控えの無いレーンの鍵（6.0.0 のうちに出した鍵・コネクタの鍵）は
  `part_medium_unbound`（`thth login --lane <レーン> --medium <媒体>` で出し直す）。
- **通してよい命令の一覧は部品が持つ**（hub は `hub/wsmark.py` の ALLOW_READ・ALLOW_WRITE）。THTH は写しを持たない。
  ここで見るのは部品の名前（`PARTS` の 2 つ）と、引数の形（数・長さ・制御文字なし）だけ。一覧に無い命令は、
  部品の断り（hub なら rc 2 と `not_allowed` の JSON）がそのまま返る。
- 印（`THTH_WS`・`THTH_MEDIUM`・`THTH_LANE`・`THTH_KEY_ID`、h2d には `H2D_ACTOR_MEDIUM`・`H2D_ACTOR` も）は鍵から決める。
  VM の常駐の環境に同じ名前があっても、頼みが何を書いてきても、鍵の値で上書きする（柵「印の出どころ」）。
- 頼みから運んでよい控えは部品ごとの表（`Part.carry`）の名前だけ。hub は Mac の入口が ssh に載せている
  `HUB_CWD`・`HUB_SESSION`・`HUB_HOST_SESSION` の 3 つ（hub が読む環境変数を 11/29 に洗って、印つきの命令が要るのはこれだけ）。
- 標準入力は渡さない（hub の印つきの一覧に標準入力を読む命令は無い・11/29 `hub/hub.py` を読んで確かめた）。
- 書いてよい鍵（`writes`）は求めない【推・第6】: hub に書くのはレーン自身の状態の 1 行で、THTH の公開や口座の書き込みではない。
  何を書かせるかは hub の一覧が決める。
- h2d は CLI の側に MCP の口と同じ関門（設計 §4 の D2）ができるまで開かない（`part_not_open`）。
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass

ARGV_MAX = 64
ARG_MAX = 4000
CARRY_MAX = 1024
OUT_MAX = 60000
TIMEOUT = 120
REQUEST_KEYS = frozenset({"operation", "account", "part", "argv", "carry"})
# 常駐の環境から、部品へそのまま渡さない名前（印・控え・名乗り）。名前の一致で落とす（頭合わせにすると
# `THTH_WS_MAP` まで落ち、THTH と hub が同じ対応表を読む前提が黙って崩れる・監査 T1 の 3）。
SCRUB = frozenset(("THTH_WS", "THTH_MEDIUM", "THTH_LANE", "THTH_KEY_ID", "THTH_ACTOR", "THTH_ACCOUNTS_DIR",
                   "THTH_REMOTE_CONFIG", "H2D_ACTOR", "H2D_ACTOR_MEDIUM", "H2D_MCP_MEDIUM", "HUB_CWD", "HUB_SESSION",
                   "HUB_HOST_SESSION", "HUB_MAIL_STDIN"))


@dataclass(frozen=True)
class Part:
    bin_env: str            # 入口のパスを替える環境変数（試験と VM の置き替え用）
    default_bin: str        # VM の入口（11/29 `ssh wt` で確かめた）
    carry: frozenset = frozenset()
    open: bool = True
    h2d_actor: bool = False


PARTS: dict[str, Part] = {
    # VM の `~/.local/bin/hub` はこれへの symlink。常駐（thth-worker）と同じ利用者 wt で打てる。
    "hub": Part("THTH_HUB_BIN", "/srv/hub/app/hub/hub.py",
                carry=frozenset({"HUB_CWD", "HUB_SESSION", "HUB_HOST_SESSION"})),
    # D2 が無いうちは閉じる（CLI の側に一覧が効かない）。開くときは open=True にして柵を足す。
    "h2d": Part("THTH_H2D_BIN", "/usr/local/bin/h2d", open=False, h2d_actor=True),
}


def _plain(text: str, limit: int) -> bool:
    return isinstance(text, str) and len(text) <= limit and not any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _check(request):
    """頼みの形を確かめ、(部品の名, Part, argv, carry) を返す。"""
    from .report_service import ReportServiceError
    if type(request) is not dict or set(request) - REQUEST_KEYS:
        raise ReportServiceError("invalid_request")
    name = request.get("part")
    part = PARTS.get(name) if isinstance(name, str) else None
    if part is None:
        raise ReportServiceError("part_unsupported")
    if not part.open:
        raise ReportServiceError("part_not_open")
    argv = request.get("argv")
    if type(argv) is not list or not 0 < len(argv) <= ARGV_MAX or not all(_plain(a, ARG_MAX) for a in argv):
        raise ReportServiceError("invalid_request")
    carry = request.get("carry", {})
    if carry is None:
        carry = {}
    if type(carry) is not dict or set(carry) - part.carry \
            or not all(_plain(v, CARRY_MAX) for v in carry.values()):
        raise ReportServiceError("invalid_request")
    return name, part, list(argv), dict(carry)


def marks(context, medium: str, part: Part) -> dict:
    """鍵から決める印。鍵の id は指紋の先頭 12 桁（`server_passthrough` の記録の名乗りと同じ）。"""
    out = {"THTH_WS": context.workspace, "THTH_MEDIUM": medium, "THTH_LANE": context.lane,
           "THTH_KEY_ID": context.credential_digest[:12]}
    if part.h2d_actor:
        out.update(H2D_ACTOR_MEDIUM=medium, H2D_ACTOR=f"thth:{context.workspace}/{medium}")
    return out


def environment(context, medium: str, part: Part, carry: dict, base=None) -> dict:
    """部品へ渡す環境: 常駐の環境から印と控えの名前を落とし、運ぶ控え → 印の順に立てる（印が最後に勝つ）。"""
    base = os.environ if base is None else base
    env = {k: v for k, v in base.items() if k not in SCRUB}
    env.update({k: v for k, v in carry.items() if k in part.carry})
    env.update(marks(context, medium, part))
    env["NO_COLOR"] = "1"
    return env


def _workspace_of_medium(medium: str):
    """対応表（VM の `workspaces.json`）でのその媒体の括り。表が読めなければ None（どの括りでもない・閉じる側）。"""
    from . import activity
    try:
        return activity._workspaces_map().workspace_of(medium)
    except ValueError:
        return None


def execute(context, request) -> dict:
    """`{"operation": "part_command", "account": …, "part": "hub", "argv": [...], "carry": {...}}` を VM の部品で打つ。"""
    from . import lane_media, server_passthrough
    from .report_service import ReportServiceError
    if getattr(context, "workspace", None) is None or getattr(context, "lane", None) is None:
        # 括りとレーンの無い鍵（口座の鍵・招待の鍵）は入れない。無い口と同じに断る。
        raise ReportServiceError("unsupported_operation")
    server_passthrough._environment_ok(context)
    name, part, argv, carry = _check(request)
    if context.lane.startswith(server_passthrough.CONNECTOR_LANE):
        # コネクタの鍵（段 K）はこの道に入れない。控えは付かない作りだが、守りを Worker の 1 枚にしない（監査 T1 の 1）。
        raise ReportServiceError("part_medium_unbound")
    digest = getattr(context, "credential_digest", None)
    found = lane_media.lookup(digest, context.workspace) if digest else None
    if found is None or found["lane"] != context.lane or found["workspace"] != context.workspace:
        raise ReportServiceError("part_medium_unbound")
    medium = found["medium"]
    # 監査 6.1.0 の軽い 3: 媒体と括りの照らしは鍵を出す時だけでなく、打つたびに対応表で引き直す（鍵は 365 日生きる。
    # 媒体を別の括りへ移したあと、前の括りの鍵でその媒体として hub を打たせない）。表が読めなければ閉じる側。
    if _workspace_of_medium(medium) != context.workspace:
        raise ReportServiceError("part_medium_unbound")
    entry = os.environ.get(part.bin_env) or part.default_bin
    try:
        proc = subprocess.run([entry, *argv], capture_output=True, text=True, timeout=TIMEOUT,
                              env=environment(context, medium, part, carry), stdin=subprocess.DEVNULL, cwd="/")
    except (subprocess.TimeoutExpired, OSError):
        # hub が居ない・時間切れ。書く命令は入ったかどうか分からないので、符丁を分けて確かめ方を添える（監査 T1 の 8）。
        raise ReportServiceError("part_unavailable") from None
    stdout = proc.stdout
    return {"part": name, "rc": proc.returncode, "stdout": stdout[:OUT_MAX], "stderr": proc.stderr[:OUT_MAX // 6],
            "truncated": len(stdout) > OUT_MAX, "workspace": context.workspace, "medium": medium,
            "lane": context.lane}
