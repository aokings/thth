"""Every --json CLI entry point: real error/read handlers, isolated empty ledger."""
import argparse
import json
import socket
from pathlib import Path
import pytest
from thth import cli, topic_cli


def json_parsers():
    found = {}
    def visit(parser, path):
        if any('--json' in a.option_strings for a in parser._actions):
            found[' '.join(path)] = parser
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():visit(child, [*path, name])
    visit(cli.build_parser(), [])
    visit(topic_cli.build_parser(), ['topics'])
    found["account add"] = found["account"]
    found["account migrate"] = found["account"]
    return found

# This list is independent of the parser traversal: a newly added JSON command
# must acquire a table row, rather than quietly escaping the contract.
COMMANDS = '''lint|preview|approve|account|revoke|withdraw|posts|replies|measured|threads|study-report|analytics-report|after|topics|forms|queue|schedule|throw|handoff-report|board|pull|maintain|doctor|app show|admin inventory|admin account|admin log|admin tokens|admin timers|admin release|admin diff|ask before-you-post|mentions|profile|thread|where|who|retract|location|topics suggest|topics observe|topics record-decision|topics decision|topics observation|topics retract|topics unretract|topics profile|topics adopt-reason|topics adoptions|topics record-vocabulary|topics vocabulary|topics record-review|topics review|topics record-form-spec|topics form-spec|topics form-check|topics improvements|topics impact|topics record-hypothesis|topics hypotheses'''.split('|') + ['account add', 'account migrate', 'unanswered', 'study add', 'admin deletion sync', 'admin budget', 'admin media cleanup-retry', 'admin media gc',
     # 3.1.0: 毎朝の一枚と監視語（設計 3.1.0 §1・§3）。
     'morning', 'admin watch set', 'admin watch show',
     # 3.3.0 §F: 観測（observe）。morning は別名として残る。
     'observe',
     # 3.1.2: 報告の口（設計 3.1.2 §1）。
     'report file', 'report list', 'report show', 'report add', 'admin reports list', 'admin reports show',
     'admin reports reply', 'admin reports close', 'admin reports export',
     # 3.3.1 §4: 人の口 thth inflight（show|resolve・--json）。
     'inflight',
     # 3.4.0 §4: 施策の広場（利用者と管理者の口・--json）。
     'plaza post', 'plaza list', 'plaza show', 'plaza reply', 'plaza update',
     'admin plaza join', 'admin plaza leave', 'admin plaza hide', 'admin plaza list',
     'admin plaza show',
     # 3.5.0 §1: 観測の地図の点と線（管理者の口・--json）。
     'admin map node add', 'admin map node remove', 'admin map edge add', 'admin map edge remove',
     # 3.5.0 §3: 観測の地図を読む口。
     'map show',
     # 3.5.0 §2: 世間の層を集める口（既定で無効）。
     'map collect',
     # 3.5.0 §2・照合 §6-4・§6-6: 保持と削除の依頼（管理者の口）。
     'admin map retention', 'admin map purge',
     # 3.6.0 §B: つまずきの年表（読むだけ・--json）。
     'report timeline',
     # 3.8.0 §A・§E: 持ち主の組（管理者の口）と生きたコツ集（読むだけ）。
     'admin plaza owner set', 'admin plaza owner unset', 'admin plaza owner list', 'plaza digest',
     # 3.10.0 §2: 招待の一覧（管理者の口・code も hash も出さない）。
     'admin invite list',
     # 3.14.0 段 3: 遠くの道と同じ形の --json（send は結果 1 つ・collect は measured の形）。
     'send', 'collect',
     # 3.15.0: 反応（再投稿・いいね・その取り消し）。
     'repost', 'unrepost', 'like', 'unlike',
     # 3.17.0: X の非公開リスト。
     'list create', 'list add', 'list remove', 'list show',
     # 3.18.0: where … --keep で残した数を読む口。
     'where-log',
     # 3.19.0: X のコミュニティを探す。
     'community search', 'trends', 'counts',
     # 4.0 の柱 1: 出来事の流れと数の要約（読むだけ・版つき）。
     'events', 'summary',
     # 4.0 S1: 主体（はてな ID）の台帳。auth（S2）は端末での対話なので --json を持たない。
     'principal add', 'principal show', 'principal set', 'principal resume',
     # 4.0 S1 §3.4: 配信の台帳（読むだけ・版つき）。
     'deliveries',
     # 4.0 S1 §7.3: はてなブックマークの 2 段の承認（送信は S4）。
     'bookmark add',
     # 4.0 S4 §8・§7・§11: 消す（2 段）・結果不明の照合（CLI だけ）・一覧（読むだけ）。
     'bookmark delete', 'bookmark reconcile', 'bookmark list',
    # 4.1（S4 §20）: まとめて承認（2 段）・札の状態（読むだけ）・待ちの札の取り消し。
    'bookmark batch', 'bookmark batch-status', 'bookmark batch-cancel',
     # 4.0 S3 §12.4: 主体のフォトライフの画像の台帳（読むだけ）。
     'fotolife',
     # 4.0 S5 §3.3・§5.2: 記事の修正の検出（読むだけ）と衝突を見る・確かめる・解く（2 段）。
     'article diff', 'conflict',
     # 4.0 S6 §5: 記事の反応を束ねる（読むだけ）。
     'article reactions',
     # 上限と連投の柵 段 0: 媒体の特性の台帳（読むだけ・版つき）。
     'media traits', 'media check']
