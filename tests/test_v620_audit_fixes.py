"""監査 6.2.0（`docs/監査_6.2.0_2026-12-02.md`）の直しの柵。

危ない 1: 出られない原稿が束に 1 本あっても、ほかの根が置いた時刻に出る（口座の回を何回か回す形）。
軽い 1・2・3・4・5・12・13 の柵もここに置く。承認の画面（危ない 2）は `test_v620_backlog.py` と同じ作りで
node の本物の描画を当てる。
"""
from __future__ import annotations

import datetime
import os

import pytest

from tests.conftest import FIXED_NOW_JST, parse_verified
from tests.test_v620_autoset import ACCOUNT, _write
from thth import autoset, core, jst, queuefile
from thth import select as select_mod

NOW = FIXED_NOW_JST  # 2026-09-09 10:00 JST
STEP = datetime.timedelta(minutes=10)


def _cfg(interval):
    return {"media": "threads", "quiet_hours": ["22:00", "06:00"], "min_interval_hours": interval, "stale_days": 7,
            "hashtags": False, "post_jitter_minutes": 25, "daily_max_posts": 8}


def _files(queue_dir):
    names = sorted(n for n in os.listdir(queue_dir) if n.endswith(".md"))
    return [parse_verified(os.path.join(queue_dir, n)) for n in names]


def _rounds(files, cfg, *, start, until):
    """口座の回（`core._throw_locked` と同じ順: 置く → 選ぶ → 出す）を `STEP` ごとに回す。出したら手元の
    front-matter を posted にする（disk と git は触らない・select と maintain は渡した並びだけを見る）。"""
    posted, events = {}, []
    now = start
    while now <= until:
        events.extend(autoset.maintain(ACCOUNT, cfg, files, now=now))
        last = core.last_post_at(files, ACCOUNT)
        result = select_mod.select_one(files, account_name=ACCOUNT, account_cfg=cfg, now=now, last_post_at=last,
                                       recent_texts=set())
        if result.chosen is not None:
            fm = result.chosen.front_matter
            fm.update({"status": "posted", "post_id": f"p{len(posted)}", "posted_at": jst.iso(now)})
            posted[os.path.basename(result.chosen.path)] = now
            continue  # 同じ分にもう 1 回（max_per_run の外の返信と同じく、選べる限り）
        now += STEP
    return posted, events


@pytest.mark.parametrize("interval", [2, 0])
def test_危ない1_出られない根が1本あってもほかの根が置いた時刻に出る(isolated_account_factory, interval):
    acct = isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=interval,
                                    post_jitter_minutes=25, daily_max_posts=8)
    cfg = _cfg(interval)
    by = (NOW + datetime.timedelta(days=3)).date()
    # 名前の順で先頭の 1 本は出さない期限（not_after）がもう過ぎている = select が時刻のほかの理由で止める。
    _write(acct["queue_dir"], "w6-00.md", by=by.isoformat(), cfg=cfg, not_after="2026-09-09T09:00:00+09:00")
    for i in range(1, 10):
        _write(acct["queue_dir"], f"w6-{i:02d}.md", by=by.isoformat(), cfg=cfg)
    files = _files(acct["queue_dir"])
    autoset.maintain(ACCOUNT, cfg, files, now=NOW)
    placed = {row["file"]: row for row in autoset.load(ACCOUNT)["items"].values()}
    # 止められている原稿は枠を取らない（理由だけを持つ）。
    assert placed["w6-00.md"]["placed_at"] is None and placed["w6-00.md"]["blocked"] == queuefile.NOT_AFTER_PASSED
    first = {name: jst.parse(row["placed_at"]) for name, row in placed.items() if row["placed_at"]}
    assert len(first) == 9
    posted, events = _rounds(files, cfg, start=NOW, until=autoset.deadline_for(by, cfg))
    assert sorted(posted) == [f"w6-{i:02d}.md" for i in range(1, 10)], (posted, events)
    assert not [e for e in events if e["why"] == "late"], events
    rows = autoset.load(ACCOUNT)["items"]
    assert all(row.get("replaced", 0) == 0 for row in rows.values()), rows
    width = datetime.timedelta(minutes=25)
    for name, at in posted.items():
        # 置いた時刻（揺らぎの幅と回の歩幅の内）に出た。間隔 2 時間なら前の投稿の揺らぎのぶん待つことがある。
        slack = width + STEP + (width if interval else datetime.timedelta(0))
        assert first[name] - width <= at <= first[name] + slack, (name, first[name], at)
    # 間隔 0 でも夕方に寄らない（3 日に散る）。
    assert len({at.date() for at in posted.values()}) >= 2


