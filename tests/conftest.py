"""共通 fixture。account 台帳・queue ファイルの組み立て、THTH_ROOT の隔離を提供する。"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys

import pytest

from thth import approval as approval_mod
from thth import jst
from thth import queuefile as queuefile_mod

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN_THTH = os.path.join(REPO_ROOT, "bin", "thth")
FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

DEFAULT_ACCOUNT_NAME = "nigamilab-threads"
# make_queue_text() が既定で仮定する媒体（DEFAULT_ACCOUNT_NAME は threads）。
# approved_sha の自動計算（下記）に使う。
DEFAULT_MEDIA = "threads"

DEFAULT_FM = {
    "thth": "1",
    "account": DEFAULT_ACCOUNT_NAME,
    "publish_at": "2026-09-09T08:00:00+09:00",
    "status": "approved",
    "approved_sha": None,
    "approved_at": "2026-09-08T12:00:00+09:00",
    "topic": None,
    "reply_to": None,
    "post_id": None,
    "posted_at": None,
}

# `reply_to_file`（設計 3.2.0）・`retracted_at` は既定の front-matter に入れない
# （`fm_overrides` で渡したときだけ書く）——既存の試験の原稿を 1 行も変えないため。
# `goal`・`approved_goal`（設計 3.6.0）も同じ——渡したときだけ書く。
FM_ORDER = ["thth", "account", "publish_at", "status", "approved_sha", "approved_at",
            "topic", "reply_to", "reply_to_file", "post_id", "posted_at", "retracted_at",
            "goal", "approved_goal",
            # 4.5.6: 出さない期限（渡したときだけ書く・指紋の自動計算にも入れる）。
            "not_after",
            # 10/30: 緊急の札（渡したときだけ書く・指紋の自動計算にも入れる）。
            "urgent"]

# quiet_hours の既定（22:00〜07:00）の外にある値。frozen_now_jst() の既定値に使う。
FIXED_NOW_JST = datetime.datetime(2026, 9, 9, 10, 0, 0, tzinfo=jst.JST)


@pytest.fixture(autouse=True)
def wrapper_without_default_main(monkeypatch, tmp_path_factory):
    """括りを 2 つ以上作る試験が、repo のラッパの「名指しが無ければ main」の印（監査 6.2.0 の軽い 9）で
    断られないように、印の無い写しを見せる（subprocess にも環境変数で運ぶ）。印を見る試験は自分で向け直す。"""
    path = tmp_path_factory.getbasetemp() / "thth-remote-without-default-main"
    if not path.exists():
        path.write_text("#!/usr/bin/env bash\n# 試験の写し（既定の main の印なし）\n", encoding="utf-8")
    monkeypatch.setenv("THTH_WRAPPER_PATH", str(path))


@pytest.fixture(autouse=True)
def local_http_test_transport(monkeypatch):
    """Explicit fake-server allowance; production defaults remain HTTPS-only.

    Endpoint refusal tests remove this variable to exercise the actual default.
    Only exact loopback hostnames are allowed; proxy/file/FTP/data stay disabled.
    """
    monkeypatch.setenv('THTH_TEST_ALLOW_HTTP','1')
    # The suite-wide fake allowance must never permit a non-loopback request.
    # Check the actual opener before its HTTP handler, without any DNS/socket.
    import urllib.request
    from thth import httpsafe
    with monkeypatch.context() as boundary:
        def must_not_connect(*args,**kwargs):
            pytest.fail('test HTTP allowance reached a non-loopback transport')
        boundary.setattr(urllib.request.HTTPHandler,'http_open',must_not_connect)
        opener=httpsafe.build_opener()
        for host in ('example.invalid','localhost.example','127.0.0.2','127.1',
                     '0x7f000001','2130706433','[::2]'):
            with pytest.raises(httpsafe.EndpointRejected):
                opener.open('http://'+host,timeout=0.01)


@pytest.fixture(autouse=True)
def no_public_bookmark_entry_info(monkeypatch):
    """はてなブックマークの公開のエントリー情報（4.0 S4 の柵 2）を既定で「確かめられなかった」にする。

    1 段目（`hatena_bookmark.prepare`）は認証なしの GET を `https://b.hatena.ne.jp` へ打つ。https は
    上の柵（http だけを止める）に掛からないので、試験が本物のはてなへ出て行かないよう既定で差し替える。
    本物の経路を見る試験は `hatena_bookmark.ENTRY_INFO = None` に戻して偽物の HTTP を置く。
    """
    from thth import hatena_bookmark
    monkeypatch.setattr(hatena_bookmark, "ENTRY_INFO", lambda url: None)


def no_real_hatena_adapter(account_cfg, principal_cfg):
    """はてなの本物の口（ブログ・フォトライフ・ブックマーク）の既定の柵（4.0 S4 監査 低-3）。

    本物の adapter は https ではてなへ出る。上の柵（http だけを止める）では止まらないので、既定では
    「呼ばれたら落ちる」にする。偽物の HTTP（`tests/hatena_s2_http.fake_http`）を置いた試験と、
    明示して戻した試験（`restore_real_hatena_adapters`）だけが本物の口を作れる。
    """
    pytest.fail("はてなの本物の adapter を偽物の HTTP なしで作ろうとした")


HATENA_ADAPTER_MODULES = ("hatena_publish", "hatena_fotolife", "hatena_bookmark")


def no_real_hatena_fetch(kind, arg):
    """はてなの公開の読む口（件数・エントリー情報・スター・4.0 S6）の既定の柵。

    認証なしの https ではてなへ出るので、上の柵（http だけを止める）では止まらない。偽物の HTTP
    （`fake_http`）を置いた試験か、`hatena_reactions.FETCH` を差し替えた試験だけが読める。
    """
    pytest.fail(f"はてなの公開の読む口（{kind}）を偽物なしで呼ぼうとした")


def restore_real_hatena_adapters(monkeypatch):
    """既定の柵（`no_real_hatena_adapter`）のままの差し込み口を None（本物の factory）に戻す。"""
    import importlib
    for name in HATENA_ADAPTER_MODULES:
        module = importlib.import_module("thth." + name)
        if getattr(module, "ADAPTER_FACTORY", None) is no_real_hatena_adapter:
            monkeypatch.setattr(module, "ADAPTER_FACTORY", None)


@pytest.fixture(autouse=True)
def no_real_hatena_adapters(monkeypatch):
    import importlib
    for name in HATENA_ADAPTER_MODULES:
        monkeypatch.setattr(importlib.import_module("thth." + name), "ADAPTER_FACTORY", no_real_hatena_adapter)
    from thth import hatena_reactions
    monkeypatch.setattr(hatena_reactions, "FETCH", no_real_hatena_fetch)
    # 要求の間の 2 秒は試験では待たない（数は `hatena_reactions.SLEEP` を差し替えた試験が見る）。
    monkeypatch.setattr(hatena_reactions, "SLEEP", lambda seconds: None)


@pytest.fixture(autouse=True)
def no_real_meta_app_secret(monkeypatch):
    """Meta の共通層（`thth/meta/graph.py`）が `appsecret_proof` のために読む app secret を、
    **試験が `THTH_APP_ENV_PATH` で隔離した app.env を置いたときだけ**読ませる（段 2）。

    `FacebookAdapter.from_account` は `META_APP_SECRET` を読む。HOME を隔離していない試験が
    打った人の実物の `~/.config/thth/app.env` を読まないようにする（値は出ないが、読まない）。
    """
    from thth.meta import graph as meta_graph
    original = meta_graph.load_app_secret

    def isolated():
        import os
        return original() if os.environ.get("THTH_APP_ENV_PATH") else None
    monkeypatch.setattr(meta_graph, "load_app_secret", isolated)


@pytest.fixture(autouse=True)
def no_threads_status_poll_wait(monkeypatch):
    """公開の結果が分からないときの container の問い合わせ（設計 3.3.1 §2）を
    試験では待たない。本番の既定は 20 秒おき・最大 3 回。偽サーバは status の
    GET に答えない（`query_failed`）ので、従前の試験の結果（inflight を残す）は
    変わらない——変わるのは待つ時間だけ。subprocess の `bin/thth` にも env で届く。
    """
    monkeypatch.setenv('THTH_THREADS_STATUS_POLL_SECONDS', '0')


@pytest.fixture(autouse=True)
def no_remote_login(tmp_path_factory, monkeypatch):
    """遠くの道（設計 3.14.0 §3.4）の `remote.json` を試験ごとの無い場所に向ける。

    手元の機械で `thth login` 済みでも、台帳の無い口座の試験が thth.me へ出て行かない。
    subprocess の `bin/thth` にも env で届く。遠くの道の試験は自分で置き直す。
    """
    monkeypatch.setenv('THTH_REMOTE_CONFIG',
                       str(tmp_path_factory.mktemp('remote') / 'remote.json'))


@pytest.fixture(autouse=True)
def frozen_now_jst(monkeypatch):
    """`thth.jst.now_jst()` を既定で静かな時間帯の外（2026-09-09 10:00 JST）に固定する。

    なぜ要るか（2026-09-09 に発見・記録は docs/記録/検収_T3a_2026-09-09.md）:
    投稿の経路（`thth.core.throw_once()` 等）は `now` を渡さなければ本物の壁時計
    （`jst.now_jst()`）を読む。このため、テストが `now` を注入しないまま夜間
    （静かな時間帯 22:00〜07:00）に `python3 -m pytest` を走らせると、`quiet_hours`
    が候補を全部落として assertion が必ず failed になっていた
    （`tests/test_roundtrip.py` 1 件・`tests/test_fake_api.py` 4 件）。
    これは「たまに落ちる」より悪い形: 昼は必ず緑・夜は必ず赤になる。日中に開発して
    いれば一度も見えず、夜に pytest を走らせた人だけが「自分の変更で壊した」ように
    見えてしまう（実際には無関係）。

    この fixture は autouse なので、**個々のテストが何もしなくても**既定で
    `now_jst()` が静かな時間帯の外を返す。新しく書かれるテストも自動でこの恩恵を
    受ける（再発防止の本体）。個別のテストが別の時刻（例: 静かな時間帯の中・日を
    またぐ境界）を試したいときは、この fixture が返す setter を呼んで上書きする:

        def test_何か(frozen_now_jst):
            frozen_now_jst(datetime.datetime(2026, 9, 9, 23, 0, 0, tzinfo=jst.JST))
            ...

    ただしサブプロセス越し（`run_thth()` で `bin/thth` を別プロセスとして呼ぶ
    テスト）にはこの monkeypatch は届かない（プロセス境界を越えられない）。そちら
    は `thth throw --now` の `bypass_pace` で個別に対応するか、時刻に依存しない
    形にする。
    """
    state = {"value": FIXED_NOW_JST}

    def fake_now_jst() -> datetime.datetime:
        return state["value"]

    monkeypatch.setattr(jst, "now_jst", fake_now_jst)

    def _set(dt: datetime.datetime) -> None:
        state["value"] = dt

    return _set


def render_front_matter(fm: dict, omit=()) -> str:
    lines = ["---"]
    for key in FM_ORDER:
        if key in omit or key not in fm:
            continue
        value = fm[key]
        lines.append(f"{key}: {value if value is not None else ''}")
    lines.append("---")
    return "\n".join(lines)


def make_queue_text(fm_overrides=None, body="## threads\n\n本文です。\n",
                     omit=(), no_front_matter=False, media=DEFAULT_MEDIA) -> str:
    """queue ファイルのテキストを組み立てる。

    `status: approved`（既定）で、呼び出し側が `approved_sha` を明示していなければ、
    いまの内容（`body`・`account`・`reply_to`・`topic`・`publish_at`）から
    `approval.compute_approved_sha()` で機械的に計算して埋める（外部レビュー §1・
    受け入れ 1〜4）。**ほとんどのテストは「承認された本文がそのまま出る」ことを
    前提にしている**ので、テストごとに手で計算させない。approved_sha を意図的に
    古くしたい・欠落させたいテスト（`approval_stale` を確かめるテスト）は
    `fm_overrides={"approved_sha": "...", ...}`（None を含む）を明示して渡すこと
    ——`fm_overrides` に `approved_sha` キーがあれば自動計算しない。
    """
    if no_front_matter:
        return body
    fm = dict(DEFAULT_FM)
    overrides = dict(fm_overrides or {})
    fm.update(overrides)
    if fm.get("status") == "approved" and "approved_sha" not in overrides:
        publish_at = fm.get("publish_at")
        if publish_at:
            section = queuefile_mod.extract_section(body, media)
            if section is not None:
                try:
                    fm["approved_sha"] = approval_mod.compute_approved_sha(
                        section=section, account=fm.get("account"),
                        reply_to=approval_mod.reply_to_for_fingerprint(fm), topic=fm.get("topic"),
                        publish_at=publish_at, not_after=fm.get("not_after"),
                        urgent=queuefile_mod.is_urgent(fm))
                except ValueError:
                    pass  # publish_at が壊れている型外テスト等: 計算できないので触らない
    return render_front_matter(fm, omit=omit) + "\n" + body


def write_queue_file(dir_path: str, name: str, *, commit: bool = True, **kwargs) -> str:
    """queue ファイルを 1 本置く。**置き先が git repo なら commit・push まで行う。**

    本番の queue ファイルは利用者 repo の commit として届く（masaru が手元で書いて
    push し、VM の clone が pull する）。select は「同期を確認した commit の中身と
    一致するファイル」しか候補にしない（外部レビュー第 4 巡 P1・
    `thth.writeback.matches_synced_commit()`）ので、**ディスクに置いただけの
    ファイルは本番では絶対に選ばれない**。fixture がそこだけ本番と違う形をして
    いると、テストは通るのに本番では動かない（あるいはその逆）になる——第 3 巡で
    踏んだのと同じ罠（規約 11）。

    `commit=False` は「commit されていないファイル」そのものを試すテスト用。
    """
    os.makedirs(dir_path, exist_ok=True)
    path = os.path.join(dir_path, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(make_queue_text(**kwargs))
    if commit:
        commit_and_push_path(path, message=f"test: {name}")
    return path


def commit_and_push_if_changed(repo_dir: str, rel_path: str, message: str = "test") -> bool:
    """変更があれば add・commit・push する。無ければ何もしない（失敗にしない）。

    `thth approve` 自身が commit・push するようになった（外部レビュー第 4 巡 P1）
    ので、承認のあとに手で commit しようとすると「nothing to commit」で落ちる。
    レビュアーのコードの筋（承認・変更を repo に載せてから続ける）はそのまま
    残したいので、既に載っている場合を許す形にする。
    """
    subprocess.run(["git", "-C", repo_dir, "add", "--", rel_path], capture_output=True, text=True)
    committed = subprocess.run(["git", "-C", repo_dir, "commit", "-m", message],
                                capture_output=True, text=True)
    if committed.returncode != 0:
        return False
    subprocess.run(["git", "-C", repo_dir, "push"], capture_output=True, text=True)
    return True


def parse_verified(path: str):
    """queue ファイルを読み、`verified=True`（同期を確認した commit の中身と一致）
    として返す。**select の 1 条件 1 テストの単体テスト用**。

    本番で `verified` を立てるのは `core.list_queue_files()` だけで、その判定は
    git を実際に見る（`thth.writeback.matches_synced_commit()`）。条件の並び順
    だけを見たい単体テストのために毎回 bare origin + clone を作るのは筋が悪いので、
    ここでは「同期の確認は済んでいる」という前提を**明示して**立てる。

    **その前提自体が正しいかは `tests/test_atlas_fourth_review.py` が本物の
    bare origin + clone + 実プロセスで確かめる**（確認できていないファイルは
    選ばれない・承認は commit として残る）。前提を書かずに既定値で通してしまうと、
    第 3 巡で踏んだ「fixture が本番と違う形をしていたから通っていた」（規約 11）
    の再演になるので、helper の名前と docstring で見えるようにしておく。
    """
    qf = queuefile_mod.parse(path)
    qf.verified = True
    return qf


def commit_and_push_path(path: str, *, message: str = "test") -> bool:
    """`path` が git repo の中なら add・commit・push する（repo でなければ何もしない）。

    push は upstream がある場合だけ（無ければ commit のみ）。戻り値は commit したか。
    """
    dir_path = os.path.dirname(os.path.abspath(path))
    top = subprocess.run(["git", "-C", dir_path, "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True)
    if top.returncode != 0:
        return False
    repo = top.stdout.strip()
    subprocess.run(["git", "-C", repo, "add", "--", path], capture_output=True, text=True)
    committed = subprocess.run(["git", "-C", repo, "commit", "-m", message],
                                capture_output=True, text=True)
    if committed.returncode != 0:
        return False
    has_upstream = subprocess.run(["git", "-C", repo, "rev-parse", "@{u}"],
                                   capture_output=True, text=True)
    if has_upstream.returncode == 0:
        subprocess.run(["git", "-C", repo, "push"], capture_output=True, text=True)
    return True


@pytest.fixture
def thth_root(tmp_path, monkeypatch):
    """THTH_ROOT を隔離したディレクトリに向ける（state/lock がテスト間で衝突しない）。"""
    root = tmp_path / "thth_root"
    root.mkdir()
    monkeypatch.setenv("THTH_ROOT", str(root))
    return str(root)


def init_real_repo(tmp_path, subdir: str) -> str:
    """queue_dir を持つ、利用者 repo 相当の**実 git repo**（bare origin 付き）を作る。

    `writeback.sync_repo()` の fail-closed 化（外部レビュー第 3 巡 P1）で、
    `repo_dir` は「存在しない」以外は git repo・origin・同期成功が要る形に
    なった。本番の利用者 repo は元々そうなっている（`accounts/*.json` の
    `repo_dir` はすべて実クローン）ので、テストの既定 repo_dir もそれに合わせる。
    `init_git_pair()` と同じ流儀（bare → seed → clone）だが、置くのは
    queue_dir 直下の `.gitkeep` だけ（各テストは `write_queue_file()` で queue
    ファイルを直接・未追跡のまま書き込む。push しないので `.md` と衝突しない）。
    フェッチしても新しい commit は無いので、同期は毎回 trivially 成功する。
    """
    pair = init_git_pair(tmp_path / subdir, seed_content="", seed_name=".gitkeep")
    return pair["work"]


@pytest.fixture
def nigamilab_repo(tmp_path):
    """queue_dir を持つ、利用者 repo 相当のディレクトリ（実 git repo。`init_real_repo()` 参照）。"""
    return init_real_repo(tmp_path, "nigamilab")


def make_account_json(accounts_dir: str, name: str, *, repo_dir: str, **overrides) -> str:
    data = {
        "account": name,
        "project": "nigamilab",
        "media": "threads",
        "handle": "nigamilab",
        "user_id": "123",
        "repo_dir": repo_dir,
        "queue_dir": "docs/sns/queue",
        "replies_dir": "data/sns/replies",
        # **本番の台帳と同じ既定**（masaru 受け入れ条件 2026-09-10）。
        # 「複数本の日時指定が効く」ためには、当て推量の間隔・静かな時間帯が
        # 明示した `publish_at` を上書きしてはいけない。fixture がここだけ本番と
        # 違う形をしていると、上書きの事故がテストでは見えない（規約 11）。
        "quiet_hours": None,
        "min_interval_hours": 0,
        "collect_days": 14,
        "hashtags": False,
        "stale_days": 7,
        "env": os.path.join(repo_dir, "..", "nonexistent.env"),
        "token": os.path.join(repo_dir, "..", "nonexistent.token"),
        "ping": "wrapper",
        "timeout": 300,
        "dry_run_env": "THTH_DRY_RUN",
        "production": False,
    }
    data.update(overrides)
    os.makedirs(accounts_dir, exist_ok=True)
    path = os.path.join(accounts_dir, f"{name}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return path


@pytest.fixture
def isolated_account_factory(thth_root, nigamilab_repo, monkeypatch):
    """`isolated_account` の中身をテストごとの台帳上書きに対応させたファクトリ。

    `thth.accounts.APP_DIR` を差し替えて、**打った人の実物の台帳**
    （`$THTH_ROOT/accounts/*.json`・repo_dir が実クローンを指している）を
    読みにも書きにも行かせない。repo に台帳は無い（2026-09-14 に 6 本を
    `git rm`・設計 v2 §3）が、`THTH_ROOT` を向け損ねれば実物に届いてしまう。
    """
    import thth.accounts as accounts_mod

    fake_app_dir = os.path.dirname(thth_root)
    accounts_dir = os.path.join(fake_app_dir, "accounts")
    monkeypatch.setattr(accounts_mod, "APP_DIR", fake_app_dir)
    # subprocess 越し（bin/thth を別プロセスで呼ぶロック・inflight・round-trip 系の
    # テスト）でも同じ隔離した accounts/ を見るように、環境変数でも渡しておく。
    monkeypatch.setenv("THTH_APP_DIR", fake_app_dir)
    # **置き場を明示する**（設計 v2 §3「台帳を repo の外へ」・v2-2a）。
    #
    # `accounts_dir_info()` の解決は (a) `$THTH_ACCOUNTS_DIR` → (b) `$THTH_ROOT/accounts`
    # → (c) 互換の app repo `accounts/` の順。**この fixture が置く台帳は (c) に
    # 当たる**ので、明示しないと隔離したテストが軒並み「互換」経路に落ちる。実害が
    # 2 つあった:
    #   - 互換の警告（「台帳が repo の中にあります」）が **stderr に混ざる**。
    #     `test_run_missing_env` は出力に `env` の 3 文字が出ないことを見ているので、
    #     tmp パスを含む警告 1 行でその assert が壊れる。
    #   - (b)(c) の判定は `os.path.isdir()` を呼ぶ。`os.path.isdir` を丸ごと
    #     monkeypatch するテスト（`test_comparability`）では、その偽物が台帳の
    #     置き場の判定まで巻き込んで「台帳が無い」になる。
    # **ここは台帳の置き場を試す場ではない**（それは `tests/test_accounts_dir.py` と
    # `tests/test_fresh_install.py` の仕事）。隔離した置き場を一意に名指しして、
    # 解決の順番に依存させない。
    monkeypatch.setenv("THTH_ACCOUNTS_DIR", accounts_dir)

    def _make(name: str = DEFAULT_ACCOUNT_NAME, *, repo_dir: str | None = None, **overrides) -> dict:
        repo_dir = repo_dir or nigamilab_repo
        make_account_json(accounts_dir, name, repo_dir=repo_dir, **overrides)
        return {
            "name": name,
            "accounts_dir": accounts_dir,
            "repo_dir": repo_dir,
            "queue_dir": os.path.join(repo_dir, "docs", "sns", "queue"),
        }

    return _make


@pytest.fixture
def isolated_account(isolated_account_factory):
    """既定の台帳（production: false・env/token 無し）1 本を隔離した状態で返す。"""
    return isolated_account_factory()


def run_thth(args, env=None, cwd=None, stdin=None) -> subprocess.CompletedProcess:
    """`bin/thth` をサブプロセスで呼ぶ（プロセス境界が要るテスト用: ロック・inflight）。

    `stdin` を渡すとその文字列を標準入力に流す（`thth app set --secret-stdin`・
    `thth token set --stdin` のような**端末から読ませない**経路の試験用。
    渡さなければ今までどおり継承する）。
    """
    full_env = dict(os.environ)
    # サブプロセスの `thth` には monkeypatch（はてなの柵）が効かないので、loopback 以外へは出さない
    # （`httpsafe.TEST_LOOPBACK_ONLY_ENV`・監査 S6 中-1）。試験が明示して外すことはできる。
    full_env["THTH_TEST_LOOPBACK_ONLY"] = "1"
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, BIN_THTH, *args],
        capture_output=True, text=True, env=full_env, cwd=cwd, input=stdin,
    )


def approve_via_cli(path, *, by: str | None = None, extra: list | None = None):
    """`thth approve` の二段確認をまとめて行う（テスト用）。

    一段目（`--confirm` 無し）は**本文と digest を表示して何も書き換えずに終わる**
    （masaru 指示 2026-09-10「AI との対話の中から承認できるようにしたい」）。
    二段目でその digest を渡すと承認される。テストは中身の確認が目的ではないので、
    ここで 2 回呼ぶ。**一段目が非ゼロで終わることも確かめる**（承認していない）。
    """
    first = run_thth(["approve", str(path)])
    assert first.returncode == 1, f"一段目が承認してしまった: {first.stdout}{first.stderr}"
    digests = [line.split(": ", 1)[1].strip() for line in first.stdout.splitlines()
               if line.startswith("digest: ")]
    if not digests:
        # **digest が出ないのは「承認に到達しなかった」**（2026-09-12）。
        # 以前はここで AssertionError にしていたので、**道具が正しく承認を
        # 断ったときに、テストの助け手のほうが落ちていた。** 断られたことを
        # 呼び出し側が見られるように、一段目の結果をそのまま返す。
        return first
    # `--by` は必須（kopicha セッション指摘 2026-09-10: 既定でホスト名が入っていた）。
    # テストは中身の確認が目的なので、指定が無ければ「テスト」と名乗る。
    args = ["approve", str(path), "--confirm", digests[0], "--by", by or "テスト"]
    return run_thth(args + list(extra or []))


def revoke_in_ledger(path, account: str, *, reason: str = "テストの取り消し"):
    """VM の承認の台帳に取り消しを書く（テスト用・4.4.1）。

    4.4.0 までは試験が repo の `status: approved` を draft に書き換えて「公開の最中の取り消し」を
    作っていた。4.4.1 から承認は台帳にあり repo は元から draft なので、`thth revoke` と同じ台帳の
    取り消しをここで直に書く（意味は同じ: 最後の関門が止めるか）。
    """
    from thth import approval_ledger, jst
    approval_ledger.record([{
        "account": account, "file": approval_ledger.rel_key(str(path)),
        "repo": approval_ledger.repo_root_of(str(path)),
        "state": approval_ledger.REVOKED, "via": "test",
        "fields": {"revoked_at": jst.iso(), "revoked_by": "テスト", "revoked_reason": reason}}])


def run_git(repo_dir: str, args: list) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, text=True)
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result


def init_git_pair(tmp_path, *, seed_content: str, seed_name: str = "a.md"):
    """`git init --bare` を origin にした隔離 clone を作る（発注 §5 受け入れ 11）。

    origin（bare）→ seed（初回 commit・push）→ work（origin から clone。THTH が
    ここで書き戻す）の 3 者を作り、`work` の queue_dir パスを返す。
    """
    bare = str(tmp_path / "origin.git")
    seed = str(tmp_path / "seed")
    work = str(tmp_path / "work")

    subprocess.run(["git", "init", "--bare", "-b", "main", bare], check=True,
                    capture_output=True, text=True)
    subprocess.run(["git", "init", "-b", "main", seed], check=True, capture_output=True, text=True)
    run_git(seed, ["config", "user.email", "thth-test@example.invalid"])
    run_git(seed, ["config", "user.name", "thth-test"])

    queue_dir = os.path.join(seed, "docs", "sns", "queue")
    os.makedirs(queue_dir, exist_ok=True)
    with open(os.path.join(queue_dir, seed_name), "w", encoding="utf-8") as f:
        f.write(seed_content)
    run_git(seed, ["add", "-A"])
    run_git(seed, ["commit", "-m", "seed"])
    run_git(seed, ["remote", "add", "origin", bare])
    run_git(seed, ["push", "-u", "origin", "main"])

    subprocess.run(["git", "clone", bare, work], check=True, capture_output=True, text=True)
    run_git(work, ["config", "user.email", "thth-test@example.invalid"])
    run_git(work, ["config", "user.name", "thth-test"])

    return {"bare": bare, "seed": seed, "work": work,
            "queue_dir": os.path.join(work, "docs", "sns", "queue")}


def is_refusal(err: str, code: str, *, with_tail: bool = False) -> bool:
    """断りの stderr が「理由の符丁 1 行＋打てる報告の 1 行」か（3.1.2 §3.5・3.3.0 B3）。

    3.3.0 から 2 行目は account と理由の符丁を埋めた `report_inbox.refusal_line()`。
    account は命令と台帳しだいで `<account>` のままになるので、ここでは形と符丁だけ見る。
    """
    lines = err.strip().splitlines()
    # 段 B（前向きな断り）: 1 行目の符丁と最後の報告の行の間に、目録の 3 つ（なぜ・通すには・もっと良く）の行。
    # 目録の口（`thth/refusal.py`）にまだ寄せていない口は、今までどおり間に何も無い。
    # `with_tail=True` は寄せた口の試験用: 間が目録の 3 つの行と一致し、空では通さない（段 B の直し 6）。
    from thth import refusal
    return (len(lines) >= 2 and lines[0] == code
            and lines[1:-1] in (([] if not with_tail else None), refusal.tail(code, lines[0]))
            and (not with_tail or bool(lines[1:-1]))
            and lines[-1].startswith("report_channel: thth report file ")
            and f'--title "{code} で断られた"' in lines[-1])
