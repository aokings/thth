"""UTF-8 でない原稿が queue に 1 本あっても口座を止めない（6.3.0 のあとの監査の重い 1 と、軽い 2 つ・12/3）。"""
from __future__ import annotations

import datetime
import json
import os

import pytest

from tests.conftest import commit_and_push_path, run_thth, write_queue_file
from tests.test_retract_restored import (  # noqa: F401 — _no_delete は autouse の fixture
    MARKED, _args as _rargs, _digest, _no_delete, _state)
from tests.test_stop_preview import _args, _draft
from tests.test_v21b_approved_writes import ACCOUNT as RETRACT_ACCOUNT
from tests.test_v21b_approved_writes import _account_with_token, _posted_queue, _sent_record
from tests.test_v620_autoset import acct  # noqa: F401 — fixture
from tests import test_v620_autoset as ta
from tests.test_v620_backlog import NOW, _Media, _place, _place_bundle, _throw
from thth import (accounts, approval, autoset, bundle, core, jst, lint, measured, operations_handoff, queuefile,
                  queue_unreadable, recent_gone, report, retract_cli, select, sent as sent_mod, stop_preview, tags, threadthrow,
                  unanswered, writeback)

BAD = "---\nthth: 1\naccount: {account}\nstatus: approved\napproved_sha: x\npublish_at: 2026-09-09T09:00:00+09:00\n---\n\n## threads\n\n読めない本文\n"


def _bad(account, name="0-bad.md", hint=None):
    path = os.path.join(account["queue_dir"], name)
    os.makedirs(account["queue_dir"], exist_ok=True)
    with open(path, "wb") as f:
        f.write(BAD.format(account=hint or account["name"]).encode("cp932"))
    commit_and_push_path(path, message=f"bad: {name}")
    return path


def _break(path, encoding="cp932"):
    """読めていた原稿を、同じ中身のまま UTF-8 でない符号で保存し直す。"""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    with open(path, "wb") as f:
        f.write(text.encode(encoding, errors="replace"))
    commit_and_push_path(path, message="break")


def _positive(text):
    return all(word in text for word in ("UTF-8", "なぜ:", "通すには:", "もっと良く:"))


@pytest.fixture
def account(isolated_account_factory):
    return isolated_account_factory(production=True, min_interval_hours=0, quiet_hours=None)


def _row(account, now=NOW):
    return next(r for r in report.board_summary(now=now)["accounts"] if r["account"] == account["name"])


# ---- 公開は進み、読めない 1 本は出ない ----

def test_読めない1本は出さずほかの原稿は1度だけ出る(account):
    _bad(account)
    good = _place(account, "a.md")
    media = _Media()
    _throw(account, media, NOW)
    _throw(account, media, NOW + datetime.timedelta(hours=1))
    assert [text for text, _r in media.calls] == ["a.md の本文です。"]
    assert queuefile.parse(good).front_matter["status"] == "posted"


def test_読めない束も出さずほかの束は進む(account):
    broken = _place_bundle(account, "0-thread.md")
    _break(broken)
    cfg = accounts.load_account(account["name"])
    tree = writeback.upstream_sha(cfg["repo_dir"])
    assert threadthrow.due_bundles(cfg, now=NOW, tree_sha=tree) == []
    assert threadthrow.pending_bundles(cfg, tree_sha=tree) == []
    _place_bundle(account, "thread.md")
    media = _Media()
    _throw(account, media, NOW)
    assert media.calls and media.calls[0][0] == "束の 1 段目です。"
    assert len([c for c in media.calls if c[0] == "束の 1 段目です。"]) == 1


def test_進みかけの束が読めなくなれば次の段を出さない(account):
    path = _place_bundle(account)
    _break(path)
    cfg = accounts.load_account(account["name"])
    media = _Media()
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(cfg["repo_dir"]))
    got = threadthrow._locked_step(account["name"], cfg, rel, cfg["repo_dir"], accounts.state_dir_for(account["name"]),
                                   adapter_factory=lambda *_: media, now=NOW, log=lambda *_: None, production=True)
    assert "not_utf8" in repr(got) and "skipped" in repr(got) and media.calls == []


def test_読めない原稿を返信先にする原稿は待ったまま出ない(account):
    _bad(account, "0-root.md")
    reply = _place(account, "b.md", reply_to_file="0-root.md")
    media = _Media()
    _throw(account, media, NOW)
    assert media.calls == [] and queuefile.parse(reply).front_matter["status"] == "approved"


