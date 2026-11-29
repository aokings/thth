"""アダプタの境界（差し替え可能な interface。設計 v1 §3.4・設計 v2 §4.2）。

礼儀（静かな時間帯・最短間隔・1 件だけ）は Adapter の外側の `select` が守る。
アダプタは「渡されたものを 1 回投げる」しかしない。

**境界の拡張**（設計 v2 §4.2・masaru 裁定 2026-09-13）。Threads の返信の形を
そのまま共通の形にする——親と根と時刻と誰が、は SNS のスレッドにもメッセンジャーの
会話にも当てはまる。足したのは 3 つ（`medium`・`author_key`・`reply_deadline`）と、
媒体差を core から締め出すための 5 つの口（`capabilities`・`inbox`・`whoami`・
`probe`・`insights` の `available`）だけ。**core は媒体名を知らない。**
"""
from __future__ import annotations

import dataclasses
import hashlib


@dataclasses.dataclass
class Post:
    text: str                       # 媒体節の本文（検査済み）
    reply_to: str | None = None     # post_id | None
    link: str | None = None
    # Threads の topic_tag（設計 §2.2・§4.1・masaru 裁定 2026-09-09。全アカウントで
    # 使う）。1〜50 字・`.`・`&` 不可・1 投稿に 1 つだけ（検査済みのものだけを渡す
    # こと・queuefile.normalize_topic()/topic_error() で検査する）。
    #
    # **topic を持たない媒体は黙って無視する**（設計 v2 §4.2）。1 つの queue
    # ファイルを Threads と Bluesky の 2 account が拾う形（設計 v1 §8-16）を
    # 壊さないため——ここで loud に断ると、媒体を足した瞬間に既存の queue が
    # 全部止まる。**使わない媒体が受け取っても何も起きない**が正しい。
    topic: str | None = None
    hashtags_allowed: bool = False
    # --- 承認を通る書き込みの口（設計 v2 §4.3・v2.1-B・2026-09-14） ---
    # 場所（Threads の `location_id`）。queue の front-matter `location:`（人が
    # 書く語）と `location_id:`（`thth location search` が引いた id を人が書く）
    # から `core._throw_chosen()` が渡す。**承認の指紋に入る**（`approval.
    # compute_approved_sha()`）——承認後に変えれば `approval_stale`。
    # 持たない媒体は黙って無視する（`topic` と同じ理由）。
    location_id: str | None = None
    # Instagram のストーリーズにも出す（Threads の `crossreshare_to_ig`・**L2**
    # create-posts/share-to-ig-stories）。front-matter `share_to_instagram: true`。
    # 台帳に `instagram_linked: true` が無ければ lint が断る。指紋に入る。
    share_to_instagram: bool = False
    # X のコミュニティ（3.19.0・`POST /2/tweets` の `community_id`・**L1** docs.x.com
    # create-post "Community to post the tweet to." `^[0-9]{1,19}$`）。queue の
    # front-matter `community_id:` か `thth send --community`。**指紋に入る**（値が
    # あるときだけ・`approval.publish_options()`）。返信（`reply_to`）とは同時に
    # 使わない（lint・select・send が断る）。持たない媒体には lint が断る。
    community_id: str | None = None

    media_manifest: dict | None = None
    media_files: tuple = dataclasses.field(default=(), repr=False)
    media_progress: object = dataclasses.field(default=None, repr=False)
    media_cache: object = dataclasses.field(default=None, repr=False)
    media_relay: object = dataclasses.field(default=None, repr=False)


def alt_present(row):
    """台帳に残すのは「alt があったか」だけ（設計 2.13.0 §1-4・§5）。

    **alt の文字そのものは残さない**——残すのは真偽 1 つ。lint が `alt_required`
    で断るので実運用では必ず真だが、**真と決め打ちしない**: 決め打ちは、将来
    alt の無い経路ができたときに記録が黙って嘘をつく。
    """
    alt = row.get("alt") if isinstance(row, dict) else None
    return isinstance(alt, str) and bool(alt.strip())


@dataclasses.dataclass
class PublishResult:
    post_id: str | None
    url: str | None
    ts: str                         # JST ISO
    error: str | None = None        # 伏字済み
    # 失敗の種類（設計 §3.5・T1 検収 2026-09-09 で追加）。core はこれだけを見て
    # inflight を消すか残すかを決める（HTTP の状態番号は core が解釈しない・§3.4）。
    #   "none"              成功
    #   "container"         コンテナ作成の失敗（全部）→ 出ていない
    #   "publish_definite"  公開が HTTP 4xx → 出ていない
    #   "publish_ambiguous" 公開が timeout・接続断・5xx・200 だが id 無し → 分からない
    #   "publish_vetoed"    公開要求の直前の関門で止めた → **出ていない**
    #   "media_ambiguous"  添付または公開の結果不明 → inflight 保持
    #   "media_held"       公開前停止・添付は作成済み → inflight 保持、再uploadしない
    #   "permission"        この投稿の任意項目（場所・Instagram 共有）に要る権限が
    #                       トークンに乗っていない → **出ていない**（コンテナ作成の
    #                       手前、または作成が権限不足で断られた）。core は inflight
    #                       を消し、`thth auth` のやり直しを促して rc=2（v2.1-B）
    failure: str = "none"
    api_diagnostic: dict | None = None
    media: list | None = None
    # 公開の結果が分からなかったあとに媒体へ訊いた答え（設計 3.3.1 §2・静的な語）。
    # Threads だけが入れる（`retried`・`published_located`・`published_unlocated`・
    # `retry_failed`・`error`・`expired`・`in_progress`・`query_failed`）。
    # core は inflight に「最後の問い合わせ結果」として写すだけで、分岐は `failure`
    # で決める（HTTP の意味をアダプタに閉じるのと同じ理由）。
    remote_state: str | None = None
    # Threads の Instagram ストーリーズへの共有（`crossreshare_to_ig`）を頼んだときだけ入る
    # 共有の成否（5.29.1・11/24）。`threads_publish` の応答の `crossreshare_to_ig_status`
    # の語を小文字で（`success`・`failed`）、欄が無ければ `unknown`。媒体は共有に失敗しても
    # エラーにせず Threads の投稿だけ出す（L2 share-to-ig-stories）ので、core はこれで言い分ける。
    ig_share: str | None = None


