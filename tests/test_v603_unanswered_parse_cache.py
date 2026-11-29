"""6.0.3（受入 6.0.2）: 返していない返信の数えで、同じ予定の書を口座の数だけ読み直さない。

kopicha の morning で `unanswered._relations` が 98 回呼ばれ、書の読みが 13 万回・43 秒だった。
柵: 同じ書（場所・inode・大きさ・更新の ns が同じ）は 1 度だけ読む。書き換えたら読み直す。
"""
from __future__ import annotations

import os

from thth import queuefile, unanswered


def _write(path, status="posted", post_id="1"):
    path.write_text(f"---\naccount: a\nstatus: {status}\npost_id: '{post_id}'\nposted_at: '2026-11-29T10:00:00+09:00'\n"
                    "reply_to: null\n---\n\n## threads\n\n本文\n", encoding="utf-8")


def test_同じ書は1度だけ読み_書き換えたら読み直す(tmp_path, monkeypatch):
    unanswered._PARSED.clear()
    calls = []
    real = queuefile.parse_text
    monkeypatch.setattr(queuefile, "parse_text", lambda text, where: calls.append(where) or real(text, where))
    path = tmp_path / "a.md"
    _write(path)
    first = unanswered._parsed(path)
    for _ in range(5):
        assert unanswered._parsed(path) is first
    assert len(calls) == 1
    _write(path, post_id="22")                                # 大きさが変わる
    os.utime(path, ns=(1, 1))                                 # 更新の時刻も変わる
    kind, value = unanswered._parsed(path)
    assert kind == "queue" and len(calls) == 2
    assert "22" in str(value.front_matter.get("post_id"))


def test_控えは上限で空にする(tmp_path, monkeypatch):
    unanswered._PARSED.clear()
    monkeypatch.setattr(unanswered, "_PARSED_MAX", 3)
    for i in range(5):
        p = tmp_path / f"{i}.md"
        _write(p, post_id=str(i))
        unanswered._parsed(p)
    assert len(unanswered._PARSED) <= 3