# 4.2（S4 §21）: ブックマークの直し（2 段）。表の行は足すだけ（上の行は変えない）。
COMMANDS += ['bookmark edit']
# 上限と連投の柵 段 4（§9.2）: 媒体の観測を数える・人が足す。
COMMANDS += ['media observations', 'media observe']
# 4.2.2（S4 §24）: 止まったまとめを今すぐ見直させる（1 段）。
COMMANDS += ['bookmark batch-resume']
# 4.4.1: VM の承認の台帳を書き出す口。
COMMANDS += ['approvals']
# 4.5.0: X の全期間の検索と件数（読むだけ・保存しない）。
COMMANDS += ['archive']
# 5.0 段 1: キャンペーンとシリーズ（読むだけ・版つき `thth.scenario/1`）。
COMMANDS += ['scenario']
# 5.0 段 2: 会話の中のダッシュボードの中身（読むだけ・版つき）。
COMMANDS += ['dashboard']
# Meta 計画 段 1: 投稿の編集・コメントを隠す・消す（二段確認・--json は 1 つの値）。
COMMANDS += ['edit', 'reply']   # reply は 11/06 に pending・approve・ignore（Threads）も同じ parser・同じ --json
# Meta 計画 段 2: 量の制限の使用量（読むだけ・--json は 1 つの値）。
COMMANDS += ['quota']
# Meta 計画 段 3: コメント欄の開け閉め（--json は 1 つの値）。
COMMANDS += ['comments']
# Meta 計画 段 4: 広告の口座を読む（読むだけ・auth は端末での対話なので --json を持たない）。
COMMANDS += ['ads add', 'ads accounts', 'ads doctor', 'ads show', 'ads insights', 'ads collect']
# Meta 計画 段 6: Webhook の購読・取り込み・様子（--json は 1 つの値・失敗は stdout を空に）。
COMMANDS += ['webhook subscribe', 'webhook pull', 'webhook status']
# Meta 計画 段 5: 広告を書く（--json は 1 つの値・断りは {"ok": false, "code": …}）。
COMMANDS += ['ads boost', 'ads activate', 'ads extend', 'ads pause', 'ads stop', 'ads end',
             'ads budget show', 'ads budget lower']
# 11/02: 成績を読み続けて止める watch と、止めの印を外す resume（masaru 11/02 の例外・2 段）。
COMMANDS += ['ads watch', 'ads resume']
# 5.6.3: 出す前の見積もり（読むだけ）と、広告の手順の skill の場所と全文。
COMMANDS += ['ads estimate', 'ads skill']
# 5.11.0 段 7: 置いた本人が自分の 1 件を隠す口。
COMMANDS += ['plaza hide']
# 5.11.0 段 7 の監査の直し: 管理者が非表示を戻す口。
COMMANDS += ['admin plaza unhide']
# 段 E（共有アプリの柵）: 全口座の合計と媒体ごとのアプリ全体の上限（読むだけ・--json は 1 つの値）。
COMMANDS += ['media app-usage']
# 段 M5（権限の不使用の見張り）: 見る・台帳・最小の読み（--json は 1 つの値）。
COMMANDS += ['admin meta watch', 'admin meta ledger', 'admin meta set', 'admin meta keepalive',
             'admin meta settle']