class AdapterError(RuntimeError):
    """媒体の呼び出しが成立しなかった（メッセージは `redact()` 済みであること）。

    **`RuntimeError` を継承する**——採取側は「例外なら記録を書かない」で成功と
    失敗を分けているので、既存の `except Exception` の網にそのまま入る。
    """


class UnknownMedium(AdapterError):
    """台帳の `media` を知らない（`thth/adapters/__init__.py` が投げる・T-B0）。"""


class PermissionMissing(AdapterError):
    """**その口に要る権限がトークンに乗っていない**（設計 v2 §4.3・受け入れ (c)・v2.1-A/B）。

    `thth doctor` と同じ判定（`threads._is_permission_error()`——Meta の
    `error.message` に `permission`、または権限系 code）で上げる。**黙って 0 件
    にしない・500 を黙って返さない**——CLI は「`<permission>` がトークンに
    乗っていません。`thth auth <account>` をやり直してください」で rc=2、
    `collect` は **`errors` に積まず** `inbox_state: permission_missing` として
    残して続行する（投稿は止めない・board に `inbox=権限なし`・本番 P1
    2026-09-14。以前は `errors` に 1 行積んでいたが、5 権限のトークンでは
    毎 run 「採取は完全ではありません」になり本物の失敗が埋もれた）。

    `permission` は権限の綴り（`threads_keyword_search` 等）。**媒体の語**だが、
    読む側（CLI・collect）は文言に流すだけで分岐はしない。

    判定は `.token` の `scopes`（一覧があるとき）→ `/debug_token`（Threads・
    実体で 1 回だけ）→ 媒体の応答の権限系エラー（4xx・または 500 で権限が無いと
    分かっているとき）の順。**不明なら叩く**（判らないことを「無い」にしない）。
    """

    def __init__(self, permission: str, detail: str = "", *, code: int | None = None, subcode: int | None = None):
        self.permission = permission
        self.detail = detail
        # 媒体の答えの code・subcode（Meta の `error.code`・`error_subcode`・分かるときだけ）。
        # 5.34.0: 権限の見張りが #100 を言い分ける（subcode 33＝口座ごと見えない は別に扱う）。
        self.code = code
        self.subcode = subcode
        super().__init__(not_granted_message(permission, detail))


class MessageAccessOff(PermissionMissing):
    """**Instagram の持ち主が、外の道具が DM を読むのを止めている**（Meta の 403・code 200・
    「The account owner has disabled access to instagram direct messages」。11/19 本物の s.o.h_shop）。

    鍵には権限が乗っていて、認可し直しても直らない。直すのは IG アプリの
    「メッセージリクエスト → リンク済みのツール → メッセージへのアクセスを許可」（11/20 本物の iOS アプリ。版により「メッセージのコントロール → 接続ツール」）。
    `PermissionMissing` の子にしておくのは、読む側（collect の `inbox_state`）が今までどおり
    「この口は今読めない」として続けられるように。CLI は別の符丁
    `meta_ig_message_access_off` で、正しい直し方を言う。
    """

    def __init__(self, permission: str, detail: str = "", *, code: int | None = None, subcode: int | None = None):
        super().__init__(permission, detail, code=code, subcode=subcode)
        self.args = (f"Instagram の持ち主が外の道具から DM を読むのを止めています（{detail}）",) if detail else \
            ("Instagram の持ち主が外の道具から DM を読むのを止めています",)


class UnsupportedOnPlatform(AdapterError):
    """**その SNS の API に口が無い操作**（設計 3.15.0 §3・Threads のいいね）。

    権限を足しても直らない（`PermissionMissing` と違う）。CLI は rc=2 で
    `unsupported_on_platform` の 1 語と理由で断る。
    """


class PostNotOwn(AdapterError):
    """**読めたが、この口座の投稿ではない**（`own_post()` が投げる・設計 持ち主の依頼で消す §3）。

    `thth retract` は記録の無い投稿を消す前に `own_post()` で 1 件読み、持ち主を比べる。
    比べて違えば（または持ち主の欄が無く確かめられなければ）これ。呼ぶ側は消さずに
    `post_not_own` で断る。
    """


