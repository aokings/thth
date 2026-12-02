"""承認の画面（`mcp/ui/approvals.html`・`ui://thth/approvals`）の柵（設計_承認の画面_2026-11-29 §8・masaru 11/29 夜の 2 つの決め）。

- 会話の中の画面は CLI の手: 押した物は書く道具 4 本の 2 段を通る。画面だけの書く道や確認の値を作らない。
- 確定のカードは本文を省かず、宛先の口座 → 日時 → 原稿 → 本文 → digest の順。
- hub の番号が要る口座（require_gate）は承認の釦を押せず、なぜ・どうすれば・より良くするには を出す。
- 読むだけの接続（writes_not_allowed）を見たら書く釦を消し、許し直しの 1 行を出す。
- VM の側: approvals --json は require_gate を、approve の 1 段目は gate_required を言う。小さな形も落とさない。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from tests.conftest import init_git_pair, make_queue_text, run_thth

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "mcp", "ui", "approvals.html")
REL = "docs/sns/queue/a.md"


def _html():
    with open(HTML, encoding="utf-8") as f:
        return f.read()


def _fn(html, name):
    m = re.search(r"function " + name + r"\(.*?\n}\n", html, re.S)
    assert m, name
    return m.group(0)


def test_確定のカードは宛先と日時を本文より先に描き本文を省かない():
    card = _fn(_html(), "drawCard")
    order = [card.index("'" + k + "'") for k in ("宛先", "日時", "原稿", "本文", "digest")]
    assert order == sorted(order)
    assert "x.text)" in card and "x.text.slice" not in card and "substring" not in card  # 本文は全文
    assert "x.digest.slice(0,8)" in card


def test_2段目は1段目の答えの確認の値を写すだけ():
    html = _html()
    second = _fn(html, "second")
    assert "confirm:card.confirm" in second and "'thth_'+card.command" in second
    card = _fn(html, "cardFrom")
    assert "d.confirm" in card and "CONFIRM.test(d.confirm)" in card
    # 画面が確認の値を作る口が無い（乱数・hash を作らない）。
    assert "crypto" not in html and "Math.random" not in html


def test_hubの番号が要る口座は承認を押せず前向きに断る():
    html = _html()
    line = _fn(html, "gateLine")
    assert "require_gate" in line                         # なぜ
    assert "hub approve ask" in line and "--approval" in line  # どうすれば
    assert "番号の要らない口座にするかは持ち主が決めます" in line  # より良くするには
    draw = _fn(html, "draw")
    assert "first('approve',acct,file);},state.requireGate===true)" in draw  # 承認へ は押せない
    card = _fn(html, "cardFrom")
    assert "d.gate_required===true" in card and "ready:!gate" in card


def test_読むだけの接続を見たら書く釦を消す():
    html = _html()
    render = html[html.index("window.ththRender=function"):]
    assert "d.error==='writes_not_allowed'" in render and "state.readOnly=true" in render
    draw = _fn(html, "draw")
    assert "canWrite=!state.readOnly" in draw and draw.count("if(canWrite&&") == 2
    assert "持ち主が同意の頁で「読むだけ」を外して許し直してください" in html


def test_会話の中の画面はCLIの手の1行がある():
    assert "会話の中の画面は CLI の手です" in _html()
    with open(os.path.join(ROOT, "callback", "src", "mcp.js"), encoding="utf-8") as f:
        assert "会話の中の画面" not in f.read()  # 12/3 画面を外した


def test_画面が呼ぶのは目録の行動の道具だけ():
    with open(os.path.join(ROOT, "mcp", "ui", "catalog.json"), encoding="utf-8") as f:
        screen = next(s for s in json.load(f)["screens"] if s["id"] == "approvals")
    allowed = {a["calls"] for a in screen["actions"]}
    called = set(re.findall(r"ththBridge\.call\('([a-z_]+)',", _html()))
    called |= {"thth_" + c for c in ("approve", "hold", "revoke", "withdraw")}  # 'thth_'+command
    assert called <= allowed, called - allowed
    assert screen["remote_tools"] == [] and screen["remote_tools_off"] == ["thth_approvals", "thth_approve"]


# ---- VM の側 ----

def _gate_account(tmp_path, factory, require_gate):
    pair = init_git_pair(tmp_path, seed_content=make_queue_text({"status": "draft"}, body="## threads\n\n本文です。\n"))
    acct = factory(repo_dir=pair["work"], production=True, quiet_hours=None, min_interval_hours=0,
                   require_gate=require_gate)
    return acct, Path(pair["work"]) / REL


def test_approveの1段目はhubの番号が要るかを言う(tmp_path, isolated_account_factory):
    acct, path = _gate_account(tmp_path, isolated_account_factory, True)
    first = json.loads(run_thth(["approve", str(path), "--json"]).stdout)
    assert first["status"] == "confirm_required" and first["gate_required"] is True
    assert "require_gate" in first["gate_note"] and "1 本も承認していません" not in first["gate_note"]


def test_番号の要らない口座の1段目はgate_requiredがFalse(tmp_path, isolated_account_factory):
    acct, path = _gate_account(tmp_path, isolated_account_factory, False)
    first = json.loads(run_thth(["approve", str(path), "--json"]).stdout)
    assert first["gate_required"] is False and first["gate_note"] is None


def test_承認の台帳はrequire_gateを言い小さな形も残す(tmp_path, isolated_account_factory):
    from thth import remote_reads
    acct, path = _gate_account(tmp_path, isolated_account_factory, True)
    ledger = json.loads(run_thth(["approvals", acct["name"], "--json"]).stdout)
    assert ledger["require_gate"] is True
    rows = {**ledger, "items": [{"file": REL, "state": "approved", "at": "2026-11-29T10:00:00+09:00", "by": "x"}]}
    assert remote_reads.compact(rows, "approvals")["require_gate"] is True


def test_予約の一覧の小さな形は承認に要るpathを残す():
    from thth import remote_reads
    rows = [{"account": "a", "file": "a.md", "path": REL, "status": "draft", "publish_at": "2026-12-01T19:00:00+09:00"}]
    assert remote_reads.compact(rows, "schedule")["items"][0]["path"] == REL


# ---- 画面を node で動かす（監査 6.1.1 の軽い 9） ----

_DOM = r"""
const els={},calls=[],timers=[];
function node(){return {children:[],style:{},hidden:true,disabled:false,textContent:'',className:'',on:{},
  get firstChild(){return this.children[0]},removeChild(n){this.children=this.children.filter(x=>x!==n)},
  append(...n){this.children.push(...n)},appendChild(n){this.children.push(n)},addEventListener(k,f){this.on[k]=f},
  scrollWidth:1,getBoundingClientRect(){return {height:1}}}}