def test_危ない1_遅れた行だけを置き直しほかの行は動かさない(isolated_account_factory):
    acct = isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=2,
                                    post_jitter_minutes=25, daily_max_posts=8)
    cfg = _cfg(2)
    by = (NOW + datetime.timedelta(days=3)).date()
    for i in range(1, 7):
        _write(acct["queue_dir"], f"w6-{i:02d}.md", by=by.isoformat(), cfg=cfg)
    files = _files(acct["queue_dir"])
    autoset.maintain(ACCOUNT, cfg, files, now=NOW)
    first = {row["file"]: row["placed_at"] for row in autoset.load(ACCOUNT)["items"].values()}
    earliest = min(first, key=lambda n: first[n])
    # 口座が止まっていた（出ないまま、いちばん早い行が遅れのしきいを越えた）。
    later = jst.parse(first[earliest]) + autoset.late_of(cfg) + datetime.timedelta(minutes=1)
    events = autoset.maintain(ACCOUNT, cfg, files, now=later)
    assert [e["why"] for e in events] == ["late"] and events[0]["n"] == 1
    second = {row["file"]: row["placed_at"] for row in autoset.load(ACCOUNT)["items"].values()}
    assert second[earliest] != first[earliest] and jst.parse(second[earliest]) >= later
    assert {n: v for n, v in second.items() if n != earliest} == {n: v for n, v in first.items() if n != earliest}


# ================================================================== 危ない 2. 承認の画面のカードに出し切り日

from tests.test_v620_backlog import NO_NODE, QREL, _html, _js_fn  # noqa: E402

_FAKE_DOM = r"""
function Node(tag){this.tag=tag;this.children=[];this.className='';this._text='';this.hidden=false;this.disabled=false;}
Object.defineProperty(Node.prototype,'textContent',{get:function(){return this._text+this.children.map(function(c){return c.textContent;}).join('');},set:function(v){this._text=String(v);this.children=[];}});
Object.defineProperty(Node.prototype,'firstChild',{get:function(){return this.children[0]||null;}});
Node.prototype.appendChild=function(c){this.children.push(c);return c;};
Node.prototype.append=function(){for(var i=0;i<arguments.length;i++)this.children.push(arguments[i]);};
Node.prototype.removeChild=function(c){this.children.splice(this.children.indexOf(c),1);return c;};
var nodes={};
var document={createElement:function(t){return new Node(t);},getElementById:function(id){return nodes[id]||(nodes[id]=new Node('div'));}};
"""


def _draw_card_in_node(first_stage: dict):
    """画面の `cardFrom` → `drawCard` を node で 1 段目の答えに当て、カードの欄（ラベルと値）を返す。"""
    import json
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        return NO_NODE
    html = _html()
    lines = [line for line in html.splitlines()
             if line.startswith(("var ACCOUNT=", "var CONFIRM=", "var LABEL=", "var state="))]
    fns = [_js_fn(html, name) for name in ("el", "clear", "present", "field", "when", "cardFrom", "drawCard")]
    script = "\n".join([_FAKE_DOM, *lines, *fns,
                        "const d=JSON.parse(require('fs').readFileSync(0,'utf8'));",
                        "state.card=cardFrom(d);drawCard();",
                        "function rows(n){var out=[];n.children.forEach(function(c){",
                        "  if(c.className==='field')out.push([c.children[0].textContent,c.children[1].textContent]);",
                        "  else out=out.concat(rows(c));});return out;}",
                        "process.stdout.write(JSON.stringify({card:state.card,rows:rows(nodes['card-fields'])}));"])
    got = subprocess.run([node, "-e", script], input=json.dumps(first_stage), capture_output=True, text=True,
                         timeout=30)
    assert got.returncode == 0, got.stderr
    return json.loads(got.stdout)


