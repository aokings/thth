"""予約投稿の時刻の揺らぎ（12/1 masaru「定時配信してる投稿は、時間を散らすようにしませんか？」）。

12/1 染めと化学の Threads で 2 本がスパムとして消された（予約が毎回 :38 に出ていた）。口座の台帳の
`post_jitter_minutes` を置くと、原稿ごとに −N〜+N 分ずらした「出す目安」で「9. publish_at が未来」を判定する。

- 同じ原稿は同じずれ・口座が違えば違う・幅の中に収まる
- 夜へ押し出さない（逆向きにする・それでも夜ならずらさない）・夜に予約された物は動かさない
- はてなと burst の順番待ちは揺らさない・0／無いなら今と同じ
- 目安が未来なら出さず過ぎたら出す。`stale` と `not_after` は publish_at のまま。承認の照合に触れない
- 返信は根が出るまで待つ（reply_to_file の待ちが効く）
- `thth account set` で置け、範囲外は断る。quiet_hours も置ける
"""
from __future__ import annotations

import datetime
import json
import os

import pytest

from tests.conftest import make_queue_text, parse_verified, write_queue_file
from thth import account_settings, accounts, cli, post_jitter, queuefile
from thth import select as select_mod

ACCOUNT = "nigamilab-threads"
PUBLISH = "2026-12-01T10:30:00+09:00"
PUBLISH_AT = datetime.datetime.fromisoformat(PUBLISH)
CFG = {"media": "threads", "quiet_hours": ["22:00", "06:00"], "min_interval_hours": 0,
       "stale_days": 7, "hashtags": False, "post_jitter_minutes": 30}


