"""6.2.0 オートセットの柵（`docs/設計_オートセット_2026-12-01.md` §8-1 の表・§8-4 の 2 つの知らせ）。

原稿に `publish_at`（時刻）でなく `publish_by`（出し切り日）を書くと、何日に何本・何時に出すかを THTH が置く。
承認は 本文・口座・期間・本数 に掛かり、置いた時刻は指紋に入らない（置き直しで承認し直しは要らない）。

試験の名前の頭の【】は §8-1 の表の「守ること」。hub の行（media-hub の側）はこの repo の外なので無い。
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys

import pytest

from tests.conftest import FIXED_NOW_JST, commit_and_push_path, parse_verified
from thth import approval, autoset, cli, fingerprint_golden, jst, lint, morning, queuefile, report
from thth import select as select_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNT = "nigamilab-threads"
NOW = FIXED_NOW_JST  # 2026-09-09 10:00 JST（conftest が now_jst() をここに止める）
CFG = {"media": "threads", "quiet_hours": ["22:00", "06:00"], "min_interval_hours": 2, "stale_days": 7,
       "hashtags": False, "post_jitter_minutes": 25, "daily_max_posts": 8}
START = datetime.datetime(2026, 9, 10, 0, 0, tzinfo=jst.JST)
BY = datetime.date(2026, 9, 16)


def _deadline(by=BY, cfg=CFG):
    return autoset.open_window(by, autoset.night_of(cfg))[1]


def _roots(n, prefix="w6"):
    return [autoset.Item(f"{prefix}-{i:02d}.md", f"q/{prefix}-{i:02d}.md") for i in range(1, n + 1)]


def _plan(items, *, account=ACCOUNT, cfg=CFG, start=START, deadline=None, **kwargs):
    return autoset.plan(items, account=account, account_cfg=cfg, start=start,
                        deadline=deadline or _deadline(cfg=cfg), **kwargs)


def _in_night(at, night):
    return select_mod.in_quiet_hours(at, list(night))


# ------------------------------------------------------------------ 原稿の組み立て（repo の中・commit 済み）

def _text(fm: dict, body: str) -> str:
    lines = ["---"] + [f"{k}: {'' if v is None else v}" for k, v in fm.items()] + ["---", "", body]
    return "\n".join(lines)


def _sha(fm: dict, body: str, cfg=CFG, account=ACCOUNT) -> str:
    section = queuefile.extract_section(body, cfg["media"])
    return approval.compute_queue_sha(fm, section=approval.effective_section(section, cfg, fm.get("topic")),
                                      account=account)


def _write(dir_path, name, *, by=BY.isoformat(), status="approved", account=ACCOUNT, cfg=CFG, commit=True,
           body=None, **extra):
    os.makedirs(dir_path, exist_ok=True)
    body = body or f"## threads\n\n{name} の本文です。\n"
    fm = {"thth": "1", "account": account, "status": status}
    if by is not None:
        fm["publish_by"] = by
    fm.update({k: v for k, v in extra.items() if v is not None})
    if status == "approved":
        fm["approved_sha"] = _sha(fm, body, cfg=cfg, account=account)
        fm["approved_at"] = "2026-09-08T12:00:00+09:00"
    path = os.path.join(str(dir_path), name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(_text(fm, body))
    if commit:
        commit_and_push_path(path, message=f"test: {name}")
    return path


@pytest.fixture
def acct(isolated_account_factory):
    return isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=2,
                                    post_jitter_minutes=25, daily_max_posts=8)


def _files(acct):
    names = sorted(n for n in os.listdir(acct["queue_dir"]) if n.endswith(".md"))
    return [parse_verified(os.path.join(acct["queue_dir"], n)) for n in names]


def _select(files, now, cfg=CFG):
    return select_mod.select_one(files, account_name=ACCOUNT, account_cfg=cfg, now=now, last_post_at=None,
                                 recent_texts=set())


def _placed(account=ACCOUNT):
    return {row["file"]: row["placed_at"] for row in autoset.load(account)["items"].values()}


def _reasons(result, path):
    return [r.reason for r in result.rejections if r.file == path]


# ================================================================== 【置き直しで承認が止まらない】

def test_置き直しで承認が止まらない_置いた時刻だけを変えて指紋が同じでselectがapproval_staleを返さない(acct):
    paths = [_write(acct["queue_dir"], f"w6-{i:02d}.md") for i in range(1, 6)]
    files = _files(acct)
    shas = {p: queuefile.parse(p).front_matter["approved_sha"] for p in paths}
    autoset.maintain(ACCOUNT, CFG, files, now=NOW)
    first = _placed()
    assert len(first) == 5 and all(first.values())
    # 置き直し（--replace と同じ・時刻だけが変わる）。開始を 1 日あとにずらして時刻が動くのを確かめる。
    autoset.maintain(ACCOUNT, CFG, files, now=NOW + datetime.timedelta(days=1), force=True, why="test")
    second = _placed()
    assert first != second
    for p in paths:
        fm = queuefile.parse(p).front_matter
        assert fm["approved_sha"] == shas[p] == _sha({k: fm.get(k) for k in ("thth", "account", "status",
                                                                              "publish_by")},
                                                     f"## threads\n\n{os.path.basename(p)} の本文です。\n")
    # 置いた時刻を過ぎた時に select: approval_stale にならず、1 本が選ばれる。
    earliest = min(jst.parse(v) for v in second.values())
    result = _select(_files(acct), earliest + datetime.timedelta(minutes=1))
    assert result.chosen is not None
    assert all(r.reason != "approval_stale" for r in result.rejections)


def test_置いた時刻は指紋の入力に無い():
    kw = dict(section="本文", account=ACCOUNT, reply_to=None, topic=None, publish_by="2026-09-16")
    parts = approval.compute_autoset_components(**kw)
    assert "publish_at" not in parts and "placed_at" not in parts
    assert approval.compute_autoset_sha(**kw) == approval.compute_autoset_sha(**kw)


# ================================================================== 【期間を変えたら承認し直し】

@pytest.mark.parametrize("key,value", [("publish_by", "2026-09-17"), ("publish_from", "2026-09-11"),
                                       ("gap_days", "2")])
def test_期間を変えたら承認し直し_publish_by_from_gapでそれぞれ指紋が変わる(key, value):
    base = dict(section="本文", account=ACCOUNT, reply_to=None, topic=None, publish_by="2026-09-16",
                publish_from="2026-09-10", gap_days="1")
    changed = dict(base, **{key: value})
    assert approval.compute_autoset_sha(**base) != approval.compute_autoset_sha(**changed)


def test_期間を変えたらselectがapproval_staleで止める(acct):
    path = _write(acct["queue_dir"], "w6-01.md")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.replace(f"publish_by: {BY.isoformat()}", "publish_by: 2026-09-20"))
    commit_and_push_path(path, message="change by")
    result = _select(_files(acct), NOW)
    assert "approval_stale" in _reasons(result, path)


# ================================================================== 【今の承認を壊さない】

def test_今の承認を壊さない_v1と束とはてなのgoldenが1字も変わらずautosetのgoldenがある():
    assert fingerprint_golden.drift() == []
    assert "autoset" in fingerprint_golden.GOLDEN
    assert set(fingerprint_golden.GOLDEN["autoset"][1]) == {"autoset_plain", "autoset_from_gap", "autoset_options"}
    # 6.1.2 の golden の表（v1・束・はてな・WordPress）と字で突き合わせる（足しただけ・1 字も変わらない）。
    old = subprocess.run(["git", "-C", ROOT, "show", "a47b4c25:thth/fingerprint_golden.py"],
                         capture_output=True, text=True)
    if old.returncode != 0:
        pytest.skip("6.1.2 の golden を git から読めない（浅い clone）")
    import ast
    tree = ast.parse(old.stdout)
    golden = next(ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node, (ast.Assign, ast.AnnAssign))
                  and any(getattr(t, "id", None) == "GOLDEN"
                          for t in (node.targets if isinstance(node, ast.Assign) else [node.target])))
    assert golden
    for kind, versions in golden.items():
        assert fingerprint_golden.GOLDEN[kind] == versions, kind


def test_時刻つきの原稿の指紋はv1そのもの():
    fm = {"publish_at": "2026-09-09T08:00:00+09:00", "account": ACCOUNT}
    assert approval.compute_queue_sha(fm, section="本文", account=ACCOUNT) == approval.compute_approved_sha(
        section="本文", account=ACCOUNT, reply_to=None, topic=None, publish_at="2026-09-09T08:00:00+09:00")


# ================================================================== 【打ち直してもぶれない】

_DETERMINISM = r"""
import datetime, json, sys
sys.path.insert(0, sys.argv[1])
from thth import autoset, jst
cfg = {"media": "threads", "quiet_hours": ["22:00", "06:00"], "min_interval_hours": 2, "post_jitter_minutes": 25,
       "daily_max_posts": 8}
