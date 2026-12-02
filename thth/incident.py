"""Durable account incident outbox. SMTP acceptance is not end-user delivery.

No post bodies, exception strings, credentials or recipient addresses enter the
outbox or repository. A corrupt outbox freezes notifications for manual repair.
SMTP is at-least-once best effort: a crash after DATA acceptance can duplicate a
message; a stable Message-ID makes that ambiguity visible to the mail system.
"""
from __future__ import annotations

from . import api_diagnostic

import contextlib
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import subprocess
import uuid
from email.message import EmailMessage

from . import accounts, gitopts, healthcheck, inflight, jst, lock, queuefile, redact, writeback

STATE_FILE = "incident-outbox.json"
# outbox の事象の種類。`blocked` には承認済みなのに出られない（held）も入る（3.3.0 A1）。
# `notice` は指紋の版が変わって再承認が要る知らせ（A3・1 回だけ）。
EVENT_STATES = {"blocked", "recovered", "notice"}
CONFIG_FILE = "notifications.json"
# 送り終えた事象を outbox に残す日数（設計 3.3.1 §5）。以前は両方の宛先が受領した
# 時点で消していたので、09-22 の停止の通知を送ったかどうかを翌日に言えなかった。
RETENTION = datetime.timedelta(days=30)
# それでも数で溢れさせない。30 日以内でも、送り終えた事象がこの数を超えたら古い順に畳む。
RETENTION_CAP = 50
# 送り終えていない事象も含めた上限。溢れたら止めずに古い順に落とす（`_trim`）。6.2.0 までは
# 101 件目で `outbox_full` として読むのもやめ、宛先の無い口座の知らせが 11/19 から止まっていた。
OUTBOX_MAX = 100
ROLES = ("user", "admin")
# maintain が outbox を待つ秒数（毎日 1 回なので、run の通知と重なっても 1 日遅らせない）。
TOKEN_LOCK_WAIT_SECONDS = 60
FIELDS = {"thth_run_state", "thth_run_at", "thth_run_reason", "thth_run_action", "thth_incident_id", "thth_run_detail", "thth_run_next"}


