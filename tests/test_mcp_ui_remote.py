"""画面をリモート MCP（thth.me/mcp）に載せる部品の柵（段取り 11/30）。

- `callback/src/mcp-ui.js` は `tools/render_mcp_ui.py` が mcp/ui の表と HTML から作る生成物。1 字でもずれたら赤。
- 12/3 から画面は 1 枚も載せない（`remote_tools` は空・外した名は `remote_tools_off`）。
- 画面はリモートの包み（{command, rc, output, workspace}）を開き、pending は thth_result で待ち、下見の道具の無いリモートでは「開く」を出さない。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "tools", "render_mcp_ui.py")


def _render():
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    try:
        import render_mcp_ui
        return render_mcp_ui.render()
    finally:
        sys.path.pop(0)


def test_生成物が表とHTMLに合う():
    r = subprocess.run([sys.executable, TOOL, "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_画面は1枚も載せない_外した名は戻せるように残す():
    text = _render()
    body = json.loads(text.split("export default ", 1)[1].rstrip().rstrip(";"))
    assert body["screens"] == []
    with open(os.path.join(ROOT, "mcp", "ui", "catalog.json"), encoding="utf-8") as f:
        off = [(s["id"], s["remote_tools_off"]) for s in json.load(f)["screens"] if s.get("remote_tools_off")]
    assert off == [
        ("queue", ["thth_board"]), ("numbers", ["thth_analytics_report", "thth_morning"]),
        ("approvals", ["thth_approvals", "thth_approve"])]
    assert body["mimeType"] == "text/html;profile=mcp-app"


def test_画面はリモートの包みとpendingを扱う():
    with open(os.path.join(ROOT, "mcp", "ui", "queue.html"), encoding="utf-8") as f:
        html = f.read()
    assert "ththBridge.call('thth_result'" in html
    assert "sc.status==='pending'" in html
    assert "!remote&&" in html  # リモートでは下見の「開く」を出さない
    assert "waits>=6" in html  # 待つのは 6 回まで


def test_remote_toolsはリモートの読む道具だけ_書く道具は承認の画面のthth_approveだけ():
    """画面を付けるのは、リモートにある・書かない道具だけ。例外は承認の画面の thth_approve（1 段目の答えを確定のカードに
    描く・masaru 11/29 夜「内でいいよ」・設計_承認の画面 §9）。"""
    with open(os.path.join(ROOT, "mcp", "ui", "catalog.json"), encoding="utf-8") as f:
        catalog = json.load(f)
    with open(os.path.join(ROOT, "callback", "src", "mcp-tools.js"), encoding="utf-8") as f:
        tools = json.loads(f.read().split("export default ", 1)[1].rstrip().rstrip(";"))["tools"]
    reads = {t["name"] for t in tools if t["writes"] is False}
    writes = {t["name"] for t in tools if t["writes"] is True}
    for screen in catalog["screens"]:
        for name in (screen.get("remote_tools") or []) + (screen.get("remote_tools_off") or []):
            if (screen["id"], name) == ("approvals", "thth_approve"):
                assert name in writes
                continue
            assert name in reads, (screen["id"], name)


def test_数字の画面はリモートの包みとpendingと期間の釦を扱う():
    with open(os.path.join(ROOT, "mcp", "ui", "numbers.html"), encoding="utf-8") as f:
        html = f.read()
    assert "ththBridge.call('thth_result'" in html
    assert "sc.status==='pending'" in html and "waits>=6" in html
    # リモートの数字の報告は project と文字の日数で呼ぶ（callback/src/mcp-tools.js の inputSchema）。
    assert "['thth_analytics_report',args]" in html and "window_days:String(day)" in html
    # 口座が的の朝の一枚（target_kind account）では期間の釦を出さない（リモートの報告に口座の引数は無い）。
    assert "d.target_kind==='project'?d.target:null" in html