items = [autoset.Item(f"w6-{i:02d}.md", f"q/w6-{i:02d}.md") for i in range(1, 31)]
items.append(autoset.Item("w6-ans.md", "q/w6-ans.md", parent="w6-03.md", gap=1))
start = datetime.datetime(2026, 9, 10, 0, 0, tzinfo=jst.JST)
dl = autoset.open_window(datetime.date(2026, 9, 16), autoset.night_of(cfg))[1]
p = autoset.plan(items, account="nigamilab-threads", account_cfg=cfg, start=start, deadline=dl)
print(json.dumps({k: jst.iso(v) for k, v in sorted(p.times.items())}))
"""


def test_打ち直してもぶれない_同じ入力で2回と別のPYTHONHASHSEEDの子プロセスで同じ():
    outs = []
    for seed in ("0", "1", "12345"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        done = subprocess.run([sys.executable, "-c", _DETERMINISM, ROOT], capture_output=True, text=True, env=env)
        assert done.returncode == 0, done.stderr
        outs.append(done.stdout)
    assert outs[0] == outs[1] == outs[2]
    items = _roots(30) + [autoset.Item("w6-ans.md", "q/w6-ans.md", parent="w6-03.md", gap=1)]
    here = _plan(items)
    assert json.loads(outs[0]) == {k: jst.iso(v) for k, v in sorted(here.times.items())}
    assert _plan(items).times == here.times


def test_置き方の部品にrandomとhashが無い():
    with open(os.path.join(ROOT, "thth", "autoset.py"), encoding="utf-8") as f:
        source = f.read()
    import ast
    tree = ast.parse(source)
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {(node.module or "").split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert "random" not in imported and "secrets" not in imported
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "random" not in names
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
             and node.func.id == "hash"]
    assert calls == []


# ================================================================== 【媒体ごとに違う】

def test_媒体ごとに違う_口座だけ変えると日の重みも時刻も違う():
    days = [START.date() + datetime.timedelta(days=i) for i in range(7)]
    assert [autoset.day_weight(ACCOUNT, d) for d in days] != [autoset.day_weight("nigamilab-bluesky", d)
                                                              for d in days]
    items = _roots(20)
    a = _plan(items, account=ACCOUNT)
    b = _plan(items, account="nigamilab-bluesky")
    assert a.times != b.times
    assert a.per_day != b.per_day or [t.time() for t in a.times.values()] != [t.time() for t in b.times.values()]


def test_同じprojectの口座どうしが10分の内に重ならない():
    items = _roots(20)
    for other_account in ("nigamilab-bluesky", ACCOUNT):
        # ACCOUNT と同じ時刻を相手に置く（避けなければ必ず重なる）場合も、避けて置く。
        other = _plan(items, account=other_account)
        mine = _plan(items, account=ACCOUNT, avoid=list(other.times.values()))
        assert not mine.overflow
        for at in mine.times.values():
            assert all(abs(at - o) >= datetime.timedelta(minutes=10) for o in other.times.values()), at


def test_同じprojectの口座の置いた時刻を控えから読んで避ける(isolated_account_factory):
    names = ("nigamilab-threads", "nigamilab-bluesky")
    accs = {}
    for name in names:
        accs[name] = isolated_account_factory(name, quiet_hours=["22:00", "06:00"], min_interval_hours=2,
                                              post_jitter_minutes=25, daily_max_posts=8, media="threads")
    qdir = accs[names[0]]["queue_dir"]
    for name in names:
        for i in range(1, 13):
            _write(qdir, f"{name}-{i:02d}.md", account=name)
    files = [parse_verified(os.path.join(qdir, n)) for n in sorted(os.listdir(qdir)) if n.endswith(".md")]
    from thth import accounts
    for name in names:
        autoset.maintain(name, accounts.load_account(name), files, now=NOW)
    a = [jst.parse(v) for v in _placed(names[0]).values()]
    b = [jst.parse(v) for v in _placed(names[1]).values()]
    assert len(a) == 12 and len(b) == 12
    for at in b:
        assert all(abs(at - o) >= datetime.timedelta(minutes=10) for o in a), at


# ================================================================== 【本数の幅】

@pytest.mark.parametrize("n,days", [(5, 3), (6, 3), (12, 4), (20, 7), (35, 7), (9, 9), (40, 14), (3, 7)])
def test_本数の幅_合計がNで各日が下限から上限の内でD3以上かつN2D以上なら全部同じにならない(n, days):
    deadline = _deadline(START.date() + datetime.timedelta(days=days - 1))
    found = _plan(_roots(n), deadline=deadline)
    assert not found.overflow
    assert sum(found.per_day.values()) == n
    counts = [found.per_day.get(START.date() + datetime.timedelta(days=i), 0) for i in range(days)]
    assert all(found.lower <= c <= max(found.upper, CFG["daily_max_posts"]) for c in counts if c), counts
    assert all(c <= CFG["daily_max_posts"] for c in counts)
    if days >= 3 and n >= 2 * days:
        assert len(set(counts)) > 1, counts


# ================================================================== 【夜間】

def test_夜間_置いた時刻が夜に1つも無い():
    cfg = dict(CFG, quiet_hours=["21:00", "08:00"])
    items = _roots(30) + [autoset.Item("w6-rep.md", "q/w6-rep.md", parent="w6-05.md")]
    found = _plan(items, cfg=cfg)
    assert found.times and not found.overflow
    assert not [at for at in found.times.values() if _in_night(at, cfg["quiet_hours"])]


def test_夜間の無い口座で22時から6時に1つも無い():
    cfg = dict(CFG, quiet_hours=None)
    found = _plan(_roots(30), cfg=cfg)
    assert found.times
    assert not [at for at in found.times.values() if _in_night(at, ("22:00", "06:00"))]


# ================================================================== 【間隔】

def test_間隔_根どうしが時刻つきの原稿を含めて最短の間隔より離れ1日が上限を越えない():
    fixed = [datetime.datetime(2026, 9, 11, 12, 0, tzinfo=jst.JST), datetime.datetime(2026, 9, 12, 9, 30,
                                                                                         tzinfo=jst.JST)]
    counts = {at.date(): 1 for at in fixed}
    found = _plan(_roots(40), occupied=fixed, day_counts=counts)
    roots = sorted(list(found.times.values()) + fixed)
    gap = datetime.timedelta(hours=CFG["min_interval_hours"])
    assert all(b - a >= gap for a, b in zip(roots, roots[1:]))
    per_day: dict = {}
    for at in roots:
        per_day[at.date()] = per_day.get(at.date(), 0) + 1
    assert max(per_day.values()) <= CFG["daily_max_posts"]


# ================================================================== 【順】

def test_順_原稿名の順が時刻の順で返信は根の後でgap_daysの日数を守る():
    items = _roots(20) + [autoset.Item("w6-ans.md", "q/w6-ans.md", parent="w6-03.md", gap=1),
                          autoset.Item("w6-rep.md", "q/w6-rep.md", parent="w6-05.md")]
    found = _plan(items)
    roots = [found.times[it.name] for it in _roots(20)]
    assert roots == sorted(roots)
    rep = found.times["w6-rep.md"] - found.times["w6-05.md"]
    assert datetime.timedelta(minutes=2) <= rep <= datetime.timedelta(minutes=20)
    assert found.times["w6-ans.md"].date() == found.times["w6-03.md"].date() + datetime.timedelta(days=1)
    assert not _in_night(found.times["w6-ans.md"], CFG["quiet_hours"])


# ================================================================== 【期限】

def test_期限_置いた時刻が全部出し切り日の内():
    deadline = _deadline()
    items = _roots(40) + [autoset.Item("w6-rep.md", "q/w6-rep.md", parent="w6-40.md")]
    found = _plan(items, deadline=deadline)
    assert found.times
    assert all(START <= at < deadline for at in found.times.values())


def test_期限_過ぎた原稿をselectが選ばず要確認に出す(acct):
    path = _write(acct["queue_dir"], "w6-01.md", by="2026-09-10")
    files = _files(acct)
    autoset.maintain(ACCOUNT, CFG, files, now=NOW)
    assert _placed()["w6-01.md"]
    after = datetime.datetime(2026, 9, 10, 22, 0, tzinfo=jst.JST)
    result = _select(_files(acct), after)
    assert result.chosen is None
    assert autoset.DEADLINE_PASSED in _reasons(result, path)
    assert path in result.needs_review
    held = select_mod.held_items(result, _files(acct), after)
    assert held and held[0]["category"] == "autoset_deadline_passed" and held[0]["publish_by"] == "2026-09-10"


# ================================================================== 【断りの直し方が本当に通る】

def _first_stage(capsys, path):
    rc = cli.main(["approve", path])
    out = capsys.readouterr()
    return rc, out.out + out.err


def test_断りの直し方が本当に通る_window_too_smallの日付に書き換えると1段目を通る(acct, capsys):
    paths = [_write(acct["queue_dir"], f"w6-{i:02d}.md", by="2026-09-10", status="draft") for i in range(1, 21)]
    rc, text = _first_stage(capsys, acct["queue_dir"])
    assert rc != 0
    assert autoset.WINDOW_TOO_SMALL in text
    assert "digest:" not in text
    found = re.search(r"publish_by: (\d{4}-\d{2}-\d{2})", text)
    assert found, text
    fix_by = found.group(1)
    for p in paths:
        with open(p, encoding="utf-8") as f:
            body = f.read()
        with open(p, "w", encoding="utf-8") as f:
            f.write(body.replace("publish_by: 2026-09-10", f"publish_by: {fix_by}"))
        commit_and_push_path(p, message="fix by")
    rc, text = _first_stage(capsys, acct["queue_dir"])
    assert autoset.WINDOW_TOO_SMALL not in text
    assert "digest:" in text
    # 問い 2 の推し: 1 段目の文は日ごとの本数だけ（原稿ごとの時刻は出さない）。
    assert "置く見込み:" in text
    assert not re.search(r"w6-\d\d\.md[^\n]*\d\d:\d\d", text)


# ================================================================== 【断りの 3 つ】

def test_断りの3つ_新しい符丁の全部になぜと直し方とより良くがある():
    from thth import refusal_catalog as rc
    for code in autoset.CODES:
        entry = rc.CATALOG[code]
        assert entry["why"].strip() and entry["fix"]["text"].strip() and entry["better"].strip(), code


# ================================================================== 【取り消しでほかが動かない】

def test_取り消しでほかが動かない_1本を取り消す前後でほかの置いた時刻が同じ(acct):
    paths = [_write(acct["queue_dir"], f"w6-{i:02d}.md") for i in range(1, 9)]
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=NOW)
    before = _placed()
    # 1 本を取り消す（下書きに戻す）。
    gone = paths[3]
    with open(gone, encoding="utf-8") as f:
        text = f.read()
    with open(gone, "w", encoding="utf-8") as f:
        f.write(text.replace("status: approved", "status: draft"))
    commit_and_push_path(gone, message="withdraw")
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=NOW + datetime.timedelta(minutes=10))
    after = _placed()
    assert os.path.basename(gone) not in after
    assert after == {k: v for k, v in before.items() if k != os.path.basename(gone)}


# ================================================================== 【両方書いたら断る】

def test_両方書いたら断る_lintもselectも(acct):
    fm = {"publish_at": "2026-09-12T10:00:00+09:00", "publish_by": "2026-09-16"}
    assert autoset.static_problem(fm) == autoset.AND_PUBLISH_AT
    assert any(line.startswith(autoset.AND_PUBLISH_AT) for line in autoset.lint_errors(fm, CFG))
    path = _write(acct["queue_dir"], "both.md", publish_at="2026-09-09T09:00:00+09:00")
    assert any(autoset.AND_PUBLISH_AT in str(line) for line in lint.lint_file(path))
    picked = _select(_files(acct), NOW)
    assert picked.chosen is None
    assert autoset.AND_PUBLISH_AT in _reasons(picked, path)


def test_lintの口で両方を断る(acct, capsys):
    path = _write(acct["queue_dir"], "both.md", status="draft", publish_at="2026-09-12T10:00:00+09:00")
    rc = cli.main(["lint", path])
    out = capsys.readouterr()
    assert rc != 0
    assert autoset.AND_PUBLISH_AT in out.out + out.err


# ================================================================== 【はてな】

def test_はてなの口座のpublish_byを断る():
    hatena = dict(CFG, media="hatenablog", principal="p", blog_id="b.hatenablog.com")
    assert autoset.account_problem(hatena) == autoset.NOT_FOR_HATENA
    assert any(line.startswith(autoset.NOT_FOR_HATENA)
               for line in autoset.lint_errors({"publish_by": "2026-09-16"}, hatena))


def test_揺らぎがオフの口座はオートセットを受けない():
    off = dict(CFG, post_jitter_minutes=0)
    assert autoset.account_problem(off) == autoset.JITTER_OFF


# ================================================================== 【同じ分に並ばない】

def test_同じ分に並ばない_14日ぶん置いて同じ時分が2日続かない():
    deadline = _deadline(START.date() + datetime.timedelta(days=13))
    found = _plan(_roots(56), deadline=deadline)
    assert not found.overflow
    by_day: dict = {}
    for at in found.times.values():
        by_day.setdefault(at.date(), set()).add(at.strftime("%H:%M"))
    days = sorted(by_day)
    for a, b in zip(days, days[1:]):
        if b - a == datetime.timedelta(days=1):
            assert not (by_day[a] & by_day[b]), (a, by_day[a] & by_day[b])


# ================================================================== §8-4 知らせの 2 段

def test_知らせ_置き切れない見込みはautoset_tightで黄(acct):
    for i in range(1, 9):
        _write(acct["queue_dir"], f"w6-{i:02d}.md", by="2026-09-10")
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=NOW)
    assert all(_placed().values())
    # 口座が止まっていた（9/10 の夕方まで回が来なかった）→ 置いた時刻を大きく過ぎて置き直すと入り切らない。
    late = datetime.datetime(2026, 9, 10, 18, 0, tzinfo=jst.JST)
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=late)
    rows = autoset.load(ACCOUNT)["items"].values()
    assert any(row["overflow"] for row in rows)
    stuck = autoset.stuck_row(ACCOUNT, CFG, _files(acct), now=late)
    assert stuck["code"] == autoset.TIGHT and stuck["level"] == "yellow"
    result = _select(_files(acct), late)
    tight = [r.file for r in result.rejections if r.reason == autoset.TIGHT]
    assert tight
    # tight は前もっての知らせ（held の数には入れない）。
    assert select_mod.held_category(autoset.TIGHT) is None


def test_知らせ_過ぎたらautoset_deadline_passedで黄と朝の報告に原稿名と延ばし方(acct):
    path = _write(acct["queue_dir"], "w6-01.md", by="2026-09-10")
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=NOW)
    after = datetime.datetime(2026, 9, 11, 9, 0, tzinfo=jst.JST)
    stuck = autoset.stuck_row(ACCOUNT, CFG, _files(acct), now=after)
    assert stuck["code"] == autoset.DEADLINE_PASSED and stuck["level"] == "yellow"
    assert "w6-01.md" in stuck["what"] and "publish_by" in stuck["fix"]
    result = _select(_files(acct), after)
    held = select_mod.held_items(result, _files(acct), after)
    assert held[0]["file"] == os.path.basename(path)
    assert "publish_by" in held[0]["fix"]
    lines = []
    node = {"medium": "threads", "today": {"cannot_say": None, "value": {"n": 0, "items": []}},
            "queue": {"cannot_say": "試験"},
            "held_items": {"value": {"n": 1, "n_due": 1, "items": held}}}
    try:
        morning._render_today(ACCOUNT, node, lines.append)
    except KeyError:
        pass  # 出られない行のあとの欄（inflight など）はこの試験では渡さない
    text = "\n".join(lines)
    assert "出られない: w6-01.md" in text and "出し切り日 2026-09-10" in text
    assert "延ばし方:" in text and "publish_by" in text


def test_知らせ_boardのstuckに出る(acct):
    _write(acct["queue_dir"], "w6-01.md", by="2026-09-10")
    autoset.maintain(ACCOUNT, CFG, _files(acct), now=NOW)
    after = datetime.datetime(2026, 9, 11, 9, 0, tzinfo=jst.JST)
    row = report._autoset_stuck(ACCOUNT, CFG, _files(acct), after)
    assert row is not None and row["code"] == autoset.DEADLINE_PASSED


def test_承認を確定するとその場で置き_置いた控えの時刻で選ばれる(acct, capsys):
    for i in range(1, 7):
        _write(acct["queue_dir"], f"w6-{i:02d}.md", status="draft")
    rc, text = _first_stage(capsys, acct["queue_dir"])
    assert rc == 1 and "digest:" in text
    digest = [line.split(": ", 1)[1].strip() for line in text.splitlines() if line.startswith("束の digest: ")][0]
    rc = cli.main(["approve", acct["queue_dir"], "--confirm", digest, "--by", "テスト"])
    out = capsys.readouterr()
    assert rc == 0, text + "\n----\n" + out.out + out.err
    placed = _placed()
    assert len(placed) == 6 and all(placed.values())
    files = _files(acct)
    first = min(jst.parse(v) for v in placed.values())
    result = _select(files, first + datetime.timedelta(minutes=1))
    assert all(r.reason != "approval_stale" for r in result.rejections), result.rejections
    assert result.chosen is not None