def _write(dir_path, name, text):
    path = os.path.join(str(dir_path), name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _qf(tmp_path, name, fm=None, body=None):
    text = make_queue_text({"publish_at": PUBLISH, **(fm or {})},
                           body=body or f"## threads\n\n{name} の本文\n")
    return parse_verified(_write(tmp_path, name, text))


def _select(files, now, cfg=CFG, **kwargs):
    return select_mod.select_one(files, account_name=ACCOUNT, account_cfg=cfg, now=now,
                                 last_post_at=None, recent_texts=set(), **kwargs)


def _name_with(predicate, account=ACCOUNT, width=30):
    for i in range(1000):
        name = f"p{i:03d}.md"
        if predicate(post_jitter.offset_minutes(name, account, width)):
            return name
    raise AssertionError("見つからない")


# ------------------------------------------------------------------ ずれの決まり方

def test_同じ原稿は同じずれ_口座が違えば違う_幅の中():
    first = post_jitter.offset_minutes("a.md", ACCOUNT, 30)
    assert all(post_jitter.offset_minutes("a.md", ACCOUNT, 30) == first for _ in range(5))
    names = [f"x{i}.md" for i in range(200)]
    here = [post_jitter.offset_minutes(n, ACCOUNT, 30) for n in names]
    there = [post_jitter.offset_minutes(n, "nigamilab-bluesky", 30) for n in names]
    assert here != there
    assert all(-30 <= v <= 30 for v in here + there)
    assert min(here) < 0 < max(here)          # 前にずらすのも込み
    assert len(set(here)) > 30                # 散っている
    assert all(-5 <= post_jitter.offset_minutes(n, ACCOUNT, 5) <= 5 for n in names)


def test_目安は名前の基底名で決まりpublish_atを書き換えない():
    a = post_jitter.estimate("/repo/queue/a.md", PUBLISH_AT, account_name=ACCOUNT, account_cfg=CFG)
    b = post_jitter.estimate("/elsewhere/a.md", PUBLISH_AT, account_name=ACCOUNT, account_cfg=CFG)
    assert a == b
    assert a - PUBLISH_AT == datetime.timedelta(minutes=post_jitter.offset_minutes("a.md", ACCOUNT, 30))


def test_幅が0か無いなら今と同じ():
    for cfg in (dict(CFG, post_jitter_minutes=0), {k: v for k, v in CFG.items() if k != "post_jitter_minutes"}):
        assert post_jitter.estimate("a.md", PUBLISH_AT, account_name=ACCOUNT, account_cfg=cfg) == PUBLISH_AT


# ------------------------------------------------------------------ 夜

def test_夜へ押し出すなら向きを逆にする():
    at = datetime.datetime.fromisoformat("2026-12-01T21:50:00+09:00")
    name = _name_with(lambda v: v > 15)       # 前へずらすと 22:00 を越える
    got = post_jitter.estimate(name, at, account_name=ACCOUNT, account_cfg=CFG)
    assert got < at and not select_mod.in_quiet_hours(got, CFG["quiet_hours"])
    morning = datetime.datetime.fromisoformat("2026-12-01T06:05:00+09:00")
    name = _name_with(lambda v: v < -10)
    got = post_jitter.estimate(name, morning, account_name=ACCOUNT, account_cfg=CFG)
    assert got > morning


def test_両向きとも夜ならずらさない():
    cfg = dict(CFG, quiet_hours=["10:45", "10:15"])   # 10:15〜10:45 だけが昼
    name = _name_with(lambda v: abs(v) > 20)
    assert post_jitter.estimate(name, PUBLISH_AT, account_name=ACCOUNT, account_cfg=cfg) == PUBLISH_AT


def test_夜に予約された物は動かさない():
    night = datetime.datetime.fromisoformat("2026-12-01T23:30:00+09:00")
    for i in range(50):
        assert post_jitter.estimate(f"n{i}.md", night, account_name=ACCOUNT, account_cfg=CFG) == night


def test_quiet_hoursの無い口座は22時から6時へ押し出さない():
    cfg = dict(CFG, quiet_hours=None)
    at = datetime.datetime.fromisoformat("2026-12-01T21:50:00+09:00")
    name = _name_with(lambda v: v > 15)
    got = post_jitter.estimate(name, at, account_name=ACCOUNT, account_cfg=cfg)
    assert got < at
    late = datetime.datetime.fromisoformat("2026-12-01T23:00:00+09:00")
    assert post_jitter.estimate(name, late, account_name=ACCOUNT, account_cfg=cfg) == late


# ------------------------------------------------------------------ 揺らさない物

def test_はてなとburstの順番待ちは揺らさない():
    hatena = dict(CFG, media="hatenablog", principal="p", blog_id="b.hatenablog.com")
    name = _name_with(lambda v: v != 0)
    assert post_jitter.estimate(name, PUBLISH_AT, account_name=ACCOUNT, account_cfg=hatena) == PUBLISH_AT
    assert post_jitter.estimate(name, PUBLISH_AT, account_name=ACCOUNT, account_cfg=CFG,
                                front_matter={"queued_for": "burst"}) == PUBLISH_AT


def test_はてなの関門は目安でなくpublish_atで見る():
    hatena = dict(CFG, media="hatenablog", principal="p", blog_id="b.hatenablog.com")
    name = _name_with(lambda v: v > 5)
    qf = queuefile.parse_text(make_queue_text({"publish_at": PUBLISH}), "/x/" + name)
    result = select_mod._apply_timing_gate(
        [(qf, PUBLISH_AT, None, None)], rejections=[], type_mismatch=[], needs_review=[],
        account_cfg=hatena, now=PUBLISH_AT + datetime.timedelta(minutes=1), last_post_at=None,
        bypass_pace=False, account_name=ACCOUNT)
    assert result.chosen is qf


# ------------------------------------------------------------------ select の関門

def test_目安が未来なら出さず過ぎたら出す(tmp_path):
    name = _name_with(lambda v: v >= 10)
    qf = _qf(tmp_path, name)
    due = PUBLISH_AT + datetime.timedelta(minutes=post_jitter.offset_minutes(name, ACCOUNT, 30))
    before = _select([qf], now=due - datetime.timedelta(minutes=1))
    assert before.chosen is None
    assert [r.reason for r in before.rejections] == ["future"]
    assert qf.path not in before.needs_review
    # 6.2.0: 目安には原稿ごとの秒が付く（分は変えない・`post_jitter.second_of`）。
    sec = datetime.timedelta(seconds=post_jitter.second_of(name, ACCOUNT))
    assert _select([qf], now=due + sec).chosen is qf
    # 揺らさない口座なら publish_at の分で出る（秒だけ足す）
    assert _select([qf], now=PUBLISH_AT + sec, cfg=dict(CFG, post_jitter_minutes=0)).chosen is qf
    # --now（bypass_pace）は揺らしも外す
    assert _select([qf], now=PUBLISH_AT, bypass_pace=True).chosen is qf


def test_前へずれた原稿はpublish_atより前に出る_承認の照合は通る(tmp_path):
    name = _name_with(lambda v: v <= -10)
    qf = _qf(tmp_path, name)
    result = _select([qf], now=PUBLISH_AT - datetime.timedelta(minutes=5))
    assert result.chosen is qf             # approval_stale にならない（publish_at・本文は触らない）
    assert qf.front_matter["publish_at"] == PUBLISH


def test_staleはpublish_atで数える(tmp_path):
    name = _name_with(lambda v: v <= -10)
    qf = _qf(tmp_path, name)
    just_over = PUBLISH_AT + datetime.timedelta(days=7, seconds=1)
    result = _select([qf], now=just_over)
    assert [r.reason for r in result.rejections] == ["stale"]


def test_返信は根が出るまで待つ(tmp_path):
    # 返信の目安が根の目安より前でも、reply_to_file の待ち（根の post_id が無い）で出ない。
    root = _name_with(lambda v: v >= 20)
    reply = _name_with(lambda v: v <= -20)
    root_qf = _qf(tmp_path, root)
    reply_qf = _qf(tmp_path, reply, {"reply_to_file": root})
    now = PUBLISH_AT                         # 返信の目安は過ぎ、根の目安はまだ
    result = _select([root_qf, reply_qf], now=now)
    assert result.chosen is None
    reasons = {os.path.basename(r.file): r.reason for r in result.rejections}
    assert reasons[root] == "future"
    assert reasons[reply].startswith("reply_to_unresolved") and root in reasons[reply]


def test_最短間隔の関門はそのまま効く(tmp_path):
    name = _name_with(lambda v: v <= -10)
    qf = _qf(tmp_path, name)
    cfg = dict(CFG, min_interval_hours=2)
    result = select_mod.select_one([qf], account_name=ACCOUNT, account_cfg=cfg, now=PUBLISH_AT,
                                   last_post_at=PUBLISH_AT - datetime.timedelta(hours=1),
                                   recent_texts=set())
    assert result.chosen is None
    assert [r.reason for r in result.rejections] == ["min_interval"]


# ------------------------------------------------------------------ account set

def _ledger(account):
    with open(os.path.join(account["accounts_dir"], account["name"] + ".json"), encoding="utf-8") as f:
        return json.load(f)


def test_account_setで幅を置けて範囲外は断る(capsys, isolated_account_factory):
    account = isolated_account_factory()
    name = account["name"]
    assert cli.main(["account", "set", name, "post_jitter_minutes", "15", "--by", "t"]) == 0
    assert _ledger(account)["post_jitter_minutes"] == 15
    capsys.readouterr()
    assert cli.main(["account", "status", name]) == 0
    assert "±15 分" in capsys.readouterr().out
    before = _ledger(account)
    for bad in ("61", "-1", "1.5", "abc", "true"):
        capsys.readouterr()
        rc = cli.main(["account", "set", name, "post_jitter_minutes", bad, "--by", "t"])
        out, err = capsys.readouterr()
        assert rc != 0 and "invalid_post_jitter" in out + err, bad
        assert "0〜60" in out + err
    assert _ledger(account) == before
    assert cli.main(["account", "set", name, "post_jitter_minutes", "0", "--by", "t"]) == 0
    assert "post_jitter_minutes" not in _ledger(account)
    assert "post_jitter_minutes" not in account_settings.KEYS   # MCP の設定の道からは変えない


def test_account_setでquiet_hoursを置ける(capsys, isolated_account_factory):
    account = isolated_account_factory()
    name = account["name"]
    assert cli.main(["account", "set", name, "quiet_hours", "23:00,07:00", "--by", "t"]) == 0
    assert _ledger(account)["quiet_hours"] == ["23:00", "07:00"]
    assert cli.main(["account", "set", name, "quiet_hours", "22:00", "06:30", "--by", "t"]) == 0
    assert _ledger(account)["quiet_hours"] == ["22:00", "06:30"]
    before = _ledger(account)
    for bad in ("25:00,06:00", "22:00", "22:00,22:00", "夜"):
        capsys.readouterr()
        rc = cli.main(["account", "set", name, "quiet_hours", bad, "--by", "t"])
        out, err = capsys.readouterr()
        assert rc != 0 and "invalid_quiet_hours" in out + err, bad
    assert _ledger(account) == before
    assert cli.main(["account", "set", name, "quiet_hours", "-", "--by", "t"]) == 0
    assert _ledger(account)["quiet_hours"] is None


def test_台帳の幅が範囲外なら読み込みで断る(isolated_account_factory):
    from thth import accounts as accounts_mod
    account = isolated_account_factory()
    path = os.path.join(account["accounts_dir"], account["name"] + ".json")
    raw = _ledger(account)
    raw["post_jitter_minutes"] = 90
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f)
    try:
        accounts_mod.load_account(account["name"])
    except accounts_mod.AccountError as exc:
        assert "invalid_post_jitter" in str(exc)
    else:
        raise AssertionError("断らなかった")