def test_危ない2_承認の画面のカードに出し切り日と置き始めとTHTHが置くと束の文が出る(tmp_path, isolated_account_factory):
    import json
    from tests.conftest import init_git_pair, run_thth
    from tests.test_v620_autoset import _text
    fm = {"thth": "1", "account": ACCOUNT, "status": "draft", "publish_by": "2027-03-14",
          "publish_from": "2027-03-10"}
    pair = init_git_pair(tmp_path, seed_content=_text(fm, "## threads\n\n本文です。\n"))
    isolated_account_factory(repo_dir=pair["work"], production=True, quiet_hours=["22:00", "06:00"],
                             min_interval_hours=0, post_jitter_minutes=25)
    path = os.path.join(pair["work"], QREL)
    got = run_thth(["approve", path, "--json"])
    assert got.stdout.strip(), got.stderr
    first = json.loads(got.stdout)
    assert first["status"] == "confirm_required", got.stdout + got.stderr
    assert first["files"][0]["autoset"]["publish_by"] == "2027-03-14"
    assert first["autoset"] and first["autoset"][0]["text"]
    drawn = _draw_card_in_node(first)
    if drawn is NO_NODE:
        pytest.skip("node が無い")
    rows = dict(drawn["rows"])
    assert "2027-03-14" in rows["日時"] and "2027-03-10" in rows["日時"] and "THTH が置く" in rows["日時"], rows
    assert rows["置き方"] == first["autoset"][0]["text"], rows
    # 時刻つきの原稿は今までどおり publish_at（置き方の欄は出ない）。
    plain = dict(first, autoset=None, files=[dict(first["files"][0], autoset=None,
                                                   publish_at="2027-03-10T09:00:00+09:00")])
    rows = dict(_draw_card_in_node(plain)["rows"])
    assert rows["日時"] == "2027-03-10T09:00:00+09:00" and "置き方" not in rows


# ================================================================== 軽い 1・2・3. 置き方（夜の手前・最後の分・0 時を越える夜）

def _roots(n, prefix="w6"):
    return [autoset.Item(f"{prefix}-{i:02d}.md", f"q/{prefix}-{i:02d}.md") for i in range(1, n + 1)]


def test_軽い1_夜の手前で置くと当日ぶんを残りの時間に詰めない():
    cfg = dict(_cfg(0), daily_max_posts=10)
    start = datetime.datetime(2026, 9, 9, 20, 30, tzinfo=jst.JST)
    by = datetime.date(2026, 9, 16)
    found = autoset.plan(_roots(40), account="kopicha-threads", account_cfg=cfg, start=start,
                         deadline=autoset.deadline_for(by, cfg))
    assert not found.overflow
    today = [at for at in found.times.values() if at.date() == start.date()]
    # 当日の開いている時間の残りは 1 日の 1 割に満たない。平均 5 本／日なら当日は 1 本まで。
    assert len(today) <= 1, sorted(today)


def test_軽い2_その日の最後の分まで置かず夜の始まりの15分前までにする():
    cfg = dict(_cfg(0), daily_max_posts=30)
    items = _roots(60) + [autoset.Item(f"ans-{i:02d}.md", f"q/ans-{i:02d}.md", parent=f"w6-{i:02d}.md")
                          for i in range(1, 61)]
    start = datetime.datetime(2026, 9, 10, 0, 0, tzinfo=jst.JST)
    found = autoset.plan(items, account=ACCOUNT, account_cfg=cfg, start=start,
                         deadline=autoset.deadline_for(datetime.date(2026, 9, 12), cfg))
    assert found.times
    for name, at in found.times.items():
        night_start = datetime.datetime.combine(at.date(), datetime.time(22, 0), tzinfo=jst.JST)
        if name.startswith("w6-"):
            assert at <= night_start - autoset.END_MARGIN, (name, at)
        else:
            assert at < night_start, (name, at)
    # 1 日いっぱいに詰めた日もある（端まで使う日で確かめている）。
    assert max(at.time() for at in found.times.values()) >= datetime.time(21, 30)