# 段 M3（読むだけの最小の口）: 埋め込み・予定・広告のカタログ／リード／ネットワーク／ショップ。
COMMANDS += ['embed', 'upcoming', 'ads catalog list', 'ads catalog products', 'ads leads', 'ads network', 'ads shop']
# 段 M4（書く最小の口・二段確認）: ページの行動ボタン・ライブ・DM（--json は 1 つの値・断りは {"ok": false, …}）。
COMMANDS += ['page cta', 'live', 'dm']
# ブランドコンテンツとクリエイターマーケットプレイス（`thth/meta_brand.py`・--json は 1 つの値）。
COMMANDS += ['brand creators', 'brand promote', 'brand ads-permissions', 'brand content', 'creators search']
# Instagram の商品タグ（`thth/meta_shop.py`・--json は 1 つの値）。
COMMANDS += ['shop eligibility', 'shop catalogs', 'shop products', 'shop tags', 'shop tag']
# WhatsApp の口（`thth/wa/`・--json は 1 つの値）。
COMMANDS += ['wa add', 'wa numbers', 'wa templates', 'wa template create', 'wa send']
# 段 M5 の (d)(e)（審査の台本と提出の前の点検）: --json は 1 つの値（check は赤でも 1 つの値・rc 2）。
COMMANDS += ['admin appreview script', 'admin appreview check']
# 設計 広告の資格と遠くの道 段 5: 広告の口座の退出（--json は 1 つの値・断りは {"completed": false, …}）。
COMMANDS += ['ads leave']
# Google 広告（読むだけ・auth は端末での対話なので --json を持たない）。
COMMANDS += ['gads accounts', 'gads keywords', 'gads report']
# Search Console（読むだけ・auth は端末での対話なので --json を持たない）。
COMMANDS += ['gsc sites', 'gsc query', 'gsc compare', 'gsc inspect']
# Google ビジネス プロフィール（`thth/gbp/`・auth は端末での対話なので --json を持たない・書く口は二段）。
COMMANDS += ['gbp doctor', 'gbp locations', 'gbp show', 'gbp special', 'gbp posts', 'gbp post', 'gbp unpost']
# 店を読む口（`thth/shop/`・BASE v2・読むだけ・add と token set は --json を持たない）。
COMMANDS += ['shop whoami', 'shop items', 'shop diff', 'shop draft']
# 監査 5.15.0 の 1: 店を外す（二段確認・--json は 1 つの値）。
COMMANDS += ['shop remove']
# 台帳の機械（`thth/register/`・計画 実店舗 段 1〜4・網に出ない・--json は 1 つの値）。
COMMANDS += ['register add', 'register check', 'register show', 'register use', 'register confirm', 'register deny',
             'register remove', 'register triggers', 'register draft', 'register holes', 'register ask',
             'register answer', 'register questions', 'register paste', 'register pasted', 'register compare',
             'register kinds', 'register links']  # 台帳の器 段 1（読むだけ）
# 台帳の器 段 2: 取り込み・戻す・変えた跡・控え・束・止まった入れ替え・表の 1 行（網に出ない・--json は 1 つの値）。
COMMANDS += ['register adopt', 'register restore', 'register diff', 'register keep', 'register merge',
             'register resume', 'register row set', 'register row add']
# 台帳の器 段 3: 判断・採る・材料・受け入れと封・公開の直前の確かめ・持ち主の鍵（`thth/register/route_cli.py`）。
COMMANDS += ['register judge', 'register take', 'register export', 'register accept', 'register verify',
             'register key init', 'register key show']