def test_出たあとに読めなくなった返信先にも返信を出さない(account):
    root = _place(account, "0-root.md")
    media = _Media()
    _throw(account, media, NOW)
    _break(root)
    _place(account, "b.md", reply_to_file="0-root.md")
    _throw(account, media, NOW + datetime.timedelta(hours=1))
    assert len(media.calls) == 1


def test_出たあとに読めなくなっても同じ本文を2度出さない(account):
    first = _place(account, "a.md")
    media = _Media()
    _throw(account, media, NOW)
    assert len(media.calls) == 1
    _break(first)
    path = write_queue_file(account["queue_dir"], "b.md", body="## threads\n\na.md の本文です。\n", fm_overrides={
        "account": account["name"], "publish_at": jst.iso(NOW - datetime.timedelta(minutes=5)), "status": "approved"})
    _throw(account, media, NOW + datetime.timedelta(hours=1))
    assert len(media.calls) == 1 and queuefile.parse(path).front_matter["status"] == "approved"


def test_出たあとに読めなくなっても最短の間隔を縮めない(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=3, quiet_hours=None)
    first = _place(account, "a.md")
    media = _Media()
    _throw(account, media, NOW)
    _break(first)
    _place(account, "b.md")
    _throw(account, media, NOW + datetime.timedelta(hours=1))
    assert len(media.calls) == 1
    _throw(account, media, NOW + datetime.timedelta(hours=4))
    assert len(media.calls) == 2


def test_直して保存し直せば読める(account):
    path = _bad(account)
    cfg = accounts.load_account(account["name"])
    with open(path, "wb") as f:
        f.write(BAD.format(account=account["name"]).encode("utf-8"))
    commit_and_push_path(path, message="fix")
    (qf,) = core.list_queue_files(cfg, tree_sha=writeback.upstream_sha(cfg["repo_dir"]))
    assert not queuefile.is_not_utf8(qf) and qf.verified
    assert queue_unreadable.stuck_row(account["name"], [qf]) is None


def test_読めない原稿の頭は空のまま(account):
    path = _bad(account)
    with open(path, "rb") as f:
        qf = queuefile.parse_bytes(f.read(), path)
    assert qf.malformed and qf.front_matter == {} and qf.body == "" and _positive(qf.parse_error)
    assert bundle.readable_from_queuefile(qf) is None


# ---- 見る側（board・schedule・remote board・lint・申し送り・つなぎの読み） ----

def test_boardは名指しの黄色を1行出し時刻は動かない(account):
    os.utime(_bad(account), (1_700_000_000, 1_700_000_000))
    _place(account, "a.md")
    row = _row(account)
    stuck = row["stuck"]
    assert stuck["code"] == "draft_not_utf8" and stuck["level"] == "yellow" and "0-bad.md" in stuck["what"]
    path = os.path.join(account["queue_dir"], "0-bad.md")
    assert stuck["since"] == jst.iso(datetime.datetime.fromtimestamp(os.stat(path).st_mtime, tz=jst.JST))
    assert all(stuck[k] for k in ("what", "fix", "better", "since"))
    assert row["approved_waiting"] == 1 and row["type_mismatch"] == 1
    assert _row(account, now=NOW + datetime.timedelta(hours=2))["stuck"] == stuck


def test_読めない原稿が無ければboardは今までどおり(account):
    _place(account, "a.md")
    assert _row(account)["stuck"] is None


def test_知っている別の口座の原稿なら知らせない(isolated_account_factory):
    account = isolated_account_factory("kopicha", production=True)
    isolated_account_factory("nigamilab-threads", production=True)
    path = _bad(account, hint="nigamilab-threads")
    cfg = accounts.load_account("kopicha")
    files = core.list_queue_files(cfg, tree_sha=None)
    assert [qf.path for qf in files] == [path]
    assert queue_unreadable.stuck_row("kopicha", files) is None
    assert queue_unreadable.stuck_row("nigamilab-threads", files)["code"] == "draft_not_utf8"


def test_scheduleと命令は落ちない(account):
    path = _bad(account)
    _place(account, "a.md", minutes_ago=-60)
    rows = report.schedule(account["name"], now=NOW)
    assert [r["file"] for r in rows] == ["a.md"]
    for args in (["board", "--json"], ["schedule", account["name"], "--json"], ["queue", account["name"]],
                 ["account", account["name"], "--no-remote"], ["run", account["name"]]):
        r = run_thth(args)
        assert "Traceback" not in r.stderr and "UnicodeDecodeError" not in r.stderr + r.stdout, (args, r.stderr)
    r = run_thth(["lint", path, "--json"])
    got = json.loads(r.stdout)
    assert r.returncode == 1 and got["file"] == path and len(got["errors"]) == 1 and _positive(got["errors"][0])
    r = run_thth(["preview", path])
    assert r.returncode == 1 and path in r.stderr and _positive(r.stderr) and "Traceback" not in r.stderr