def test_軽い3_夜の始まりが0時を越える口座の出し切りは出し切り日の翌日0時():
    cfg = dict(_cfg(0), quiet_hours=["01:00", "07:00"])
    by = datetime.date(2026, 9, 12)
    midnight = datetime.datetime(2026, 9, 13, 0, 0, tzinfo=jst.JST)
    assert autoset.deadline_for(by, cfg) == midnight
    fm = {"publish_by": by.isoformat()}
    assert not autoset.deadline_passed(fm, cfg, midnight - datetime.timedelta(minutes=1))
    assert autoset.deadline_passed(fm, cfg, midnight + datetime.timedelta(minutes=30))
    start = datetime.datetime(2026, 9, 12, 7, 0, tzinfo=jst.JST)
    found = autoset.plan(_roots(12), account=ACCOUNT, account_cfg=cfg, start=start,
                         deadline=autoset.deadline_for(by, cfg))
    assert found.times and all(at < midnight for at in found.times.values()), sorted(found.times.values())
    # ふつうの夜（22:00〜）はこれまでどおり夜の始まり。
    assert autoset.deadline_for(by, _cfg(0)) == datetime.datetime(2026, 9, 12, 22, 0, tzinfo=jst.JST)


# ================================================================== 軽い 4. --confirm-file の道

@pytest.fixture
def acct2(isolated_account_factory):
    return isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=2,
                                    post_jitter_minutes=25, daily_max_posts=8)


def _digest(capsys, path):
    import json
    from thth import cli
    rc = cli.main(["approve", path, "--json"])
    out = capsys.readouterr()
    assert rc == 1, out.out + out.err
    return json.loads(out.out)["files"][0]["digest"]


def test_軽い4_confirm_fileでも置けない束を断り確定した原稿をその場で置く(acct2, capsys, tmp_path):
    import json
    from thth import cli
    ok = [_write(acct2["queue_dir"], f"w6-{i:02d}.md", by="2026-09-16", status="draft") for i in range(1, 4)]
    # 1 日 8 本の口座に、明日までで 20 本（置き切れない束）。
    tight = [_write(acct2["queue_dir"], f"t6-{i:02d}.md", by="2026-09-10", status="draft") for i in range(1, 21)]
    lines = [f"{path} {_digest(capsys, path)}" for path in ok + tight]
    source = tmp_path / "confirm.txt"
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rc = cli.main(["approve", "--confirm-file", str(source), "--by", "テスト", "--json"])
    out = capsys.readouterr()
    assert rc == 1, out.out + out.err  # 断った行がある
    got = json.loads(out.out)
    assert sorted(os.path.basename(row["file"]) for row in got["files"]) == ["w6-01.md", "w6-02.md", "w6-03.md"]
    assert len(got["refused"]) == 20 and all(autoset.WINDOW_TOO_SMALL in row["reason"] for row in got["refused"])
    assert got["autoset"] and got["autoset"][0]["by"] == "2026-09-16"
    placed = {row["file"]: row["placed_at"] for row in autoset.load(ACCOUNT)["items"].values()}
    assert sorted(placed) == ["w6-01.md", "w6-02.md", "w6-03.md"] and all(placed.values())


# ================================================================== 軽い 5. 置けないままが続いたら知らせる

def test_軽い5_承認から30分たっても置いていなければboardのstuckに黄(acct2, monkeypatch):
    from thth import report
    cfg = _cfg(2)
    for i in range(1, 4):
        _write(acct2["queue_dir"], f"w6-{i:02d}.md", by="2026-09-16")
    _write(acct2["queue_dir"], "w6-00.md", by="2026-09-16", not_after="2026-09-09T09:00:00+09:00")
    files = _files(acct2["queue_dir"])
    # 承認（09-08 12:00）から 30 分の内は言わない。
    early = datetime.datetime(2026, 9, 8, 12, 20, tzinfo=jst.JST)
    assert autoset.stuck_row(ACCOUNT, cfg, files, now=early) is None
    # 口座の回の置き方が落ち続けた（控えに行が無いまま）。
    row = report._autoset_stuck(ACCOUNT, cfg, files, NOW)
    assert row is not None and row["code"] == autoset.UNPLACED and row["level"] == "yellow", row
    assert row["since"] == "2026-09-08T12:00:00+09:00" and "w6-01.md" in row["files"]
    assert "--replace" in row["fix"]
    # 置けたら消える。止められている原稿（not_after 切れ）は枠を取らないが、置いていないとは言わない。
    autoset.maintain(ACCOUNT, cfg, files, now=NOW)
    assert autoset.stuck_row(ACCOUNT, cfg, files, now=NOW) is None