# ------------------------------------------------------------------ thth schedule

def test_scheduleに出す目安が出る_同じなら出ない(tmp_path, capsys):
    from thth import report as report_mod
    moved = _name_with(lambda v: v >= 10)
    qf = _qf(tmp_path, moved)
    estimate = report_mod._post_at_estimate(qf, PUBLISH_AT, ACCOUNT, CFG)
    offset = post_jitter.offset_minutes(moved, ACCOUNT, 30)
    assert estimate == (PUBLISH_AT + datetime.timedelta(minutes=offset)).isoformat()
    assert report_mod._post_at_estimate(qf, PUBLISH_AT, ACCOUNT, dict(CFG, post_jitter_minutes=0)) is None
    row = {"account": ACCOUNT, "file": moved, "publish_at": PUBLISH, "status": "approved", "topic": None,
           "past": False, "head": "本文", "post_at_estimate": estimate}
    cli.show_schedule([row, dict(row, file="b.md", post_at_estimate=None)])
    lines = capsys.readouterr().out.splitlines()
    assert f"[目安 {estimate[11:16]}]" in lines[0]
    assert "目安" not in lines[1]
    from thth import remote_reads
    assert "post_at_estimate" in remote_reads.SCHEDULE_KEYS


# ------------------------------------------------------------------ 監査 6.1.1 の危ない 1・2 と軽い 1