def test_lintはディレクトリの中の1本だけを断る(account):
    path = _bad(account)
    _place(account, "a.md")
    assert lint.lint_file(path) == [queuefile.NOT_UTF8]
    r = run_thth(["lint", account["queue_dir"], "--json"])
    rows = json.loads(r.stdout)
    assert {os.path.basename(x["file"]): bool(x["errors"]) for x in rows}["0-bad.md"] is True and len(rows) == 2


def test_ほかの読み手も落ちない(account, monkeypatch):
    path = _bad(account)
    _place(account, "a.md")
    cfg = accounts.load_account(account["name"])
    got = operations_handoff._account(account["name"], cfg, NOW)
    assert '"approved_waiting": 1' in json.dumps(got, default=str) and '"unattributed_malformed": 1' in json.dumps(
        got, default=str)
    assert any("queue_unreadable" in part for part in unanswered._relations(account["name"], cfg, NOW))
    from thth import server_writes
    monkeypatch.setattr(accounts, "common_root", lambda: os.path.realpath(cfg["repo_dir"]))
    monkeypatch.setattr(server_writes, "_queue", lambda c, real=server_writes._queue: real(
        {**c, "repo_dir": os.path.realpath(c["repo_dir"])}))
    assert [r[0] for r in server_writes._rows(cfg, account["name"])] == ["a.md"]
    assert core._current_fingerprint(path, "threads", cfg) is None
    assert core._mismatch_fields(path, "threads", {}, cfg) == ["file_unreadable"]
    assert measured._form_state(account["queue_dir"], os.path.basename(path)) == (None, False)
    from thth import collect
    files = core.list_queue_files(cfg, tree_sha=None)
    errors = []
    assert collect._with_bundle_posts(files, account["name"], cfg, errors=errors) == files and errors == []


# ---- オートセット ----

def test_読めないオートセットの行は動かさずほかの行も動かない(acct):  # noqa: F811
    paths = [ta._write(acct["queue_dir"], f"w6-{i:02d}.md") for i in range(1, 5)]
    cfg = accounts.load_account(ta.ACCOUNT)

    def maintain():
        return autoset.maintain(ta.ACCOUNT, cfg, core.list_queue_files(
            cfg, tree_sha=writeback.upstream_sha(cfg["repo_dir"])), now=ta.NOW)
    maintain()
    before = ta._placed()
    assert len(before) == 4
    with open(paths[1], encoding="utf-8") as f:
        whole = f.read()
    _break(paths[1])
    assert maintain() == [] and ta._placed() == before
    files = core.list_queue_files(cfg, tree_sha=writeback.upstream_sha(cfg["repo_dir"]))
    assert autoset.bundles(ta.ACCOUNT, cfg, files, now=ta.NOW)
    assert set(autoset.schedule_times(ta.ACCOUNT, cfg, files, now=ta.NOW)) == {
        qf.path for qf in files if not qf.malformed}
    chosen = ta._select(files, ta.NOW + datetime.timedelta(days=8))
    assert chosen.chosen is None or chosen.chosen.path != paths[1]
    with open(paths[1], "w", encoding="utf-8") as f:
        f.write(whole)
    commit_and_push_path(paths[1], message="fix")
    assert maintain() == [] and ta._placed() == before


# ---- retract --restored の断りすぎ ----

@pytest.mark.parametrize("with_sent", [True, False])
def test_外し終えた原稿でまた消えた控えだけを外すとき人の書きかけがあっても断らない(
        isolated_account_factory, tmp_path, capsys, with_sent):
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    if with_sent:
        _sent_record()
        sent_mod.mark_retracted(_state(), "555", **MARKED)
    assert retract_cli.cmd_retract(_rargs(_digest(capsys))) == 0
    capsys.readouterr()
    repo = writeback.repo_toplevel(path)
    head = writeback._run_git(repo, ["rev-parse", "HEAD"]).stdout
    now = jst.now_jst()
    recent_gone.note(_state(), [{"post_id": "555", "posted_at": "x", "age_hours": 1}], now=now)
    with open(path, "a", encoding="utf-8") as f:
        f.write("\nHUMAN DRAFT\n")
    digest = _digest(capsys)
    assert retract_cli.cmd_retract(_rargs(digest)) == 0
    assert recent_gone.visible(RETRACT_ACCOUNT, _state(), now=now) == []
    assert writeback._run_git(repo, ["rev-parse", "HEAD"]).stdout == head      # 人の書きかけは commit しない
    assert "HUMAN DRAFT" in open(path, encoding="utf-8").read()