class PostUnreadable(AdapterError):
    """**その投稿を読めなかった**（5xx・時間切れ・形の違う応答・見せない種類）。

    `own_post()` が投げる。読めなければ本文を見せられないので、呼ぶ側は消さずに
    `post_unreadable` で断る（媒体の DELETE が他人の物を断る媒体でも同じ）。
    """


class PostGone(AdapterError):
    """**媒体がその投稿を「無い」と答えた**（Meta の HTTP 400・code 100・subcode 33 など）。

    消えた・期限の切れたストーリーズ・この鍵から見えない、のどれかで、媒体の答えだけでは
    決まらない。**権限の欠け（`PermissionMissing`）とは分ける**——subcode 33 の文面には
    「missing permissions」が入るので、文面で権限と読むと `thth auth` へ誤って案内する
    （11/29 kopicha-ig の 3 本・鍵には instagram_basic が乗っていた）。採取は次の回に
    すぐ取り直さず、間を空けて確かめる（`collect._GONE_RETRY_HOURS`）。
    """


class ScopeMissing(AdapterError):
    """**この操作に要る scope がトークンに無いと分かっている**（設計 3.15.0 §3・
    Mastodon の `write:favourites`・X の `like.write`）。

    `PermissionMissing` は「叩いたら権限系で断られた」も含むが、こちらは
    **叩く前に** `.token` の記録（`scopes_source: response`）で分かったときだけ。
    CLI は rc=2 で `scope_missing` と `thth auth <account> --by <名前>` を案内する。
    """

    def __init__(self, permission: str, account: str = "<account>"):
        self.permission = permission
        super().__init__(
            f"scope_missing: `{permission}` がトークンにありません。"
            f"thth auth {account} --by <名前> で認可し直してください")


def not_granted_message(permission: str, detail: str = "") -> str:
    """「乗っていません」の 1 行（doctor の `NOT_GRANTED` と同じ意味・文言は口向け）。"""
    tail = f"（{detail}）" if detail else ""
    return (f"`{permission}` がトークンに乗っていません{tail}。"
            "`thth auth <account>` をやり直してください")


# `Adapter.capabilities()` が返しうる語（設計 v2 §4.2）。**ここに無い語を返さない**
# ——読み手（`select`・`collect`・`core`）はこの一覧だけを見て分岐する。
KNOWN_CAPABILITIES = frozenset({
    "topic",          # 投稿に語（Threads の topic_tag）を付けられる
    "link_preview",   # 本文の URL がリンクとして展開される
    "views",          # 投稿ごとの表示回数が取れる
    "quota",          # 残量を問える
    "inbox",          # 利用者から始まった会話が取れる（**WhatsApp の芽**）
    "refresh",        # トークンを更新できる
    # そのアカウントが**実際に出している**直近の投稿を引ける（`Adapter.recent_posts()`）。
    # **THTH を通していない投稿を含む**のがこの口の目的（`thth posts`・`thth account`
    # の「外で出したもの」）。持たない媒体には**聞きに行かない**——
    # `account_report.fetch_posts()` がこの語で塞ぐ（F2・2026-09-13）。
    "recent_posts",
    # アカウント単位の日次（`account_insights()`）が取れる。**Threads だけ**
    # （T0 の残件・2026-09-13）。以前は `collect._collect_account_daily()` が
    # 媒体を問わず呼んでいたので、持たない媒体では毎回 `errors` に
    # `account_insights: …` が積まれ、**採取が「1 本でも失敗したか」で
    # 非ゼロ終了し続けた**——「無い」を「失敗」と呼ばないための語。
    "account_insights",
    # --- Threads の 11 権限を使う読み取りの口（設計 v2 §4.3・v2.1-A・2026-09-14）
    # 語で公開投稿を検索できる（`keyword_search()`・`threads_keyword_search`）。
    "keyword_search",
    # 自分への言及を引ける（`mentions()`・`threads_manage_mentions`）。Threads は
    # これを `inbox` にも流す（言及＝利用者から始まった会話）。
    "mentions",
    # 公開プロフィールを引ける（`profile_lookup()`・`threads_profile_discovery`）。
    "profile_lookup",
    # 根を 1 件だけ引ける（`fetch_post()`・設計「自分の泉」§2.1・T1-1）。
    # `thread_read` がこの口で根を取り、`conversation()` で枝を辿る。
    "thread_read",
    # --- 反応（設計 3.15.0・`thth repost`／`thth like`）。取り消し（`unrepost`・
    # `unlike`）も同じ語で表す——取り消しの口が無い媒体は語を持たせない。
    # 再投稿して取り消せる（`Adapter.repost()`・`unrepost()`）。
    "repost",
    # いいねして取り消せる（`Adapter.like()`・`unlike()`）。Threads は API に無い。
    "like",
    # --- Meta 計画 段 1（10/29・設計 MetaAPI 計画 B-2）
    # 複数の画像を 1 本にできる（FB の `attached_media`・IG の `CAROUSEL`）。
    "carousel",
    # 返信（コメント）を隠せる・戻せる・消せる（`hide_reply()`・`delete_reply()`・`thth reply`）。
    "hide_reply",
    # 承認制の投稿に付いた返信を一覧し、承認・無視できる（`pending_replies()`・`manage_pending_reply()`・
    # `thth reply pending|approve|ignore`・Threads だけ・監査 2026-11-06 #2）。
    "reply_approvals",
    # 出した投稿の本文を直せる（`edit_post()`・`thth edit`）。
    "edit_post",
    # --- Meta 計画 段 3（10/29）
    # 投稿のコメント欄を開ける・閉める（IG の `comment_enabled`・`set_comments_enabled()`・`thth comments`）。
    "comment_control",
    # --- 計画 Meta 全部盛り M3（読むだけ・審査の録画に映す最小の口）
    # 公開の投稿の埋め込みの HTML を読める（`oembed()`・`thth embed`）。
    "embed",
    # Meta の公開の検索（`public_search()`・`thth where`）。IG はハッシュタグ、FB はページの検索。
    # `keyword_search` と語を分ける: 朝の報告と観測の地図（timer）が IG の 7 日 30 種を食わないように。
    "public_search",
    # IG の口座が主催する予定を読める（`upcoming_events()`・`thth upcoming`）。
    "upcoming_events",
    # --- 計画 Meta 全部盛り M4（書く最小の口・`thth/meta_write.py`）
    # ページの行動ボタンを読む・消す（`page_cta()`・`delete_page_cta()`・`thth page cta`）。
    "page_cta",
    # ライブ配信の宛先を作る・終える（`live_create()`・`live_end()`・`thth live`）。
    "live_video",
    # 受信箱を読む・24 時間の窓の中で返す・コメントへの非公開の返事（`dm_*`・`thth dm`）。
    "direct_messages",
    # --- 計画 Meta 全部盛り（ブランドコンテンツ・クリエイターマーケットプレイス・`thth/meta_brand.py`）
    # 承認クリエイターの一覧・パートナー昇格の許可・口座の段の広告の許可（`brand_*`・`promote_*`・`ad_permissions()`・
    # `thth brand creators|promote|ads-permissions`・Instagram だけ）。
    "branded_content",
    # 提携広告に使える投稿を読む（`partnership_content()`・`thth brand content`）。
    "partnership_content",
    # クリエイターマーケットプレイスの検索（`creator_search()`・`thth creators search`）。
    "creator_marketplace",
    # 商品タグ（資格・カタログ・商品・既存の投稿に付ける。`shop_*`・`thth shop`・Instagram だけ）。
    "shopping_tags",
})

