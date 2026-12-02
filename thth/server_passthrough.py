"""括りの段 3: 読むだけの命令を、鍵で括りの中に通す通り道（VM の受け口）。

設計: docs/設計_THTHアカウント（括り）_叩き台_2026-11-26.md §5.2「読むだけの命令は 1 つの通り道でまとめて通す」。
命令の名前と引数を VM に渡し、VM が括りの中で同じ命令を打って答えを返す。1 つずつ作り直さない。

開くのは **括りとレーンに結び付いた鍵（括りの表 `lane-keys.json` のレーンの鍵）だけ**。今の口座の鍵（招待で入った
外の人の鍵を含む）は口座 1 つにしか結び付いていないので、括り全体を読むこの道には入れない。
Worker が括りの単位で頼みを束ねる所（括りの束）は Meta の審査のあと（008acdae）なので、今は受け口だけ。

通してよい命令と旗は `PASS` の表だけ。目印を付ける・書く・手元の道を取る旗は表に無いので断る。
値は英数字と `. : + - _ ,` だけ（`/` が無い＝道を取らせない）。

書く命令（`WRITE_PASS`: approve・revoke・withdraw・hold）は設計 §5.2 のとおり 1 つずつ表に載せる。読む表と違うのは 4 つ:
- 書いてよい鍵（資格の行の `writes`）だけ。無ければ `writes_not_allowed`。
- `--account` を必ず取り、その口座が鍵の `accounts` にあること。
- 原稿は口座の repo の中の相対パスだけ。VM がその repo の中で探して絶対パスに替えてから打つ
  （ほかの口座・ほかの括り・repo の外は `pass_target_invalid`）。
- 記録の名乗り（`--by`）は頼みから取らない。鍵の持ち主・レーン・鍵の id（指紋の先頭 12 桁）を VM が付ける。
`reply` は小さな命令ごとに表を持つ（`ACTION_PASS`・`pending`・`approve`・`ignore` だけ。`hide`・`unhide`・`delete` は無い）。
口座は名前の位置で取り、鍵の `accounts` にある口座だけ（`pending` も同じ・承認待ちの返信は口座の媒体を読む）。
`approve`・`ignore` は書く物なので `writes` が要り、名乗りは VM が付ける。返信の id は数字だけ。
3 つとも CLI は 1 段（`--confirm` は `delete` だけ）で、二段の確認は表に無い（そのまま通す）。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

from . import command_scope

VALUE = re.compile(r"[A-Za-z0-9_.:+,-]{1,64}\Z")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
CONNECTOR_LANE = "connector-"   # 同意の頁が出すレーンの名の頭（callback/src/oauth.js の connectorLane）
ARGV_MAX = 32   # 書く命令の原稿 20 本＋旗 7 つ＋`--`（段 K）
OUT_MAX = 60000
TIMEOUT = 120


@dataclass(frozen=True)
class Spec:
    values: frozenset = frozenset()     # 値を 1 つ取る旗
    flags: frozenset = frozenset()      # 値を取らない旗
    positionals: tuple = (0, 0)         # 名前（口座・project）の数の (最小, 最大)
    forced: tuple = ()                  # 必ず足す旗（読むだけにするため）
    choices: dict = field(default_factory=dict)
    texts: frozenset = frozenset()      # 文を 1 つ取る旗（理由など。改行と制御文字は断る）


PASS: dict[str, Spec] = {
    "board": Spec(flags=frozenset({"--json"})),
    "morning": Spec(flags=frozenset({"--json", "--no-world", "--counts-only"}), positionals=(1, 1),
                    forced=("--no-mark",)),
    "observe": Spec(flags=frozenset({"--json", "--no-world", "--counts-only"}), positionals=(1, 1),
                    forced=("--no-mark",)),
    "schedule": Spec(values=frozenset({"--days", "--window"}), flags=frozenset({"--unapproved", "--json"}),
                     positionals=(0, 1)),
    "where-log": Spec(values=frozenset({"--since", "--medium"}), flags=frozenset({"--json"}),
                      choices={"--medium": {"threads", "bluesky", "mastodon", "x"}}),
    "handoff-report": Spec(values=frozenset({"--project"}), flags=frozenset({"--json"}), positionals=(0, 1)),
    "analytics-report": Spec(values=frozenset({"--project", "--window-days", "--min-n", "--by", "--weeks",
                                               "--since"}),
                             flags=frozenset({"--compare-previous", "--weekly-goals", "--per-post-clicks",
                                              "--json"}),
                             choices={"--by": {"kind", "hour_band", "topic", "tag", "attachment_kind", "goal"}}),
    "unanswered": Spec(values=frozenset({"--since"}), flags=frozenset({"--json"}), positionals=(1, 1)),
    # 承認の台帳を書き出す（読むだけ・4.4.1）。
    "approvals": Spec(flags=frozenset({"--json"}), positionals=(1, 1)),
}

# 書く命令（1 つずつ）。名前の位置には原稿の相対パスが来る。`--by`・`--confirm-file`・`-`（標準入力）は無い。
WRITE_PASS: dict[str, Spec] = {
    "approve": Spec(values=frozenset({"--account", "--confirm", "--approval", "--wait"}),
                    flags=frozenset({"--json", "--digest-only"}), positionals=(1, 20)),
    "revoke": Spec(values=frozenset({"--account", "--wait", "--confirm"}), texts=frozenset({"--reason"}),
                   flags=frozenset({"--json", "--dry-run"}), positionals=(1, 20)),
    "withdraw": Spec(values=frozenset({"--account", "--wait", "--confirm"}), texts=frozenset({"--reason"}),
                     flags=frozenset({"--json", "--undo", "--dry-run"}), positionals=(1, 20)),
    # 試しなどで止めた draft に期限と理由（`--undo` で戻す）。`-`（標準入力）は相対パスの形で断る。
    "hold": Spec(values=frozenset({"--account", "--until", "--wait", "--confirm"}), texts=frozenset({"--reason"}),
                 flags=frozenset({"--json", "--undo", "--dry-run"}), positionals=(1, 20)),
}
ALL = {**PASS, **WRITE_PASS}

# 小さな命令を持つ命令（`thth reply <小さな命令> <口座> <id>`）。名前の位置は (口座, id) の 2 つ。
ACTION_PASS: dict[str, dict[str, Spec]] = {
    "reply": {
        "pending": Spec(values=frozenset({"--status"}), flags=frozenset({"--json"}), positionals=(2, 2),
                        choices={"--status": {"pending", "ignored", "all"}}),
        "approve": Spec(values=frozenset({"--wait"}), texts=frozenset({"--reason"}), flags=frozenset({"--json"}),
                        positionals=(2, 2)),
        "ignore": Spec(values=frozenset({"--wait"}), texts=frozenset({"--reason"}), flags=frozenset({"--json"}),
                       positionals=(2, 2)),
    },
}
ACTION_WRITES = {"reply": frozenset({"approve", "ignore"})}
# コネクタの鍵では `--dry-run`（1 段目）か `--confirm`（2 段目）のちょうど 1 つが要る命令。
TWO_STEP = frozenset({"revoke", "withdraw", "hold"})
# 通り道に入る命令の名前のすべて（Mac の `remote.passthrough` が見る）。
PASS_COMMANDS = frozenset(ALL) | frozenset(ACTION_PASS)
ID = re.compile(r"[0-9]{1,32}\Z")
TEXT_MAX = 200
PATH_MAX = 300


class PassRefused(ValueError):
    pass


def _parse(argv, *, strict: bool = False):
    """頼まれた argv を表で確かめ、(命令, 旗の並び, 名前かパスの並び, 書くか) を返す。

    `--` のあとは旗と読まない（名前かパスとして確かめる）。`strict`（コネクタのレーンの鍵・段 K）は、名前かパスを
    `--` のあとにしか置かせない: Worker が道具の位置の引数を旗と取り違えさせて通すこと（例えば原稿の欄に
    `--confirm=…` を入れて approve の 2 段目を飛ぶ）を、VM の側だけでも閉じる。

    `reply` のような小さな命令を持つ命令は、名前の並びの頭に小さな命令が入る（`["approve", 口座, id]`）。
    """
    if type(argv) is not list or not argv or len(argv) > ARGV_MAX or any(type(a) is not str for a in argv):
        raise PassRefused("invalid_request")
    command, rest = argv[0], argv[1:]
    if command in ACTION_PASS:
        if command_scope.scope_of(command) != command_scope.WS:
            raise PassRefused("pass_unsupported")
        # 小さな命令は命令のすぐあと（`thth reply approve …` の形）。表に無い小さな命令（hide・delete …）は断る。
        if not rest or rest[0] not in ACTION_PASS[command]:
            raise PassRefused("pass_unsupported")
        action = rest[0]
        opts, names = _parse_rest(ACTION_PASS[command][action], rest[1:], paths=False, strict=strict)
        account, reply_id = names
        if not ID.fullmatch(reply_id):
            raise PassRefused("invalid_request")
        return command, opts, [action, account, reply_id], action in ACTION_WRITES[command]
    spec = ALL.get(command)
    if spec is None or command_scope.scope_of(command) != command_scope.WS:
        raise PassRefused("pass_unsupported")
    writes = command in WRITE_PASS
    opts, names = _parse_rest(spec, rest, paths=writes, strict=strict)
    return command, opts, names, writes


def _parse_rest(spec: Spec, rest: list, *, paths: bool, strict: bool = False):
    """旗と名前（`paths` なら原稿の相対パス）を表で確かめ、(旗の並び＋表が足す旗, 名前の並び) を返す。"""
    out = []
    names = []
    i = 0
    ended = False
    while i < len(rest):
        token = rest[i]
        if token == "--" and not ended:
            ended = True
            i += 1
            continue
        if token.startswith("--") and not ended:
            flag, eq, inline = token.partition("=")
            if flag in spec.flags and not eq:
                out.append(flag)
                i += 1
                continue
            if flag in spec.values or flag in spec.texts:
                if eq:
                    value = inline
                    i += 1
                else:
                    if i + 1 >= len(rest):
                        raise PassRefused("invalid_request")
                    value = rest[i + 1]
                    i += 2
                if flag in spec.texts:
                    if not 0 < len(value) <= TEXT_MAX or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                        raise PassRefused("invalid_request")
                    out.append(f"{flag}={value}")  # `-` で始まる理由を旗と取り違えさせない
                    continue
                if not VALUE.fullmatch(value) or value.startswith("-") and flag != "--window":
                    raise PassRefused("invalid_request")
                if flag in spec.choices and value not in spec.choices[flag]:
                    raise PassRefused("invalid_request")
                out += [flag, value]
                continue
            raise PassRefused("pass_unsupported")
        if strict and not ended:
            raise PassRefused("invalid_request")
        if paths:
            if not relative_path_ok(token):
                raise PassRefused("invalid_request")
        elif token.startswith("-") or not NAME.fullmatch(token):
            raise PassRefused("invalid_request")
        names.append(token)
        i += 1
    low, high = spec.positionals
    if not low <= len(names) <= high:
        raise PassRefused("invalid_request")
    return out + list(spec.forced), names


def relative_path_ok(path: str) -> bool:
    """repo の中の相対パスの形か（絶対・`..`・`.`・`\\`・制御文字・`-` 始まりは断る）。"""
    if not 0 < len(path) <= PATH_MAX or path.startswith(("/", "-")) or "\\" in path:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    parts = path.rstrip("/").split("/")
    return all(part not in ("", ".", "..") for part in parts)


def build_argv(argv) -> list[str]:
    """頼まれた argv を表で確かめ、打つ argv を返す。表に無い物は `pass_unsupported`。"""
    command, opts, names, _writes = _parse(argv)
    return [command, *opts, *names]


def _option(opts, flag):
    for i, token in enumerate(opts):
        if token == flag and i + 1 < len(opts):
            return opts[i + 1]
    return None


def _check_account(context, account: str) -> dict:
    """口座が鍵の `accounts` にあり、鍵の括りの台帳で読めるか。違えば `pass_target_invalid`。"""
    from . import accounts
    from .report_service import ReportServiceError
    if account not in context.allowed_accounts:
        raise ReportServiceError("pass_target_invalid")
    try:
        with accounts.use_workspace(context.workspace):
            return accounts.load_account(account)
    except Exception:
        raise ReportServiceError("pass_target_invalid") from None


def resolve_targets(context, opts, names) -> list[str]:
    """書く命令の原稿を、鍵の口座の repo の中で探して絶対パスにする（括りの中だけ）。"""
    from .report_service import ReportServiceError
    account = _option(opts, "--account")
    if account is None:
        raise ReportServiceError("invalid_request")
    cfg = _check_account(context, account)
    repo = cfg.get("repo_dir")
    if not isinstance(repo, str) or not os.path.isdir(repo):
        raise ReportServiceError("pass_target_invalid")
    root = os.path.realpath(repo)
    out = []
    for name in names:
        candidate = os.path.realpath(os.path.join(root, name))
        if candidate == root or os.path.commonpath([root, candidate]) != root or not os.path.exists(candidate):
            raise ReportServiceError("pass_target_invalid")
        out.append(candidate)
    return out


def _environment_ok(context) -> None:
    """レーンの鍵の頼みを行う前に、その鍵の置き場を検める（落ちたら `lane_key_environment_refused`）。

    worker の一巡の頭の検めは、落ちても「その行だけ使えない」と知らせて続ける（6.0.1）。遠くの道
    （api_requests → server_writes.serve → ここ）には別の門が無かったので、ここで同じ検めを通す（監査 6.0.1 の危ない 1）。
    """
    from . import accounts
    from .report_isolation import IsolationError, validate_context
    from .report_service import ReportServiceError
    try:
        validate_context(accounts.common_root(), context)
    except IsolationError:
        raise ReportServiceError("lane_key_environment_refused") from None
    except Exception:
        raise ReportServiceError("lane_key_environment_refused") from None


def execute(context, request) -> dict:
    """`{"operation": "ws_command", "account": …, "argv": [...]}` を括りの中で打つ。"""
    from .report_service import ReportServiceError
    if getattr(context, "workspace", None) is None or getattr(context, "lane", None) is None:
        # 括りとレーンの無い鍵（口座の鍵）は入れない。無い口と同じに断る。
        raise ReportServiceError("unsupported_operation")
    _environment_ok(context)
    if type(request) is not dict or set(request) - {"operation", "account", "argv"}:
        raise ReportServiceError("invalid_request")
    try:
        # コネクタ（段 K）のレーンの鍵は、名前かパスを `--` のあとにだけ受ける（Worker の組み方の取り違えを VM で止める）。
        command, opts, names, writes = _parse(request.get("argv"), strict=context.lane.startswith(CONNECTOR_LANE))
    except PassRefused as exc:
        raise ReportServiceError(str(exc)) from None
    actor = f"lane:{context.lane}"
    if command in ACTION_PASS:
        # 口座は名前の位置。読むだけ（pending）でも、鍵の口座で括りの台帳にある口座だけ。
        _check_account(context, names[1])
    if writes:
        if not context.writes or not context.actor or not context.credential_digest:
            raise ReportServiceError("writes_not_allowed")
        if command in TWO_STEP and context.lane.startswith(CONNECTOR_LANE) and (
                ("--dry-run" in opts) == (_option(opts, "--confirm") is not None)):
            # コネクタの鍵の止める向きの操作は 1 段で書かせない（Worker の組み方だけに頼らない・第26 12/3）。
            raise ReportServiceError("connector_two_step_required")
        if command not in ACTION_PASS:
            names = resolve_targets(context, opts, names)
        # 記録の名乗りは頼みから取らない: 鍵の持ち主・レーン・鍵の id（設計 §5.2「記録に鍵の id とレーンの名」）。
        actor = f"{context.actor}（lane:{context.lane}・key:{context.credential_digest[:12]}）"
    argv = [command, *opts, *names]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("THTH_WS", "THTH_ACCOUNTS_DIR", "THTH_LANE",
                                                                      "THTH_REMOTE_CONFIG"))}
    env.update(THTH_WS=context.workspace, THTH_ACTOR=actor, NO_COLOR="1")
    env.pop("THTH_PASS_NOTES", None)
    if context.lane.startswith(CONNECTOR_LANE):
        env["THTH_PASS_NOTES"] = "1"   # ほかのレーンの鍵の答えの形は変えない
    try:
        proc = subprocess.run([sys.executable, "-m", "thth", *argv], capture_output=True, text=True,
                              timeout=TIMEOUT, env=env, stdin=subprocess.DEVNULL,
                              cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    except subprocess.TimeoutExpired:
        raise ReportServiceError("upstream_unavailable") from None
    stdout = proc.stdout
    if argv[0] == "board" and "--json" in argv and (context.lane.startswith(CONNECTOR_LANE) or len(stdout) > OUT_MAX):
        # board はコネクタ（画面と AI）には小さな形で返す。CLI のレーンでも上限を超えるなら同じ形にして、
        # 切れて JSON でなくなるのを防ぐ（受け入れ 6.0.1 の気づき 1・`thth/remote_board.py`）。
        from . import remote_board
        stdout = remote_board.compact_text(stdout) or stdout
    elif argv[0] in remote_reads_commands() and "--json" in argv and (
            context.lane.startswith(CONNECTOR_LANE) or len(stdout) > OUT_MAX):
        # 数字の報告・毎朝の一枚・観測・予約の一覧・未返信も同じ壊れ方（11/29 VM で 6 万〜600 万字・受け入れ 6.0.2 の 3）。
        # 明細を落とした小さな形に（`thth/remote_reads.py`）。
        from . import remote_reads
        stdout = remote_reads.compact_text(stdout, argv[0]) or stdout
    if argv[0] == "approve" and "--confirm" not in argv and len(stdout) > OUT_MAX:
        # 承認の 1 段目の答え（本文と digest）が上限を超えると、切れて JSON でなくなり、Worker が 2 段目を開けない
        # （監査 6.1.0 の軽い 8）。切った答えを渡さず、本数を分けてと断る。1 段目は何も書かないので、断っても失うものは無い。
        raise ReportServiceError("approve_too_large")
    if "--dry-run" in argv and len(stdout) > OUT_MAX:
        # 止める向きの操作の 1 段目（`stop_preview`・本文の全文）も同じ。切った答えでは判断できない。
        raise ReportServiceError("first_stage_too_large")
    # 答えに括りの名を付ける（括りの段 2）: CLI は鍵のファイルの控えと照らし、違えば `workspace_mismatch`。
    return {"command": argv[0], "rc": proc.returncode, "stdout": stdout[:OUT_MAX],
            "stderr": proc.stderr[:OUT_MAX // 6], "truncated": len(stdout) > OUT_MAX,
            "workspace": context.workspace}


def remote_reads_commands():
    """小さな形（`thth.read.remote/1`）を通す読む命令。"""
    return ("analytics-report", "morning", "observe", "schedule", "unanswered", "approvals")


def lane_status(context, request) -> dict:
    """`{"operation": "lane_status", "account": …}`: レーンの鍵が VM で生きているか（login の直後の確かめ・括りの段 2）。

    答えは括り・レーン・持ち主・書いてよいか・口座の数だけ（口座の名前の並びは出さない）。
    """
    from .report_service import ReportServiceError
    if getattr(context, "workspace", None) is None or getattr(context, "lane", None) is None:
        raise ReportServiceError("unsupported_operation")
    _environment_ok(context)
    if type(request) is not dict or set(request) - {"operation", "account"}:
        raise ReportServiceError("invalid_request")
    return {"workspace": context.workspace, "lane": context.lane, "owner": context.actor,
            "writes": bool(context.writes), "accounts": len(context.allowed_accounts)}