@pytest.mark.parametrize("with_sent", [True, False])
def test_外す途中で止まった原稿は今までどおり断る(isolated_account_factory, tmp_path, capsys, monkeypatch, with_sent):
    """履歴の行が無い（queue だけの）口座でも、commit していない外しかけに人の変更が混ざれば成功と言わない。"""
    account = _account_with_token(isolated_account_factory, tmp_path)
    path = _posted_queue(account, **MARKED)
    if with_sent:
        _sent_record()
        sent_mod.mark_retracted(_state(), "555", **MARKED)
    digest = _digest(capsys)
    with monkeypatch.context() as m:
        m.setattr(writeback, "commit_and_push", lambda *a, **k: (False, "commit が止まった"))
        assert retract_cli.cmd_retract(_rargs(digest)) == 1
    capsys.readouterr()
    recent_gone.note(_state(), [{"post_id": "555", "posted_at": "x", "age_hours": 1}], now=jst.now_jst())
    with open(path, "a", encoding="utf-8") as f:
        f.write("\nHUMAN DRAFT\n")
    digest = _digest(capsys)
    assert retract_cli.cmd_retract(_rargs(digest)) == 1
    assert "commit していない変更" in capsys.readouterr().out


# ---- hold の止め直し: 期限の切れた止め ----

def test_期限の切れた止めはもう止めてあると言わない(isolated_account):
    live, over = _draft(isolated_account), _draft(isolated_account, "b.md")
    assert run_thth(_args("hold", live)).returncode == 0
    old = (datetime.datetime.now(jst.JST).date() - datetime.timedelta(days=400)).isoformat()
    writeback.set_front_matter_fields(over, {"held_until": old, "held_reason": "昔の止め", "held_by": "テスト",
                                             "held_at": "2025-01-01T00:00:00+09:00"})
    commit_and_push_path(over, message="expired hold")
    until = (datetime.datetime.now(jst.JST).date() + datetime.timedelta(days=20)).isoformat()
    cmd = ["hold", "--by", "テスト", "--reason", "別の試し", "--until", until, "--json", "--dry-run"]
    only = json.loads(run_thth([*cmd, over]).stdout)
    assert "もう止めてある" not in only["effect"] and "期限が切れている 1 本" in only["effect"]
    for word in (old, "昔の止め", until, "別の試し"):
        assert word in only["effect"]
    both = json.loads(run_thth([*cmd, live, over]).stdout)
    assert "もう止めてある 1 本" in both["effect"] and "期限が切れている 1 本" in both["effect"]
    by_file = {os.path.basename(r["file"]): r["previous"] for r in both["files"]}
    assert by_file["b.md"] == {"until": old, "reason": "昔の止め"} and by_file["a.md"]["reason"] == "試し"
    assert stop_preview._replaced_holds([], {}) == ""


def test_見る命令は1本読めなくても同じ場所のほかの原稿の口座を数える(account, monkeypatch):
    import argparse
    from thth import cli, read_coordination
    _bad(account)
    _place(account, "a.md")
    monkeypatch.setattr(cli, "_resolve_repo_path", lambda value, *_a: value)
    args = argparse.Namespace(command="lint", file=account["queue_dir"], account=None)
    assert read_coordination.names(args, "lint") == [account["name"]]


# ---- 6.3.0 のあとの残り: 間隔の数え方と、タグを足して出した本文の照合 ----

def _send(account, media, text, at):
    media.at = at
    digest = approval.compute_send_digest(account=account["name"], text=text, reply_to=None, topic=None)
    got = core.send_once(account["name"], text=text, confirm=digest, production_flag=True,
                         adapter_factory=lambda *_: media, now=at, log=lambda *_: None)
    assert got.exit_code == 0 and got.post_id, got
    return got.post_id


def _files(account):
    cfg = accounts.load_account(account["name"])
    return core.list_queue_files(cfg, tree_sha=writeback.upstream_sha(cfg["repo_dir"]))


def test_読めない原稿があってもその場の投稿は最短の間隔に数えない(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=3, quiet_hours=None)
    _bad(account)
    media = _Media()
    _send(account, media, "その場の 1 本です。", NOW)
    assert sent_mod.records(accounts.state_dir_for(account["name"]))
    _place(account, "b.md")
    _throw(account, media, NOW + datetime.timedelta(hours=1))
    assert [t for t, _r in media.calls] == ["その場の 1 本です。", "b.md の本文です。"]