# 反応の種類（記録の `kind`・CLI の 4 つの命令の元）。
REACTION_KINDS = ("repost", "like")


def author_key(medium: str, username: str | None) -> str | None:
    """媒体と投稿者から決まる**非可逆**の識別子（設計 v2 §4.2・§2）。

    **泉に出るのはこれで、`username` は出ない**（§2「落ちないもの」）。偏りを
    数える（同じ人が何度も返しているか）ためだけに要るので、**戻せない形**で
    十分。媒体名を混ぜるのは、別媒体の同名アカウントを同一人物として数えない
    ため（§2.1「媒体をまたいで比較しない」と同じ筋）。

    `username` が無ければ `None`——**空文字を鍵にしない**（誰も彼もが同じ鍵に
    なる）。
    """
    if not username:
        return None
    digest = hashlib.sha256(f"{medium}\n{username}".encode("utf-8")).hexdigest()
    return digest[:16]


def normalize_message(row: dict, *, medium: str) -> dict:
    """媒体の生の行を`Message`の形（`message_id`・`replied_to`・`root_post`は
    id の文字列）に揃える（T7-1・設計「自分の泉」§2.1）。

    **`conversation()`自身の戻りは変えない**——`collect`・`threadshape`・
    `replies`の台帳（ndjson）は媒体ごとの生の鍵（Threadsなら`id`・
    `replied_to: {"id": …}`）をそのまま読むので、そこを揃えると既存の台帳の
    互換が壊れる（設計「自分の泉」T7-1発注書）。ここは`thread_read`など
    「読んで見せる」口が、adapterの生の行を使う直前にだけ通す変換。

    やること（3 つ）:
      - `message_id`が無ければ`id`から写す（あれば触らない）。
      - `replied_to`・`root_post`が dict（Threadsの`{"id": …}`）なら`.get("id")`
        を、文字列ならそのまま、無ければ`None`のまま。
      - `author_key`が無ければ`author_key(medium, username)`で埋める。

    他の鍵（`text`・`username`・`timestamp`・`permalink`・`has_replies`・
    `is_reply`等）はそのまま素通しする。

    **冪等**: 既に`Message`の形の行（Bluesky・Mastodonの`conversation()`・
    Threadsの`_message_row()`・`fetch_post()`の戻り）を渡しても同じ行が返る
    ——2 回通しても壊れない。
    """
    out = dict(row)
    if not out.get("message_id"):
        out["message_id"] = out.get("id")
    for key in ("replied_to", "root_post"):
        value = out.get(key)
        if isinstance(value, dict):
            out[key] = value.get("id")
        # 文字列・None はそのまま（既に揃っている・またはそもそも無い）。
    if not out.get("author_key"):
        out["author_key"] = author_key(medium, out.get("username"))
    return out