def _qf_extra(tmp_path, name, extra):
    """`make_queue_text` が書かない欄（`held_minutes`・`not_after`）を front matter の末尾に足す。"""
    text = make_queue_text({"publish_at": PUBLISH}, body=f"## threads\n\n{name} の本文\n")
    head, sep, rest = text.partition("\n---\n")
    lines = "".join(f"\n{k}: {v}" for k, v in extra.items())
    return parse_verified(_write(tmp_path, name, head + lines + sep + rest))


def test_猶予つきの今すぐは揺らさず猶予の前に出ない(tmp_path):
    """危ない 1: `held_minutes` の原稿が負のずれで猶予の前に選ばれ、持ち主が取り消せる時間が消えた。"""
    name = _name_with(lambda v: v < -10)
    assert not post_jitter.applies({"held_minutes": "10"}, CFG)
    qf = _qf_extra(tmp_path, name, {"held_minutes": 10})
    assert qf.front_matter.get("held_minutes") is not None
    before = _select([qf], PUBLISH_AT - datetime.timedelta(minutes=5))
    assert before.chosen is None
    assert _select([qf], PUBLISH_AT).chosen is not None


def test_出さない期限のある原稿は揺らさず期限の前に出る(tmp_path):
    """危ない 2: `not_after` が近いと、正のずれで一度も出ないまま期限が来た。"""
    name = _name_with(lambda v: v > 20)
    assert not post_jitter.applies({"not_after": "2026-12-01T10:50:00+09:00"}, CFG)
    # not_after は承認の指紋に入るので、ここでは目安だけを見る（選ぶ所は目安で「未来か」を決める）。
    fm = {"not_after": "2026-12-01T10:50:00+09:00"}
    assert post_jitter.estimate(name, PUBLISH_AT, account_name=ACCOUNT, account_cfg=CFG, front_matter=fm) == PUBLISH_AT


