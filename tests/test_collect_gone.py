"""媒体が「無い」と答えた投稿を、採取が 10 分ごとに取りに行かない（11/29 本番）。

**見つかった形**: kopicha-threads の 3 本（17918556507497963 ほか）で insights と conversation が
10 分ごとに `HTTP Error 400`（24 時間で 500 回超）。VM で読むだけの GET を打つと Meta の答えは
code 100・subcode 33「Object with ID … does not exist, cannot be loaded due to missing permissions」。
3 本とも `thth retract` で取り下げ済み（`sent/` に `retracted_at`）だった。music-research-threads の
1 本は THTH の外で消えた返信（根は読めて、会話に出てこない）。kopicha-ig の 3 本は同じ subcode 33
を「`instagram_basic` がトークンに乗っていません」と言い換えていた（鍵には乗っていた）。

柵:
- 取り下げた投稿は取りに行かない。
- subcode 33 は 1 回で印を付け、次の回は取りに行かない。失敗に数えない（rc 0）。確かめ直しの
  時刻が来たら 1 度だけ取りに行き、取れたら印を外す。
- 5xx・429・時間切れ・ほかの 400 は今までどおり失敗に数え、次の回にやり直す。
- Instagram の subcode 33 と (#10) Not enough viewers を権限の欠けと言わない。
"""
from __future__ import annotations

import datetime
import io
import json
import urllib.error

import pytest

from thth import accounts as accounts_mod
from thth import collect as collect_mod
from thth import jst
from thth import measured as measured_mod
from thth import sent as sent_mod
from thth.adapters import base
from thth.adapters import instagram as ig
from tests.test_facebook_adapter import fake_graph

NOW = datetime.datetime(2026, 11, 29, 12, 0, tzinfo=jst.JST)
GONE_BODY = {"error": {"message": "Unsupported get request. Object with ID '17918556507497963' does not "
                                  "exist, cannot be loaded due to missing permissions, or does not support "
                                  "this operation", "type": "THApiException", "code": 100,
                       "error_subcode": 33}}


def http_error(status: int, body: dict | None = None) -> urllib.error.HTTPError:
    raw = json.dumps(body or {}).encode()
    return urllib.error.HTTPError("https://graph.threads.net/v1.0/x", status, "Bad Request", {},
                                  io.BytesIO(raw))


class Adapter:
    """`insights`・`conversation` が post_id ごとに決めた失敗を上げる偽（Threads と同じく生の HTTPError）。"""

    def __init__(self, failures: dict | None = None):
        self.failures = failures or {}
        self.insight_calls, self.reply_calls = [], []

    def _fail(self, post_id, kind):
        make = self.failures.get((post_id, kind))
        if make is not None:
            raise make()

    def insights(self, post_id):
        self.insight_calls.append(post_id)
        self._fail(post_id, "insights")
        return {"metrics": {"views": 10}, "available": list(measured_mod.POST_METRIC_NAMES)}

    def conversation(self, post_id, *, since=None):
        self.reply_calls.append(post_id)
        self._fail(post_id, "conversation")
        return []


def _account(tmp_path, factory):
    return factory(name="gone-threads", repo_dir=str(tmp_path / "repos" / "_none"), media="threads",
                   handle="gone", production=True, scheduled=False)


def _sent(name, post_id, sent_at="2026-11-29T11:00:00+09:00"):
    sent_mod.write(accounts_mod.state_dir_for(name), post_id=post_id, text="本文",
                   body_hash="h", sent_at=sent_at)


def _collect(name, adapter, now=NOW):
    lines = []
    rc = collect_mod.run_collect(name, adapter=adapter, now=now, log=lines.append)
    return rc, lines


def test_取り下げた投稿は取りに行かない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    _sent(account["name"], "111")
    _sent(account["name"], "222")
    sent_mod.mark_retracted(accounts_mod.state_dir_for(account["name"]), "222",
                            retracted_at="2026-11-29T11:05:00+09:00", retracted_by="試験",
                            retract_reason="確かめ用")
    adapter = Adapter()
    rc, _ = _collect(account["name"], adapter)
    assert rc == 0
    assert adapter.insight_calls == ["111"] and adapter.reply_calls == ["111"]