@dataclasses.dataclass
class Message:
    """会話の 1 行（設計 v2 §4.2。旧 `Reply` の改名）。

    **改名した理由**: 同じ形が「返信」でも「利用者から届いた問い合わせ」でも
    使える（親と根と時刻と誰が、は両方にある）。`Reply` は別名として残すが、
    新しく書くものは `Message` を使うこと。
    """
    message_id: str
    username: str
    text: str
    timestamp: str
    replied_to: str | None
    root_post: str | None
    # --- 設計 v2 §4.2 で足した 3 つ ---
    medium: str | None = None
    # 媒体と投稿者から決まる非可逆の識別子（`author_key()` で作る）。
    author_key: str | None = None
    # **WhatsApp の芽**（設計 v2 §4.1・§4.2）。利用者の最後のメッセージから
    # 24 時間の会話窓を過ぎると自由文で返せない。SNS では `None`。
    reply_deadline: str | None = None


# 旧名（設計 v2 §4.2「`Reply = Message` の別名を残す」）。
Reply = Message


def metrics_of(result) -> tuple:
    """`insights()` の戻り `{"metrics": {...}, "available": [...]}` を開く（設計 v2 §4.2）。

    **`available` は「その媒体が持っている指標の名前」**で、`metrics` に無い
    ものは「持っているのに取れなかった」——`available` に無いものは
    「**そもそも媒体に無い**」。この 2 つを混ぜないためだけに在る欄。

    **旧い形（指標の辞書そのもの）は受けない**（F3・2026-09-13・規約 5）。以前は
    鍵が揃っていなければ辞書全体を指標とみなし、`available` を `None`（＝判らない）
    にしていた。**その `None` が黙って通る**のが穴で、

    - `collect` は `available is not None` のときだけ「媒体に無い指標」を `null`
      で埋める。旧い形の戻りは埋めないので、**「そもそも媒体に無い」と「今回
      取れなかった」が同じ「欄が無い」になった**（`comparable_views()` が理由を
      言い分けられない）。
    - 鍵を綴り間違えた新しいアダプタ（`metric` / `availables`）は、**戻り全体が
      指標として通り**、`{"metrics": {...}}` という名前の指標が 1 つある行が
      台帳に入る。

    どちらも**黙って間違える**形なので、ここで断る。`AdapterError`（`RuntimeError`
    の子）なので、採取側の「例外なら記録を書かない」にそのまま乗る——1 本の
    アダプタの不備で**投稿は止まらず**、`errors` に理由が残る。
    """
    if (isinstance(result, dict) and isinstance(result.get("metrics"), dict)
            and isinstance(result.get("available"), (list, tuple, set, frozenset))):
        return dict(result["metrics"]), list(result["available"])
    見えたもの = (f"dict（鍵: {sorted(result)[:8]}）" if isinstance(result, dict)
                 else type(result).__name__)
    raise AdapterError(
        'insights() の戻りは {"metrics": {…}, "available": […]} です'
        f"（受け取ったのは {見えたもの}）。**旧い形（指標の辞書そのもの）は"
        "受けません**——`available` が無いと「媒体に無い指標」と「今回取れなかった"
        "指標」を言い分けられません（設計 v2 §4.2・F3）")


def missing_for_post(adapter, token, post: "Post") -> list:
    """`adapter` がこの `Post` に要求する権限のうち、`.token` に無いもの。

    **`Adapter` を継がない差し替え（テストの偽アダプタ）でも落ちない**——口を
    持たないものは「要求する権限が無い」として空を返す。
    """
    needed_fn = getattr(adapter, "permissions_for_post", None)
    missing_fn = getattr(adapter, "missing_permissions", None)
    if not callable(needed_fn) or not callable(missing_fn):
        return []
    return list(missing_fn(token, needed_fn(post)))


