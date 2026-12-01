"""accounts/<account>.json の読みと形式検査（設計 §4.2）。"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import sys
import urllib.parse

from . import refusal_catalog

# この thth アプリ repo 自身の場所（thth/ パッケージの 1 つ上）。
# VM では $THTH_ROOT/app がここに一致する。
#
# **v2-2a まで `accounts/` は常にここ基準だった**（台帳は app repo に commit する・
# 設計 v1 §4.2）。設計 v2 §3「台帳を repo の外へ」（masaru 裁定 2026-09-13「出す」）で
# それを変えた——正は `$THTH_ROOT/accounts/`、ここ基準の `accounts/` は
# **互換の最後の手段**（`accounts_dir_info()` を読むこと）。
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 台帳の置き場を明示で差し替える環境変数（いちばん強い）。
ACCOUNTS_DIR_ENV = "THTH_ACCOUNTS_DIR"

# `accounts_dir_info()["source"]` が返す値。
SOURCE_ENV = "env"            # $THTH_ACCOUNTS_DIR
SOURCE_ROOT = "root"          # $THTH_ROOT/accounts（**正**）
SOURCE_APP_REPO = "app_repo"  # app repo の accounts/（**互換・1 版だけ**）

LEGACY_WARNING = ("台帳が repo の中にあります。"
                  "`thth account migrate` で外へ出してください")

# 6.2.0: `ping`・`timeout`・`dry_run_env`（watchtower の `wt-run` の名残）は必須から外した（設計 起こし方 L18）。
# 書いてある台帳は断らない（読む所の無い欄はそのまま残る）。`timeout` ははてな・WordPress の口だけが読む（任意）。
REQUIRED_FIELDS = [
    "account", "project", "media", "handle", "repo_dir", "queue_dir",
    "replies_dir", "quiet_hours", "min_interval_hours", "collect_days",
    "hashtags", "stale_days", "env", "token", "production",
]


# **監視語**（設計 3.1.0 §3）。台帳の任意項目 `watch_words`——account ごとに
# **管理者が入れる**（`thth admin watch set`）。道具（LLM）は語を選ばない
# （masaru 裁定 3.1.0 §7-2）。`thth morning` の第 3 段（世間）がこの語だけを
# `where` に渡し、語が無い account はその段を `no_watch_words` で飛ばす。
WATCH_WORDS_MAX = 5
WATCH_WORD_MAX_CHARS = 40


def valid_watch_words(value) -> bool:
    """台帳の `watch_words` として受け取れる形か（他の項目と同じく loader が見る）。

    受け取るのは**空でない文字列の配列**（最大 `WATCH_WORDS_MAX` 語・1 語
    `WATCH_WORD_MAX_CHARS` 字まで・制御文字なし）。**空の配列は正しい**
    （「監視語を入れていない」）。
    """
    if not isinstance(value, list) or len(value) > WATCH_WORDS_MAX:
        return False
    for word in value:
        if not isinstance(word, str) or not word.strip():
            return False
        if len(word) > WATCH_WORD_MAX_CHARS:
            return False
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in word):
            return False
    return True


# **プロフィールのリンク**（設計 3.7.0 §A1）。台帳の任意項目 `profile_links`——
# click を投稿単位で数えるとき、プロフィールのリンクと同じリンク先の投稿は日次に
# プロフィールからのクリックが混ざるので数えない（`click_attribution`）。道具は
# プロフィールを読みに行かない（推測しない）——人が台帳に書く。
PROFILE_LINKS_MAX = 5


def valid_profile_links(value) -> bool:
    """`profile_links` として受け取れる形か（http(s) の URL の配列・最大 5 つ）。"""
    if not isinstance(value, list) or len(value) > PROFILE_LINKS_MAX:
        return False
    for url in value:
        if (not isinstance(url, str) or not url.startswith(("https://", "http://"))
                or len(url) > 2048 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)):
            return False
    return True


def watch_words(account_cfg: dict) -> list:
    """台帳の監視語（無ければ空）。**推測で語を足さない。**"""
    value = (account_cfg or {}).get("watch_words")
    return [word.strip() for word in value] if isinstance(value, list) else []


# 3.12.0 の台帳の項目 `approval`（none/publish/all）は 3.13.0 で無くなった（承認ページを消した）。
# 台帳に残っていても**読まずに通す**（`thth account status` が「古い項目」と 1 行言う）。
IGNORED_FIELDS = ("approval",)

# **安全装置の数値**（設計 3.12.0 §3.3）。口座ごと・持ち主が値を決める（上げる方向も）。
# 運営者は上限を押し付けないが、既定値は置く。**段 3（設計 上限と連投の柵 §8.4）から値は柵の表から引く**
# （`limits_config.TableDefaults`・鍵は今の鍵のまま）。下の `_GUARD_FALLBACK` は媒体の台帳が検査を通らない
# ときだけ返す 4.1.0 の数（柵は `invalid_media_traits` で断る）。
_GUARD_FALLBACK = {
    "daily_max_posts": 8,      # JST の 1 日の公開の上限（表 `post.daily`）
    "daily_max_retracts": 5,   # JST の 1 日の削除の上限（表 `retract.daily`）
    "burst": {"count": 3, "minutes": 10},  # 公開と削除の合計がこれを超えたら口座を止める（表 `post.burst`）
    "hold_minutes": 0,         # 今すぐの公開を待たせる分（0 は待たない・表の行でない）
    # 反応（再投稿・いいね・その取り消し）の JST の 1 日の上限（設計 3.15.0 §2.5・表 `reaction.daily`）。
    # **公開の枠（daily_max_posts・burst）とは別に数える**——返信 4 件にいいねした
    # だけで公開が止まらないように。
    "daily_max_reactions": 50,
}


def _guard_defaults():
    from .limits_config import TableDefaults
    return TableDefaults({"daily_max_posts": "post.daily", "daily_max_retracts": "retract.daily",
                          "burst": "post.burst", "daily_max_reactions": "reaction.daily"},
                         {"hold_minutes": 0}, _GUARD_FALLBACK)


GUARD_DEFAULTS = _guard_defaults()
GUARD_INT_MAX = {"daily_max_posts": 1000, "daily_max_retracts": 1000, "hold_minutes": 1440,
                 "daily_max_reactions": 1000}
BURST_COUNT_MAX = 1000
BURST_MINUTES_MAX = 1440


def _plain_int(value) -> bool:
    return type(value) is int


def valid_guard_value(key: str, value) -> bool:
    """安全装置の 1 項目として受け取れる形か（loader と設定の口が同じものを見る）。"""
    if key == "burst":
        return (type(value) is dict and set(value) == {"count", "minutes"}
                and _plain_int(value["count"]) and 1 <= value["count"] <= BURST_COUNT_MAX
                and _plain_int(value["minutes"]) and 1 <= value["minutes"] <= BURST_MINUTES_MAX)
    if key == "hold_minutes":
        return _plain_int(value) and 0 <= value <= GUARD_INT_MAX[key]
    if key in ("daily_max_posts", "daily_max_retracts", "daily_max_reactions"):
        return _plain_int(value) and 0 <= value <= GUARD_INT_MAX[key]
    return False


def is_invite_account(account_cfg: dict) -> bool:
    provenance = (account_cfg or {}).get("provenance")
    return isinstance(provenance, dict) and provenance.get("created_via") == "invite"


def _media_default(rows, media, default):
    """口座の媒体の行の既定（はてなの口座は `entry.daily` など）。引けなければ表の代表の既定。"""
    if not rows or not (isinstance(media, str) and media):
        return default
    try:
        from . import limits_policy
        value = limits_policy.default_value(sorted(rows, key=lambda r: r != "post.burst")[0], media=media)
    except (ValueError, KeyError):
        value = None
    return default if value is None else value


def guard_limits(account_cfg: dict) -> dict:
    """安全装置の数値（今の鍵の形）。`min_interval_hours` と `quiet_hours` は既存の項目。

    段 3: 台帳の `limits`（行の id）が今の鍵より勝つ（`burst` は SNS の口座が `post.burst`・はてなの口座が
    `entry.burst`、`daily_max_posts` は `post.daily`／`entry.daily` など）。無い項目は既定（柵の表から）。
    """
    from . import limits_config
    cfg = account_cfg or {}
    media = cfg.get("media")
    out = {}
    for key, default in GUARD_DEFAULTS.items():
        value = None
        rows = limits_config.rows_for_alias("account", key, media)
        # SNS の `burst` は投稿の行（`post.burst`）を代表にする（返信の行は `limits_config.explicit` で別に引く）
        for rule_id in sorted(rows, key=lambda r: r != "post.burst"):
            given = limits_config.explicit("account", cfg, rule_id)
            if given is not None and given[1] == "limits":
                value = given[0]
                break
        if value is None:
            value = cfg.get(key)
            if value is None or not valid_guard_value(key, value):
                value = _media_default(rows, media, default)
        out[key] = dict(value) if isinstance(value, dict) else value
    return out


class AccountError(Exception):
    """台帳が無い・壊れている・必須項目が足りない。"""


class AccountStopped(AccountError):
    """Known account was stopped before dispatch; never a publish ambiguity."""


class AccountLeaving(AccountStopped):
    """Exit currently holds the exclusive lease; readers must never wait."""


class AccountConfig(dict):
    def copy(self):
        value=AccountConfig(self)
        value._thth_account_name=self._thth_account_name
        return value


# --------------------------------------------------------------------------
# 雛形のダミー値（監査 2・C10「あるべきもの 9」・masaru 裁定 2026-09-13
# 「手がかかっても最善を」）
# --------------------------------------------------------------------------
#
# `thth account add` は `accounts.example/<media>.json` の雛形を写して 1 本書く。
# 雛形には**そのままでは絶対に通らない値**が入っている（`redirect_uri` は
# `https://example.invalid/`、Mastodon の `instance` は `https://mastodon.example`、
# handle は `demo`）。**その 1 本で `thth auth` を打つ人は、どこにも書かれていない
# 手作業を 2 つ挟む必要があった**——しかも `thth doctor` は何も言わなかった。
# 設計 v2 §3 の狙いは「見つかった瞬間に 1 回で成功する」なので、**道具のほうが
# 名指しで言う**。ここは「どの値が雛形のままか」の 1 か所の知識で、
# `thth doctor`（言う）と `thth auth`（進ませない）の両方が読む。
DUMMY_REDIRECT_URI_HOST = "example.invalid"
DUMMY_INSTANCE_HOST = "mastodon.example"
# 媒体ごとの雛形の handle。**「`demo` を含む」では見ない**——`demo-band` のような
# 実在の綴りを巻き込む。雛形の値と丸ごと一致したときだけダミーと呼ぶ。
DUMMY_HANDLES = {"threads": ("demo",), "mastodon": ("demo",), "facebook": ("0",), "instagram": ("0",),
                 "bluesky": ("demo.bsky.social",), "hatenablog": ("demo",)}
# はてなの雛形（設計 4.0 S1 §3.3）。口座の `blog_id` と主体の `blogs[].blog_id`・`hatena_id`。
DUMMY_BLOG_ID = "demo.hatenablog.com"
DUMMY_HATENA_ID = "demo"
# はてなの口座の `link_base`（設計 4.0 S2 §4.2・§16）の雛形。ホストで見る（`redirect_uri` と同じ）。
DUMMY_LINK_BASE_HOST = "example.invalid"

_DUMMY_NEXT = {
    **refusal_catalog.fix_view("accounts._DUMMY_NEXT"),
    # `handle`・`instance` は欄の名前（1 語で符丁の形でない）なので目録に載らない。文はここに置く。
    "handle": ("そのアカウントの本物の handle を台帳の `handle` に入れてください"
               "（Bluesky は `name.bsky.social`・Mastodon は `@` を除いた利用者名・"
               "導入文書 §4）。"),
    "instance": ("自分のインスタンスの URL を "
                 "`thth account add <name> --instance https://<instance>` か、"
                 "台帳の `instance` に入れてください（導入文書 §4）。"),
}


def redirect_uri_is_dummy(value) -> bool:
    """`redirect_uri` が雛形のダミー（`https://example.invalid/`）か。

    **ホスト名で見る**（末尾の `/` の有無・`?` 付きの綴りで擦り抜けないように）。
    """
    return bool(value) and DUMMY_REDIRECT_URI_HOST in str(value)


def link_base_is_dummy(value) -> bool:
    """`link_base` が雛形のダミー（`https://example.invalid/`）か。ホスト名で見る。"""
    if not isinstance(value, str) or not value:
        return False
    try:
        return (urllib.parse.urlsplit(value).hostname or "") == DUMMY_LINK_BASE_HOST
    except ValueError:
        return False


def valid_link_base(value) -> bool:
    """はてなの口座の `link_base` として受け取れるか（https・ホストあり・query／fragment／利用者名なし）。"""
    if not isinstance(value, str) or len(value) > 2048 or not value.startswith("https://"):
        return False
    from . import httpsafe
    try:
        httpsafe.validated_url(value, base=True)
    except httpsafe.EndpointRejected:
        return False
    return True


def link_base(cfg) -> str | None:
    """変換が相対リンクの基準に使う URL（末尾は `/`）。無い・雛形のダミーなら None（断る側）。"""
    value = (cfg or {}).get("link_base")
    if not valid_link_base(value) or link_base_is_dummy(value):
        return None
    return value if value.endswith("/") else value + "/"


def dummy_fields(cfg: dict) -> list[dict]:
    """台帳のうち**雛形のダミーのまま**の欄を並べる（`thth doctor` が名指しする）。

    返すのは `{"field", "value", "next"}` の並び。空なら「ダミーは残っていない」。
    **判定するだけで、何も直さない**（値を直すのは人の手・設計 §4.2）。
    """
    out: list[dict] = []
    media = cfg.get("media")

    def 足す(field: str, value) -> None:
        out.append({"field": field, "value": str(value), "next": _DUMMY_NEXT[field]})

    if redirect_uri_is_dummy(cfg.get("redirect_uri")):
        足す("redirect_uri", cfg.get("redirect_uri"))
    handle = (cfg.get("handle") or "").strip().lstrip("@")
    if handle and handle in DUMMY_HANDLES.get(media, ()):
        足す("handle", cfg.get("handle"))
    instance = cfg.get("instance")
    if instance and DUMMY_INSTANCE_HOST in str(instance):
        足す("instance", instance)
    # はてな（設計 4.0 S1 §3.3）: 口座の `blog_id`、主体の台帳の `hatena_id`・`blogs[]`。
    if media == "hatenablog" and str(cfg.get("blog_id") or "").strip().lower() == DUMMY_BLOG_ID:
        足す("blog_id", cfg.get("blog_id"))
    if media == "hatenablog" and link_base_is_dummy(cfg.get("link_base")):
        足す("link_base", cfg.get("link_base"))
    if cfg.get("kind") == "hatena" and "principal" in cfg:
        if cfg.get("hatena_id") == DUMMY_HATENA_ID:
            足す("hatena_id", cfg.get("hatena_id"))
        for blog in cfg.get("blogs") or []:
            if isinstance(blog, dict) and blog.get("blog_id") == DUMMY_BLOG_ID:
                足す("blog_id", blog.get("blog_id"))
                break
    return out


def thth_root() -> str:
    """state・logs の置き場の基準。設計 §3.1 の $THTH_ROOT。

    優先順位:
      1. 環境変数 `THTH_ROOT`（systemd unit が渡す）
      2. **app repo の basename が "app" なら、その親**（VM の `$THTH_ROOT/app` 配置）
      3. **repo から走っているとき**（`APP_DIR` に `.git` か `bin/thth` がある）は
         app repo 自身（Mac 手元・pytest。.gitignore の state/・logs/ と対応）
      4. それ以外＝`pip install` で入った道具は `$XDG_DATA_HOME/thth`、無ければ `~/.thth`

    2 を足した理由（2026-09-09・最初の本番投稿で踏んだ）: VM で masaru が手で
    `thth send` を打つと `THTH_ROOT` が無いので state が `/srv/thth/app/state/` に、
    timer から走ると unit が渡すので `/srv/thth/state/` に出来ていた。**置き場が
    2 つに割れると、ロックも inflight も別物になる**。§3.7 で「ロックを core の
    入口に置く」と直したのに、パスが割れていては同じ穴が開く（timer が走っている
    最中の手打ちがロックを踏まない）。**同じ機械の上では、呼び方が違っても同じ
    場所を指す**ことをコードで保証する。

    4 を足した理由（監査 1・P1-2・2026-09-13）: `pip install thth` で入れた人が
    `THTH_ROOT` を設定せずに打つと、`APP_DIR` は **`site-packages/`** になる。
    台帳も state も share の outbox（横断の泉の名残——`share.py` ごと T5-1 で
    消えた。当時はまだあった）も塩も仮名も、そこに落ちていた——
    **`pip install --upgrade thth` が黙って全部消す**（wheel の入れ替えで
    site-packages の中身が作り直される）。しかも消えたことは誰にも言われない。
    **道具の入れ替えで利用者のデータが消える置き場は、置き場ではない。**

    「repo から走っているか」は `APP_DIR` に `.git`（worktree では**ファイル**）か
    `bin/thth` があるかで見る。site-packages にはどちらも無い。
    """
    env = os.environ.get("THTH_ROOT")
    if env:
        return env
    if os.path.basename(APP_DIR) == "app":
        return os.path.dirname(APP_DIR)
    if running_from_repo():
        return APP_DIR
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return os.path.join(xdg, "thth")
    return os.path.join(os.path.expanduser("~"), ".thth")


def common_root() -> str:
    """共通の根（括りをまたぐ物の置き場）。括りの設計 §2.1 の `/srv/thth/` そのもの。

    置く物: private/（管理者の資格・署名の鍵）・state/_admin・state/_webhook・state/_meta・
    state/_media・state/_app.lock・worker の控え・app の設定・`workspaces.json`。
    守りの検査（ある道がサーバの置き場の中か）もこの根で見る（括りの根は共通の根の中にある）。
    """
    return thth_root()


def ws_root() -> str:
    """括りの根（1 つの括りの物の置き場）。設計 §2.1 の `ws/<括り>/`。

    置く物: accounts/・state/<口座>/・logs/・principals/・registers/・stores/・adaccounts/・
    waba/・repos/・secrets/ と、括りの中の集計（topics・threads・_leave・_auth・_repos）。

    どの括りか（段 1）: `use_workspace()` の中ならその括り、無ければ環境変数 `THTH_WS`、
    どちらも無ければ `main`。`<共通の根>/ws/<括り>/` があればそこ。`main` は `ws/main/` へ移す夜
    （段 5）までは共通の根にいるので、`ws/main/` が無ければ共通の根を返す（今の本番と同じ）。
    それ以外の括りでフォルダが無ければ `workspace_unavailable` で断る（黙って根に倒さない）。

    **main の 2 つの形を見分けるのは `workspace_dir()` の 1 か所だけ**（段 5・`tools/ws_move_main.py`）:
    `ws/main/` があれば移したあと、無ければ移す前。移す台本は中身を `ws/.main-staging/` に集めてから
    最後に 1 回の rename で `ws/main` にするので、半分だけ移った `ws/main/` は見えない。移す・戻すの
    途中は印 `ws/.main-move/MOVING` があり、その間は main を `workspace_moving` で断る（R11: 名指しの
    無い打ち方が、半分空の根を黙って main として読まない）。

    **accounts.py の外で `thth_root()` を呼ばない**（tests/test_ws_roots.py の柵）。
    """
    return workspace_dir(current_workspace())


WS_ENV = "THTH_WS"
MAIN_WS = "main"
# 段 5（main を `ws/main/` へ移す夜）の印。`tools/ws_move_main.py` と同じ綴り（tests/test_ws_main_move.py が照らす）。
MAIN_MOVE_DIR = ".main-move"
MAIN_MOVING_MARK = "MOVING"
# 段 6（VM の上では括りの名指しが要る）の印。`<共通の根>/ws/.name-required` があれば、`cli._require_workspace_name`
# が括りの中の命令を名指し（`THTH_WS`・鍵）無しでは断る。6.1.0 からは VM（`server_install()`）なら印が無くても断る。
# 印は、VM の外（手元の試しの置き場など）で同じ断りを立てたいときに使う。
NAME_REQUIRED_MARK = ".name-required"
# 段 6 の逃がしの印（6.1.0・masaru 11/30「入れる・1 週間は待たない」）。`<共通の根>/ws/.name-optional` があれば、
# VM でも印 `.name-required` があっても、名指しの無い打ち方を今までどおり main と読む。版のあとに見落とした呼び手が
# 出ても、版を戻さずに `touch` 1 つで逃がすための物。期限は NAME_OPTIONAL_UNTIL の版まで（版がそこに届くと
# tests/test_ws_name_required.py が赤になり、逃がしの道ごと外すのを止めない）。2 つ目の括りを開く前に外す。
# 12/2: ラッパの既定の main（masaru「はい、残す」）と同じく、版の数字は目安で条件は 2 つ目の括りの前。6.2.0 → 7.0.0。
NAME_OPTIONAL_MARK = ".name-optional"
NAME_OPTIONAL_UNTIL = "7.0.0"
WS_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_WS_CTX: contextvars.ContextVar = contextvars.ContextVar("thth_workspace", default=None)


class WorkspaceError(AccountError):
    """括りの名が違う・括りのフォルダが無い。"""


def current_workspace() -> str:
    """今入っている括りの名。"""
    name = _WS_CTX.get() or os.environ.get(WS_ENV) or MAIN_WS
    if not WS_NAME.match(name):
        raise WorkspaceError("workspace_name_invalid")
    return name


def workspaces_base() -> str:
    return os.path.join(common_root(), "ws")


def server_install() -> bool:
    """VM の据え付けの形か: 道具が置き場の中の `app/` にあり（`<根>/app`）、その根を置き場として使っている。

    VM の `/srv/thth/app/bin/thth` は、`THTH_ROOT=/srv/thth` を付けても付けなくてもこの形。手元の repo・worktree・
    pip で入れた物（`app/` の外）と、写しのコードを別の根で動かす物（monban の thth-trial）はこの形でない。
    """
    if os.path.basename(APP_DIR) != "app":
        return False
    try:
        return os.path.realpath(os.path.dirname(APP_DIR)) == os.path.realpath(common_root())
    except OSError:
        return False


def workspace_name_optional() -> bool:
    """段 6 の逃がしの印があるか（あれば名指しの無い打ち方を main と読む・NAME_OPTIONAL_UNTIL の版まで）。"""
    return os.path.lexists(os.path.join(workspaces_base(), NAME_OPTIONAL_MARK))


def workspace_name_required() -> bool:
    """括りを名指ししない打ち方を断るか（段 6）。

    6.1.0 から: VM の据え付け（`server_install()`）なら印が無くても断る。VM の外は印 `.name-required` があれば断る。
    逃がしの印 `.name-optional` があれば、どちらでも断らない（今までどおり main と読む）。
    """
    if workspace_name_optional():
        return False
    return os.path.lexists(os.path.join(workspaces_base(), NAME_REQUIRED_MARK)) or server_install()


def workspace_dir(name: str) -> str:
    """括りのフォルダ。symlink は断る（置き場の検査と同じ考え）。"""
    if not isinstance(name, str) or not WS_NAME.match(name):
        raise WorkspaceError("workspace_name_invalid")
    path = os.path.join(workspaces_base(), name)
    if os.path.islink(path) or os.path.islink(workspaces_base()):
        raise WorkspaceError("workspace_unavailable")
    if name == MAIN_WS and os.path.lexists(os.path.join(workspaces_base(), MAIN_MOVE_DIR, MAIN_MOVING_MARK)):
        raise WorkspaceError("workspace_moving")
    if os.path.isdir(path):
        return path
    if name == MAIN_WS:
        return common_root()
    raise WorkspaceError("workspace_unavailable")


class use_workspace:
    """`with accounts.use_workspace("garden"):` の中では、括りの根がその括りになる。"""

    def __init__(self, name: str):
        workspace_dir(name)  # 入る前に確かめる
        self.name = name
        self._token = None

    def __enter__(self):
        self._token = _WS_CTX.set(self.name)
        return self.name

    def __exit__(self, *exc):
        _WS_CTX.reset(self._token)
        return False


def account_workspace(account_name: str) -> "use_workspace":
    """口座の名前から括りを引いて、その括りに入る（括りの段 2）。

    **使ってよいのは、括りをまたいで口座を回す VM の常駐（`activity`・`api_requests`）だけ。**
    命令は括りの中で動くので、名前で別の括りへ入ってはいけない。どの括りにも台帳が無い名前は
    `main`（招待を受ける前の口座・今の本番と同じ）。
    """
    return use_workspace(workspace_of_account(account_name) or MAIN_WS)


def list_workspace_dirs() -> list[str]:
    """フォルダのある括りの名（`main` は根にいても含める）。管理者の一覧用。"""
    names = {MAIN_WS}
    base = workspaces_base()
    if os.path.isdir(base) and not os.path.islink(base):
        for entry in sorted(os.listdir(base)):
            full = os.path.join(base, entry)
            if WS_NAME.match(entry) and os.path.isdir(full) and not os.path.islink(full):
                names.add(entry)
    return sorted(names)


def workspace_of_account(account_name: str) -> str | None:
    """口座の名前から括りを引く（設計 §2.2: 名前は全体で 1 つ。写しの表を作らず台帳を探す）。"""
    if not isinstance(account_name, str) or not name_is_safe(account_name):
        return None
    found = [ws for ws in list_workspace_dirs()
             if os.path.isfile(os.path.join(workspace_dir(ws), "accounts", account_name + ".json"))]
    if len(found) > 1:
        raise WorkspaceError("account_in_two_workspaces")
    return found[0] if found else None


def workspace_of_project(project: str) -> str | None:
    """project の名前から括りを引く（括りの段 4 の準備・`thth map collect <project>` の timer の入口）。

    台帳の `project` 欄を全部の括りで見る（写しの表を作らない）。どの括りの台帳にも無ければ None。
    2 つの括りに同じ project の口座があれば、どちらとも決めずに断る（`project_in_two_workspaces`）。
    読めない台帳は飛ばす（その口座を map が拾わないのと同じ・`map_store.project_accounts`）。
    """
    found = set()
    for ws in list_workspace_dirs():
        folder = os.path.join(workspace_dir(ws), "accounts")
        if not os.path.isdir(folder) or os.path.islink(folder):
            continue
        for entry in sorted(os.listdir(folder)):
            if not entry.endswith(".json") or not name_is_safe(entry[:-5]):
                continue
            try:
                with open(os.path.join(folder, entry), encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("project") == project:
                found.add(ws)
                break
    if len(found) > 1:
        raise WorkspaceError("project_in_two_workspaces")
    return next(iter(found), None)


def running_from_repo() -> bool:
    """`APP_DIR` が clone（か worktree）か。**`site-packages/` では False。**

    `.git` は clone ならディレクトリ、worktree ならファイルなので `exists` で見る。
    `bin/thth` を併せて見るのは、`.git` を持たない export（tarball を展開しただけの
    置き方）でも従来どおり動かすため。
    """
    return (os.path.exists(os.path.join(APP_DIR, ".git"))
            or os.path.exists(os.path.join(APP_DIR, "bin", "thth")))


def app_dir() -> str:
    """`accounts/` を探す基準。`THTH_APP_DIR` 環境変数で上書きできる（テストが
    subprocess 越しに隔離した accounts/ ディレクトリを指すのに使う。単体テストは
    `accounts.APP_DIR` を直接 monkeypatch してもよい。両方に対応するため、ここは
    毎回 `APP_DIR` を読み直す＝モジュール属性の書き換えを拾える）。"""
    return os.environ.get("THTH_APP_DIR") or APP_DIR


def env_accounts_dir() -> str | None:
    """`$THTH_ACCOUNTS_DIR`。**その場で絶対パスにする**（監査 1・P3）。

    相対パスのまま持ち回ると、**cwd が変わった瞬間に別の場所を指す**——
    timer（`WorkingDirectory` 次第）と手打ちで置き場が割れるし、`thth board` が
    出す 1 行は読んだ人がそのまま `ls` できる綴りでなくなる。`~` も展開する。
    """
    value = os.environ.get(ACCOUNTS_DIR_ENV)
    if not value:
        return None
    return os.path.abspath(os.path.expanduser(value))


def root_accounts_dir() -> str:
    """**正**の置き場（設計 v2 §3「台帳を repo の外へ」）。無くてもこの綴り。"""
    return os.path.join(ws_root(), "accounts")


def legacy_accounts_dir() -> str:
    """app repo の中の `accounts/`（設計 v1 §4.2 の置き場・互換）。"""
    return os.path.join(app_dir(), "accounts")


def accounts_dir_info() -> dict:
    """台帳の置き場を決める（設計 v2 §3・裁定 §7-1「出す」）。

    順番:
      (a) 環境変数 `THTH_ACCOUNTS_DIR`（明示。テストと特殊な配置のため）
      (b) `$THTH_ROOT/accounts/` —— **正**。あればこれ
      (c) それが無ければ **app repo の `accounts/`** —— **互換。1 版だけ**

    **(c) はこの版でも残す。** repo の `accounts/`（6 本）は **2026-09-14 に
    `git rm` した**——VM の `thth account migrate` が済み、board の互換警告が
    消え、次の `thth run` が通ってから（設計 v2 §8 の順番）。それでも (c) を
    残すのは、**(b) を失った機械を止めないための安全網**。VM の `/srv/thth/app`
    は `merge --ff-only` の clone なので、この削除が release に届けば作業ツリー
    からも 6 本が消えるが、(b) を先に見るので稼働には影響しない。
    **(c) を消すのは次の版。**

    **(b) は「ディレクトリがあるか」だけで見る**（中に台帳があるかは見ない）。
    空でもあれば正——`thth account add` を 1 本打った時点で外が正になり、repo の
    台帳は二度と読まれない。「外に足したのに repo の分も混ざって並ぶ」を作らない
    ため（監査 1・P3-12 が見つけたのがまさにそれ）。

    返り値は `{"path": …, "source": …}`。`source` は上の 3 つの定数のどれか。
    どちらも無いときは (b) の綴りを `root` として返す（＝台帳 0 本）。
    """
    outside = root_accounts_dir()
    if ws_root() != common_root():
        # 根の外の括り（`ws/<括り>/`）にいるときは、その括りの台帳だけ。
        # (a) の環境変数と (c) の互換の置き場は根の括り（main）の物なので見ない（括りの段 1）。
        return {"path": outside, "source": SOURCE_ROOT}
    env = env_accounts_dir()
    if env:
        return {"path": env, "source": SOURCE_ENV}
    if os.path.isdir(outside):
        return {"path": outside, "source": SOURCE_ROOT}
    legacy = legacy_accounts_dir()
    if os.path.isdir(legacy):
        return {"path": legacy, "source": SOURCE_APP_REPO}
    return {"path": outside, "source": SOURCE_ROOT}


# 互換の警告は**1 プロセスに 1 行**。`accounts_dir()` は 1 回の実行で何十回も
# 呼ばれるので、毎回出すと画面が警告で埋まって読まれなくなる。
_legacy_warned = False


def reset_legacy_warning() -> None:
    """テスト用。1 プロセスの中で警告をもう一度出させる。"""
    global _legacy_warned
    _legacy_warned = False


def _warn_legacy_once(path: str) -> None:
    global _legacy_warned
    if _legacy_warned:
        return
    _legacy_warned = True
    # **stderr へ出す。** `--json` は stdout に JSON 1 個だけ、という出力契約
    # （設計 §6）を警告で壊さないため。
    print(f"⚠ {LEGACY_WARNING}（{path}）", file=sys.stderr)


def accounts_dir() -> str:
    info = accounts_dir_info()
    if info["source"] == SOURCE_APP_REPO:
        _warn_legacy_once(info["path"])
    return info["path"]


def _expand(value):
    if not isinstance(value, str):
        return value
    value = value.replace("$THTH_ROOT", ws_root())
    if value.startswith("~"):
        value = os.path.expanduser(value)
    return value


SECRET_OUTSIDE = "workspace_secret_outside"


def secret_ref(name: str, suffix: str) -> str:
    """新しく書く台帳の秘密（env・token・consumer）の綴り。

    `main` は今までどおり `~/.config/thth/`（本番の 28 本と同じ・段 5 でも動かさない）。
    ほかの括りは初めから括りの中の `secrets/`（`$THTH_ROOT` は括りの根に展開される）。
    """
    if current_workspace() == MAIN_WS:
        return f"~/.config/thth/{name}{suffix}"
    return f"$THTH_ROOT/secrets/{name}{suffix}"


def secret_path_problem(raw) -> bool:
    """`main` でない括りで、秘密の道が括りの `secrets/` の外を指すか（設計 §3 の段 5 の注）。

    `~` を指す台帳・絶対の道でほかの括りや共通の根を指す台帳を、新しい括りでは読まない
    （括りを消す・移すときに秘密だけが取り残される／ほかの括りの token を読めてしまうのを防ぐ）。
    """
    if current_workspace() == MAIN_WS or not isinstance(raw, str):
        return False
    if raw.startswith("~"):
        return True
    expanded = os.path.normpath(_expand(raw))
    base = os.path.normpath(os.path.join(ws_root(), "secrets"))
    return not os.path.isabs(expanded) or os.path.commonpath([base, expanded]) != base or expanded == base


def dir_is_unreadable(d: str) -> bool:
    """**ディレクトリはあるのに読めない**（権限）か。

    `os.path.exists()` は権限が無いときも False を返す。それをそのまま
    「無い」と言うと、`thth doctor` が **嘘をつく**——台帳はそこに在るのに
    「台帳が無い」と言われた人は、作り直しに行ってしまう（監査 1・P2-2）。
    """
    return os.path.isdir(d) and not os.access(d, os.R_OK | os.X_OK)


# **アカウント名はそのままファイル名になる**（`<accounts_dir>/<name>.json`）。
# 区切りや `..` を混ぜると置き場の外を指せる。`thth account add` の側は前から
# 断っていたが（監査 1・P2-1）、**読む側に検査が無かった**（セキュリティ監査
# 2026-09-14・P2-2）——`thth queue ../../etc/passwd` は `json.JSONDecodeError` を
# 出し、存在しない綴りは `FileNotFoundError` になるので、**返る文言の違いで
# 「そこに何かあるか」を探れた**。書く側と読む側で 1 か所の知識にする。
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


# 名前はそのままファイル名になる。拡張子や `.<用途>.json` の添字を足しても
# どの filesystem の 255 byte 制限にも収まる長さで、上から切る。
NAME_MAX = 64


def name_is_safe(name) -> bool:
    """置き場の中の 1 ファイルに必ず収まる名前か。`.`・`..` は名前ではない。"""
    return (isinstance(name, str) and bool(name) and len(name) <= NAME_MAX
            and bool(NAME_RE.match(name)) and name not in (".", ".."))


def validate_name(name):
    """Shared name check, before filesystem/stop-state observation."""
    if not name_is_safe(name):
        raise AccountError(
            f"アカウント名に使えない字が入っています: {name!r}"
            f"（使えるのは英数字と `_`・`.`・`-` だけ。名前はそのまま"
            f"ファイル名になるので、`/` や `..` は置き場の外を指せます）")


def load_account(name: str) -> dict:
    """`accounts/<name>.json` を読んで検査する。$THTH_ROOT・~ を展開したコピーを返す。

    **「無い」と「読めない」を言い分ける**（監査 1・P2-2）。

    **名前そのものを先に検査する**（セキュリティ監査 2026-09-14・P2-2）。
    置き場の外を指せる綴りは、読む前に同じ 1 つの文言で断る——**存在の探りを
    させない**（在る／無い／壊れているで文言が変わらない）。
    """
    validate_name(name)
    from .leave_gate import require_active
    require_active(name)
    d = accounts_dir()
    path = os.path.join(d, f"{name}.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError as e:
        if dir_is_unreadable(d):
            raise AccountError(
                f"台帳の置き場が読めません（権限）: {d}"
                f"——**無いのではありません。** 権限を直してください") from e
        # 遠くの道（設計 3.14.0 §3.4）: 台帳が無くても `thth login` の鍵で動かせる。
        raise AccountError(f"台帳が無い: {name}（{path}）。thth.me の鍵で動かすなら thth login") from e
    except PermissionError as e:
        raise AccountError(
            f"台帳が読めません（権限）: {path}"
            f"——**無いのではありません。** 権限を直してください") from e
    except OSError as e:
        raise AccountError(f"台帳が読めません: {path}（{e.strerror}）") from e
    except json.JSONDecodeError as e:
        raise AccountError(f"台帳が壊れている: {name}（{e}）") from e
    missing = [k for k in REQUIRED_FIELDS if k not in data]
    if missing:
        raise AccountError(f"{name}: 台帳に項目が足りません: {missing}")
    # **監視語も他の項目と同じ入口で検査する**（設計 3.1.0 §3）。形が違えば
    # 黙って無視せず断る——値そのものは文面に出さない（静的な符丁だけ）。
    if "watch_words" in data and not valid_watch_words(data["watch_words"]):
        raise AccountError(
            f"{name}: 台帳の watch_words が受け取れません（invalid_watch_words・"
            f"空でない文字列を最大 {WATCH_WORDS_MAX} 語・1 語 {WATCH_WORD_MAX_CHARS} 字まで）")
    if "profile_links" in data and not valid_profile_links(data["profile_links"]):
        raise AccountError(
            f"{name}: 台帳の profile_links が受け取れません（invalid_profile_links・"
            f"http(s) の URL を最大 {PROFILE_LINKS_MAX} つ）")
    # 12/1: 予約投稿の時刻の揺らぎ（`thth/post_jitter.py`）。0〜60 の整数のほかは既定に倒さず断る。
    from . import post_jitter
    if post_jitter.KEY in data and not post_jitter.valid(data[post_jitter.KEY]):
        raise AccountError(
            f"{name}: 台帳の {post_jitter.KEY} が受け取れません（invalid_post_jitter・"
            f"0〜{post_jitter.MAX_MINUTES} の整数の分。0 は揺らさない。"
            f"直すなら thth account set {name} {post_jitter.KEY} <分> --by <名前>）")
    # 4.4.1 ⑦: hub の承認の番号の無い確定を断る口座（`require_gate: true`）。真偽以外は断る。
    if "require_gate" in data and type(data["require_gate"]) is not bool:
        raise AccountError(
            f"{name}: 台帳の require_gate が受け取れません（invalid_require_gate・true か false）")
    # 会話の続く投稿の取り直し（4.4.0・`thth/reply_follow.py`）。形が違えば既定に倒さず断る。
    from . import reply_follow
    if "reply_follow" in data and not reply_follow.valid(data["reply_follow"]):
        raise AccountError(
            f"{name}: 台帳の reply_follow が受け取れません（invalid_reply_follow・鍵は "
            f"enabled（true/false）・every_minutes（5〜1440）・live_hours（1〜720）・max_posts（0〜50））")
    # 安全装置（設計 3.12.0）。知らない値は黙って既定に倒さず断る。
    # `approval`（3.12.0）は読まない（IGNORED_FIELDS）。
    for key in GUARD_DEFAULTS:
        if key in data and not valid_guard_value(key, data[key]):
            raise AccountError(
                f"{name}: 台帳の {key} が受け取れません（invalid_guard_limits・"
                f"0 以上の整数。burst は {{\"count\": 1〜, \"minutes\": 1〜1440}}）")
    # 段 3（設計 上限と連投の柵 §8.1）: `limits`（鍵は柵の行の id）。知らない id・口座の媒体に当たらない行・
    # 形の違う値は既定に倒さず断る。値は文面に出さない（行の id だけ）。
    from . import limits_config
    try:
        limits_config.check("account", data, media=data.get("media"))
    except limits_config.LimitsError as exc:
        raise AccountError(
            f"{name}: 台帳の limits の {exc.key} が受け取れません（invalid_guard_limits・鍵は柵の行の id"
            f"（口座の行は {'・'.join(limits_config.ACCOUNT_ROWS)}）・値は日の行が 0 以上の整数・窓の行が "
            f"{{\"count\": 1〜, \"minutes\": 1〜1440}}・write.floor を上げるなら reason）") from None
    # はてなの口座の相対リンクの基準（設計 4.0 S2 §4.2）。任意・https だけ。
    from . import article_media
    if "link_base" in data and article_media.is_article_account(data) and not valid_link_base(data["link_base"]):
        raise AccountError(f"{name}: 台帳の link_base が受け取れません（invalid_link_base・https の URL・"
                           f"query と # は付けない）")
    for key in ("env", "token"):
        if secret_path_problem(data.get(key)):
            raise AccountError(
                f"{name}: 台帳の {key} が括り {current_workspace()} の secrets/ の外を指しています"
                f"（{SECRET_OUTSIDE}・main でない括りの秘密は $THTH_ROOT/secrets/<口座>{'.env' if key == 'env' else '.token'}"
                f" に置く）")
    out = AccountConfig(data)
    out._thth_account_name=name
    for key in ("repo_dir", "env", "token"):
        out[key] = _expand(out[key])
    # **はてなの口座は主体の台帳と突き合わせる**（設計 4.0 S1 §3.3 の 1〜5）。外れれば
    # `AccountError`（`principals.PrincipalError`・符丁つき）。ほかの媒体は `principal` を
    # 書いてあっても読まない（SNS の口座の読みは 1 バイトも変えない・T-1c）。
    if article_media.is_article_account(out):
        from . import principals
        principal_cfg = principals.check_account(out, name)
        # S2 が送れるのは Markdown のブログだけ（設計 4.0 S2 §5 の 1）。欄が無ければ markdown。
        blog = principals.blog_entry(principal_cfg, out.get("blog_id")) or {}
        if blog.get("syntax", "markdown") != "markdown":
            raise principals.PrincipalError(
                "blog_syntax_unsupported",
                f"{name}: {blog.get('blog_id')} の syntax は {blog.get('syntax')}——送れるのは markdown の"
                f"ブログだけです。はてなの編集モードを Markdown にし、主体の台帳の syntax を markdown に")
    return out


ACCOUNT_KIND = "account"      # `accounts/<名前>.json`（SNS の口座）
ADACCOUNT_KIND = "adaccount"  # `adaccounts/<名前>.json`（広告の口座・`thth/ads/ledger.py`）
AMBIGUOUS = "account_registry_ambiguous"
LEDGER_KIND_REFUSALS = frozenset(("account_registry_ambiguous",))  # 目録の棚卸し（AST）が数える集合


def ledger_kind(name: str) -> str | None:
    """名前の台帳がどちらの置き場にあるか（設計 広告の資格と遠くの道 案 B）。無ければ None。

    資格の行（`accounts: {名前: project}`）の形は変えず、台帳の置き場で口座の種類を決める。**両方の置き場に
    同じ名前があれば `account_registry_ambiguous` で断る**（どちらの柵で見るか決められない・fail-closed）。
    読めるかは見ない（symlink も「ある」に数える。中身の検査は読む側の門）。
    """
    validate_name(name)
    from .ads import ledger as ads_ledger
    in_accounts = os.path.lexists(os.path.join(accounts_dir_info()["path"], f"{name}.json"))
    in_ads = os.path.lexists(os.path.join(ads_ledger.adaccounts_dir(), f"{name}.json"))
    if in_accounts and in_ads:
        raise AccountError(f"{AMBIGUOUS}: {name} の台帳が accounts/ と adaccounts/ の両方にあります。"
                           "どちらか片方を別の名前に移してください")
    if in_accounts:
        return ACCOUNT_KIND
    return ADACCOUNT_KIND if in_ads else None


def state_dir_for(account_name: str) -> str:
    return os.path.join(ws_root(), "state", account_name)


def logs_dir_for(account_name: str) -> str:
    return os.path.join(ws_root(), "logs", account_name)


# **「はじめから repo を持たない」印**（`$THTH_ROOT/repos/_none`）。送信専用の
# アカウント（`thth send` だけで使う）の台帳が指す捨て場で、**作られることは無い**。
REPO_NONE_BASENAME = "_none"

# `repo_state()` の 3 値。
REPO_NONE = "none"        # はじめから repo を持たない（空・`_none`・null）
REPO_OK = "ok"            # 実在する git repo
REPO_BROKEN = "broken"    # 指定があるのに使えない（無い・`.git` が無い・読めない）


def resolved_repo_dir(account_cfg: dict) -> str:
    """台帳の `repo_dir` を**絶対パス**にして返す（無指定なら空文字列）。

    相対で書かれていたら `$THTH_ROOT` 基準で畳む（`_expand()` が `$THTH_ROOT`・
    `~` を展開するのと同じ基準に合わせる）。**cwd 基準にしない**——timer から
    走るときの cwd は `/` で、手で打つときの cwd は人それぞれなので、
    **同じ台帳が実行のたびに別の場所を指す。**
    """
    raw = (account_cfg or {}).get("repo_dir")
    raw = raw.strip() if isinstance(raw, str) else ""
    if not raw:
        return ""
    if not os.path.isabs(raw):
        raw = os.path.join(ws_root(), raw)
    return os.path.normpath(raw)


def repo_state(account_cfg: dict) -> str:
    """置き場の判定（セキュリティ監査 2 回目・P2-1）。`REPO_NONE`／`OK`／`BROKEN`。

    **「repo を持たない」と「repo が使えない」は別物**。v2.0.1 で
    `is_repo_backed()` を「実在する git repo か」の 1 つの真偽値にしたとき、
    **この 2 つが同じ False に潰れた**——`repo_dir` が一時的に見えない
    （mount が落ちた・clone を移した・`.git` を退避した・権限が変わった）だけで
    採取が**黙って `state/` に転び**、書いたものは版管理にも `thth board` の
    「未送信」にも出なくなる。v2.0.0 はここで loud に断っていた（断られれば
    人は直しに行ける。黙って別の場所に書かれると、気づくのは数日後）。

    - `REPO_NONE`: `repo_dir` が空・`null`・`repos/_none`。**はじめから持たない。**
      置き場は `$THTH_ROOT/state/<account>/data/sns/…`（`data_dirs()`）。
    - `REPO_OK`: 実在して `.git` がある。従来どおり repo の中。
    - `REPO_BROKEN`: 指定があるのに使えない。**採取しない・取り直さない**
      （`collect.run_collect()`・`collect.refresh_replies()` が断る）。
    """
    raw = (account_cfg or {}).get("repo_dir")
    raw = raw.strip() if isinstance(raw, str) else ""
    if not raw:
        return REPO_NONE
    if os.path.basename(raw.rstrip("/\\")) == REPO_NONE_BASENAME:
        return REPO_NONE
    path = resolved_repo_dir(account_cfg)
    if not os.path.isdir(path):
        return REPO_BROKEN
    if not os.path.exists(os.path.join(path, ".git")):
        return REPO_BROKEN
    return REPO_OK


def repo_problem(account_cfg: dict) -> str | None:
    """`REPO_BROKEN` の理由を 1 行で（そうでなければ None）。

    **何がどう駄目かを名指しする**——「repo がありません」だけでは、mount が
    落ちているのか台帳の綴りが違うのかが判らない。
    """
    if repo_state(account_cfg) != REPO_BROKEN:
        return None
    path = resolved_repo_dir(account_cfg)
    if dir_is_unreadable(path):
        理由 = "読めません（権限）——**無いのではありません**"
    elif not os.path.isdir(path):
        理由 = "そこにありません（mount・綴り・移動を確かめてください）"
    else:
        理由 = "`.git` がありません（git repo ではありません）"
    return (f"台帳の repo_dir が使えません: {path}（{理由}）。"
            f"**repo を持たないアカウント**（`thth send` だけで使う）なら、"
            f"台帳の repo_dir を `$THTH_ROOT/repos/{REPO_NONE_BASENAME}` に"
            f"してください——そう名乗れば採取は state に置きます")


def is_repo_backed(account_cfg: dict) -> bool:
    """`repo_dir` が**実在する git repo** か（設計 v2.0.1 §1）。

    **「ディレクトリがある」では足りない。** `.git` だけ失われた壊れた clone に
    採取を書き足すと、版管理に載らないまま `thth board` の「未送信」にも出ない
    （`writeback.sync_repo()` が同じ理由でここを同期失敗として扱う）。
    **git が無いなら repo ではない。**

    **これで「state に転ばせてよいか」を決めてはいけない**（監査 2 回目・P2-1）。
    転ばせてよいのは `repo_state() == REPO_NONE` のときだけで、`REPO_BROKEN` は
    断る側。ここは「いま git を呼べるか」を聞く口として残す。
    """
    return repo_state(account_cfg) == REPO_OK


def data_dirs(account_cfg: dict, account_name: str) -> dict:
    """採集が書き、読み手が読む**置き場を 1 か所で決める**（設計 v2.0.1 §1）。

    規則は 2 行。

    1. `repo_dir` が実在する git repo なら、従来どおり `repo_dir/data/sns/…`。
       `replies_dir` の指定もそのまま効く（**既存の経路は 1 バイトも変えない**）。
    2. **`repo_dir` を持たないとき**（空・`null`・`repos/_none`）だけ
       **`$THTH_ROOT/state/<account>/data/sns/…`**。

    **「指定があるのに使えない」は 2 ではない**（監査 2 回目・P2-1）。そこは
    従来どおり repo の中を指したまま——採取の側（`collect.run_collect()`）が
    loud に断るので、書かれることはない。**黙って別の場所に転ばせない。**

    2 が要る理由（運用 2026-09-14）。`thth send`（同席の様態）で出した投稿は
    queue を通らないので原稿 repo が無く、**書く先が無いという理由だけで実測も
    返信も 1 件も採れていなかった。** 出したものを測れないなら、出す意味が薄い。

    state 側で `replies_dir` を効かせないのは、**合わせる相手の repo が無い**から
    （あの指定は「利用者 repo のどこに置くか」の話）。置き場は道具が決める。

    戻り値の鍵は `insights_posts`・`insights_account`・`replies`・`inbox`・
    `engagements`（絡みの台帳・発注 T0-1）。
    **読み手も書き手もここを通る**——直書きが 1 か所でも残ると、そこだけ別の
    場所を見る（`thth/measured.py`・`thth/replies.py`・`thth/account_report.py`）。
    """
    account_cfg = account_cfg or {}
    if repo_state(account_cfg) == REPO_NONE:
        base = state_dir_for(account_name)
        replies = os.path.join(base, "data", "sns", "replies")
    else:
        base = resolved_repo_dir(account_cfg)
        replies = os.path.join(
            base, account_cfg.get("replies_dir") or "data/sns/replies")
    return {
        "insights_posts": os.path.join(base, "data", "sns", "insights", "posts"),
        "insights_account": os.path.join(base, "data", "sns", "insights", "account"),
        "replies": replies,
        "inbox": os.path.join(base, "data", "sns", "inbox"),
        # 絡みの台帳（設計「自分の泉」§4・発注 T0-1）。`insights_posts` 等と
        # 同じ流儀——repo が無い account は state 側、あれば repo の中。
        "engagements": os.path.join(base, "data", "sns", "engagements"),
        # はてなの反応の台帳（設計 4.0 S6 §4.3）。`state/<account>/reactions/`（THTH が付けたいいね・
        # `guard.reactions_today`）とは別の木。repo があれば repo の中・無ければ state 側（上と同じ流儀）。
        "hatena_reactions": os.path.join(base, "data", "hatena", "reactions"),
    }


_SAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9_.-]")


def repo_lock_path_for(repo_dir: str) -> str:
    """`repo_dir` を正規化した単位のロックパス（外部レビュー §2・受け入れ 7・8）。

    設計は「1 repo に clone は 1 つ、アカウントは複数ぶら下がってよい」なので、
    別アカウントの投稿でも同じ index・作業ツリー・rebase 状態を同時に触りうる。
    ロックの単位を account ではなく **repo_dir** にする。

    `os.path.realpath()` で正規化するので、同じ clone を指す別表記（相対パス・
    末尾スラッシュの有無・symlink 越し）でも同じロックファイルになる。realpath は
    パスが実在しなくても正規化できるので、repo を持たないアカウント
    （`masaru-threads` の `repos/_none` 等）でも壊れない——そのディレクトリ用の
    ロックが 1 本できるだけで、他とは衝突しない。
    """
    real = os.path.realpath(repo_dir)
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:12]
    base = os.path.basename(real.rstrip(os.sep)) or "root"
    safe_base = _SAFE_CHARS_RE.sub("_", base)
    return os.path.join(ws_root(), "state", "_repos", f"{safe_base}-{digest}.lock")


def account_lock_path_for(account_name: str) -> str:
    """1 アカウント分の実行ロック（`core._account_locks()` が握る）。

    **綴りを 1 か所にする**——`thth board` が「いま run が走っているか」を見る
    ために同じパスを組み立てる（別々に書くと、片方を直したときに board が
    黙って別のファイルを見る）。
    """
    return os.path.join(state_dir_for(account_name), "lock")


def app_lock_path() -> str:
    """自己更新のロック（`selfupdate._pull_locked()` が握る・アカウント別ではない）。"""
    return os.path.join(common_root(), "state", "_app.lock")


def load_token(account_cfg: dict, *, refresh_x: bool = True) -> dict | None:
    """`<account>.token` を読む。無ければ None（T1 はここに触れない・秘密を扱わない）。

    `refresh_x=False` は、期限そのものを調べて自分で更新を決める口（maintain）用。"""
    from .leave_gate import check_config
    check_config(account_cfg)
    path = account_cfg.get("token")
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        token = json.load(f)
    if refresh_x and account_cfg.get("media") == "x" and _refresh_x_if_due(account_cfg, token):
        with open(path, encoding="utf-8") as f:
            token = json.load(f)
    return token


_X_REFRESHING = contextvars.ContextVar("thth_x_refreshing", default=False)
TOKEN_REFRESH_FAILURE_FILE = "token-refresh-failure.json"


def _refresh_x_if_due(account_cfg: dict, token) -> bool:
    """X のトークンが期限の 5 分前を切っていたら、読む前に更新する（不具合 r20261008-51544896）。

    X の access token は約 2 時間で切れる。以前は 1 日 1 回の maintain と手の `thth refresh`
    だけが更新していたので、send・予約の throw・where・thread が 401 で落ちていた。
    更新できなければ（入れ子の管理の処理の中・予算切れ・失効など）古いトークンのまま返し、
    呼び手が今までどおり 401 を受ける。更新したら True。"""
    if _X_REFRESHING.get() or not isinstance(token, dict) or not token.get("refresh_token"):
        return False
    from . import jst
    from .leave_gate import name_for
    from .adapters import auth_x
    name = name_for(account_cfg)
    if not name:
        return False
    try:
        seconds = auth_x.remaining(token, jst.now_jst())
    except (ValueError, TypeError):
        return False
    if seconds > auth_x.REFRESH_BEFORE_SECONDS:
        return False
    reset = _X_REFRESHING.set(True)
    try:
        if auth_x.run_refresh(name, log=lambda _line: None) == 0:
            return True
    except Exception:  # 更新の失敗で読む口を止めない（呼び手が 401 を受ける）
        pass
    finally:
        _X_REFRESHING.reset(reset)
    from . import admin_log
    if admin_log._active_fd.get() is None:  # 入れ子の管理の処理は断られただけで、失敗ではない
        _note_token_refresh_failure(name, jst.now_jst())
    return False


def _note_token_refresh_failure(name: str, now) -> None:
    """読む口の自動更新の失敗を、時刻だけ残す（次の `thth run` の運用通知が読む）。

    理由の文は残さない（例外の文に値が混ざらないように）。記録の失敗で読む口を止めない。
    """
    from . import jst
    path = os.path.join(state_dir_for(name), TOKEN_REFRESH_FAILURE_FILE)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"at": jst.iso(now)}, f)
        os.replace(path + ".tmp", path)
    except (OSError, ValueError):
        pass


def token_refresh_failed_at(state_dir: str):
    """読む口の自動更新が最後に失敗した時刻（無い・読めないなら None）。読むだけ。"""
    from . import jst
    try:
        with open(os.path.join(state_dir, TOKEN_REFRESH_FAILURE_FILE), encoding="utf-8") as f:
            row = json.load(f)
    except (OSError, ValueError):
        return None
    return jst.parse(row.get("at")) if isinstance(row, dict) else None


def token_exists(account_cfg: dict) -> bool:
    """`thth run` の事前確認（設計 §3.2・T3a 訂正 2026-09-09）。

    以前の名前は `env_and_token_exist()` で、env ファイルと token の**両方**が
    無ければ False にしていた。**設計が変わって env ファイルは要らなくなった**:
    アプリ ID・シークレットは Meta 管理画面の「ユーザートークン生成ツール」で
    tester ごとに直接発行する運用にしたので（設計 §4.2）、`~/.config/thth/<account>.env`
    を置かない。実際 VM に置いてあるのは `<account>.token` だけ（統括が 2026-09-09
    に確認・L1）。env を必須のままにすると `thth run` は毎回ここで exit 2 になり、
    timer を立てても何も投げない。

    **token だけを必須にする。env は任意**（あれば `load_env()` で読める。中身は
    `HEALTHCHECK_URL` 等・秘密ではない付随情報）。
    """
    token_path = account_cfg.get("token")
    return bool(token_path and os.path.exists(token_path))


def load_env(account_cfg: dict) -> dict:
    """`accounts/<account>.json` の `env`（任意・`HEALTHCHECK_URL` 等）を読む。

    無ければ空の dict（`thth run` を止める理由にはしない・`token_exists()` 参照）。
    """
    path = account_cfg.get("env")
    if not path or not os.path.exists(path):
        return {}
    data: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            data[key] = value
    return data


def list_account_names() -> list[str]:
    """置き場にある台帳の名前。**無い**なら空、**読めない**なら loud に落ちる。

    前は `os.listdir()` の `PermissionError` がそのまま traceback になっていた
    （`thth board`・`thth account`・監査 1・P2-2）。「台帳 0 本」と黙って返すのは
    もっと悪い——**本番 6 本が消えたように見える**。`AccountError` に言い換えて、
    呼んだ側が置き場を 1 行出してから非ゼロで終われるようにする。
    """
    d = accounts_dir()
    try:
        names = os.listdir(d)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except PermissionError as e:
        raise AccountError(
            f"台帳の置き場が読めません（権限）: {d}"
            f"——**0 本なのではありません。** 権限を直してください") from e
    except OSError as e:
        raise AccountError(f"台帳の置き場が読めません: {d}（{e.strerror}）") from e
    return sorted(name[:-5] for name in names if name.endswith(".json"))
