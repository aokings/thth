"""Unanswered replies grounded in owned local roots; answer() is pure."""
import json
import sys
from pathlib import Path
from . import accounts, bundle, collect, engagements, jst, queuefile, replies, runs, sent
from . import read_window, lock
from .adapters import base
from .threads_read_cli import _one_line, print_full_text


def _id(value):
    return value if isinstance(value, str) and value.strip() else None


# 予定の書の読みの控え（6.0.3・受入 6.0.2）。同じ repo の予定の置き場を口座の数だけ読み直していたので、
# kopicha の morning で `_relations` が 98 回・書の読みが 13 万回・43 秒かかっていた。書の中身は
# (場所・inode・大きさ・更新の ns) が同じ間は同じなので、その間だけ読んだ形を使い回す（呼び手は形を書き換えない）。
_PARSED: dict = {}
_PARSED_MAX = 20000


def _parsed(path):
    st = path.stat()
    key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
    hit = _PARSED.get(key)
    if hit is not None:
        return hit
    text = path.read_text(encoding='utf-8')
    if bundle.is_bundle_text(text):
        hit = ('bundle', bundle.parse_text(text, str(path)))
    else:
        hit = ('queue', queuefile.parse_text(text, str(path)))
    if len(_PARSED) >= _PARSED_MAX:
        _PARSED.clear()
    _PARSED[key] = hit
    return hit


def _relations(name, cfg, now, posted=None):
    """`posted` を渡すと post_id → 出した時刻（いちばん早い記録）を書き込む（observe の
    `live_posts`・11/06）。"""
    relations, reasons, owned = {}, set(), set()

    def accept(row, *, timestamp):
        pid = _id(row.get('post_id'))
        if not pid:
            return
        at = jst.parse(row.get(timestamp))
        if at is None or at > now:
            reasons.add('own_post_time_unknown')
            return
        owned.add(pid)
        if posted is not None and (pid not in posted or at < posted[pid]):
            posted[pid] = at
        if 'reply_to' not in row:
            reasons.add('own_post_parent_unknown')
            return
        parent = row['reply_to']
        if parent not in (None, '') and _id(parent) is None:
            reasons.add('own_post_parent_unknown')
            return
        relations.setdefault(pid, set()).add(parent or None)

    errors = []
    for row in sent.records(accounts.state_dir_for(name), errors=errors):
        accept(row, timestamp='sent_at')
    if errors:
        reasons.add('sent_unreadable')
    repo = cfg.get('repo_dir')
    if repo and Path(repo).name != accounts.REPO_NONE_BASENAME:
        directory = Path(repo) / cfg['queue_dir']
        try:
            entries = sorted(directory.glob('*.md')) if directory.is_dir() else []
            if not directory.is_dir():reasons.add('queue_unavailable')
            for path in entries:
                try:
                    kind, value = _parsed(path)
                    if kind == 'bundle':
                        if value.malformed:
                            reasons.add('queue_unreadable');continue
                        if value.front_matter.get('account') != name:continue
                        if value.front_matter.get('status') not in ('approved', 'posted'):
                            reasons.add('queue_publication_not_recorded');continue
                        for row in value.posts:
                            # Missing bundle reply_to is unknown, never a root.
                            normalized = {k: bundle.unquote(v) for k, v in row.items()}
                            accept(normalized, timestamp='posted_at')
                        if not any(_id(p.get('post_id')) for p in value.posts):
                            reasons.add('bundle_publication_not_recorded')
                    else:
                        if value.malformed:
                            reasons.add('queue_unreadable');continue
                        if value.front_matter.get('account') == name:
                            if value.front_matter.get('status') != 'posted':
                                if value.front_matter.get('post_id'):reasons.add('queue_publication_not_recorded')
                                continue
                            accept(value.front_matter, timestamp='posted_at')
                except (OSError, ValueError, TypeError, AttributeError):
                    reasons.add('queue_unreadable')
        except OSError:
            reasons.add('queue_unreadable')
    ledger = engagements.load(cfg, name)
    if ledger['broken']:reasons.add('engagements_unreadable')
    for row in ledger['rows']:
        if row.get('account') == name and row.get('medium') == cfg['media']:
            accept(row, timestamp='posted_at')
    for pid, parents in relations.items():
        if len(parents)>1:reasons.add('own_post_parent_conflict')
    roots = {pid for pid, parents in relations.items() if parents == {None}}
    answered = {next(iter(parents)) for parents in relations.values()
                if len(parents)==1 and None not in parents}
    # 自分の返信（絡みに行った返信を含む）。その台帳の行のうち、この返信に**直接**
    # 付いたものだけを数える（要望 r20261007-4b57e1ee）。
    branches = {pid for pid, parents in relations.items()
                if len(parents)==1 and None not in parents}
    return roots | branches, answered, reasons, owned, branches