def test_夜の始まりの直前へずらさない():
    """軽い 1: 21:58 の目安は 22:08 の回で夜に当たり翌朝に回るので、そこへはずらさない。"""
    at = datetime.datetime.fromisoformat("2026-12-01T21:35:00+09:00")
    for name in (f"p{i:03d}.md" for i in range(300)):
        got = post_jitter.estimate(name, at, account_name=ACCOUNT, account_cfg=CFG)
        assert not select_mod.in_quiet_hours(got + post_jitter.TIMER_STEP, CFG["quiet_hours"]), name


# ------------------------------------------------------------------ 監査 6.1.1 の軽い 7・8

WIDE = {**CFG, "post_jitter_minutes": 60}


def test_時刻超過は揺らぎの目安から数える(isolated_account_factory):
    from thth import morning, operations_handoff, report
    account = isolated_account_factory(production=True, quiet_hours=["22:00", "06:00"], min_interval_hours=0,
                                       post_jitter_minutes=60)
    name = _name_with(lambda m: m == 60, account=account["name"], width=60)
    write_queue_file(account["queue_dir"], name, fm_overrides={"account": account["name"], "status": "approved",
                                                               "publish_at": PUBLISH})
    for minutes, late in ((63, False), (119, False), (122, True)):
        now = PUBLISH_AT + datetime.timedelta(minutes=minutes)
        row = next(r for r in report.board_summary(now=now)["accounts"] if r["account"] == account["name"])
        assert bool([x for x in row["needs_review"] if x["file"] == name]) is late, minutes
        assert morning._overdue_rows(account["name"], now)["n"] == int(late), minutes
        got = operations_handoff._account(account["name"], accounts.load_account(account["name"]), now)
        assert got["queue"]["counts"]["overdue"] == int(late), minutes


@pytest.mark.parametrize("offset,minutes,want", [
    (60, 30, "承認してもすぐには出ません"), (60, 61, "承認するとすぐ出ます"),
    (-60, -30, "承認するとすぐ出ます"), (-60, -61, None)])
def test_承認の1段目の注意は揺らぎの目安を見る(monkeypatch, offset, minutes, want):
    monkeypatch.setattr(cli.jst, "now_jst", lambda: PUBLISH_AT + datetime.timedelta(minutes=minutes))
    name = _name_with(lambda m: m == offset, width=60)
    fm = {"publish_at": PUBLISH, "account": ACCOUNT}
    got = cli._late_warning(fm, WIDE, path="/q/" + name)
    assert (got is None) if want is None else want in got
    if (offset, minutes) == (60, 30):
        assert "2026-12-01 11:30" in got
    # 揺らさない原稿（出さない期限つき）は予定時刻のまま。
    plain = cli._late_warning({**fm, "not_after": "2026-12-05T10:30:00+09:00"}, WIDE, path="/q/" + name)
    assert ("承認するとすぐ出ます" in (plain or "")) is (minutes > 0)


def test_予定時刻の前の告知は記事がまだならすぐ出ますと言わない(monkeypatch):
    monkeypatch.setattr(cli.jst, "now_jst", lambda: PUBLISH_AT - datetime.timedelta(minutes=30))
    name = _name_with(lambda m: m == -60, width=60)
    fm = {"publish_at": PUBLISH, "account": ACCOUNT}
    assert cli._late_warning(fm, WIDE, {"url": None, "line": "記事を待つ"}, path="/q/" + name) is None


def test_承認の1段目の準備は原稿の名で目安を出す(isolated_account_factory, monkeypatch):
    account = isolated_account_factory(post_jitter_minutes=60)
    monkeypatch.setattr(cli.jst, "now_jst", lambda: PUBLISH_AT + datetime.timedelta(minutes=30))
    name = _name_with(lambda m: m == 60, account=account["name"], width=60)
    path = write_queue_file(account["queue_dir"], name, fm_overrides={
        "account": account["name"], "status": "draft", "approved_sha": None, "publish_at": PUBLISH})
    one, problem = cli._prepare_one(path)
    assert problem is None and "承認してもすぐには出ません" in one["warning"] and "11:30" in one["warning"]