# 実店舗のレジ（計画 実店舗 段 5）: 鍵の広さと THTH が打つものを言う口（網に出ない・--json は 1 つの値）。
COMMANDS += ['shop doctor']
# 台帳の器 段 5・段 7・段 8: 消す求め（`erase_cli.py`）・使った先と出した URL の関門（`route_cli.py`）・健康と姉妹リンク
# （`health_cli.py`）・メディアと持ち主の外し（`thth/leave.py`・二段）。網に出ない・--json は 1 つの値。
COMMANDS += ['register erase request', 'register erase scope', 'register erase run', 'register erase status',
             'register erase done', 'register used', 'register published', 'register health', 'register sisters',
             'register fix',
             'register seeds',
             'project leave', 'owner leave']
# 5.23.0: 返信の印（`thth/reply_marks.py`・報告 r20261021-c6f28e99）。--json は 1 つの値。
COMMANDS += ['reply-mark']
# 店の変化の連動（`thth/link/`・設計 店の変化の連動 段 3〜6・send は二段か同意のある物だけ）。--json は 1 つの値。
COMMANDS += ['link check', 'link consent', 'link make', 'link show', 'link send', 'link run']
# 2026-11-25: 週の振り返りの材料（skill thth-weekly-review）。
COMMANDS += ['review weekly']
# 11/25: 意図して止めた draft の印（期限と理由・未承認の数えから外す）。
COMMANDS += ['hold']
# 括りの段 1: 括りの器（管理者）。
COMMANDS += ['admin ws list', 'admin ws show', 'admin ws add', 'admin ws media add']
# 11/27: monban の家の係の表を書くための種類の一覧（値は出さない）。
COMMANDS += ['secret kinds']
# 6.2.0: オートセットの束の見え方と置き直し（`thth autoset <口座> [--replace] --json`）。
COMMANDS += ['autoset']


def test_json_table_covers_every_parser():
    assert set(COMMANDS) == set(json_parsers())


@pytest.mark.parametrize('command', COMMANDS)
def test_json_cli_stdout_is_one_value_or_empty_error(command, tmp_path, monkeypatch, capsys):
    root=tmp_path/'root';(root/'accounts').mkdir(parents=True)
    monkeypatch.setenv('THTH_ROOT',str(root));monkeypatch.setenv('THTH_ACCOUNTS_DIR',str(root/'accounts'))
    monkeypatch.setenv('HOME',str(root));monkeypatch.setenv('XDG_CONFIG_HOME',str(root/'config'))
    monkeypatch.setattr(socket,'socket',lambda *a,**k:pytest.fail('unexpected network'))
    parser=json_parsers()[command];argv=command.split()
    for action in parser._actions:
        if isinstance(action,argparse._SubParsersAction):continue
        if not action.option_strings and action.required:
            argv.append(str(tmp_path/'missing.md') if action.dest in ('file','path') else
                        str(next(iter(action.choices))) if action.choices else 'missing-json-account')
        elif action.option_strings and action.required:
            flag=next((s for s in action.option_strings if s.startswith('--')),action.option_strings[0])
            argv.append(flag)
            if action.nargs!=0:argv.append(str(next(iter(action.choices))) if action.choices else 'fixture')
    if command=='admin diff':argv.append('--since-last-read')
    argv.append('--json')
    try:rc=cli.main(argv)
    except SystemExit as exc:rc=exc.code
    output=capsys.readouterr()
    if output.out.strip():
        json.loads(output.out)
    else:
        assert rc!=0 and output.err, (command,rc,output)


@pytest.mark.parametrize('command', ['throw', 'maintain', 'account', 'handoff-report'])
def test_json_real_account_read_and_rehearsal(command, isolated_account_factory, capsys, monkeypatch):
    isolated_account_factory('json-one')
    monkeypatch.setattr(socket, 'socket', lambda *a, **k: pytest.fail('unexpected network'))
    args=[command,'json-one','--json']
    if command=='maintain':args=[command,'--account','json-one','--check','--json']
    cli.main(args)
    output=capsys.readouterr()
    value=json.loads(output.out)
    assert isinstance(value, dict)
    assert value

# Successful report transports: nonempty evidence, not just error/empty replies.
# The existing draft-file MCP tools intentionally expose user-supplied paths and
# are separate from this server-path-free report contract.
from tests.test_admin_report import fixture as report_seed