# `collection_stale_hours` の数え始め（設計 3.7.0 §B2）: 根投稿ごとの最後の取得の成功
# （0 件の成功を含む）のうち最も古いもの。返信が 1 件以上取れた時刻ではない。
STALE_BASIS = 'oldest_root_last_successful_fetch'


def answer(account_name, *, since='7d', now=None, allowed_names=None):
    if allowed_names is None:
        allowed_names = replies.active_report_scope()
    if allowed_names is not None and account_name not in allowed_names:
        raise accounts.AccountError("scope_unavailable")
    now = now or jst.now_jst()
    floor = read_window.cutoff(since, now=now)
    cfg = accounts.load_account(account_name)
    posted = {}
    roots, answered, reasons, _, branches = _relations(account_name, cfg, now, posted)
    try:
        data = replies.load(account_name, allowed_names=allowed_names)
    except (OSError, ValueError, TypeError, AttributeError):
        data = {'replies': [], 'fetches': [], 'broken': ['unreadable'], 'unreadable_accounts': []}
    if data['broken']:reasons.add('replies_unreadable')
    if data['unreadable_accounts']:reasons.add('reply_ownership_unknown')
    # Registry *names* are trusted host metadata, unlike the account ledgers.
    # Consult them only for legacy rows missing the account owner. A credential that
    # covers the full registry keeps the original CLI inference; a partial
    # credential cannot rule out an unseen owner of a shared-repo root.
    incomplete_owner_scope = False
    if allowed_names is not None and any(
            'account' not in row
            for row in data['replies'] + data['fetches']):
        try:
            incomplete_owner_scope = not set(accounts.list_account_names()).issubset(
                set(allowed_names))
        except accounts.AccountError:
            incomplete_owner_scope = True
    # Shared repositories may contain identical platform-local ids. Metadata
    # can disambiguate; an old row without it cannot choose between owners.
    owners = {pid: {(account_name, cfg['media'])} for pid in roots}
    directory = Path(accounts.data_dirs(cfg, account_name)['replies']).resolve()
    for other in (accounts.list_account_names() if allowed_names is None
                  else sorted(set(allowed_names))):
        if other == account_name:continue
        try:
            # 退出の途中の台帳も持ち主の見分けには読む（3.1.2 件 7・replies と同じ）。
            other_cfg = replies.load_for_ownership(other)
            if Path(accounts.data_dirs(other_cfg, other)['replies']).resolve() != directory:continue
            _, _, _, other_owned, _ = _relations(other, other_cfg, now)
            for pid in roots & other_owned:owners[pid].add((other, other_cfg['media']))
        except (accounts.AccountError, OSError, ValueError, TypeError, KeyError):
            reasons.add('reply_ownership_unknown')

    def belongs(row):
        pid = _id(row.get('post_id'))
        if pid not in roots:
            reasons.add('unproven_roots_excluded');return False
        if ('account' in row and row['account'] != account_name
                or 'medium' in row and row['medium'] != cfg['media']):
            reasons.add('foreign_reply_evidence_excluded');return False
        # A present account name is a sufficient owner declaration even when
        # the older row omits medium. Without account, an unseen tenant may
        # share this directory and platform-local post id.
        if incomplete_owner_scope and 'account' not in row:
            reasons.add('reply_scope_ambiguous');return False
        candidates = {(name, medium) for name, medium in owners[pid]
                      if ('account' not in row or row['account'] == name)
                      and ('medium' not in row or row['medium'] == medium)}
        if candidates != {(account_name, cfg['media'])}:
            reasons.add('reply_scope_ambiguous');return False
        return True

    selected = [row for row in data['replies'] if belongs(row)]
    # 5.23.0: 人（か THTH）が付けた印（枝の中で答えた・返さない・もう返せない）は未回答に数えない
    # （報告 r20261021-c6f28e99・r20261104-366caff8・`thth/reply_marks.py`）。読むだけ。
    from . import reply_marks
    marks, marks_ok = reply_marks.load(account_name)
    if not marks_ok:reasons.add('reply_marks_unreadable')
    marked = []
    # Exact parent edges only: replying elsewhere under this root proves nothing
    # about whether a different participant's reply received an answer.
    for row in selected:
        if (row.get('own') is True and replies._normalize_handle(row.get('username'))
                == replies._normalize_handle(cfg.get('handle'))):
            message = base.normalize_message(row, medium=cfg['media'])
            parent = _id(message.get('replied_to'))
            if parent:answered.add(parent)
            else:reasons.add('own_reply_parent_unknown')
    rows, seen = [], set()
    for row in selected:
        if row.get('own') is not False:
            if row.get('own') is None:reasons.add('reply_ownership_unknown')
            continue
        if not isinstance(row.get('username'), str):
            reasons.add('reply_ownership_unknown');continue
        message = base.normalize_message(row, medium=cfg['media'])
        rid = _id(message.get('message_id'))
        if not rid:
            reasons.add('reply_id_unknown');continue
        if row['post_id'] in branches and _id(message.get('replied_to')) != row['post_id']:
            continue
        # 同じ返信が根の台帳と枝の台帳の両方に入っていても 1 件と数える。
        key = rid
        if rid in answered or key in seen:continue
        seen.add(key)
        at = jst.parse(message.get('timestamp'))
        if at is None:
            reasons.add('reply_time_unknown');continue
        if at > now or floor and at < floor:continue
        if rid in marks:
            found = marks[rid]
            marked.append(dict(post_id=row['post_id'], reply_id=rid, mark=found['mark'],
                               answered_by=found.get('answered_by'), by=found.get('by'), at=found.get('at')))
            continue
        rows.append(dict(post_id=row['post_id'], reply_id=rid,
                         author_key=_id(message.get('author_key')), username=message.get('username'),
                         preview=_one_line(message.get('text')),
                         # 全文（10/15・点検 §B-2）。台帳に前からある本文を見せるだけで、新しく書かない。
                         text=message.get('text') if isinstance(message.get('text'), str) else None,
                         # 返信そのものへのリンク（台帳の行にあれば）。morning が読むのに入れていなかった（10/15 調べ_JSONの欄 §7）。
                         permalink=message.get('permalink') if isinstance(message.get('permalink'), str) else None,
                         age_hours=round((now-at).total_seconds()/3600, 3), verified='ledger_only'))
    observed = {}
    for row in data['fetches']:
        pid=_id(row.get('post_id'));at=jst.parse(row.get('collected_at'))
        if belongs(row) and at is not None and at <= now:
            observed[pid]=max(observed.get(pid, at), at)
    stale = max(((now-at).total_seconds()/3600 for at in observed.values()), default=None)
    if roots-set(observed):reasons.add('collection_not_recorded')
    if stale is not None and stale>24:reasons.add('collection_stale_hours')
    # **何の時刻から数えたか**（設計 3.7.0 §B2）。`collection_stale_hours` は、根投稿
    # ごとの「最後に取得が成功した時刻」（`kind: fetch` の行・返信 0 件の成功も書く・
    # 失敗した試行は台帳に残らない）のうち**いちばん古いもの**からの時間。返信が
    # 1 件以上取れた時刻とは別物なので、両方の時刻を添える。
    last_reply = max((at for at in (jst.parse(row.get('collected_at')) for row in selected)
                      if at is not None and at <= now), default=None)
    stale_since = min(observed.values()) if observed else None
    rows.sort(key=lambda row: (-row['age_hours'], row['reply_id']))
    follow = _follow_window(account_name, cfg, now,
                            {pid: at for pid, at in posted.items() if pid in roots}, selected)
    marked.sort(key=lambda row: row['reply_id'])
    return dict(account=account_name, n_total=len(rows), replies=rows,
                n_marked=len(marked), marked=marked,
                window=dict(since=jst.iso(floor) if floor else None, until=jst.iso(now), basis='reply_timestamp'),
                collection_stale_hours=round(stale, 3) if stale is not None else None,
                collection_stale_basis=STALE_BASIS,
                collection_stale_since=jst.iso(stale_since) if stale_since else None,
                last_fetch_at=jst.iso(max(observed.values())) if observed else None,
                last_reply_collected_at=jst.iso(last_reply) if last_reply else None,
                cannot_say=sorted(reasons),
                **follow,
                summary=dict(n=len(rows), oldest_age_hours=max((r['age_hours'] for r in rows), default=None)))


