"""VM の常駐（`thth worker`）: 招待の完了と /activity を回す。

設計 3.13.0 で承認ページは無くなった。承認 job を作る道も、Worker に承認を問い合わせる道も
無い。この常駐に残っているのは:

  - 招待の完了を拾う（`invites.run_once`）
  - 持ち主ごとの要約を Worker へ押し上げ、/activity で頼まれた操作を行う（`activity.run_once`）。
    3.14.0: 同じ sync で鍵の表を押し上げ、thth.me/api/v1 の依頼を行う（`api_requests`・待ちがあれば 2 秒ごと）
  - Meta の Webhook の通知を取り込む（`webhook.run_due`・Meta 計画 段 6・購読した口座があるときだけ）
  - ディスクの版が動いたら自分で終わる（`worker_version`・systemd が新しい版で起こし直す）

3.13.0 で `approval_jobs`・`thth approval-worker`・`thth-approval-worker.service` から改名した。
旧名の `thth approval-worker` は alias として残す（deprecated・3.12.0 以前の unit がそれで起こす）。

3.12.0 までに作られた承認 job（`state/<口座>/approval-jobs/*.json`）は、起動時に
`status: expired` に書き換えて残す（消さない・記録として）。
"""
import json
import os
import time
from pathlib import Path
from . import accounts, relay, server_files

TERMINAL = frozenset(('completed','failed','unknown','expired'))
# 3.13.0 で承認ページを外したので期限切れにした、の印。
REMOVED_REASON = 'approval_page_removed'


def directory(account):
    """3.12.0 までの承認 job の置き場（読むのは起動時の `expire_leftover_jobs` だけ）。"""
    if not accounts.name_is_safe(account): raise ValueError('invalid_account')
    return Path(accounts.state_dir_for(account))/'approval-jobs'


def expire_leftover_jobs():
    """残っている承認 job のうち終わっていないものを `expired` にする。戻り値は書き換えた数。

    消さない。読めないものは触らない（記録として残す）。何度呼んでも同じ結果。
    """
    changed=0
    for account in accounts.list_account_names():
        try:
            path=directory(account)
            if not path.is_dir(): continue
            with server_files.directory(path,private=True) as fd:
                names=sorted(os.listdir(fd))
                for name in names:
                    if not name.endswith('.json') or not relay.OPAQUE.fullmatch(name[:-5]): continue
                    try:
                        with server_files.lock_at(fd,name[:-5]+'.lock'):
                            raw=server_files.read_at(fd,name,private=True)
                            job=json.loads(raw)
                            if type(job) is not dict or job.get('status') in TERMINAL: continue
                            job.update(status='expired',reason=REMOVED_REASON)
                            server_files.replace_at(fd,name,server_files.encode(job),expected=raw,private=True)
                            changed+=1
                    except (OSError,ValueError,RecursionError):
                        continue
        except (OSError,ValueError):
            continue
    return changed


_LAST_REFUSED={}   # 資格のファイルの道 → 前の一巡で落ちていた行（括り・レーン → 行）
_LAST_SAID={}      # 資格のファイルの道 → journal に最後に言った行（記録が書けずに書き直すときに言い直さない）


def _note_lane_refusals(credentials_path,refused):
    """落ちたレーンの鍵の知らせは、顔ぶれが変わったときだけ（監査 6.0.1 の軽い 1: 2 秒おきに同じ行を出し続けない）。

    stderr（journal）に 1 行ずつ出し、board が読む記録（`worker_version.record_lane_refusals`）を書き直す。
    戻った行は `lane_key_environment_ok` と 1 行。process が起き直したら最初の一巡で一度だけ言い直す。
    """
    import sys
    from . import worker_version
    now={(r['workspace'],r['lane']):r for r in refused}
    slot=str(credentials_path)
    last=_LAST_REFUSED.get(slot)
    said=_LAST_SAID.get(slot)
    if last is not None and {k:v['reason'] for k,v in now.items()}=={k:v['reason'] for k,v in last.items()}:
        return
    # journal の 1 行は、言ったものから変わったときだけ（書けずに次の一巡で書き直すときに、同じ行を言い直さない）。
    if said is None or {k:v['reason'] for k,v in now.items()}!={k:v['reason'] for k,v in said.items()}:
        for key,row in now.items():
            if said is None or key not in said or said[key]['reason']!=row['reason']:
                print(f"lane_key_environment_refused: {row['workspace']} {row['lane']} {row['reason']}",file=sys.stderr)
        for key in (said or {}):
            if key not in now:
                print(f"lane_key_environment_ok: {key[0]} {key[1]}",file=sys.stderr)
        _LAST_SAID[slot]=now
    # board が読む記録は、書けたときだけ「済んだ」とする。書けなければ次の一巡で書き直す（監査 6.0.2 の軽い 3）。
    if worker_version.record_lane_refusals(refused):
        _LAST_REFUSED[slot]=now