def test_原稿から出した分はその場の投稿があとにあっても間隔に数える(isolated_account_factory):
    account = isolated_account_factory(production=True, min_interval_hours=3, quiet_hours=None)
    first = _place(account, "a.md")
    media = _Media()
    _throw(account, media, NOW)
    _break(first)
    _send(account, media, "その場の 1 本です。", NOW + datetime.timedelta(hours=3, minutes=30))
    assert core.last_post_at(_files(account), account["name"]) == NOW


@pytest.mark.parametrize("spoil", ["行が無い", "読めない", "原稿の名もある", "失敗の行"])
def test_その場の投稿と言い切れなければ間隔に数える(isolated_account_factory, spoil):
    account = isolated_account_factory(production=True, min_interval_hours=3, quiet_hours=None)
    _bad(account)
    post_id = _send(account, _Media(), "その場の 1 本です。", NOW)
    state = accounts.state_dir_for(account["name"])
    path, = [os.path.join(state, n) for n in os.listdir(state) if n.startswith("runs-")]
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    mine, = [r for r in rows if r.get("post_id") == post_id]
    assert core.last_post_at(_files(account), account["name"]) is None
    if spoil == "行が無い":
        rows = []
    elif spoil == "原稿の名もある":
        rows.append({**mine, "file": "x.md"})
    elif spoil == "失敗の行":
        mine["status"] = "error"
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows) + ("{\n" if spoil == "読めない" else ""))
    assert core.last_post_at(_files(account), account["name"]) == NOW


def _sent_row(account, text, **extra):
    sent_mod.write(accounts.state_dir_for(account["name"]), post_id="777", text=text, body_hash="h",
                   sent_at=jst.iso(NOW - datetime.timedelta(hours=2)), **extra)


def _recent(account, media):
    return select.recent_posted_texts(_files(account), account_name=account["name"], media=media, now=NOW)


@pytest.mark.parametrize("media", ["bluesky", "mastodon"])
def test_タグを足して出した本文は足す前の本文とも照らす(account, media):
    _bad(account)
    sent_text = tags.prepared(media, "本文です。\n2 行目。\n", "珈琲", hashtags=True)
    assert sent_text.endswith("\n#珈琲")
    _sent_row(account, sent_text)
    assert "本文です。\n2 行目。" in _recent(account, media)
    assert tags.without_appended(media, "本文 #珈琲") is None
    assert tags.without_appended(media, "本文\n#a #b") is None
    assert tags.without_appended("threads", sent_text) is None


def test_タグを足して出した同じ本文は読めなくなっても2度出さない(isolated_account_factory):
    account = isolated_account_factory(name="m", media="mastodon", production=True, min_interval_hours=0,
                                       quiet_hours=None, hashtags=True)
    _bad(account)
    _sent_row(account, "本文です。\n#珈琲")
    cfg = accounts.load_account("m")
    fm = {"account": "m", "publish_at": jst.iso(NOW - datetime.timedelta(minutes=5)), "status": "approved",
          "topic": "珈琲"}
    sha = approval.compute_queue_sha(fm, section=approval.effective_section("本文です。", cfg, "珈琲"), account="m")
    write_queue_file(account["queue_dir"], "b.md", body="## mastodon\n\n本文です。\n",
                     fm_overrides={**fm, "approved_sha": sha})
    held = core.held_items_for_account("m", accounts.load_account("m"), now=NOW)
    assert [(h["file"], h["reason"]) for h in held] == [("b.md", "duplicate_text")]


def test_読めない原稿が無ければ今までどおり出した記録では照らさない(account):
    _place(account, "a.md")
    _sent_row(account, "本文です。\n#珈琲")
    assert _recent(account, "bluesky") == set()


def test_告知はURLを埋める前の本文とも照らす(account):
    _bad(account)
    _sent_row(account, "記事です https://b.example/entry/1", announces="dl_" + "0" * 12,
              article_url="https://b.example/entry/1")
    assert "記事です {article_url}" in _recent(account, "threads")


def test_告知の本文に手書きの同じURLがあっても原稿の形と照らす(account):
    _bad(account)
    url = "https://b.example/entry/1"
    _sent_row(account, f"手書き {url}\n記事 {url}\n#珈琲", announces="dl_" + "0" * 12, article_url=url)
    got = _recent(account, "bluesky")
    for form in (f"手書き {url}\n記事 {{article_url}}", f"手書き {{article_url}}\n記事 {url}"):
        assert form in got and form + "\n#珈琲" in got
    assert f"手書き {url}\n記事 {url}" in got