def _follow_window(account_name, cfg, now, posts, reply_rows):
    """取り直しの窓（`thth/reply_follow.py`）から見た口座の様子（11/06・依頼
    `docs/依頼_media-hub_返信の取得の窓_2026-11-06.md`）。

    - `live_posts`: 窓の中にある自分の投稿の数（`reply_follow.in_window` と同じ判定・
      `every_minutes` の間隔は見ない）。取り直しが無効の口座は None。
    - `follow_last_at`: VM の `state/<口座>/reply_follow.json` の、最後に取り直した時刻。
      新しい返信の無い取り直しは台帳に書かない（10/21）ので、`last_fetch_at` とは別に持つ。
    - `follow_cannot_say`: 言えない理由のコード（無ければ空）。
    """
    from . import reply_follow
    follow_cfg = reply_follow.settings(cfg)
    why = []
    by_post = {}
    for row in reply_rows:
        by_post.setdefault(row.get('post_id'), []).append(row)
    errors = []
    own = reply_follow.own_reply_times(sent.records(accounts.state_dir_for(account_name), errors=errors))
    live = reply_follow.live_count(
        now=now, posts=posts, reply_rows_by_post=by_post, own_reply_at=own, cfg=follow_cfg,
        max_age_hours=int(cfg.get('collect_days', 14) or 14) * 24)
    if live is None:
        why.append('follow_disabled')
    elif errors:
        # 自分の返信の時刻が読めなければ、窓が延びているかを言い切れない。
        live = None
        why.append('sent_unreadable')
    last, state_why = reply_follow.last_followed(accounts.state_dir_for(account_name))
    if state_why:
        why.append(state_why)
    return dict(live_posts=live, live_hours=follow_cfg['live_hours'],
                follow_last_at=jst.iso(last) if last else None,
                follow_cannot_say=why)