def test_無いと答えた投稿は印を付け_次の回は取りに行かず_失敗に数えない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    _sent(account["name"], "17918556507497963")
    _sent(account["name"], "555")
    adapter = Adapter({("17918556507497963", "insights"): lambda: http_error(400, GONE_BODY),
                       ("17918556507497963", "conversation"): lambda: http_error(400, GONE_BODY)})
    rc, lines = _collect(account["name"], adapter)
    assert rc == 0, lines
    said = "\n".join(lines)
    assert "取りに行きません" in said and "なぜ:" in said and "通すには:" in said and "もっと良く:" in said
    assert "thth auth" not in said
    gone = collect_mod.read_gone(accounts_mod.state_dir_for(account["name"]))
    assert set(gone["17918556507497963"]) == {"insights", "conversation"}

    # 10 分後: 印のある投稿は叩かない。ほかの投稿は今までどおり。
    adapter2 = Adapter(adapter.failures)
    # 刻みを跨がせるため 6 時間後にする（印が無ければ取りに行く時刻）。
    later = NOW + datetime.timedelta(hours=6)
    rc2, lines2 = _collect(account["name"], adapter2, now=later)
    assert rc2 == 0, lines2
    assert "17918556507497963" not in adapter2.insight_calls + adapter2.reply_calls
    assert "555" in adapter2.insight_calls