class Adapter:
    """媒体ごとの実装（`thth/adapters/__init__.py` の `REGISTRY` に登録する）。

    **`CAPABILITIES` はクラス属性**（設計 v2 §4.2・受け入れ 6）。台帳の `media`
    から `REGISTRY` を引くだけで判定できないと、`select` が「トピック検査を
    するかどうか」を決めるためにトークンを読んでアダプタを組み立てる羽目になる。
    """

    # 設計 v2 §4.2 の部分集合（`KNOWN_CAPABILITIES` の語だけを使う）。
    CAPABILITIES: frozenset = frozenset()

    # **`.token` に何が入っていればトークンが在ると言えるか**（設計 v2 §4.2
    # 「認可とトークン」・T1/T2 の配線 2026-09-13）。`doctor.diagnose()` は
    # 以前 `token.get("access_token")` で早期 return していたので、
    # **Bluesky（`identifier` と `app_password`）は正しく認可されていても
    # 「トークンが無い」と言われた。** 媒体ごとの鍵の名前は媒体の知識なので
    # ここに置く。**値は見ない**（在るかどうかだけ）。
    TOKEN_KEYS: tuple = ("access_token",)

    # トークンが無いときに人へ示す次の一手（`doctor`）。Bluesky は
    # `thth token set` ではなく `thth auth`（App Password を対話で受ける）。
    TOKEN_SETUP_HINT: str = "thth token set"

    # `thread_read` が post_id の形違いを断るときに添える手本。形の知識は
    # `is_post_id()` と同じ adapter 境界に置き、呼ぶ側は媒体名で分岐しない。
    POST_ID_FORM_HINT: str = "post_id の形が違います。"

    # `thth reply delete` を媒体が受けないときの断りの 1 行（None なら受ける）。`hide_reply` の語は
    # 「隠す・戻す」を言い、消す口の無い媒体（Threads）はここで前向きに断る（監査 2026-11-06 #1）。
    REPLY_DELETE_REFUSAL: str | None = None

    # 語検索の結果を読むときに利用者へ伝える、媒体側の制約。たとえば
    # Mastodon の全文検索可否はインスタンスの検索設定に依存する。
    KEYWORD_SEARCH_NOTE: str | None = None

    # `thth auth` に Meta の `app.env`（app id と secret）が要るか。**Threads だけ**
    # （OAuth の往復をこちらが組み立てるので）。Bluesky は App Password を対話で
    # 受けるだけ、Mastodon はそもそも `thth auth` を使わない。`doctor` が
    # 「`thth auth` を使うなら先に `thth app set`」と**要らない一手を勧めない**
    # ようにするための印（T3・2026-09-13）。
    AUTH_NEEDS_APP_ENV: bool = False

    # **`Post` の任意項目に要る権限**（設計 v2 §4.3・v2.1-B）。`Post` の属性名 →
    # その媒体で要る権限名。core は `missing_permissions()` を通してだけ見る
    # （媒体名も権限名も core には書かない）。持たない媒体は空のまま。
    OPTION_PERMISSIONS: dict = {}
    # 投稿の取り下げ（`delete_post()`）に要る権限。`None` は「この媒体の取り下げは
    # 未対応」（`thth retract` が rc=2 で断る）。
    DELETE_PERMISSION: str | None = None

    # `.token` に `expires_in` を書かず `no_expiry: true` を立てる媒体
    # （Bluesky の App Password・Mastodon の access token・設計 v2 §4.2）。
    # `oauth.token_age_and_remaining()` がこの印を見て `remaining_days` を
    # `None`（＝**判らない、ではなく期限を持たない**）にする。
    TOKEN_NO_EXPIRY: bool = False

    @classmethod
    def has_token(cls, token) -> bool:
        """`.token` の中身が、この媒体にとって「在る」と言える形か。

        **値は読まない**——在るかどうかだけを見る（値を触る口を増やさない）。
        """
        token = token or {}
        return all(token.get(key) for key in cls.TOKEN_KEYS)

    @classmethod
    def capabilities(cls) -> set:
        """この媒体にできることの集合。**実体を作らずにも引ける**（classmethod）。"""
        return set(cls.CAPABILITIES)

    @classmethod
    def is_post_id(cls, value) -> bool:
        """`value` がこの媒体の `post_id` の形として使えるか（T6-2）。

        **実体を作らずに引ける**（classmethod）——`thread_read` は token を
        取る前にここで形違いを断る。既定は `postid.is_usable()`（書けない値
        だけを弾く緩い判定）。**媒体固有の形**（Bluesky の AT URI 等）を持つ
        媒体だけが上書きする——被験者が Bluesky の post_id に rkey だけの
        短い id を渡して adapter の生のエラーに落ちた試験の摩擦（発注
        T6-2・`thth-notes/記録/試験_この枝に絡んで_2026-09-16.md`）を、
        adapter へ渡す前に断るための口。
        """
        from .. import postid as postid_mod
        return postid_mod.is_usable(value)

    COUNT_UNIT = "codepoint・emoji UTF-8"

    @classmethod
    def count_text(cls, text: str) -> int:
        """**この媒体の数え方**で本文の長さを数える（`queuefile.limit_for()` と対）。

        **実体を作らずに引ける**（classmethod）——`send`・`select`・`lint` は
        トークンを持たずに文字数を数えるため。既定は `queuefile.char_count()`
        （Threads の数え方: 絵文字は UTF-8 バイト数・設計 §2.2）で、**違う
        数え方を持つ媒体だけが上書きする**（Bluesky は grapheme の近似）。

        以前は 3 か所とも `queuefile.char_count()` を直に呼んでいたので、
        **Bluesky の 300 を Threads の数え方で測っていた**——絵文字の多い本文が
        「超えている」と断られていた（引継ぎ 2026-09-15 §3-D）。
        """
        from .. import queuefile
        return queuefile.char_count(text)

    @classmethod
    def permissions_for_post(cls, post: "Post") -> list:
        """この `Post` の任意項目が、この媒体で要求する権限の一覧（無ければ空）。"""
        out = []
        for attr, permission in cls.OPTION_PERMISSIONS.items():
            if getattr(post, attr, None):
                out.append(permission)
        return out

    @classmethod
    def missing_permissions(cls, token, needed) -> list:
        """`needed` のうち `.token` の `scopes` に**無い**もの（doctor と同じ物差し）。

        `.token` の `scopes` が一覧でなければ（`thth token set` の管理画面発行・
        `scopes_source: "unknown"`）**判らない**ので空を返す——止めない。その
        場合は媒体の応答の権限系エラーで判る（`PermissionMissing`・
        `PublishResult.failure == "permission"`）。**嘘の一覧で断らない**。
        """
        scopes = (token or {}).get("scopes")
        if not isinstance(scopes, list):
            return []
        return [p for p in needed if p not in scopes]

    def location_search(self, query: str, *, limit: int = 5) -> list:
        """場所を検索して `[{"id", "name", …}, …]`（読み取り・設計 v2 §4.3）。

        持たない媒体は `AdapterError`（`thth location search` が rc=2 で断る）。
        """
        raise AdapterError(
            f"{type(self).__name__}: この媒体に場所の検索はありません")

    # --- 反応（設計 3.15.0） ------------------------------------------------
    # 反応の種類 → 要る権限（`thth repost` などが叩く前に `.token` の記録で見る）。
    # 取り消しに別の権限が要る媒体は `REACTION_UNDO_PERMISSIONS` に書く。
    REACTION_PERMISSIONS: dict = {}
    REACTION_UNDO_PERMISSIONS: dict = {}
    # 元の投稿の id だけで「自分の、その投稿への反応」を外せる反応（設計 持ち主の依頼で消す §5）。
    # ここにある反応は THTH の記録が無くても `thth unrepost|unlike` で 1 回頼める（他人の反応には届かない）。
    # Threads の再投稿は再投稿そのものの id が要る・Bluesky は反応の記録の uri が要るので入れない。
    REACTION_UNDO_BY_POST: frozenset = frozenset()
    # 口を持たない反応 → 断りの理由（`unsupported_on_platform` に添える 1 行）。
    UNSUPPORTED_REACTIONS: dict = {}

    @classmethod
    def reaction_supported(cls, kind: str) -> bool:
        """`kind`（repost・like）を、この媒体で出せて取り消せるか。"""
        return kind in cls.CAPABILITIES

    @classmethod
    def reaction_unsupported_message(cls, kind: str) -> str:
        return cls.UNSUPPORTED_REACTIONS.get(
            kind, f"この SNS の API には {kind} の口がありません")

    @classmethod
    def reaction_permission(cls, kind: str, *, undo: bool = False) -> str | None:
        if undo and kind in cls.REACTION_UNDO_PERMISSIONS:
            return cls.REACTION_UNDO_PERMISSIONS[kind]
        return cls.REACTION_PERMISSIONS.get(kind)

    @classmethod
    def reaction_scope_missing(cls, token, kind: str, *, undo: bool = False) -> str | None:
        """要る権限がトークンに**無いと分かっている**ならその名前、それ以外は None。

        既定は `missing_permissions()`（doctor と同じ物差し・一覧が無ければ不明＝None）。
        """
        permission = cls.reaction_permission(kind, undo=undo)
        if not permission:
            return None
        missing = cls.missing_permissions(token, [permission])
        return missing[0] if missing else None

    def repost(self, post_id: str) -> dict:
        """再投稿を 1 回（**再試行しない**）。戻りは `{"reaction_id": …}`。"""
        raise UnsupportedOnPlatform(self.reaction_unsupported_message("repost"))

    def unrepost(self, reaction_id: str, *, post_id: str | None = None) -> dict:
        """再投稿を取り消す（記録した `reaction_id` と元の `post_id` を渡す）。"""
        raise UnsupportedOnPlatform(self.reaction_unsupported_message("repost"))

    def like(self, post_id: str) -> dict:
        raise UnsupportedOnPlatform(self.reaction_unsupported_message("like"))

    def unlike(self, reaction_id: str, *, post_id: str | None = None) -> dict:
        raise UnsupportedOnPlatform(self.reaction_unsupported_message("like"))

    def delete_post(self, post_id: str) -> dict:
        """公開済みの投稿 1 本を取り下げる（**承認の二段を通った後にだけ呼ばれる**）。

        `DELETE_PERMISSION` が `None` の媒体は未対応——`thth retract` は
        **このメソッドに来る前**に rc=2 で断る（Bluesky / Mastodon は v2.2）。
        """
        raise AdapterError(
            f"{type(self).__name__}: この媒体の取り下げは未対応です")

    def own_post(self, post_id: str) -> dict:
        """**自分の口座の投稿 1 件**を読む（設計 持ち主の依頼で消す §3・読むだけ）。

        `thth retract` が THTH の記録の無い投稿を消す前に、**id 1 件を読んで持ち主を比べる**ための口
        （直近 25 件の一覧を探すのはやめた）。返す形:
        `{"post_id", "text", "timestamp", "url", "kind"}`（`kind` は post・story・repost）。

        - 読めたが自分の物でない（持ち主の欄が無く確かめられないときも）→ `PostNotOwn`
        - 読めない（5xx・時間切れ・形の違う応答・見せない種類）→ `PostUnreadable`
        - 権限が乗っていない → `PermissionMissing`

        持たない媒体は `PostUnreadable`（読めないので消さない）。`fetch_post`（枝の根を引く口）は
        媒体ごとに持ち主の見方がばらばらなので流用しない。
        """
        raise PostUnreadable(f"{type(self).__name__}: この媒体で投稿 1 件を読む口がありません")

    @classmethod
    def from_account(cls, account_cfg: dict, token: dict):
        """台帳とトークンから実体を作る（`make_adapter()` が呼ぶ）。

        **媒体ごとの台帳項目・環境変数の読み方はアダプタの中に閉じる**——core は
        `media` の名前すら見ない（設計 v2 §4.2「台帳と登録」）。
        """
        raise NotImplementedError

    def publish(self, post: Post, *, dry_run: bool, on_container_created=None,
                before_publish=None) -> PublishResult:
        """`before_publish` は**実際の公開要求の直前**に呼ばれる最後の関門。

        文字列を返せば公開しない（`failure="publish_vetoed"`）。**container を
        作ったあと・待機のあとに呼ぶ**——待っているあいだに継続期限を越える
        ことがある（独立検収 2026-09-11・P1-3）。
        """
        raise NotImplementedError

    def conversation(self, post_id: str, *, since: str | None = None) -> list:
        """会話全体（**全階層**）。`replies`（上位 1 階層）から改名・2026-09-12。

        各行に `medium` と `author_key` を添えること（設計 v2 §4.2）。
        **返信の台帳（ndjson）の既存の鍵は変えない——足すだけ。**
        """
        raise NotImplementedError

    def fetch_post(self, post_id: str) -> dict:
        """根を 1 件だけ引く（設計「自分の泉」§2.1・T1-1）。**読み取りだけ。**

        返す形は `Message` と同じ鍵（`message_id`・`username`・`text`・
        `timestamp`・`replied_to`・`root_post`・`medium`・`author_key`・
        `reply_deadline`）に `permalink`（あれば）を足したもの。**`thread_read`
        が枝の根を取るための口**で、`conversation()` と組み合わせて使う
        （`conversation()` は投稿そのものを含まないので、根は別に引く）。

        持たない媒体は `AdapterError`（既定）。**媒体差はここに閉じる**——
        core は媒体名を知らない（§8「何を裏返さないか」）。
        """
        raise AdapterError(
            f"{type(self).__name__}: この媒体では投稿を単体で引けません")

    def inbox(self, *, since: str | None = None) -> list:
        """利用者から始まった会話（`root_post` 無し）。**WhatsApp の芽**。

        **既定は空**——持たない媒体は何も返さない（`capabilities()` に `inbox`
        が無ければ `collect` は呼ばない）。
        """
        return []

    def recent_posts(self, *, limit: int = 25) -> list:
        """そのアカウントが**実際に出している**直近の投稿（新しい順）。

        **THTH を通していない投稿も入る**のがこの口の目的（`thth posts`・
        `thth account` の「外で出したもの」）。読み取りだけ——投稿・返信・削除は
        呼ばない。

        1 行の形（**媒体差はここで吸収する**。core も `account_report` も媒体名を
        知らない）:

          `post_id`   台帳の `post_id` と突き合わせる鍵（`PublishResult.post_id`
                      と同じ綴り。Threads は数字・Bluesky は AT URI）
          `timestamp` 媒体が返す時刻の綴りそのまま（**揃えない**——揃えたふりを
                      すると、揃っていないことが見えなくなる）
          `url`       人が開ける URL（無ければ `None`）
          `text`      本文（**切り詰めない**）
          `topic`     語（Threads の `topic_tag`）。持たない媒体は `None`

        **「取れなかった」を「取れて 0 件」にしない**——引けなければ
        `AdapterError` を上げる（`_rows()`・`_get_json()` と同じ規律）。

        以前この口は `account_report.fetch_posts()` の中にあり、`graph.threads.net`
        の URL を直に組み立てていた（**設計 v2 §4.2 が数えた「Threads 固有になって
        いる 6 箇所」に入っていなかった 7 つめ**）。境界へ移したので、**媒体ごとの
        宛先は媒体が決める**——他媒体の `.token` が Meta のサーバへ行く筋が、
        分岐ではなく構造で無くなる。
        """
        raise AdapterError(
            f"{type(self).__name__}: 直近の投稿を引く口がありません"
            f"（capabilities に recent_posts がある媒体だけが答えます）")

    def insights(self, post_id: str) -> dict:
        """`{"metrics": {...}, "available": [...]}`（設計 v2 §4.2）。

        `available` には**その媒体が持っている指標の名前**を並べる。views が
        無い媒体は `views` を入れない——実測の行は `views: null` になり、
        `account_report.comparable_views()` が「媒体に views が無い」の理由で
        **除外して数える**（捨てない・設計 v1 §3.2.2）。
        """
        raise NotImplementedError

    def whoami(self) -> dict:
        """`{"user_id", "username"}`（`thth token set` と `thth doctor` の検証）。

        失敗したら `AdapterError`（メッセージは伏字済み）。
        """
        raise NotImplementedError

    def probe(self, *, get=None) -> list:
        """読み取りだけで能力を測る（`thth doctor`）。`[{"name", "ok", "detail"}, …]`。

        `ok` は 3 値（`True` ○ / `False` × / `None` －「試せていない」）。

        `get` は**取得口の差し替え**（省略可）。`thth/doctor.py` は自分の
        `_get(base_url, path, params, token)` を渡す——doctor は「読み取りしか
        呼ばない」ことを自分の source に対する検査で担保しており（`tests/
        test_doctor.py::test_doctor_は書き込みの口を持たない`）、その唯一の
        HTTP 呼び出しを doctor 側に残すため。**媒体側は使わなくてよい。**
        """
        return []

    def quota(self) -> dict | None:
        return None

    def refresh_token(self, token: dict) -> dict:
        raise NotImplementedError