# Clarification 5: user reports hide server paths; admin reports preserve
# their established location fields. Every scope still protects secret values.
REPORT_CASES = [('http','analytics_report'),('http','operations_handoff'),
                ('mcp','analytics_report'),('mcp','operations_handoff'),('mcp','study_report')]



def _all_strings(value):
    if isinstance(value,str):yield value
    elif isinstance(value,dict):
        for key,child in value.items():
            yield str(key)
            yield from _all_strings(child)
    elif isinstance(value,list):
        for child in value:yield from _all_strings(child)


def _assert_no_server_paths(value):
    import re
    assert not [s for s in _all_strings(value)
                if re.match(r'^/(?:Users|private|tmp|srv|Volumes)',s)]


@pytest.mark.parametrize('prefix',['/Users','/private','/tmp','/srv','/Volumes'])
def test_report_path_scanner_covers_each_deployment_root(prefix):
    with pytest.raises(AssertionError):_assert_no_server_paths({'nested':[{'path':prefix+'/FAKE_INTERNAL'}]})


USER_REPORT_TARGETS = [(via,operation,'account') for via,operation in REPORT_CASES] + [
    (via,operation,'project') for via in ('http','mcp')
    for operation in ('analytics_report','operations_handoff')]
ADMIN_REPORT_CASES = [('http', name) for name in (
    'admin_inventory','admin_account','admin_log','admin_tokens','admin_timers',
    'admin_release','admin_diff')] + [('mcp', name) for name in (
    'admin_inventory','admin_account','admin_log','admin_tokens','admin_release','admin_diff')]
REPORT_TARGET_CASES = [(via,operation,target,scope)
    for via,operation,target in USER_REPORT_TARGETS for scope in ('user','admin')] + [
    (via,operation,'account','admin') for via,operation in ADMIN_REPORT_CASES]