globalThis.window=globalThis;window.addEventListener=()=>{};window.parent={postMessage(){}};
globalThis.document={getElementById:k=>els[k]||(els[k]=node()),createElement:node,body:node(),documentElement:node()};
globalThis.setTimeout=f=>timers.push(f);
"""
_AFTER = r"""
ththBridge.call=(name,args)=>{calls.push(name);return new Promise(()=>{})};
const wrap=(output,more)=>({structuredContent:{command:'approve',workspace:'main',rc:0,output,...more}});
const rid=c=>c.repeat(43)+'~main',pend=c=>({structuredContent:{status:'pending',request_id:rid(c)}});
const CARD={status:'confirm_required',command:'approve',account:'acc',confirm:'a'.repeat(16),files:[{file:'q/a.md',text:'本文'}]};
const LEDGER={report_type:'approvals',account:'acc',items:[],holds:[]};
const msg=()=>els.message.textContent,btn=()=>els.confirm,press=k=>els[k].on.click();
"""


def _run_screen(body):
    import shutil
    import subprocess

    import pytest
    exe = shutil.which("node")
    if exe is None:
        pytest.skip("node が無い")
    script = re.search(r"<script>(.*?)</script>", _html(), re.S).group(1)
    got = subprocess.run([exe, "-e", _DOM + script + _AFTER + "const A=require('assert');" + body],
                         capture_output=True, text=True, timeout=30)
    assert got.returncode == 0, got.stderr


def test_待ちの回数は頼みごとに数え前の頼みを持ち越さない():
    _run_screen("""
for(let i=0;i<6;i++)ththRender(pend('a'));
A.equal(timers.length,6);ththRender(pend('a'));
A.equal(timers.length,6);A.match(msg(),/答えがまだ来ません/);
ththRender(pend('b'));A.equal(timers.length,7);A.match(msg(),/待っています/);
""")


def test_確定を送ったあとは一覧が読み直されても釦が押せない():
    _run_screen("""
ththRender(wrap(LEDGER));ththRender(wrap(CARD));A.equal(btn().disabled,false);
press('confirm');ththRender(pend('a'));ththRender(wrap(LEDGER));
A.equal(btn().disabled,true);press('confirm');
A.equal(calls.filter(c=>c==='thth_approve').length,1);
first('approve','acc','q/b.md');A.equal(calls.filter(c=>c==='thth_approve').length,1);
press('cancel');A.doesNotMatch(msg(),/何もしていません/);
""")


def test_2段目の答えが来ないときは済んだか分からないと言う():
    _run_screen("""
ththRender(wrap(LEDGER));ththRender(wrap(CARD));press('confirm');
for(let i=0;i<7;i++)ththRender(pend('a'));
A.match(msg(),/確定を送りましたが/);A.equal(btn().disabled,true);
ththRender({isError:true,structuredContent:{error:'not_found'}});A.match(msg(),/確定を送りましたが/);
""")


def test_2段目の断りは理由を出しカードを閉じる():
    _run_screen("""
for(const [out,more,want] of [['',{stderr:'本文が変わった'},/本文が変わった/],[{refused:[{file:'q/a.md',reason:'型が違う'}]},{},/q\\/a.md: 型が違う/],[{},{},/理由は返りませんでした/]]){
ththRender(wrap(LEDGER));ththRender(wrap(CARD));press('confirm');
ththRender({isError:true,...wrap(out,{rc:1,...more})});
A.match(msg(),want);A.equal(els.card.hidden,true);}
""")