# ================================================================== 軽い 12. 前向きな断りの抜け

def _three_parts(text):
    return "通る直し方" in text and "より良く" in text


def test_軽い12_replaceの断りははてなに揺らぎを言わずどちらもなぜと直し方とより良くがある():
    from thth import cli
    hatena = cli._autoset_account_refusal(autoset.NOT_FOR_HATENA, "x-hatena")
    assert "はてな" in hatena and "post_jitter" not in hatena and "揺らぎをオン" not in hatena
    assert _three_parts(hatena)
    jitter = cli._autoset_account_refusal(autoset.JITTER_OFF, "x-threads")
    assert "post_jitter_minutes 25" in jitter and _three_parts(jitter)


def test_軽い12_出し切り日はもう過ぎていますにより良くがある(acct2):
    path = _write(acct2["queue_dir"], "w6-01.md", by="2026-09-08", status="draft")
    view = autoset.preview([(path, queuefile.parse(path).front_matter)], account=ACCOUNT, account_cfg=_cfg(2),
                           files=_files(acct2["queue_dir"]), now=NOW)
    assert view["problem"] == autoset.BY_INVALID
    assert "もう過ぎています" in view["text"] and "なぜ" in view["text"] and _three_parts(view["text"])


def test_軽い12_nowで置いた時刻の前はfutureだけでなく添え書きを出す(acct2, capsys):
    from thth import cli
    _write(acct2["queue_dir"], "w6-01.md", by="2026-09-16")
    result = core.throw_once(ACCOUNT, bypass_pace=True, now=NOW)
    assert result.action == "none", result
    rej = [r for r in result.rejections if r["file"] == "w6-01.md"]
    assert rej and rej[0]["reason"] == "future" and "--now でも出しません" in rej[0]["note"], result.rejections
    assert "今すぐ出すなら" in rej[0]["note"] and "より良く" in rej[0]["note"]
    # 人向けの出力にも出る。
    rc = cli.main(["throw", ACCOUNT, "--now"])
    out = capsys.readouterr().out
    assert rc == 0 and "--now でも出しません" in out, out


# ================================================================== 軽い 13. 試験の無かった道

def test_軽い13_出す直前に出し切りを過ぎていたら出さず口座を止めない(acct2, monkeypatch):
    _write(acct2["queue_dir"], "w6-01.md", by="2026-09-09")
    files = _files(acct2["queue_dir"])
    autoset.maintain(ACCOUNT, _cfg(2), files, now=NOW)
    placed = jst.parse(autoset.load(ACCOUNT)["items"]["docs/sns/queue/w6-01.md"]["placed_at"])
    run_at = placed + datetime.timedelta(minutes=30)
    deadline = autoset.deadline_for(datetime.date(2026, 9, 9), _cfg(2))
    assert run_at < deadline  # select は出し切りの前に選ぶ
    # 選んでから出すまでの間に出し切りを過ぎた（返信を出していた・公開を待っていた）。
    monkeypatch.setattr(core, "_deadline_now", lambda now: deadline + datetime.timedelta(minutes=1))
    result = core.throw_once(ACCOUNT, now=run_at)
    assert result.error == autoset.DEADLINE_PASSED and result.action == core.NOT_AFTER_ACTION, result
    assert result.exit_code == 0
    assert queuefile.parse(os.path.join(acct2["queue_dir"], "w6-01.md")).front_matter["status"] == "approved"