def _save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("unsafe_state_path")
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def _load(path, default):
    if Path(path).is_symlink():
        raise ValueError("unsafe_state_path")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def address(value):
    # A single mailbox, no display names / lists / SMTP header control characters.
    return (isinstance(value, str) and len(value) <= 254 and
            bool(re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}", value)))


class ConfigLocationError(ValueError):
    """Never store or read email credentials from a Git working tree."""


def require_private_directory(path):
    root = Path(path).expanduser().resolve()
    for directory in (root, *root.parents):
        if (directory / ".git").exists():
            raise ConfigLocationError("通知設定は Git repo 外の THTH_ROOT に保存してください。")
    return root


def config_path():
    return require_private_directory(accounts.common_root()) / CONFIG_FILE


def settings(cfg):
    global_cfg = _load(config_path(), {})
    if not isinstance(global_cfg, dict):
        raise ValueError("invalid_notification_config")
    users = global_cfg.get("users", {})
    if not isinstance(users, dict):
        raise ValueError("invalid_notification_config")
    user = users.get((cfg or {}).get("account")) or (cfg or {}).get("notification_email")
    admin = global_cfg.get("admin_email")  # never read admin recipient from account env
    smtp = global_cfg.get("smtp", {})
    if not isinstance(smtp, dict):
        raise ValueError("invalid_smtp_config")
    env = {"THTH_SMTP_" + {"sender": "FROM"}.get(k, k.upper()): v for k, v in smtp.items()}
    env.update(os.environ)
    if cfg:
        try:
            env.update(accounts.load_env(cfg))
        except (OSError, UnicodeError):
            pass  # global administrator transport must survive broken account env
    result = {"user": user, "admin": admin, "host": env.get("THTH_SMTP_HOST"),
              "port": env.get("THTH_SMTP_PORT", "465"),
              "tls": env.get("THTH_SMTP_TLS", "ssl"),
              "sender": env.get("THTH_SMTP_FROM"),
              "username": env.get("THTH_SMTP_USERNAME"),
              "password": env.get("THTH_SMTP_PASSWORD")}
    for key in ("user", "admin", "sender", "username", "password"):
        if result[key]:
            redact.register_secret(result[key])
    return result


def readiness(cfg):
    try:
        s = settings(cfg)
        smtp = (isinstance(s["host"], str) and bool(re.fullmatch(r"[A-Za-z0-9.-]+", s["host"]))
                and str(s["port"]).isdigit() and 1 <= int(s["port"]) <= 65535
                and s["tls"] in {"ssl", "starttls"} and address(s["sender"])
                and bool(s["username"]) == bool(s["password"]))
        return {"user_configured": bool(address(s["user"])),
                "admin_configured": bool(address(s["admin"])), "smtp_configured": bool(smtp)}
    except (OSError, ValueError, TypeError):
        return {"user_configured": False, "admin_configured": False, "smtp_configured": False}


def hub_reads_stuck():
    """hub が `thth board --json` の `stuck` を読むという宣言（`notifications.json` の `hub_reads_stuck`・5.12.4）。"""
    try:
        config = _load(config_path(), {})
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(config, dict) and config.get("hub_reads_stuck") is True


def _send(s, recipient, event, account):
    message = EmailMessage()
    message["From"] = s["sender"]
    message["To"] = recipient
    message["Subject"] = f"THTH {account}: {'復旧' if event['state'] == 'recovered' else '停止・要確認' if event['state'] == 'blocked' else '承認の確定待ち' if healthcheck.is_confirm_due_code(event.get('reason')) else '再承認が必要' if event['state'] == 'notice' else '通知テスト'}"
    message["Message-ID"] = f"<{event['id']}.{hashlib.sha256(recipient.lower().encode()).hexdigest()[:16]}@thth.local>"
    repo_status = "repo へ反映済み" if event.get("repo") == "written" else "repo 未反映（後続実行で再試行。原稿を特定できない場合は account 単位の通知のみ）"
    file_hint = healthcheck._safe_file(event.get("file")) or "特定できません（account 全体の状況）"
    message.set_content(f"原稿: {file_hint}\naccount: {account}\n状況: {event['state']}\n発生日時: {event['at']}\n理由: {healthcheck.reason_text(event['reason'])}{api_diagnostic.suffix(event.get('api_diagnostic'))}\n次の対応: {healthcheck.next_action_text(healthcheck.next_action_for(event['reason']))}\n{repo_status}\n\nこの通知は定期実行から送信しました。VM 自体の停止は外部の死活監視で検知してください。\n")
    if event.get("state") == "admin_change":
        message.replace_header("Subject", f"THTH {account}: 管理変更")
        message.set_content(json.dumps(event["admin_event"], ensure_ascii=False, sort_keys=True) + "\n")
    client = None
    accepted = False
    try:
        context = ssl.create_default_context()
        if s["tls"] == "ssl":
            client = smtplib.SMTP_SSL(s["host"], int(s["port"]), timeout=10, context=context)
        elif s["tls"] == "starttls":
            client = smtplib.SMTP(s["host"], int(s["port"]), timeout=10)
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        else:
            raise ValueError("tls_required")
        if s["username"]:
            client.login(s["username"], s["password"])
        accepted = client.send_message(message, from_addr=s["sender"], to_addrs=[recipient]) == {}
        return accepted
    finally:
        if client:
            try:
                client.quit()
            except Exception:
                # DATA was already accepted; a failed QUIT must not cause resend.
                with contextlib.suppress(Exception):
                    client.close()


def _git(repo, *args):
    result = subprocess.run(gitopts.git(repo, *args), capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError("repo_operation_failed")
    return result.stdout.strip()


def _safe_source(cfg, raw):
    if not isinstance(raw, str) or not raw or not cfg or accounts.repo_state(cfg) != accounts.REPO_OK:
        return None
    repo = Path(accounts.resolved_repo_dir(cfg))
    queue = repo / cfg["queue_dir"]
    path = Path(raw)
    if not path.is_absolute():
        path = repo / path
    # raw result is normally a basename; resolve that only in configured queue.
    if len(Path(raw).parts) == 1:
        path = queue / raw
    try:
        rel = path.relative_to(repo)
        path.relative_to(queue)
    except ValueError:
        return None
    if ".." in rel.parts or path.suffix != ".md":
        return None
    cursor = repo
    if cursor.is_symlink():
        return None
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    return rel.as_posix()


def source(cfg, state_dir, result):
    try:
        row = inflight.read(state_dir)
    except (OSError, ValueError, TypeError):
        row = None
    if row is not None and not isinstance(row, dict):
        return None  # corrupt publication state: account notification, never rewrite it
    raw = (row or {}).get("file") or getattr(result, "file", None)
    if not raw:
        from . import threadrun
        try:
            unresolved = threadrun.has_unresolved(cfg["account"]) if cfg else []
        except (OSError, ValueError, TypeError):
            unresolved = []
        if len(unresolved) == 1:
            raw = unresolved[0].get("rel_path")
    return _safe_source(cfg, raw)


def _fingerprint(path):
    text = Path(path).read_text(encoding="utf-8")
    lines = text.split("\n")
    end = writeback._split_front_matter_lines(lines)
    stable = [line for line in lines[1:end] if line.split(":", 1)[0].strip() not in FIELDS]
    return hashlib.sha256(("\n".join(stable) + "\n---\n" + "\n".join(lines[end + 1:])).encode()).hexdigest()



def _publication_fingerprint(path, cfg):
    from . import core, bundle, approval
    text = Path(path).read_text(encoding="utf-8")
    if bundle.is_bundle_text(text):
        b = bundle.parse_text(text, str(path))
        segments, problems = bundle.load_segments(b, cfg["media"])
        if b.malformed or problems:
            raise ValueError("invalid_bundle")
        return approval.compute_bundle_sha(segments=bundle.effective_segments(segments, cfg, b.get("topic")), account=b.get("account"), topic=b.get("topic"),
                                           publish_at=b.get("publish_at"), continue_until=b.get("continue_until"),
                                           not_after=b.get("not_after"))
    value = core._current_fingerprint(str(path), cfg["media"], cfg)
    if not value:
        raise ValueError("invalid_queue")
    return value

def _repo_write(cfg, account, event, persist):
    if event["reason"] in {"repo_sync_failed", "writeback_push_failed", "text_mismatch_before_writeback", "text_mismatch_after_rebase"}:
        raise ValueError("unsafe_writeback_context")
    if not event["file"]:
        event["repo"] = "no_source"
        return
    if _safe_source(cfg, event["file"]) != event["file"]:
        raise ValueError("unsafe_queue_path")
    repo = accounts.resolved_repo_dir(cfg)
    path = Path(repo) / event["file"]
    if _git(repo, "status", "--porcelain"):
        raise ValueError("repo_dirty")
    _git(repo, "fetch", "origin")
    head = _git(repo, "rev-parse", "HEAD")
    upstream = _git(repo, "rev-parse", "@{u}")
    # Retry only our exact known commit, never unrelated ahead commits.
    if event.get("commit"):
        if head != event["commit"] or _fingerprint(path) != event["fingerprint"]:
            raise ValueError("repo_changed")
        if upstream != head and _git(repo, "rev-parse", "HEAD^") != upstream:
            raise ValueError("repo_diverged")
        if upstream != head:
            _git(repo, "push", "origin", "HEAD")
        event["repo"] = "written"
        return
    if head != upstream:
        # Permit only remote fast-forward, never ahead/diverged state.
        _git(repo, "merge-base", "--is-ancestor", "HEAD", "@{u}")
        _git(repo, "merge", "--ff-only", "@{u}")
    if _git(repo, "status", "--porcelain"):
        raise ValueError("repo_dirty")
    if _safe_source(cfg, event["file"]) != event["file"]:
        raise ValueError("unsafe_queue_path")
    qf = queuefile.parse(str(path))
    if qf.get("thth") == "2":
        from . import bundle
        qf = bundle.parse(str(path))
    if qf.malformed or qf.get("account") != account:
        raise ValueError("wrong_queue_account")
    current = _fingerprint(path)
    if event.get("fingerprint") and event["fingerprint"] != current:
        raise ValueError("queue_changed")
    if not event.get("fingerprint"):
        raise ValueError("missing_original_fingerprint")
    persist()
    writeback.set_front_matter_fields(str(path), {
        "thth_run_state": event["state"], "thth_run_at": event["at"],
        "thth_run_reason": event["reason"], "thth_run_action": healthcheck.next_action_for(event["reason"]),
        "thth_incident_id": event["id"],
        "thth_run_detail": healthcheck.reason_text(event["reason"]) + api_diagnostic.suffix(event.get("api_diagnostic")),
        "thth_run_next": healthcheck.next_action_text(healthcheck.next_action_for(event["reason"]))})
    if _fingerprint(path) != current:
        raise ValueError("queue_changed")
    _git(repo, "add", "--", event["file"])
    _git(repo, "commit", "--only", "-m", "thth: record account incident state", "--", event["file"])
    event["commit"] = _git(repo, "rev-parse", "HEAD")
    persist()  # durable known commit before push
    _git(repo, "push", "origin", "HEAD")
    event["repo"] = "written"


def _is_run_stop(event) -> bool:
    """`thth run` の止まりの事象か（held の知らせは別の筋で解ける）。"""
    return event["state"] == "blocked" and not healthcheck.is_held_code(event["reason"])


def _open_run_event(row):
    """開いている止まりの事象（いちばん新しい run の blocked）。無ければ None。"""
    return next((e for e in reversed(row["events"]) if _is_run_stop(e)), None)


def _validate(row):
    if not isinstance(row, dict) or row.get("version") != 1 or not isinstance(row.get("events"), list) or row.get("last") not in {None, "success", "fail"}:
        raise ValueError("invalid_outbox")
    for e in row["events"]:
        if (not isinstance(e, dict) or not re.fullmatch(r"[a-f0-9]{32}", e.get("id", ""))
                or e.get("state") not in EVENT_STATES or not jst.parse(e.get("at"))
                or not healthcheck._reason_code_is_safe(e.get("reason"))
                or not isinstance(e.get("accepted"), dict)
                or e.get("repo") not in {"pending", "written", "no_source"}
                or (e.get("file") is not None and not isinstance(e.get("file"), str))):
            raise ValueError("invalid_outbox")
        for role, value in e["accepted"].items():
            if role not in {"user", "admin"} or not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
                raise ValueError("invalid_outbox")
    # 止まりの間にも held・notice の事象は積まれるので、末尾でなく開いた止まりの有無を見る。
    if row["last"] == "fail" and _open_run_event(row) is None:
        raise ValueError("invalid_outbox")
    # 承認済みなのに出られない本数（前回の run の値・設計 3.3.0 A1）と、最後に
    # 数えた run の指紋の版（A3）。旧い outbox には無い（0・未記録として読む）。
    held = row.get("held", 0)
    if type(held) is not int or held < 0:
        raise ValueError("invalid_outbox")
    if type(row.get("held_notified", False)) is not bool:
        raise ValueError("invalid_outbox")
    # 承認の確定待ちで 3 時間を切った本数（前回の run の値・設計 3.7.0 §B3）。
    confirm_due = row.get("confirm_due", 0)
    if type(confirm_due) is not int or confirm_due < 0:
        raise ValueError("invalid_outbox")
    version = row.get("fingerprint_version")
    if version is not None and (type(version) is not int or version < 1):
        raise ValueError("invalid_outbox")
    # 鍵の止まり（5.12.3）。今の符丁と始まった時刻。旧い outbox には無い。
    token = row.get("token_incident")
    if token is not None and token not in healthcheck.TOKEN_CODES:
        raise ValueError("invalid_outbox")
    if row.get("token_since") is not None and not jst.parse(row.get("token_since")):
        raise ValueError("invalid_outbox")
    # 最後に SMTP が受領した運用通知（設計 3.3.1 §5）。旧い outbox には無い。
    sent = row.get("last_sent")
    if sent is not None and (
            not isinstance(sent, dict) or not jst.parse(sent.get("at"))
            or sent.get("state") not in EVENT_STATES
            or not healthcheck._reason_code_is_safe(sent.get("reason"))
            or not isinstance(sent.get("roles"), list)
            or any(role not in ROLES for role in sent["roles"])):
        raise ValueError("invalid_outbox")


def _mark_sent(row, event):
    """SMTP が受領した事象を「最後に送った運用通知」として控える（§5）。

    宛先と本文は入れない——時刻・状態・理由の符丁・受領した役割だけ。受信箱に
    届いたかどうかは道具には分からない（SMTP の受領は到達ではない）ので、人が
    受信箱と照合するための手掛かり。事象が畳まれても残る。
    """
    row["last_sent"] = {"at": jst.iso(jst.now_jst()), "state": event["state"],
                        "reason": event["reason"], "event_at": event["at"],
                        "roles": sorted(event["accepted"])}


def _prunable(row, now, index=0, roles=ROLES) -> bool:
    """`index` の事象を畳んでよいか（送り終えていて、30 日を過ぎたか数が溢れた）。

    `roles` は送る先のある役割。宛先の無い役割には送りようが無いので、受領を待たない。
    """
    events = row["events"]
    if len(events) <= index + 1:
        return False
    first = events[index]
    if not set(roles) <= set(first["accepted"]) or first["repo"] not in {"written", "no_source"}:
        return False
    at = jst.parse(first.get("at"))
    return len(events) > RETENTION_CAP or at is None or now - at > RETENTION


def _prune(row, now, roles=ROLES):
    """送り終えた古い事象を畳む。開いた止まりは 30 日を過ぎても残し、その次から畳む
    （復旧と結ぶ相手で、消すと `_validate` が outbox を壊れたと読んで通知が止まる）。"""
    keep = _open_run_event(row) if row["last"] == "fail" else None
    held = _held_chain(row) if row.get("held", 0) > 0 and row.get("held_notified") else []
    while row["events"]:
        index = 1 if row["events"][0] is keep else 0
        if not _prunable(row, now, index, roles):
            break
        if set(roles) != set(ROLES) and any(row["events"][index] is e for e in held):
            break  # 送らずに畳むときは、今も解けていない held を board から消さない
        row["events"].pop(index)
    _trim(row)


def _trim(row):
    """送れない・書き戻せない事象で溢れた outbox を、止めずに古い順に落とす。

    今も開いている止まり（run の止まり・held）は残す。それだけで溢れるときは、復旧と結ぶ
    いちばん新しい止まりの 1 件だけを残す。落とした本数は箱の `dropped` に控える（監査 6.3.0 の軽い 8）。
    """
    before = len(row["events"])
    _trim_events(row)
    lost = before - len(row["events"])
    if lost:
        row["dropped"] = {"count": dropped_view(row)["dropped_events"] + lost, "last_at": jst.iso(jst.now_jst())}


def dropped_view(row) -> dict:
    """上限で落とした事象の本数と最後に落とした時刻（`thth notifications status` が出す）。

    旧い版は `dropped` を読まず、箱を書き直すときもそのまま残す。形が違っても箱は壊れたことにしない（`_validate`
    では見ない・0 本と読む）——数の控えのために通知を止めない。"""
    value = row.get("dropped") if isinstance(row, dict) else None
    count = value.get("count") if isinstance(value, dict) else None
    if type(count) is not int or count <= 0:
        return {"dropped_events": 0, "last_dropped_at": None}
    at = value.get("last_at")
    return {"dropped_events": count, "last_dropped_at": at if isinstance(at, str) and jst.parse(at) else None}


def _trim_events(row):
    excess = len(row["events"]) - OUTBOX_MAX
    if excess <= 0:
        return
    stops = _stop_chain(row) if row["last"] == "fail" else []
    held = _held_chain(row) if row.get("held", 0) > 0 and row.get("held_notified") else []
    # `_stop_chain` は復旧で切れるので、`_validate` が求める 1 件は別に足す。
    last = [e for e in (_open_run_event(row) if row["last"] == "fail" else None,
                        held[-1] if held else None) if e is not None]
    for keep in (stops + held + last, last):
        kept = {id(e) for e in keep}
        drop = [id(e) for e in row["events"] if id(e) not in kept][:excess]
        row["events"] = [e for e in row["events"] if id(e) not in set(drop)]
        excess = len(row["events"]) - OUTBOX_MAX
        if excess <= 0:
            return


def _attempt_left_no_trace(account, state_dir, result) -> bool:
    """公開を試みて断られ、止まりの印（inflight など）が何も残らなかった run か。

    原稿は approved のまま queue に残り、次に時刻が来た run が出し直す（`core` の
    「実際には出ていない」失敗）。だから試みなかった run が通っても、解けたとは言えない。
    """
    if getattr(result, "action", None) not in {"post", "failed"}:
        return False
    return not healthcheck.has_blocking_state(account, state_dir)


def _published_after(event, state_dir, result) -> bool:
    """止まりのあとに公開が成功したか（この run の結果か、`sent` の記録・手の `thth send` も入る）。"""
    if getattr(result, "exit_code", None) == 0 and getattr(result, "mode", None) == "production":
        action = getattr(result, "action", None)
        if action == "posted" or (action == "post" and getattr(result, "post_id", None)):
            return True
    from . import sent
    try:
        sent_at = sent.latest_sent(state_dir)[0]
    except (OSError, ValueError, TypeError):
        return False
    blocked_at = jst.parse(event.get("at"))
    return sent_at is not None and blocked_at is not None and sent_at > blocked_at


def _source_withdrawn(cfg, event) -> bool:
    """止まった原稿が queue から退いたか（消した・取り下げた）。出し直すものが無いので止まりは閉じる。

    原稿を特定できない事象・repo を読めないときは言えないので False。
    """
    file = event.get("file")
    if not file or not cfg or accounts.repo_state(cfg) != accounts.REPO_OK:
        return False
    try:
        source = queuefile.parse(str(Path(accounts.resolved_repo_dir(cfg)) / file))
        # `not_after` を過ぎた原稿は approved のまま二度と試みられない（core）。退いたのと同じに見る。
        return source.get("status") != "approved" or queuefile.not_after_blocks(source.front_matter, jst.now_jst())
    except FileNotFoundError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def _still_awaiting_publish(row, cfg, state_dir, result) -> bool:
    """公開の失敗の止まりが、まだ解けていないか。解けるのは公開が成功したか原稿が退いたときだけ。"""
    # 間に試みの前の止まり（account_locked など）が挟まっても待ちを落とさないよう、止まりの列を全部見る。
    chain = _stop_chain(row) if row["last"] == "fail" else []
    return any(event.get("awaiting_publish")
               and not _published_after(event, state_dir, result)
               and not _source_withdrawn(cfg, event) for event in chain)


def _new_event(state, reason, file=None):
    """repo に書かない事象（held・notice）。原稿を 1 本に結ばない account 全体の知らせ。"""
    return {"id": uuid.uuid4().hex, "state": state, "at": jst.iso(jst.now_jst()),
            "reason": reason, "file": file, "repo": "no_source", "accepted": {},
            "api_diagnostic": {}}


def _held_transition(row, diag, *, ready):
    """承認済みなのに出られない本数の遷移（設計 3.3.0 A1）。

    **増えたときだけ** `blocked` を 1 件積み、**0 に戻ったら** `recovered`
    （`held_cleared`）を積む。同じ本数・減った本数では何も積まない——毎 10 分の
    timer で同じ知らせを連打しない。本数は前回の run の値と比べる（最高値では
    ない）ので、直して減ったあとに新しく増えればまた知らせる。

    SMTP が使えないときは事象を積まない（送る先が無い事象が outbox に溜まって
    `outbox_full` で他の知らせまで止めないため）。本数だけは記録する。
    `fail` の run（inflight 等）では本数を動かさない——その run は held を数えて
    いない。
    """
    if diag.state == "fail":
        return False
    previous = row.get("held", 0)
    current = healthcheck.held_total(diag.reason_code) if diag.state == "held" else 0
    changed = False
    if current > previous and ready:
        row["events"].append(_new_event("blocked", diag.reason_code))
        row["held_notified"] = True
        changed = True
    elif current == 0 and previous > 0 and row.get("held_notified") and ready:
        row["events"].append(_new_event("recovered", healthcheck.HELD_CLEARED))
        row["held_notified"] = False
        changed = True
    if current == 0 and not ready:
        row["held_notified"] = False
    if row.get("held", 0) != current:
        row["held"] = current
        changed = True
    return changed


def _confirm_due_transition(row, diag, *, confirm_due, ready):
    """確定待ちで publish_at まで 3 時間を切った本数の遷移（設計 3.7.0 §B3）。

    **増えたときだけ** `notice`（`confirm_due: n`）を 1 件積む。同じ本数・減った本数では
    何も積まない（毎 10 分の timer で連打しない・held と同じ筋）。数えていない run
    （`confirm_due` が None・停止中）は本数を動かさない。
    """
    if diag.state == "fail" or confirm_due is None:
        return False
    previous = row.get("confirm_due", 0)
    changed = False
    if confirm_due > previous and ready:
        row["events"].append(_new_event("notice", f"confirm_due: {confirm_due}"))
        changed = True
    if previous != confirm_due:
        row["confirm_due"] = confirm_due
        changed = True
    return changed


def _reapproval_transition(row, diag, *, reapproval, ready):
    """指紋の版が変わったら、再承認が要る本数を運用通知に 1 回だけ（設計 3.3.0 A3）。

    記録が無い（初めての run）ときは版を控えるだけで知らせない——どの版から
    変わったのか言えないので、推測で知らせない。
    """
    from . import approval
    if diag.state == "fail" or reapproval is None:
        # 数えていない run（停止中・rehearsal）では版の記録も動かさない
        # ——変わったことを数えられる run まで持ち越す。
        return False
    current = approval.FINGERPRINT_VERSION
    recorded = row.get("fingerprint_version")
    changed = False
    if (recorded is not None and recorded < current and ready
            and type(reapproval) is int and reapproval > 0):
        row["events"].append(_new_event("notice", f"reapproval_required: {reapproval}"))
        changed = True
    if recorded != current:
        row["fingerprint_version"] = current
        changed = True
    return changed


def _token_transition(row, code) -> bool:
    """鍵の止まりの状態を控える（`code` は今の符丁・None は使える状態）。

    **事象は積まない**——鍵の止まりはメールにせず、board の `stuck` が読むだけ（masaru 11/05）。
    符丁が変わっても `token_since` は最初に止まった時刻のまま。
    """
    previous = row.get("token_incident")
    if previous == code:
        return False
    row["token_incident"] = code
    row["token_since"] = None if code is None else row.get("token_since") or jst.iso(jst.now_jst())
    return True


def _run_token_code(account, row, state_dir):
    """run の刻みで見た鍵の止まり。読む口の自動更新の失敗を拾い、鍵が戻っていれば解く。

    鍵の値は読まない（期限と時刻だけ・API も叩かない）。何も言えないときは今の符丁のまま。
    """
    from . import maintain
    current = row.get("token_incident")
    failed_at = accounts.token_refresh_failed_at(state_dir)
    if failed_at is None and current is None:
        return None
    try:
        view = maintain.inspect(account, now=jst.now_jst())
    except Exception:
        return current
    if view["state"] == maintain.OK:
        return None
    obtained = jst.parse(view.get("obtained_at"))
    if failed_at is not None and (obtained is None or failed_at >= obtained):
        return "token_refresh_failed"
    return current


def note_token(account, code, *, state_dir):
    """`thth maintain` の鍵の状態を outbox に控える（`code` は `TOKEN_CODES` か、使える状態の None）。

    **account ロックは取らない**（`maintain.py`: inflight で止まった口座でも鍵は見る）。
    repo にもメールにも触れないので outbox のロックだけで足りる。
    """
    if not accounts.name_is_safe(account):
        return "invalid_account"
    if code is not None and code not in healthcheck.TOKEN_CODES:
        raise ValueError("invalid_diagnostic")
    path = Path(state_dir) / STATE_FILE
    if code is None and not path.exists():
        return "quiet"  # 止まったことのない口座に outbox を作らない
    outbox_lock = lock.AccountLock(str(Path(state_dir) / "incident.lock"))
    lock.acquire(outbox_lock, TOKEN_LOCK_WAIT_SECONDS)
    try:
        row = _load(path, {"version": 1, "last": None, "events": []})
        _validate(row)
        if _token_transition(row, code):
            _trim(row)
            _save(path, row)
        return "recorded"
    finally:
        outbox_lock.release()


def _stop_chain(row):
    """最後の本物の復旧より後の run の止まり（古い順）。原稿が変わって積み直された分も 1 つの止まり。"""
    chain = []
    for event in reversed(row["events"]):
        if event["state"] == "recovered" and event["reason"] == "healthy":
            break
        if _is_run_stop(event):
            chain.append(event)
    return chain[::-1]


def _held_chain(row):
    chain = []
    for event in reversed(row["events"]):
        if event["state"] == "recovered" and event["reason"] == healthcheck.HELD_CLEARED:
            break
        if event["state"] == "blocked" and healthcheck.is_held_code(event["reason"]):
            chain.append(event)
    return chain[::-1]


def _stuck_row(account, code, since, *, what=None, action=None):
    text = healthcheck.next_action_text(action or healthcheck.next_action_for(code))
    return {"code": code, "since": since, "what": what or healthcheck.reason_text(code),
            "fix": text.replace("<account>", account)}


def _earlier(first, second):
    return min((value for value in (first, second) if value), key=jst.parse, default=None)


def stuck(account, state_dir):
    """board の `stuck`: 今も解けていない止まり（無ければ None）。読むだけ・何も書かない。

    run の止まりは `row["last"]`（偽の復旧を直した同じ判定の結果）で見るので、何も試みなかった
    run では消えない。`since` は最初に止まった時刻。公開の 401 に鍵の止まりが重なっていれば、
    根の鍵の符丁で言う。宛先・本文・原稿名・鍵の値は入れない。
    """
    try:
        row = _load(Path(state_dir) / STATE_FILE, None)
        if row is None:
            return None
        _validate(row)
    except (OSError, ValueError, TypeError, AttributeError):
        return _stuck_row(account, "incident_outbox_unreadable", None)
    token = row.get("token_incident")
    chain = _stop_chain(row) if row["last"] == "fail" else []
    if chain:
        code, since = chain[-1]["reason"], chain[0]["at"]
        unauthorized = re.fullmatch(r"(?:container|publish)_http_401", code)
        if token and unauthorized:
            return _stuck_row(account, token, _earlier(since, row.get("token_since")))
        return _stuck_row(account, code, since, action="retry_token_refresh" if unauthorized else None)
    if token:
        return _stuck_row(account, token, row.get("token_since"))
    held = _held_chain(row) if row.get("held", 0) > 0 and row.get("held_notified") else []
    if held:
        return _stuck_row(account, "approved_but_held", held[0]["at"],
                          what=healthcheck.reason_text(held[-1]["reason"]),
                          action=healthcheck.next_action_for(held[-1]["reason"]))
    return None


def notify(account, cfg, diag, *, state_dir, result=None, reapproval=None, confirm_due=None):
    """Invoked after core locks release; lock order repo -> account -> outbox.

    `diag.state` は `fail`・`success`・`held`（3.3.0 A1）。`held` は run 自体は
    成功しているので、停止（fail）の遷移は `success` として進め（前の停止が
    直っていれば recovered を出す）、そのあとで held の本数の遷移を見る。
    公開が断られて印の残らない止まり（`awaiting_publish`）だけは、success でも解かない
    （`_still_awaiting_publish`）。inflight・同期・ロックの止まりは今までどおり success で解ける。
    `reapproval` は再承認が要る本数（承認済みの approval_stale・A3。`None` は
    数えていない）。指紋の版が前回の記録から上がっていれば 1 回だけ `notice`。
    """
    if not accounts.name_is_safe(account):
        return "invalid_account"
    with contextlib.ExitStack() as stack:
        if cfg and accounts.repo_state(cfg) == accounts.REPO_OK:
            stack.enter_context(lock.AccountLock(accounts.repo_lock_path_for(accounts.resolved_repo_dir(cfg))))
        stack.enter_context(lock.AccountLock(accounts.account_lock_path_for(account)))
        stack.enter_context(lock.AccountLock(str(Path(state_dir) / "incident.lock")))
        path = Path(state_dir) / STATE_FILE
        row = _load(path, {"version": 1, "last": None, "events": []})
        _validate(row)
        def persist():
            _save(path, row)
        if diag.state not in healthcheck.STATES or not healthcheck._reason_code_is_safe(diag.reason_code):
            raise ValueError("invalid_diagnostic")
        # 停止（fail）の遷移は held を success として進める（上の docstring）。
        run_state = "success" if diag.state == "held" else diag.state
        run_reason = "healthy" if diag.state == "held" else diag.reason_code
        if cfg is not None and not cfg.get("production") and not healthcheck.has_blocking_state(account, state_dir):
            return "rehearsal"
        thread_identity = None
        try:
            from . import threadrun
            unresolved = threadrun.has_unresolved(account)
            if len(unresolved) == 1:
                thread_identity = [unresolved[0].get("run_id"), unresolved[0].get("started_at")]
        except (OSError, ValueError, TypeError):
            pass
        identity = hashlib.sha256(json.dumps([diag.since, source(cfg, state_dir, result), thread_identity], ensure_ascii=False).encode()).hexdigest()
        changed_incident = run_state == "fail" and row["last"] == "fail" and row.get("identity") != identity
        # 試みなかった run の success は、公開の失敗の止まりを解かない（11/03 の偽の復旧）。
        awaiting = run_state == "success" and _still_awaiting_publish(row, cfg, state_dir, result)
        if not awaiting and (row["last"] != run_state or changed_incident):
            if run_state == "fail" or row["last"] == "fail":
                prior = _open_run_event(row)
                file = source(cfg, state_dir, result) if run_state == "fail" else prior["file"]
                event = {"id": uuid.uuid4().hex, "state": "blocked" if run_state == "fail" else "recovered",
                         "at": jst.iso(jst.now_jst()), "reason": run_reason,
                         "file": file, "repo": "pending", "accepted": {},
                         "api_diagnostic": api_diagnostic.clean(diag.api_diagnostic) if run_state == "fail" else {}}
                # Pin original content immediately, before later edits / git sync.
                if file:
                    try:
                        original_path = Path(accounts.resolved_repo_dir(cfg)) / file
                        event["fingerprint"] = _fingerprint(original_path)
                        event["publication"] = _publication_fingerprint(original_path, cfg)
                        if run_state == "success" and event["publication"] != prior.get("publication"):
                            event["file"] = None
                        record = inflight.read(state_dir)
                        if run_state == "fail" and record:
                            from . import core
                            if (record.get("post_id") or not record.get("approved_fingerprint") or
                                    not core._fingerprint_matches(str(Path(accounts.resolved_repo_dir(cfg)) / file), cfg["media"], record["approved_fingerprint"], cfg)):
                                event["file"] = None
                        elif run_state == "fail" and not getattr(result, "file", None):
                            from . import threadrun
                            matching = threadrun.has_unresolved(account)
                            if len(matching) != 1 or matching[0].get("bundle_sha") != event["publication"]:
                                event["file"] = None
                    except (OSError, ValueError, TypeError):
                        event["file"] = None
                row["events"].append(event)
            row["last"] = run_state
            row["identity"] = identity
            persist()
        if run_state == "fail" and _attempt_left_no_trace(account, state_dir, result):
            event = _open_run_event(row)
            if not event.get("awaiting_publish"):
                event["awaiting_publish"] = True
                persist()
        ready = readiness(cfg)["smtp_configured"]
        held_changed = _held_transition(row, diag, ready=ready)
        notice_changed = _reapproval_transition(row, diag, reapproval=reapproval, ready=ready)
        confirm_changed = _confirm_due_transition(row, diag, confirm_due=confirm_due, ready=ready)
        token_changed = _token_transition(row, _run_token_code(account, row, state_dir))
        if held_changed or notice_changed or confirm_changed or token_changed:
            persist()
        s = settings(cfg) if ready else None
        blocked_roles = set()
        for event in row["events"]:
            if event["repo"] == "pending":
                try:
                    if cfg is not None and not cfg.get("production"):
                        raise ValueError("rehearsal_writeback_disabled")
                    _repo_write(cfg, account, event, persist)
                except Exception:
                    event["repo_error"] = "writeback_pending"  # finite code only
                persist()
            if not ready:
                continue
            for role in ("user", "admin"):
                if role in blocked_roles:
                    continue
                recipient = s[role]
                if not address(recipient):
                    event.setdefault("mail_errors", {})[role] = "not_configured"
                    blocked_roles.add(role)
                    continue
                key = hashlib.sha256(recipient.lower().encode()).hexdigest()
                if role in event["accepted"]:
                    continue
                if key in event["accepted"].values():
                    event["accepted"][role] = key
                    _mark_sent(row, event)
                    persist()
                    continue
                try:
                    if _send(s, recipient, event, account):
                        event["accepted"][role] = key
                        event.setdefault("mail_errors", {}).pop(role, None)
                        _mark_sent(row, event)
                        persist()
                    else:
                        event.setdefault("mail_errors", {})[role] = "smtp_failed"
                except Exception:
                    event.setdefault("mail_errors", {})[role] = "smtp_failed"
                if role not in event["accepted"]:
                    blocked_roles.add(role)
            persist()

        # Keep the last transition for recovery linkage, prune only fully handled history.
        # 送り終えた事象も 30 日は残す（設計 3.3.1 §5・送ったかどうかを後から言うため）。
        # 宛先を 1 つも付けていない口座（hub が止まりを拾う）は、送り終えるのを待たない。
        _prune(row, jst.now_jst(), tuple(r for r in ROLES if address(s[r])) if ready else ROLES)
        persist()
        return "processed" if ready else "not_configured"


def cmd_notifications(args):
    """Configuration from a private JSON file/stdin, never command-line secrets."""
    import sys
    try:
        cfg = accounts.load_account(args.account) if args.account else None
        if args.action == "config":
            if not args.input:
                raise ValueError("config_requires_input")
            if args.input == "-":
                data = json.load(sys.stdin)
            else:
                with open(args.input, encoding="utf-8") as f:
                    data = json.load(f)
            if not isinstance(data, dict) or set(data) - {"user_email", "admin_email", "smtp", "hub_reads_stuck"}:
                raise ValueError("invalid_config")
            if "hub_reads_stuck" in data and not isinstance(data["hub_reads_stuck"], bool):
                raise ValueError("invalid_hub_reads_stuck")
            if "user_email" in data and (cfg is None or not address(data["user_email"])):
                raise ValueError("invalid_user_email")
            if "admin_email" in data and not address(data["admin_email"]):
                raise ValueError("invalid_admin_email")
            if "smtp" in data:
                smtp = data["smtp"]
                if not isinstance(smtp, dict) or set(smtp) - {"host", "port", "tls", "sender", "username", "password"}:
                    raise ValueError("invalid_smtp_config")
                if any(not isinstance(v, str) for v in smtp.values()):
                    raise ValueError("invalid_smtp_config")
                if smtp.get("tls", "ssl") not in {"ssl", "starttls"}:
                    raise ValueError("tls_required")
            path = config_path()
            with lock.AccountLock(str(path) + ".lock"):
                current = _load(path, {})
                if not isinstance(current, dict):
                    raise ValueError("invalid_config")
                if "user_email" in data:
                    current.setdefault("users", {})[args.account] = data["user_email"]
                if "admin_email" in data:
                    current["admin_email"] = data["admin_email"]
                if "smtp" in data:
                    current["smtp"] = data["smtp"]
                if data.get("hub_reads_stuck") is True:
                    current["hub_reads_stuck"] = True
                elif "hub_reads_stuck" in data:
                    current.pop("hub_reads_stuck", None)
                _save(path, current)
            print("通知設定を private file に保存しました。宛先・認証値は表示しません。")
            return 0
        if cfg is None:
            raise ValueError("account_required")
        status = readiness(cfg)
        if args.action == "status":
            state_dir = accounts.state_dir_for(args.account)
            status = summary(cfg, state_dir)
            # 上限で落とした本数（board の答えには足さない）。箱を読めなければ None（0 本と言わない）。
            try:
                status.update(dropped_view(_load(Path(state_dir) / STATE_FILE, {}))
                              if status["outbox"] == "ok" else {"dropped_events": None, "last_dropped_at": None})
            except (OSError, ValueError):
                status.update(dropped_events=None, last_dropped_at=None)
            print(json.dumps(status, ensure_ascii=False))
            return 0 if all(status.get(k) for k in ("user_configured", "admin_configured", "smtp_configured")) else 1
        if not all(status.values()):
            print("利用者・管理者・TLS SMTP の設定がすべて必要です", file=sys.stderr)
            return 2
        event = {"id": uuid.uuid4().hex, "state": "test", "reason": "healthy", "repo": "no_source", "at": jst.iso(jst.now_jst())}
        s = settings(cfg)
        result = {}
        seen = {}
        for role in ("user", "admin"):
            key = s[role].lower()
            if key not in seen:
                try:
                    seen[key] = _send(s, s[role], event, args.account)
                except Exception:
                    seen[key] = False
            result[role] = "accepted" if seen[key] else "failed"
        # Record configuration fingerprint, not addresses or credentials.
        record = {"at": event["at"], "roles": result, "configuration": config_fingerprint(s)}
        _save(Path(accounts.state_dir_for(args.account)) / "notification-test.json", record)
        print(json.dumps(result))
        print("accepted は SMTP サーバ受領です。両宛先の受信箱で到達を確認してください。")
        return 0 if all(v == "accepted" for v in result.values()) else 1
    except ConfigLocationError:
        print("通知設定は Git repo 外の THTH_ROOT に保存してください。repo 内には保存しませんでした。", file=sys.stderr)
        return 2
    except ValueError as exc:
        # account の書き忘れは打ち直せば済むので、汎用文に潰さず次の一手を言う
        # （3.1.1。`thth run` の案内どおりに打って汎用文になっていた）。
        if str(exc) == "account_required":
            print(f"account_required: thth notifications {args.action} <account> の形で"
                  " account を指定してください", file=sys.stderr)
            return 2
        print("通知操作に失敗しました。設定・private state・接続を確認してください（秘密値は表示しません）。", file=sys.stderr)
        return 2
    except Exception:
        print("通知操作に失敗しました。設定・private state・接続を確認してください（秘密値は表示しません）。", file=sys.stderr)
        return 2


def config_fingerprint(s):
    return hashlib.sha256(json.dumps(s, sort_keys=True).encode()).hexdigest()


def register(sub):
    p = sub.add_parser("notifications", help="共通停止通知の設定・確認・両宛先メールテスト")
    p.add_argument("action", choices=("config", "status", "test"))
    p.add_argument("account", nargs="?")
    p.add_argument("--input", help="private JSON file または - (stdin)。config で使用")
    p.set_defaults(func=cmd_notifications)


def summary(cfg, state_dir):
    result = readiness(cfg)
    if hub_reads_stuck():
        result["hub_reads_stuck"] = True
    result["tested_current_configuration"] = False
    try:
        test = _load(Path(state_dir) / "notification-test.json", {})
        result["tested_current_configuration"] = (test.get("configuration") == config_fingerprint(settings(cfg)) and test.get("roles") == {"user": "accepted", "admin": "accepted"})
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        row = _load(Path(state_dir) / STATE_FILE, {"version": 1, "last": None, "events": []})
        _validate(row)
        result.update({"outbox": "ok", "repo_pending": sum(e["repo"] == "pending" for e in row["events"]),
                       "mail_pending": sum(2 - len(e["accepted"]) for e in row["events"]),
                       "last_state": row["last"], "last_sent": last_sent(row)})
    except (OSError, ValueError, TypeError, AttributeError):
        result.update({"outbox": "unreadable", "repo_pending": None, "mail_pending": None,
                       "last_state": None, "last_sent": None})
    return result


def last_sent(row) -> dict | None:
    """最後に SMTP が受領した運用通知（`thth board`・`thth observe` が出す）。

    3.3.1 より前の outbox には控えが無いので、残っている事象のうち受領のある
    最後のものから言う（そのときの時刻は事象の時刻で、送った時刻ではない——
    `basis` で分ける）。どちらも無ければ None（「送っていない」とは言わない）。
    """
    sent = row.get("last_sent")
    if isinstance(sent, dict):
        return {"at": sent["at"], "state": sent["state"], "reason": sent["reason"],
                "roles": list(sent["roles"]), "basis": "recorded"}
    for event in reversed(row.get("events") or []):
        if event.get("accepted"):
            return {"at": event["at"], "state": event["state"], "reason": event["reason"],
                    "roles": sorted(event["accepted"]), "basis": "event_at"}
    return None


def last_sent_line(value) -> str:
    """人向けの 1 行（board・observe で同じ文）。"""
    if not value:
        return ("記録なし（SMTP が受領した運用通知は outbox に 30 日残します。"
                "無いのは送っていないか、30 日より前）")
    roles = "・".join(value["roles"]) or "なし"
    when = value["at"] if value.get("basis") == "recorded" else f"{value['at']}（事象の時刻）"
    return f"{when} {value['state']}（{value['reason']}）受領: {roles}（SMTP 受領・受信箱への到達は未確認）"
