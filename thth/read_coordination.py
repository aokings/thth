"""CLI read boundaries: no account/repo flock, only nonwaiting cleanup leases."""
import contextlib
import json
from pathlib import Path
from . import accounts, leave_gate

READS = frozenset(('account','posts','replies','measured','threads','topics','forms',
    'queue','schedule','handoff-report','board','doctor','where','thread','mentions',
    'profile','who','location','after','analytics-report','study-report','unanswered',
    'ask','lint','preview','systemd','topic-read','morning','observe','events','summary','dashboard'))


def names(args, command):
    if command in ('morning','observe'):
        # 1 枚の対象は account 名か project 名（解決は `morning.targets()` の 1 か所）。
        from . import morning
        return morning.targets(getattr(args,'target',None))
    if command in ('events','summary','dashboard'):
        # 対象は account 名か project 名（`morning.targets()` と同じ解決・欄の名前は account）。
        from . import morning
        return morning.targets(getattr(args,'account',None))
    account=getattr(args,'account',None)
    if command=='topic-read' and getattr(args,'sub',None) in ('decision','review'):
        account=getattr(args,'decision_id',None) or getattr(args,'target',None)
    if accounts.name_is_safe(account):return [account]
    project=getattr(args,'project',None)
    if command in ('where','who') and not project:
        targets=getattr(args,'targets',None)
        return [targets[0]] if targets and accounts.name_is_safe(targets[0]) else []
    if command=='study-report':
        from . import study_report,jst
        try:return [study_report.load_declaration(args.file,jst.now_jst())['account']]
        except study_report.StudyError:return [] # Keep the existing bounded input diagnostic.
    if command in ('lint','preview') or command=='topic-read' and getattr(args,'sub',None)=='suggest':
        from . import cli,queuefile
        result=[]
        values=args.file if isinstance(args.file,list) else [args.file]
        for value in values:
            try:
                path=Path(cli._resolve_repo_path(value))
                paths=path.rglob('*.md') if path.is_dir() else [path]
                for leaf in paths:
                    try:name=queuefile.parse(str(leaf)).front_matter.get('account')
                    except UnicodeDecodeError:continue
                    if accounts.name_is_safe(name):result.append(name)
            except (OSError,ValueError):pass
        return result
    if project or command in ('account','queue','board','systemd'):
        result=[];excluded=[]
        for name in accounts.list_account_names():
            if project:
                try:
                    if accounts.load_account(name).get('project')!=project:continue
                except accounts.AccountStopped:
                    from .report_isolation import read_registry_ledger,registry_project
                    try:raw=read_registry_ledger(Path(accounts.accounts_dir())/(name+'.json'))
                    except (OSError,ValueError):continue
                    if registry_project(raw)==project:excluded.append(name)
                    continue
                except accounts.AccountError:continue
            elif leave_gate.stopped(name):
                excluded.append(name);continue # Historical diagnostics remain in admin reads.
            result.append(name)
        if not result:
            for name in excluded:leave_gate.check_busy(name)
        return result
    return []


def refusal(args, reason):
    # 1 行目と今の鍵はそのまま、目録の 3 つを足す（段 B・`thth/refusal.py`）。
    from . import refusal as refusal_mod
    return refusal_mod.emit(args, reason, line=reason, payload={'error':reason,'cannot_say':[reason]}, rc=2, both=True,
                            as_json=bool(getattr(args,'json',False) or getattr(args,'as_json',False)),
                            dump=lambda value: print(json.dumps(value)))


def invoke(args, command, call=None):
    if command=='send' and call is None:return args.func(args)
    call=call or (lambda:args.func(args))
    # account subcommands change state; send reads its input before calling here.
    if command not in READS and command!='send':return call()
    if command=='topic-read' and getattr(args,'sub',None) not in ('suggest','decision','review','improvements','impact','form-check'):return call()
    if command=='account' and getattr(args,'account',None) in ('add','migrate','leave'):return call()
    if command in ('replies','unanswered') and getattr(args,'refresh',False):return call()
    if command=='send' and getattr(args,'production',False):return call()
    try:selected=names(args,command)
    except accounts.AccountLeaving:return refusal(args,'account_leaving')
    except (accounts.AccountError,OSError,ValueError):return call()
    if command=='doctor' and selected:
        from .stop_observation import diagnostic
        if diagnostic(selected[0])['error']:
            # Static diagnosis never creates state. Preserve a known live leave
            # conflict, but an unreadable lock path is itself a diagnostic.
            try:leave_gate.check_busy(selected[0])
            except accounts.AccountLeaving:return refusal(args,'account_leaving')
            except (OSError,ValueError):pass
            return call()
    stack=contextlib.ExitStack()
    try:stack.enter_context(leave_gate.read_leases(selected))
    except accounts.AccountLeaving:return refusal(args,'account_leaving')
    except accounts.AccountStopped as exc:
        # Static doctor diagnostics need no network/state lease and must expose
        # the unsafe directory that prevented acquisition.
        if command=='doctor':return call()
        from .stop_observation import reason
        return refusal(args,reason(exc))
    except (OSError,ValueError):return refusal(args,'account_stop_state_unreadable')
    with stack:
        try:return call()
        except accounts.AccountLeaving:return refusal(args,'account_leaving')