def run_once(credentials_path):
    from .report_http import load_credentials
    root, credentials=load_credentials(Path(credentials_path))
    from .report_isolation import IsolationError, validate_context
    refused=[]
    for item in credentials:
        try:
            validate_context(root,item[3])
        except IsolationError as exc:
            # レーンの鍵の 1 行は、その行だけ使えないと言って続ける（worker を丸ごと止めない・6.0.0 本番 11/28 23:42）。
            # 資格のファイルの行は今までどおり止める（運営者の置いた資格が崩れたら気づかせる）。
            if item[3].lane is None:
                raise
            refused.append({'workspace':str(item[3].workspace),'lane':str(item[3].lane),'reason':str(exc)})
    _note_lane_refusals(credentials_path,refused)
    # 招待リンク（設計 3.10.0）: 押された招待を拾い、認可の完了で口座を用意する。
    # 同じ常駐に載せる（Worker を定期に見ている process は 1 つにする）。
    from . import invites
    invites.run_once(credentials_path)
    # 動きの一覧（設計 3.12.0 §3.4）: 持ち主ごとの要約を Worker へ押し上げ、/activity で頼まれた操作を行う。
    from . import activity
    activity.run_once(credentials_path)
    # Meta 計画 段 6: Webhook の通知を Worker から取り込む（購読が無ければ何もしない・30 秒に 1 回・
    # 失敗は `state/_webhook/status.json` に残して上げない）。
    from . import webhook
    webhook.run_due()


def command(args):
    import sys
    # 3.12.0 §6-6: ssh で手で打っても（umask 0002）state に 775/664 を作らない。unit の UMask=0077 に頼らない。
    os.umask(0o077)
    # 3.12.0 §6-1: 読み込んだ版を残し、ディスクの版が動いたら終わる（systemd が新しい版で起こし直す）。
    from . import worker_version
    start=worker_version.loaded()
    if not args.once: worker_version.record_start(start)
    checked=time.monotonic()
    try:
        # 3.13.0: 承認ページは無い。残っている承認 job は期限切れにして残す。
        expire_leftover_jobs()
        while True:
            run_once(args.credentials)
            if args.once: return 0
            if time.monotonic()-checked>=worker_version.CHECK_SECONDS:
                checked=time.monotonic();disk=worker_version.on_disk()
                if worker_version.moved(start,disk):
                    print('worker_restart: '+worker_version.describe(start)+' -> '+worker_version.describe(disk),file=sys.stderr)
                    return worker_version.EXIT_MOVED
            time.sleep(2)
    except KeyboardInterrupt: return 0
    except (OSError,ValueError):
        print('worker_unavailable',file=sys.stderr);return 2


# 旧名（deprecated）。3.12.0 以前の unit（thth-approval-worker.service）はこれで起こす。
DEPRECATED_NAME = 'approval-worker'


def register(sub):
    for name,text in (('worker','招待の完了・/activity の要約と操作・安全装置を回す常駐（管理者の常駐 process）'),
                      (DEPRECATED_NAME,'旧名（deprecated）: thth worker と同じ')):
        parser=sub.add_parser(name,help=text)
        parser.add_argument('--credentials',required=True)
        parser.add_argument('--once',action='store_true',help='1 巡だけ検査する')
        parser.set_defaults(func=command)