def cmd(args):
    try:
        read_window.cutoff(args.since)
    except ValueError as exc:
        print(str(exc), file=sys.stderr);return 2
    refresh = None
    if args.refresh:
        refresh = collect.refresh_replies(args.account, wait=args.wait,
                    log=lambda line:print(line,file=sys.stderr))
    try:
        result=answer(args.account,since=args.since)
    except (accounts.AccountError, ValueError) as exc:
        print(str(exc),file=sys.stderr);return 2
    if refresh is not None:result['refresh']=refresh
    rc=1 if refresh and (refresh.get('skipped') or refresh.get('failed') or refresh.get('errors')) else 0
    runs.record_minimal(args.account, dict(account=args.account, action='unanswered', n=result['n_total'],
                        status='ok' if rc==0 else 'error', error=None if rc==0 else 'refresh_failed'))
    if args.json:print(json.dumps(result,ensure_ascii=False,indent=2))
    else:
        tail = (f"（印を付けて外した {result['n_marked']} 件は数えていません・thth reply-mark）"
                if result.get('n_marked') else '')
        print(f"{args.account}: 台帳で未回答 {result['n_total']} 件{tail}")
        for row in result['replies']:
            print(f"  {row['age_hours']:.1f} 時間前 @{row['username'] or '—'} {row['reply_id']}")
            print_full_text(row.get('text'), indent='    ')
            print(f"    根: {row['post_id']}（ledger_only）")
        if result['cannot_say']:print('確認できないこと: '+', '.join(result['cannot_say']))
        print(_seen_until_line(result, refreshed=refresh is not None))
    return rc


def _seen_until_line(result, *, refreshed, now=None):
    """台帳がどこまでを見ているかを、件数の直後に必ず書く（つまずき r20261007-0ca85418）。

    返信は投稿ごとの刻み（`collect.REPLY_MARKS_HOURS`）でしか採らないので、「0 件」は
    「刻みで採った分に 0 件」でしかない。根ごとに最後の取得が違うので 1 つの時刻では
    言い切らない（いちばん古い時刻は最後の刻みを済ませた根の時刻で、見落としの目安に
    ならない・3.14.4〜3.14.5 で 334〜422 時間前と出た）。`collect` は刻みが来ていなければ
    何も採らないので、今採る口（`--refresh`）を同じ行で示す。"""
    marks = '・'.join(str(h) for h in collect.REPLY_MARKS_HOURS)
    last = result.get('last_fetch_at')
    if last is None:
        line = '返信を採った記録がありません。'
    else:
        at = jst.parse(last)
        now = now or jst.now_jst()
        ago = f'（{(now-at).total_seconds()/3600:.1f} 時間前）' if at else ''
        line = (f'最後に採ったのは {last}{ago}。返信は投稿ごとに {marks} 時間後に採るので、'
                f'その間に付いた返信と、{collect.REPLY_MARKS_HOURS[-1]} 時間を過ぎた投稿への返信は数えていません。')
    if refreshed:return line
    return line+'今採るなら --refresh（collect は刻みが来るまで採りません）。'


def register(sub):
    parser=sub.add_parser('unanswered',help='自分の根投稿の未回答返信を台帳から読む')
    parser.add_argument('account')
    parser.add_argument('--since',default='7d')
    parser.add_argument('--json',action='store_true')
    parser.add_argument('--refresh',action='store_true')
    parser.add_argument('--wait',type=lock.wait_seconds,default=0)
    parser.set_defaults(func=cmd)
    from . import reply_marks
    reply_marks.register(sub)