@pytest.mark.parametrize('via,operation,target,scope', REPORT_TARGET_CASES)
def test_successful_http_mcp_reports_have_evidence_without_server_paths(via,operation,target,scope,report_seed,tmp_path,monkeypatch):
    import datetime, hashlib, http.client, subprocess, threading
    from thth import accounts, admin_report, handoff_cursor, jst, operations_handoff, report_http, sent
    from tests.test_analytics_comparison import seed
    from tests.test_mcp import _load_server_module
    # Reports describe the running distribution, independently checked from its source.
    package_version=(Path(__file__).resolve().parents[1]/'thth'/'VERSION').read_text().strip()
    root,_,cfg=report_seed
    # All runtime resources remain in a private temporary root for preflight.
    now=datetime.datetime.now(datetime.timezone.utc)
    monkeypatch.setattr(jst,'now_jst',lambda:now)
    repo=Path(cfg['repo_dir']);subprocess.run(['git','init','-q',str(repo)],check=True)
    name='test-threads';account={'name':name,'repo_dir':str(repo)}
    seed(account,'BEFORE',now-datetime.timedelta(days=10),value=2)
    seed(account,'AFTER',now-datetime.timedelta(days=3),value=9)
    state=Path(accounts.state_dir_for(name))
    sent.write(str(state),post_id='OWNED',text='FAKE_PRIVATE_BODY',body_hash='hash',sent_at=jst.iso(now-datetime.timedelta(days=1)),reply_to=None)
    node=operations_handoff.answer(name,now=now)['by_account'][name]
    handoff_cursor.write(name,node,'tester',now)
    admin_report.answer('diff',since_last_read=True,mark_read=True,by='tester',now=now)
    # An actual changed field makes admin diff a nonempty success response.
    ledger=root/'accounts'/f'{name}.json';raw=json.loads(ledger.read_text());raw['production']=True;ledger.write_text(json.dumps(raw))
    timers=root/'state/_admin/timers.json'
    timers.write_text(json.dumps({'by_account':{name:{'observed_at':jst.iso(now),'units':[{'unit':'thth@test-threads.timer','active':'active'}]}}}));timers.chmod(0o600)
    policy=repo/'study.json';policy.write_text(json.dumps(dict(schema_version=1,id='study',account=name,hypothesis='h',change='c',decision={'status':'adopted','by':'tester','at':jst.iso(now-datetime.timedelta(days=7))},baseline_post_ids=['BEFORE'],changed_post_ids=['AFTER'])))
    token='a'*43
    credential=tmp_path/'transport-credential.json'
    credential.write_text(json.dumps(dict(schema_version=1,root=str(root),credentials=[dict(sha256=hashlib.sha256(token.encode()).hexdigest(),expires_at=(now+datetime.timedelta(hours=1)).isoformat(),revoked=False,scope=scope,accounts={name:'test'} if scope=='user' else {})])))
    credential.chmod(0o600)
    request={'operation':operation}
    if operation in ('analytics_report','operations_handoff','admin_account'):request['account']=name
    if target=='project':request.pop('account');request['project']='test'
    if operation=='analytics_report':request.update(compare_previous=True,min_n=1)
    if operation in ('operations_handoff','admin_diff'):request['since_last_read']=True
    if via=='http':
        with report_http.PrivateReportServer(credential,0) as server:
            worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
            try:
                connection=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=10)
                connection.request('POST','/report',json.dumps(request),{'Authorization':'Bearer '+token,'Content-Type':'application/json'})
                response=connection.getresponse();payload=json.loads(response.read());connection.close()
                assert response.status==200, payload
            finally:server.shutdown();worker.join(5)
    else:
        server=_load_server_module();monkeypatch.setattr(server,'THTH_BIN',None)
        monkeypatch.setenv('THTH_REPORT_CREDENTIALS',str(credential));monkeypatch.setenv('THTH_REPORT_TOKEN',token)
        args={key:value for key,value in request.items() if key!='operation'}
        if operation=='study_report':args={'file':str(policy),'min_n':1}
        response=server.call_tool('thth_'+operation if operation.startswith('admin_') else operation,args)
        assert not response.get('isError'),response
        payload=json.loads(response['content'][0]['text'])
    if not operation.startswith('admin_'):_assert_no_server_paths(payload)
    # Tool metadata obeys the same boundary even when embedded in admin cursors.
    def check_tools(value):
        if isinstance(value,dict):
            if isinstance(value.get('tool'),dict):
                _assert_no_server_paths(value['tool'])
                assert 'notes_root' not in value['tool']
            for child in value.values():check_tools(child)
        elif isinstance(value,list):
            for child in value:check_tools(child)
    check_tools(payload)
    dumped=json.dumps(payload)
    assert all(secret not in dumped for secret in ('FAKE_PRIVATE_TOKEN_12345','FAKE_APP_SECRET_98765','fake-private@example.test','FAKE_PRIVATE_BODY'))
    core=payload['reports'][name] if via=='http' and not operation.startswith('admin_') else payload
    if operation=='analytics_report':assert core['by_account'][name]['posts']['current']['metrics']['views']['median']==9
    elif operation=='operations_handoff':
        assert core['by_account'][name]['sent_count']==1
        assert core['tool']['version']==package_version and core['tool']['notes_root_local_hint']=='~/Developer/thth'
        assert 'notes_root' not in core['tool'] and 'notes_root' not in core['by_account'][name]['tool']
    elif operation in ('admin_inventory','admin_account'):
        row=core['by_account'][name]
        assert row['production'] is True and row['repo']['dir']==str(repo)
        if operation=='admin_account':
            assert row['ledger_fields']['env']['path']==cfg['env']
            assert row['ledger_fields']['token']['path']==cfg['token']
    elif operation=='admin_log':
        assert core['events'] and core['events'][0]['event']=='account_added'
        assert str(repo) in set(_all_strings(core['events'][0]['diff']))
    elif operation=='admin_tokens':assert core['tokens'][0]['present'] is True
    elif operation=='admin_timers':assert core['by_account'][name]['units'][0]['active']=='active'
    elif operation=='admin_release':
        assert core['release']['version']==package_version
        assert core['release']['app_env']['path']==str(root/'.config/thth/app.env')
    elif operation=='admin_diff':
        assert any(c['field']=='production' for c in core['changes'])
        assert core['snapshot']['inventory']['by_account'][name]['repo']['dir']==str(repo)
    elif operation=='study_report':assert core['observations']['changed']['metrics']['views']['median']==9