def test_確かめ直しの時刻が来たら1度だけ取りに行き_取れたら印を外す(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    _sent(account["name"], "777", sent_at="2026-11-28T11:00:00+09:00")
    failing = Adapter({("777", "insights"): lambda: http_error(400, GONE_BODY)})
    assert _collect(account["name"], failing)[0] == 0
    mark = collect_mod.read_gone(accounts_mod.state_dir_for(account["name"]))["777"]["insights"]
    assert mark["tries"] == 1

    # 続けて無いなら間が延びる。
    t1 = jst.parse(mark["next_at"]) + datetime.timedelta(minutes=1)
    assert _collect(account["name"], failing, now=t1)[0] == 0
    mark2 = collect_mod.read_gone(accounts_mod.state_dir_for(account["name"]))["777"]["insights"]
    assert mark2["tries"] == 2
    assert jst.parse(mark2["next_at"]) - t1 == datetime.timedelta(hours=collect_mod._GONE_RETRY_HOURS[1])

    # 見えるようになったら印を外す（鍵が一時に見えなかっただけの場合）。
    ok = Adapter()
    t2 = jst.parse(mark2["next_at"]) + datetime.timedelta(minutes=1)
    assert _collect(account["name"], ok, now=t2)[0] == 0
    assert "777" in ok.insight_calls
    assert "777" not in collect_mod.read_gone(accounts_mod.state_dir_for(account["name"]))


@pytest.mark.parametrize("make", [
    lambda: http_error(500, {"error": {"message": "boom", "code": 1}}),
    lambda: http_error(429, {"error": {"message": "slow down", "code": 4}}),
    lambda: http_error(400, {"error": {"message": "Invalid parameter", "code": 100}}),
    lambda: TimeoutError("timed out"),
], ids=["5xx", "429", "ほかの400", "時間切れ"])
def test_一時の失敗は今までどおり失敗に数え_次の回にやり直す(tmp_path, isolated_account_factory, make):
    account = _account(tmp_path, isolated_account_factory)
    _sent(account["name"], "888")
    adapter = Adapter({("888", "insights"): make, ("888", "conversation"): make})
    rc, _ = _collect(account["name"], adapter)
    assert rc == 1
    assert collect_mod.read_gone(accounts_mod.state_dir_for(account["name"])) == {}
    again = Adapter(adapter.failures)
    _collect(account["name"], again, now=NOW + datetime.timedelta(minutes=10))
    assert "888" in again.insight_calls


# ---------------------------------------------------------------- Instagram の言い換え

IG_ID = "17841437318552220"


def _ig(url):
    from thth.adapters import facebook as fb
    a = ig.InstagramAdapter(base_url=url, access_token="ig-token-do-not-leak-0123456789", ig_user_id=IG_ID,
                            page_id="1361492233719922")
    return a, "/" + fb.GRAPH_VERSION


def test_instagramの無いidは権限の欠けと言わずPostGone():
    from thth.adapters import facebook as fb
    v = "/" + fb.GRAPH_VERSION
    routes = {("GET", f"{v}/17915694537490162"): (400, GONE_BODY)}
    with fake_graph(routes) as (url, _):
        a, _ = _ig(url)
        with pytest.raises(base.PostGone) as got:
            a.insights("17915694537490162")
    assert not isinstance(got.value, base.PermissionMissing)
    assert "instagram_basic" not in str(got.value) and "thth auth" not in str(got.value).replace(
        "thth auth はやり直さなくてよい", "")
    assert collect_mod._is_gone(got.value)


def test_instagramの見た人が少ないは権限の欠けと言わず_その指標だけ取れない():
    from thth.adapters import facebook as fb
    v = "/" + fb.GRAPH_VERSION

    def insights(query, form, raw):
        return 400, {"error": {"message": "(#10) Not enough viewers for the media to show insights",
                               "code": 10}}
    routes = {("GET", f"{v}/18000000000000001"): (200, {"like_count": 3, "comments_count": 1}),
              ("GET", f"{v}/18000000000000001/insights"): insights}
    with fake_graph(routes) as (url, _):
        a, _ = _ig(url)
        result = a.insights("18000000000000001")
    metrics, _available = base.metrics_of(result)
    assert metrics["likes"] == 3 and metrics["replies"] == 1
    assert "views" in result["unavailable"]
    assert "見た人" in result["unavailable"]["views"]
    assert "instagram_manage_insights" not in json.dumps(result, ensure_ascii=False)


# ---------------------------------------------------------------- ストーリーの印（11/29）

def test_sentにストーリーの印を残す_無ければ鍵を足さない(tmp_path, isolated_account_factory):
    from thth import media as media_mod
    account = _account(tmp_path, isolated_account_factory)
    state = accounts_mod.state_dir_for(account["name"])
    sent_mod.write(state, post_id="901", text="", body_hash="h", sent_at="2026-11-29T11:00:00+09:00",
                   story=media_mod.is_story({"files": [], "attachments": [], "captions": [],
                                             "post_options": {"story": True}}))
    sent_mod.write(state, post_id="902", text="", body_hash="h", sent_at="2026-11-29T11:00:00+09:00",
                   story=media_mod.is_story(None))
    assert sent_mod.read(state, "901")["story"] is True
    assert "story" not in sent_mod.read(state, "902")


def test_送る3つの口はどれもストーリーの印を渡す():
    """sent を書く公開の口（不在の様態・同席の様態・inflight の解き）が、印を落とさない。"""
    import inspect
    from thth import core, inflight_resolve
    src = inspect.getsource(core) + inspect.getsource(inflight_resolve)
    calls = src.count("sent_mod.write(state_dir, post_id=")
    assert calls == 3, calls
    assert src.count("story=media_mod.is_story(manifest)") == 3


def test_ストーリーは24時間を過ぎたら採取しない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    state = accounts_mod.state_dir_for(account["name"])
    sent_mod.write(state, post_id="911", text="", body_hash="h", sent_at="2026-11-29T05:00:00+09:00",
                   story=True)                              # 7 時間前: まだ見える
    sent_mod.write(state, post_id="912", text="", body_hash="h", sent_at="2026-11-28T06:00:00+09:00",
                   story=True)                              # 30 時間前: 消えている
    sent_mod.write(state, post_id="913", text="", body_hash="h", sent_at="2026-11-28T06:00:00+09:00")
    adapter = Adapter()
    rc, _ = _collect(account["name"], adapter)
    assert rc == 0
    assert "911" in adapter.insight_calls and "913" in adapter.insight_calls
    assert "912" not in adapter.insight_calls + adapter.reply_calls


def test_ストーリーは消える前の22時間の刻みでもう1度読む(tmp_path, isolated_account_factory):
    """監査 6.0.2 の軽い 4: 24 時間の刻みに届く前に消えるので、6 時間が最後の数にならない。"""
    account = _account(tmp_path, isolated_account_factory)
    state = accounts_mod.state_dir_for(account["name"])
    sent_at = "2026-11-29T05:00:00+09:00"                    # NOW の 7 時間前
    sent_mod.write(state, post_id="921", text="", body_hash="h", sent_at=sent_at, story=True)
    sent_mod.write(state, post_id="922", text="", body_hash="h", sent_at=sent_at)
    first = Adapter()
    assert _collect(account["name"], first)[0] == 0          # 1・6 時間の刻み
    assert {"921", "922"} <= set(first.insight_calls)
    later = Adapter()
    assert _collect(account["name"], later, now=NOW + datetime.timedelta(hours=16))[0] == 0   # 23 時間
    assert "921" in later.insight_calls                      # ストーリーは 22 時間でもう 1 度
    assert "922" not in later.insight_calls                  # ふつうの投稿は 24 時間まで待つ
    again = Adapter()
    assert _collect(account["name"], again, now=NOW + datetime.timedelta(hours=16, minutes=30))[0] == 0
    assert "921" not in again.insight_calls                  # 22 は済んだ
    assert collect_mod.STORY_MARKS_HOURS[-1] < collect_mod.STORY_LIFETIME_HOURS


def test_Webhookの口座ではストーリーの返信の巡回を増やさない(tmp_path, isolated_account_factory, monkeypatch):
    """監査 6.0.3 の軽い 4: 数は 22 時間を足すが、返信は Webhook で届く口座の減らした巡回のまま。"""
    from thth import webhook as webhook_mod
    monkeypatch.setattr(webhook_mod, "live", lambda *a, **k: True)
    account = _account(tmp_path, isolated_account_factory)
    state = accounts_mod.state_dir_for(account["name"])
    sent_mod.write(state, post_id="931", text="", body_hash="h", sent_at="2026-11-29T05:00:00+09:00",
                   story=True)                              # 7 時間前
    adapter = Adapter()
    adapter.WEBHOOK_REPLIES = True
    assert _collect(account["name"], adapter)[0] == 0
    assert "931" in adapter.insight_calls                    # 数は 1・6 時間で読む
    assert "931" not in adapter.reply_calls                  # 返信は Webhook の巡回（1 時間の刻みは無い）
    assert 1 not in collect_mod.WEBHOOK_REPLY_MARKS_HOURS


# ---------------------------------------------------------------- 監査 6.0.2（11/29）

@pytest.mark.parametrize("path_of", [lambda v: f"{v}/{IG_ID}", lambda v: f"{v}/{IG_ID}/insights"],
                         ids=["口座の数", "口座の日次"])
def test_口座そのものへの読みのsubcode33は無いと言わず_今までどおり権限の判定へ(path_of):
    """危ない 2: 口座ごと見えない（ページの役が外れた等）のを「投稿が無い・鍵は関係ない」と言わない。"""
    from thth.adapters import facebook as fb
    v = "/" + fb.GRAPH_VERSION
    with fake_graph({("GET", path_of(v)): (400, GONE_BODY)}) as (url, _):
        a, _ = _ig(url)
        with pytest.raises(base.AdapterError) as got:
            a._get(path_of(""), "口座の読み", params={"fields": "id"}, permission="instagram_basic")
    assert not isinstance(got.value, base.PostGone)
    assert not collect_mod._is_gone(got.value)


def test_無いと言う文は鍵を言い切らない():
    from thth.adapters import facebook as fb
    v = "/" + fb.GRAPH_VERSION
    with fake_graph({("GET", f"{v}/17915694537490162"): (400, GONE_BODY)}) as (url, _):
        a, _ = _ig(url)
        with pytest.raises(base.PostGone) as got:
            a.insights("17915694537490162")
    said = str(got.value)
    assert "この id だけなら" in said and "鍵の権限の欠けではない" not in said


def test_取りに行った投稿がみな無いなら_口座が見えていない疑いを1行積む(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    ids = ["31", "32", "33"]
    for pid in ids:
        _sent(account["name"], pid)
    adapter = Adapter({(pid, kind): (lambda: http_error(400, GONE_BODY))
                       for pid in ids for kind in ("insights", "conversation")})
    rc, lines = _collect(account["name"], adapter)
    assert rc == 1, lines
    assert "gone_all" in "\n".join(lines) and "口座" in "\n".join(lines)
    # 印は付ける（次の回に 10 分ごとには叩かない）。
    assert set(collect_mod.read_gone(accounts_mod.state_dir_for(account["name"]))) == set(ids)


def test_一部だけ無いなら失敗に数えない(tmp_path, isolated_account_factory):
    account = _account(tmp_path, isolated_account_factory)
    for pid in ["41", "42", "43", "44"]:
        _sent(account["name"], pid)
    adapter = Adapter({(pid, kind): (lambda: http_error(400, GONE_BODY))
                       for pid in ["41", "42", "43"] for kind in ("insights", "conversation")})
    rc, lines = _collect(account["name"], adapter)
    assert rc == 0, lines


# ---- 12/3 kopicha-ig: 既知の「無い」の確かめ直しだけの回で gone_all と言わない ----

KINDS = ("insights", "conversation")


def _gone(*ids):
    return Adapter({(pid, kind): (lambda: http_error(400, GONE_BODY)) for pid in ids for kind in KINDS})


def _marks(name):
    return collect_mod.read_gone(accounts_mod.state_dir_for(name))


def test_既知の無いの確かめ直しだけならgone_allにしない(tmp_path, isolated_account_factory):
    """12/3 13:58 の形: 前の版の印（`unsure` の欄が無い）の 3 投稿・6 件の 3 回目の確かめ直しだけの回。"""
    name = _account(tmp_path, isolated_account_factory)["name"]
    ids = ("51", "52", "53")
    for pid in ids:
        _sent(name, pid)
    mark = {"first_at": "2026-11-21T12:00:00+09:00", "last_at": "2026-11-22T12:00:00+09:00", "tries": 2,
            "next_at": "2026-11-29T11:59:00+09:00"}
    collect_mod.write_gone(accounts_mod.state_dir_for(name), {p: {k: dict(mark) for k in KINDS} for p in ids}, now=NOW)
    adapter = _gone(*ids)
    rc, lines = _collect(name, adapter)
    assert len(adapter.insight_calls) + len(adapter.reply_calls) == 6
    assert rc == 0 and "gone_all" not in "\n".join(lines), lines
    assert all(m["tries"] == 3 and "unsure" not in m for kinds in _marks(name).values() for m in kinds.values())


def test_みな無いの回に付いた印の確かめ直しは疑いを続ける(tmp_path, isolated_account_factory):
    name = _account(tmp_path, isolated_account_factory)["name"]
    ids = ("61", "62", "63")
    for pid in ids:
        _sent(name, pid)
    assert _collect(name, _gone(*ids))[0] == 1
    adapter = _gone(*ids)
    rc, lines = _collect(name, adapter, NOW + datetime.timedelta(hours=24, minutes=1))
    assert adapter.insight_calls and rc == 1 and "gone_all" in "\n".join(lines)
    assert all(m.get("unsure") for kinds in _marks(name).values() for m in kinds.values())


def test_数が足りずgone_allと言わなかった回の印も既知にしない(tmp_path, isolated_account_factory):
    """見えなくなった口座を 1 投稿ずつ取りに行っても、確かめ直しが重なった回に疑いを言う。"""
    name = _account(tmp_path, isolated_account_factory)["name"]
    for pid in ("71", "72"):
        _sent(name, pid)
        rc, lines = _collect(name, _gone("71", "72"))
        assert rc == 0 and "gone_all" not in "\n".join(lines)
    rc, lines = _collect(name, _gone("71", "72"), NOW + datetime.timedelta(hours=24, minutes=1))
    assert rc == 1 and "gone_all" in "\n".join(lines)


def _doubted(tmp_path, factory, ids=("81", "82", "83")):
    """みな無いの回のあと、確かめ直しの前に別の 1 投稿（84）が読めた口座。"""
    name = _account(tmp_path, factory)["name"]
    for pid in ids:
        _sent(name, pid)
    assert _collect(name, _gone(*ids))[0] == 1
    _sent(name, "84")
    assert _collect(name, _gone(*ids), NOW + datetime.timedelta(minutes=10))[0] == 0
    return name


def test_確かめ直していない印は別の投稿が読めても既知に替えない(tmp_path, isolated_account_factory):
    """別の 1 投稿が読めたあと、口座が本当に見えなくなった回（3 投稿の確かめ直しだけ）は鳴る。"""
    ids = ("81", "82", "83")
    name = _doubted(tmp_path, isolated_account_factory)
    assert all(m.get("unsure") for kinds in _marks(name).values() for m in kinds.values())
    adapter = _gone(*ids, "84")
    rc, lines = _collect(name, adapter, NOW + datetime.timedelta(hours=24, minutes=1))
    assert rc == 1 and "gone_all" in "\n".join(lines)


def test_確かめ直した同じ回に別の投稿が読めれば既知に替える(tmp_path, isolated_account_factory):
    ids = ("81", "82", "83")
    name = _doubted(tmp_path, isolated_account_factory)
    at = NOW + datetime.timedelta(hours=24, minutes=1)
    _sent(name, "85", sent_at=jst.iso(at - datetime.timedelta(hours=2)))
    rc, lines = _collect(name, _gone(*ids), at)
    assert rc == 0 and set(_marks(name)) == set(ids), lines
    assert not any(m.get("unsure") for kinds in _marks(name).values() for m in kinds.values())
    adapter = _gone(*ids)
    rc, lines = _collect(name, adapter, at + datetime.timedelta(hours=72, minutes=1))
    assert rc == 0 and "gone_all" not in "\n".join(lines)


def test_既知の無いに初めての無いが混ざれば今までどおり疑う(tmp_path, isolated_account_factory):
    name = _account(tmp_path, isolated_account_factory)["name"]
    for pid in ("91", "92", "93", "94"):
        _sent(name, pid)
    assert _collect(name, _gone("91", "92", "93"))[0] == 0
    rc, lines = _collect(name, _gone("91", "92", "93", "94"), NOW + datetime.timedelta(hours=24, minutes=1))
    assert rc == 1 and "gone_all" in "\n".join(lines)


@pytest.mark.parametrize("tries", ["abc", [1], None, True, -2], ids=["文字", "list", "null", "bool", "負"])
def test_印のtriesが数でなくても一巡を止めない(tmp_path, isolated_account_factory, tries):
    """軽い 1: 手で触った・半端に壊れた collect_gone.json で例外にしない。"""
    account = _account(tmp_path, isolated_account_factory)
    state = accounts_mod.state_dir_for(account["name"])
    _sent(account["name"], "51")
    past = jst.iso(NOW - datetime.timedelta(hours=1))
    collect_mod.write_gone(state, {"51": {"insights": {"first_at": past, "last_at": past, "tries": tries,
                                                       "next_at": past}}}, now=NOW)
    adapter = Adapter({("51", "insights"): lambda: http_error(400, GONE_BODY)})
    rc, lines = _collect(account["name"], adapter)
    assert rc == 0, lines
    assert collect_mod.read_gone(state)["51"]["insights"]["tries"] == 1


def test_古い印は読んだ回に落とす(tmp_path, isolated_account_factory):
    """軽い 5: 印が動かない回でも、60 日より古い印を残さない。"""
    account = _account(tmp_path, isolated_account_factory)
    state = accounts_mod.state_dir_for(account["name"])
    old = jst.iso(NOW - datetime.timedelta(days=collect_mod._GONE_KEEP_DAYS + 1))
    collect_mod.write_gone(state, {"61": {"insights": {"first_at": old, "last_at": old, "tries": 3,
                                                       "next_at": old}}},
                           now=NOW - datetime.timedelta(days=collect_mod._GONE_KEEP_DAYS + 1))
    assert "61" in collect_mod.read_gone(state)
    _sent(account["name"], "62")
    assert _collect(account["name"], Adapter())[0] == 0
    assert "61" not in collect_mod.read_gone(state)