def test_軽い13_next_jsonのpost_atは置いた時刻の出す目安(isolated_account_factory):
    from thth import accounts, post_jitter
    acct = isolated_account_factory(ACCOUNT, quiet_hours=["22:00", "06:00"], min_interval_hours=2,
                                    post_jitter_minutes=25, daily_max_posts=8, production=True)
    paths = [_write(acct["queue_dir"], f"w6-{i:02d}.md", by="2026-09-16") for i in range(1, 4)]
    cfg = accounts.load_account(ACCOUNT)
    autoset.maintain(ACCOUNT, cfg, _files(acct["queue_dir"]), now=NOW)
    rows = autoset.load(ACCOUNT)["items"]
    expect = min(post_jitter.due_at(path, jst.parse(rows[f"docs/sns/queue/{os.path.basename(path)}"]["placed_at"]),
                                    account_name=ACCOUNT, account_cfg=cfg,
                                    front_matter=queuefile.parse(path).front_matter) for path in paths)
    post_at, why = core.next_post_plan(ACCOUNT, cfg, now=NOW)
    assert (post_at, why) == (expect, "future")


# ================================================================== 軽い 9. ラッパの既定の main が残ったまま 2 つ目の括り

WRAPPER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "thth-remote")


@pytest.fixture
def ws_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("THTH_ROOT", str(root))
    monkeypatch.delenv("THTH_WS", raising=False)
    monkeypatch.delenv("THTH_WS_MAP", raising=False)
    return root


def test_軽い9_ラッパの既定のmainが残っていれば2つ目の括りを開かず前向きに断る(ws_root, monkeypatch, capsys):
    import json
    from thth import cli, refusal_catalog, ws_admin
    # repo の今のラッパ（6.2.0 は既定の main を残している）を見せる。
    monkeypatch.setenv("THTH_WRAPPER_PATH", WRAPPER)
    assert ws_admin.wrapper_keeps_default_main()
    rc = cli.main(["admin", "ws", "add", "garden", "--lead", "gamma", "--json"])
    got = json.loads(capsys.readouterr().out)
    assert rc == 2 and got["error"] == "wrapper_default_main", got
    assert "~/.local/bin/thth" in got["next"]
    entry = refusal_catalog.get("wrapper_default_main")
    assert entry and entry["why"] and entry["fix"] and entry["better"]
    # 何も書いていない（台帳もフォルダも）。
    assert not (ws_root / "ws" / "garden").exists()
    assert [r["workspace"] for r in ws_admin.list_rows()] == ["main"]
    # 印を外した写しなら通る。
    plain = ws_root / "thth-remote"
    with open(WRAPPER, encoding="utf-8") as fh:
        plain.write_text(fh.read().replace(ws_admin.WRAPPER_MARK, "WRAPPER_DEFAULT_MAIN_REMOVED"), encoding="utf-8")
    monkeypatch.setenv("THTH_WRAPPER_PATH", str(plain))
    rc = cli.main(["admin", "ws", "add", "garden", "--lead", "gamma", "--json"])
    capsys.readouterr()
    assert rc == 0 and (ws_root / "ws" / "garden").is_dir()


# ================================================================== 軽い 7・11（余力の分）

def test_軽い7_MCPの小さな形がautosetの行を落とさない():
    from thth import remote_reads
    row = {"account": ACCOUNT, "file": "w6-01.md", "publish_at": "2026-09-10T10:12:00+09:00", "status": "approved",
           "head": "本文", "autoset": {"from": None, "by": "2026-09-16", "placed_at": None, "projected": True,
                                         "replaced": 0}}
    out = remote_reads.compact_schedule([row, dict(row, file="fixed.md", autoset=None)])
    assert out["items"][0]["autoset"]["projected"] is True and "autoset" not in out["items"][1]


def test_軽い11_口座の回は原稿を置くのと選ぶのとで2回読まない(acct2, monkeypatch):
    _write(acct2["queue_dir"], "w6-01.md", by="2026-09-16")
    calls = []
    real = core.list_queue_files
    monkeypatch.setattr(core, "list_queue_files", lambda *a, **k: calls.append(1) or real(*a, **k))
    result = core.throw_once(ACCOUNT, now=NOW)
    assert result.action == "none"
    assert len(calls) == 1, calls
    # 置いてはいる（読んだ並びで maintain した）。
    assert autoset.load(ACCOUNT)["items"]
