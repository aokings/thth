"""VM の常駐（`thth worker`）: 招待の完了と /activity を回す。

設計 3.13.0 で承認ページは無くなった。承認 job を作る道も、Worker に承認を問い合わせる道も
無い。この常駐に残っているのは:

  - 招待の完了を拾う（`invites.run_once`）
  - 持ち主ごとの要約を Worker へ押し上げ、/activity で頼まれた操作を行う（`activity.run_once`）。
    3.14.0: 同じ sync で鍵の表を押し上げ、thth.me/api/v1 の依頼を行う（`api_requests`・待ちがあれば 2 秒ごと）
  - Meta の Webhook の通知を取り込む（`webhook.run_due`・Meta 計画 段 6・購読した口座があるときだけ）。
    取り込んだ口座には起こし札（`thth/wake.py`）を置き、毎分の見回りがすぐ台帳に写す（6.2.0）
  - ディスクの版が動いたら自分で終わる（`worker_version`・systemd が新しい版で起こし直す）

3.13.0 で `approval_jobs`・`thth approval-worker`・`thth-approval-worker.service` から改名した。
旧名の alias と、3.12.0 までの承認 job を起動時に期限切れにする処理は 6.2.0 で外した（3.13.0 から
起動のたびに走り、読める job は済んでいる・設計 起こし方 §7-1 の L17）。
"""
import os
import time
from pathlib import Path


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


def register(sub):
    parser=sub.add_parser('worker',help='招待の完了・/activity の要約と操作・安全装置を回す常駐（管理者の常駐 process）')
    parser.add_argument('--credentials',required=True)
    parser.add_argument('--once',action='store_true',help='1 巡だけ検査する')
    parser.set_defaults(func=command)
