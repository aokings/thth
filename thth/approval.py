"""承認を「見た本文」に結び付ける hash（外部レビュー §1・§1b・受け入れ 1〜4・6・11）。

masaru が見たものだけが出る、という設計の中心を機械で守るための共通関数。
`thth approve`（CLI）が承認時にこの hash を front-matter の `approved_sha` に書き、
`select.select_one()` が投げる直前にもう一度計算して一致するかを検査する。
`thth send`（同席の送信）の確認用 digest もここに置く（本文の正規化を使い回す。
レビュー §1b: 「digest の対象は 1 と同じ正規化」）。

**この 2 つの定義自体を test_approval.py で固定する**（受け入れ 11）。順序・区切り・
正規化の有無を変えるときは、その変更が意図的であることをテストの変更で示すこと
（気づかず変えて既存の approved_sha が一斉に無効になる事故を防ぐ）。
"""
from __future__ import annotations

import datetime
import hashlib

from . import queuefile
from . import tags as tags_mod


def effective_section(section: str, account_cfg: dict | None, topic: str | None) -> str:
    """Exact text shown and sent for a v1 queue item under this account policy."""
    cfg = account_cfg or {}
    return tags_mod.prepared(cfg.get("media"), section,
                             queuefile.normalize_topic(topic),
                             hashtags=bool(cfg.get("hashtags", True)))

# **承認の指紋の版**（設計 3.3.0 A3）。`compute_approved_sha()`・
# `compute_bundle_sha()` の出力が**既知の入力で変わる**変更——本文の正規化・
# タグの付与（`effective_section()`／`tags.prepared()`）・項目の足し引きや並び——を
# するときは、次の 3 つを同じ commit で行う:
#
#   1. `FINGERPRINT_VERSION` を 1 上げる
#   2. `FINGERPRINT_HISTORY` に「新しい版 → その変更が入る道具の版」を足す
#   3. `thth/fingerprint_golden.py` の `GOLDEN` に新しい版の指紋を足す
#
# 1〜3 が揃わないと `tests/test_v330_fingerprint_version.py` が落ちる
# （`fingerprint_golden.drift()` が golden との食い違いを名指しする）。揃えると、
# 道具はその版へ上がった account に「この版で再承認が要る原稿: n 本」を言う
# （`handoff-report` の `tool`・`thth morning` の 0 段・運用通知に 1 回）。
# 2.8.0 はタグを指紋に入れたのに版を言わなかったので、承認済み 46 本が 2 日黙って
# 止まった（9/21）。
FINGERPRINT_VERSION = 2
FINGERPRINT_HISTORY = {
    1: "0.0.0",   # はじめの指紋（本文・account・reply_to・topic・publish_at）
    2: "2.8.0",   # 指紋を「公開する本文」（topic のタグを足した本文）で取る
}


def fingerprint_changed_between(previous_version, current_version) -> bool | None:
    """道具の版 `previous_version` から `current_version` の間に指紋の版が変わったか。

    どちらかの版が読めなければ None（言えない）。前回の版は `handoff-report` の
    栞（`tool_version`）から来る——栞が無ければ変わったとは言わない。
    """
    from . import tool_version
    before, after = tool_version.numbers(previous_version), tool_version.numbers(current_version)
    if before is None or after is None:
        return None
    return any(before < tool_version.numbers(introduced) <= after
               for version, introduced in FINGERPRINT_HISTORY.items() if version > 1)

# フィールド区切り: ASCII unit separator（本文にまず現れない制御文字。
# 区切り文字の衝突でハッシュが化けるのを避けるため、印字可能文字を避けた）。
_SEP = "\x1f"


def _normalize_publish_at(publish_at: str | datetime.datetime) -> str:
    """`publish_at` を `datetime.isoformat()` の文字列に揃える。

    front-matter の生文字列（例 `2026-09-09T08:00:00+09:00`）と、select.py が
    既に `queuefile.parse_publish_at()` でパース済みの `datetime` の両方を受け付け、
    どちらを渡しても同じ文字列になるようにする（表記のわずかな違い——将来 tz の
    書き方が変わる等——でハッシュがずれないようにするための正規化）。
    """
    if isinstance(publish_at, datetime.datetime):
        dt = publish_at
    else:
        dt = queuefile.parse_publish_at(publish_at)
    return dt.isoformat()


_COMPONENT_ORDER = ("body", "account", "reply_to", "topic", "publish_at")

# **承認を通る書き込みの口**（設計 v2 §4.3・v2.1-B・2026-09-14）。場所と Instagram
# 共有は「公開の側を変える」ので承認の対象に入れる——承認後に `location_id:` や
# `share_to_instagram:` を変えれば `approval_stale`。
#
# **既存の `approved_sha` を 1 つも無効にしない**ために、これらは**値があるときだけ**
# 5 項目の後ろに `\x1f` 区切りで足す（`location_id=<id>`・`share_to_instagram=true`）。
# 無いときの入力バイト列は今までと 1 バイトも変わらない（`tests/test_approval.py`
# の固定はそのまま）。鍵名付きで足すのは、`location_id` 無し＋共有ありと
# `location_id="true"` を同じ列にしないため。
# 3.19.0: X のコミュニティ（`community_id`）も「公開の側を変える」ので同じ扱い——値がある
# ときだけ末尾に `community_id=<id>` を足す（無ければ入力バイト列は今までと同じ）。
_OPTION_ORDER = ("location_id", "share_to_instagram", "media_sources", "media_manifest",
                 "community_id",
                 # 4.0 S4 §9.3: SNS の告知が結ぶ配信 id（値があるときだけ末尾・版は上げない）。
                 "announces",
                 # 4.5.6: 出さない期限（`not_after`）。値があるときだけ末尾に足す（版は上げない）——
                 # 期限を延ばしたら承認し直し。期限の無い原稿の入力バイト列は今までと同じ。
                 "not_after",
                 # 5.0.x（10/30）: 緊急の札（`urgent: true`・静かな時間帯だけ越える）。立っているときだけ
                 # 末尾に `urgent=true` を足す（版は上げない）——承認のあとに札を付けたら承認し直し。
                 # 札の無い原稿の入力バイト列は今までと同じ。
                 "urgent")


def is_true(raw) -> bool:
    """front-matter の真偽（`true` / `yes` / `1`・大文字小文字を問わない）。"""
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("true", "yes", "1")


def publish_options(fm: dict) -> dict:
    """front-matter から承認の対象になる任意項目を抜く（`compute_approved_*` に渡す形）。"""
    fm = fm or {}
    return {
        "location_id": (fm.get("location_id") or "").strip() or None,
        "share_to_instagram": is_true(fm.get("share_to_instagram")),
        "community_id": community_id_of(fm),
        "announces": announces_of(fm),
        "not_after": queuefile.not_after_raw(fm),
        "urgent": queuefile.is_urgent(fm),
    }


def announces_of(fm: dict) -> str | None:
    """front-matter の `announces`（告知が結ぶ配信 id・設計 4.0 S4 §9.3）。無い・空なら None。"""
    raw = (fm or {}).get("announces")
    if raw is None:
        return None
    return str(raw).strip() or None


def community_id_of(fm: dict) -> str | None:
    """front-matter の `community_id:`（前後の空白だけ落とす・形は lint と select が見る）。"""
    raw = (fm or {}).get("community_id")
    if raw is None:
        return None
    return str(raw).strip() or None


def reply_to_for_fingerprint(fm: dict) -> str | None:
    """承認の指紋の `reply_to` 欄に入れる値（設計 3.2.0 §3）。

    `reply_to_file` を持つ原稿は **`file:<名前>`**。承認の対象は「どの原稿への
    返信か」であって、解決後の post_id ではない（要望どおり・解決した post_id は
    入れない）。`reply_to`（post_id 直書き）は従前どおりその値——**既存の
    `approved_sha` は 1 つも変わらない**。

    `reply_to` と `reply_to_file` は同じ欄を使うので、承認のあとにどちらかへ
    書き換えれば指紋が変わって `approval_stale` で落ちる。両方あるとき（lint も
    select も断る）は、どちらか一方だけのときの値と一致しない値にする——
    片方を足しただけで承認が生き残る形を作らない。
    """
    fm = fm or {}
    name = queuefile.reply_to_file_of(fm)
    direct = fm.get("reply_to")
    if name is None:
        return direct
    if direct is not None and str(direct).strip():
        return f"{queuefile.REPLY_TO_FILE_MARK}{name}\x1e{str(direct).strip()}"
    return queuefile.REPLY_TO_FILE_MARK + name


def _normalize_not_after(not_after) -> str:
    """`not_after` を指紋の値に（読めれば `isoformat()`・読めなければ書いたまま・無ければ空）。

    読めない値でも指紋は取れるようにする（select と lint が `not_after_invalid` で別に断る）。
    """
    if not_after is None:
        return ""
    if isinstance(not_after, datetime.datetime):
        return not_after.isoformat()
    raw = str(not_after).strip()
    if not raw:
        return ""
    try:
        return queuefile.parse_publish_at(raw).isoformat()
    except ValueError:
        return raw


def _option_components(location_id, share_to_instagram, community_id=None, announces=None,
                       not_after=None, urgent=False) -> dict:
    out = {
        "location_id": (location_id or "").strip() if isinstance(location_id, str) else "",
        "share_to_instagram": "true" if is_true(share_to_instagram) else "",
    }
    community = (str(community_id).strip() if community_id is not None else "")
    if community:
        out["community_id"] = community
    announced = (str(announces).strip() if announces is not None else "")
    if announced:
        out["announces"] = announced
    until = _normalize_not_after(not_after)
    if until:
        out["not_after"] = until
    if urgent is True:
        out["urgent"] = "true"
    return out


def _option_parts(components: dict) -> list:
    parts = []
    for key in _OPTION_ORDER:
        value = components.get(key) or ""
        if value:
            parts.append(f"{key}={value}")
    return parts


def compute_approved_components(*, section: str, account: str, reply_to: str | None,
                                 topic: str | None,
                                 publish_at: str | datetime.datetime,
                                 location_id: str | None = None,
                                 share_to_instagram=False, media_sources=None, media_manifest=None,
                                 community_id: str | None = None, announces: str | None = None,
                                 not_after=None, urgent: bool = False) -> dict:
    """`compute_approved_sha()` が hash する前の、5 項目それぞれの正規化済みの値。

    外部レビュー第 3 巡・持ち越し項目 C: 指紋（`compute_approved_sha()` の
    戻り値）が食い違ったとき、hash からは「どの項目が違うか」を復元できない。
    公開直前に固定した指紋と、書き戻し前・rebase 後に読み直した現在の内容の
    **両方をこの関数に通して**キーごとに突き合わせれば、違った項目名だけを
    拾える（`thth.core._mismatch_fields()` 参照）。**正規化の定義はここが正本**
    ——`compute_approved_sha()` はこの戻り値を `_COMPONENT_ORDER` の順に連結して
    hash するだけで、sha の入力バイト列自体はいままでと変えていない
    （`tests/test_approval.py` の固定を壊さない）。
    """
    out = {
        "body": (section or "").strip(),
        "account": (account or "").strip(),
        "reply_to": (reply_to or "").strip(),
        "topic": queuefile.normalize_topic(topic) or "",
        "publish_at": _normalize_publish_at(publish_at),
    }
    out.update(_option_components(location_id, share_to_instagram, community_id, announces, not_after, urgent))
    from . import media as media_mod
    component = media_mod.fingerprint_component(media_sources)
    if component:
        out["media_sources"] = component
    prepared = media_mod.prepared_component(media_manifest)
    if prepared:
        out["media_manifest"] = prepared
    return out


def compute_approved_sha(*, section: str, account: str, reply_to: str | None,
                          topic: str | None, publish_at: str | datetime.datetime,
                          location_id: str | None = None,
                          share_to_instagram=False, media_sources=None, media_manifest=None,
                          community_id: str | None = None, announces: str | None = None,
                          not_after=None, urgent: bool = False) -> str:
    """承認の対象を固定する sha256（外部レビュー §1・受け入れ 1〜4・11）。

    ハッシュの入力は、次の 5 つをこの順序で `\\x1f`（ASCII unit separator）区切りに
    連結した UTF-8 バイト列:

      1. `section`    — 媒体の節の本文。前後の空白を落として比較する
                         （`queuefile.extract_section()` の返り値と同じ規約。
                         ここでも念のためもう一度 `.strip()` する）。
      2. `account`    — front-matter の `account` の値（`.strip()` のみ）。
      3. `reply_to`   — front-matter の `reply_to` の値（`.strip()` のみ）。
                         無ければ空文字列。
      4. `topic`      — `queuefile.normalize_topic()` で正規化（前後の空白と
                         先頭の `#` を落とす）。無ければ空文字列。
      5. `publish_at` — `datetime` として解釈した上で `.isoformat()` した文字列
                         （`_normalize_publish_at()` 参照）。

    **任意項目**（v2.1-B）: `location_id` があれば 6 つめとして `location_id=<id>`、
    `share_to_instagram` が真なら次に `share_to_instagram=true` を同じ区切りで足す。
    **どちらも無ければ 5 項目のまま**（既存の承認を無効にしない）。

    返り値は sha256 の 16 進ダイジェスト（64 文字）。**この定義は
    `tests/test_approval.py` で固定する**（受け入れ 11）。将来この関数の中身を
    変えると、いままで書かれた `approved_sha` が一斉に「食い違う」扱いになる
    （＝いま approved のファイルが軒並み `approval_stale` になる）。変えるときは
    それが分かった上で意図的にやること。
    """
    components = compute_approved_components(
        section=section, account=account, reply_to=reply_to, topic=topic,
        publish_at=publish_at, location_id=location_id,
        share_to_instagram=share_to_instagram, media_sources=media_sources, media_manifest=media_manifest,
        community_id=community_id, announces=announces, not_after=not_after, urgent=urgent)
    parts = [components[key] for key in _COMPONENT_ORDER] + _option_parts(components)
    joined = _SEP.join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# `_mismatch_fields()` が突き合わせる鍵（5 項目＋任意項目）。
COMPARED_KEYS = _COMPONENT_ORDER + _OPTION_ORDER


# --- オートセット（`publish_by`）の承認の指紋（6.2.0・設計 オートセット §2-2・§3-1） ------------------
#
# **v1（`compute_approved_sha()`）には触れない。** 先頭に版の語 `thth-autoset-1` を置いた別の入力列で、
# `publish_at` の代わりに `publish_by`（出し切り日）・`publish_from`（置き始め・無ければ空）・`gap_days`
# （無ければ空）を入れる。**THTH が置いた日と時刻は入れない**——置き直しても指紋は変わらず、承認し直しは
# 要らない（スレッド連投の `frozen` を外したのと同じ考え）。口座の設定（揺らぎ・夜・間隔・上限）と置き方の
# 算法の版も入れない（算法を直すたびに承認済みが止まるのを避ける・算法の版は置いた控えに残す）。
# `FINGERPRINT_VERSION` は上げない（はてなと同じやり方・今の承認済みは 1 本も変わらない）。並びや正規化を
# 変えるときは版の語を `-2` に上げ、`fingerprint_golden.GOLDEN["autoset"]` に新しい版の行を足す。
AUTOSET_VERSION = "thth-autoset-1"
AUTOSET_KEYS = ("publish_by", "publish_from", "gap_days")
_AUTOSET_ORDER = ("version", "body", "account", "reply_to", "topic") + AUTOSET_KEYS
# `_mismatch_fields()` が v1 の鍵に足して突き合わせる鍵（v1 の原稿では両方とも空なので食い違わない）。
AUTOSET_COMPARED_KEYS = ("version",) + AUTOSET_KEYS


def is_autoset(fm) -> bool:
    """原稿がオートセット（`publish_by` を書いた）か。値が空なら違う。"""
    raw = (fm or {}).get("publish_by")
    return raw is not None and bool(str(raw).strip())


def _autoset_text(value) -> str:
    """`publish_by`・`publish_from`・`gap_days` の指紋の値（前後の空白だけ落とす・無ければ空）。

    形の検査はしない（読めない値でも指紋は取れる・lint と select が別に断る）。"""
    if value is None:
        return ""
    return str(value).strip()


def compute_autoset_components(*, section: str, account: str, reply_to: str | None,
                               topic: str | None, publish_by, publish_from=None, gap_days=None,
                               location_id: str | None = None, share_to_instagram=False,
                               media_sources=None, media_manifest=None,
                               community_id: str | None = None, announces: str | None = None,
                               not_after=None, urgent: bool = False) -> dict:
    """`thth-autoset-1` の項目ごとの正規化した値（`compute_approved_components()` の写し・publish_at 抜き）。"""
    out = {
        "version": AUTOSET_VERSION,
        "body": (section or "").strip(),
        "account": (account or "").strip(),
        "reply_to": (reply_to or "").strip(),
        "topic": queuefile.normalize_topic(topic) or "",
        "publish_by": _autoset_text(publish_by),
        "publish_from": _autoset_text(publish_from),
        "gap_days": _autoset_text(gap_days),
    }
    out.update(_option_components(location_id, share_to_instagram, community_id, announces, not_after, urgent))
    from . import media as media_mod
    component = media_mod.fingerprint_component(media_sources)
    if component:
        out["media_sources"] = component
    prepared = media_mod.prepared_component(media_manifest)
    if prepared:
        out["media_manifest"] = prepared
    return out


def compute_autoset_sha(**kwargs) -> str:
    """オートセットの原稿の `approved_sha`。8 項目をこの順で `\\x1f` 区切りにし、任意項目を v1 と同じ決まりで足す。"""
    components = compute_autoset_components(**kwargs)
    parts = [components[key] for key in _AUTOSET_ORDER] + _option_parts(components)
    return hashlib.sha256(_SEP.join(parts).encode("utf-8")).hexdigest()


def autoset_fields(fm) -> dict:
    """front-matter から `compute_autoset_*` に渡す 3 つ（`publish_by`・`publish_from`・`gap_days`）。"""
    fm = fm or {}
    return {key: fm.get(key) for key in AUTOSET_KEYS}


def compute_queue_sha(fm, *, section: str, account: str, publish_at=None, media_manifest=None) -> str:
    """原稿の種類（時刻つき・オートセット）に合わせた指紋。時刻つきは `compute_approved_sha()` そのもの。

    `section` は公開する本文（`effective_section()` のあと）。`publish_at` を渡さなければ front-matter の値。"""
    common = dict(section=section, account=account, reply_to=reply_to_for_fingerprint(fm),
                  topic=(fm or {}).get("topic"), media_manifest=media_manifest, **publish_options(fm))
    if is_autoset(fm):
        return compute_autoset_sha(**common, **autoset_fields(fm))
    return compute_approved_sha(publish_at=(fm or {}).get("publish_at") if publish_at is None else publish_at,
                                **common)


def compute_queue_components(fm, *, section: str, account: str, publish_at=None, media_manifest=None) -> dict:
    """`compute_queue_sha()` の前の、項目ごとの値（`core._mismatch_fields()` が突き合わせる）。"""
    common = dict(section=section, account=account, reply_to=reply_to_for_fingerprint(fm),
                  topic=(fm or {}).get("topic"), media_manifest=media_manifest, **publish_options(fm))
    if is_autoset(fm):
        return compute_autoset_components(**common, **autoset_fields(fm))
    return compute_approved_components(
        publish_at=(fm or {}).get("publish_at") if publish_at is None else publish_at, **common)


# `thth approve` の二段確認で使う digest の桁数（`approved_sha` の先頭から取る）。
# `thth send` の digest と同じ 12 桁にそろえる（手順を 1 つにする）。
APPROVE_DIGEST_LENGTH = 12


def compute_bundle_digest(approved_shas: list, length: int = APPROVE_DIGEST_LENGTH) -> str:
    """複数本まとめて承認するときの**束の digest**（asmon 関東セッション指摘 2026-09-10）。

    各ファイルの `approved_sha` を**並べ替えてから**連結した文字列の sha256 の
    先頭 `length` 桁。並べ替えるのは、ファイルを渡す順で digest が変わらないように
    するため（同じ束なら同じ digest）。

    **どれか 1 本でも中身が変われば、そのファイルの `approved_sha` が変わり、
    束の digest も変わる。** 「見せたもの＝承認したもの」の保証は、本数が増えても
    崩れない。
    """
    shas = sorted(approved_shas)
    if len(shas) == 1:
        # 1 本なら「束」という概念は要らない。そのファイルの digest をそのまま使う
        # （1 本のときの手順を、複数本を足したせいで変えない）。
        return shas[0][:length]
    joined = _SEP.join(shas)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]


def compute_send_digest(*, text: str, account: str, reply_to: str | None,
                         topic: str | None, length: int = 12, media_sources=None, media_manifest=None,
                         community_id: str | None = None, share_to_instagram: bool = False) -> str:
    """`thth send` の dry-run が出す短い digest（外部レビュー §1b・受け入れ 6）。

    `compute_approved_sha()` と同じ正規化（本文＋account＋reply_to＋topic）だが、
    **`publish_at` は含めない**（`send` は同席の様態で予約時刻という概念を持たない
    ため。裁定文書の指示どおり）。sha256 の先頭 `length` 桁（既定 12・16 進）を返す。

    `--production --confirm <digest>` はここで返した文字列と完全一致するかだけを見る
    （大文字小文字も区別する。dry-run の出力をそのままコピペする運用のため）。
    """
    parts = [
        (text or "").strip(),
        (account or "").strip(),
        (reply_to or "").strip(),
        queuefile.normalize_topic(topic) or "",
    ]
    from . import media as media_mod
    component = media_mod.fingerprint_component(media_sources)
    if component:
        parts.append("media_sources=" + component)
    prepared = media_mod.prepared_component(media_manifest)
    if prepared:
        parts.append("media_manifest=" + prepared)
    # 3.19.0: X のコミュニティ。値があるときだけ足す（無ければ digest は今までと同じ）。
    if community_id is not None and str(community_id).strip():
        parts.append("community_id=" + str(community_id).strip())
    # 計画 Meta 全部盛り M4: ストーリーズへの共有。真のときだけ足す（無ければ digest は今までと同じ）。
    if share_to_instagram is True:
        parts.append("share_to_instagram=true")
    joined = _SEP.join(parts)
    full = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return full[:length]


# `thth retract` の二段確認の digest（設計 v2 §4.3・v2.1-B）。
_RETRACT_VERSION = "thth-retract-1"


def compute_retract_digest(*, post_id: str, account: str, reason: str,
                            length: int = APPROVE_DIGEST_LENGTH) -> str:
    """`thth retract` の一段目が出す digest（`compute_send_digest()` と同じ型）。

    `thth-retract-1`・`post_id`・`account`・`reason` をこの順で `\x1f` 区切りに
    連結した sha256 の先頭 `length` 桁。先頭に版の語を置くのは、同じ `post_id` と
    `account` から作る他の digest（承認・送信）と**偶然にも一致させない**ため
    ——取り下げの確認に、別の口が出した digest を流用できてはいけない。
    """
    parts = [
        _RETRACT_VERSION,
        (post_id or "").strip(),
        (account or "").strip(),
        (reason or "").strip(),
    ]
    joined = _SEP.join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]


# THTH の記録の無い自分の投稿を `thth retract` で消す二段確認の digest（設計 持ち主の依頼で消す §0 の 2）。
_RETRACT_OUTSIDE_VERSION = "thth-retract-outside-1"


def compute_outside_retract_digest(*, post_id: str, account: str, reason: str, text: str,
                                   posted_at, kind: str, length: int = APPROVE_DIGEST_LENGTH) -> str:
    """記録の無い投稿の取り下げの digest。**一段目で媒体から読んだ本文の指紋**を材料に入れる。

    `thth-retract-outside-1`・`post_id`・`account`・`reason`・本文の sha256・媒体の日時・種類
    （post・story・repost）の順。口座・id・理由だけから計算した番号（`compute_retract_digest`）では
    通らない——一段目で本文を読まないと作れない。一段目のあとに本文が変われば番号が変わり、消さない。
    版の語を別にするのは、記録のある投稿の digest と偶然にも一致させないため。
    """
    parts = [
        _RETRACT_OUTSIDE_VERSION,
        (post_id or "").strip(),
        (account or "").strip(),
        (reason or "").strip(),
        hashlib.sha256((text or "").encode("utf-8")).hexdigest(),
        str(posted_at or "").strip(),
        (kind or "").strip(),
    ]
    joined = _SEP.join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]


# `thth edit` の二段確認の digest（Meta 計画 段 1・10/29）。
_EDIT_VERSION = "thth-edit-1"


def compute_edit_digest(*, post_id: str, account: str, text: str, previous_text: str,
                        length: int = APPROVE_DIGEST_LENGTH) -> str:
    """`thth edit` の一段目が出す digest（承認は**直したあとの本文**の digest・投稿と同じ考え）。

    `thth-edit-1`・`post_id`・`account`・直したあとの本文・**直す前の本文**の順。直す前の本文を
    入れるのは、一段目のあとに別の直しが入っていたら二段目を通さないため。版の語は取り下げの
    digest（`thth-retract-1`）と同じ理由——ほかの口の digest を流用できないように。
    """
    parts = [
        _EDIT_VERSION,
        (post_id or "").strip(),
        (account or "").strip(),
        (text or "").strip(),
        (previous_text or "").strip(),
    ]
    return hashlib.sha256(_SEP.join(parts).encode("utf-8")).hexdigest()[:length]


def compute_body_hash(text: str) -> str:
    """本文だけの sha256（外部レビュー §3・受け入れ 9・10）。

    公開の直前に `state/<account>/inflight.json` へ、公開の直後に
    `state/<account>/sent/<post_id>.json` へ書く hash はこちら。`approved_sha` と
    違い account・reply_to・topic・publish_at は含めない — 「送った本文そのものと
    いま repo にある本文が同じか」だけを見るための、本文単体のハッシュ
    （メタデータが変わっても本文が同じなら一致してよい）。
    """
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()


# --- スレッド連投（`thth: 2`）の承認指紋（設計 §2・§5・工程 2） -------------

_BUNDLE_VERSION = "thth-bundle-1"
_SEG = "\x1e"          # ASCII record separator（段の境界）


def compute_bundle_components(*, segments: list, account: str, topic: str | None,
                               publish_at, continue_until,
                               frozen: list | None = None, media_sources=None, media_manifest=None,
                               not_after=None) -> dict:
    """束の承認対象を項目ごとに正規化する（設計 §2.2・§5）。

    **単なる本文連結ではなく、段の境界と順序を保った配列**（Codex 最終条件 5）。
    連結してしまうと、段の割り方を変えても指紋が同じになる
    ——「2 段で出す」と「1 段で出す」は**別の承認**でなければならない。

    **`frozen`（公開済み部分の記録）は指紋に入れない**——承認の意味は
    「この段の並びを、この account で、この時刻に、この期限まで出す」まで。

    Codex の最終条件 2 は「再承認は**固定した公開済み部分の記録と、変更後の
    残り**をまとめて対象にする」だった。**その意図は満たすが、指紋の入力には
    しない。** 入れると **1 段出すたびに `frozen` が増えて指紋が変わり、
    編集していない束の続きが `approval_stale` になって出せなくなる**
    （THTH が `approved_sha` を書き換えるわけにはいかない——それは人の承認）。

    代わりに**照合で担保する**:

    - 公開済みの段の本文は `threadthrow._frozen_drift()` が
      `text_sha256` と突き合わせる（**凍結の強制**）
    - 親は `threadrun.resolve_parent()` が**永続化した公開記録**から決める
      （**承認された親子関係を別の投稿へ付け替えられない**——不変条件そのもの）
    - 承認画面には**公開済みの段とその `post_id` を明示する**（人が
      「何が既に出ているか」を見た上で残りを承認する）

    `frozen` 引数は**承認画面の表示**のために受け取るだけで、hash には使わない。
    """
    normalized = [(s or "").strip() for s in segments]
    frozen_parts = []
    for row in (frozen or []):
        frozen_parts.append(
            f"{row.get('index')}:{row.get('post_id') or ''}"
            f":{row.get('text_sha256') or ''}")
    out = {
        "version": _BUNDLE_VERSION,
        "segments": _SEG.join(normalized),
        "segment_count": str(len(normalized)),
        "account": (account or "").strip(),
        "topic": queuefile.normalize_topic(topic) or "",
        "publish_at": _normalize_publish_at(publish_at),
        "continue_until": _normalize_publish_at(continue_until),
        "frozen": _SEG.join(frozen_parts),
    }
    from . import media as media_mod
    if media_sources is not None:
        if not isinstance(media_sources, list) or len(media_sources) != len(segments):
            raise media_mod.MediaError("media: one source array per segment required")
        components = [media_mod.fingerprint_component(rows) for rows in media_sources]
        if any(components):
            import json
            out["media_sources"] = json.dumps(components, ensure_ascii=False, separators=(",", ":"))
    if media_manifest is not None:
        if not isinstance(media_manifest, list) or len(media_manifest) != len(segments):
            raise media_mod.MediaError("media: one prepared manifest per segment required")
        prepared = [media_mod.prepared_component(row) for row in media_manifest]
        if any(prepared):
            import json
            out["media_manifest"] = json.dumps(prepared, ensure_ascii=False, separators=(",", ":"))
    # 4.5.6: 出さない期限（根の原稿の front-matter）。値があるときだけ（期限の無い束の指紋は今までと同じ）。
    until = _normalize_not_after(not_after)
    if until:
        out["not_after"] = until
    return out


# **`frozen` は入らない**（上の理由）。
_BUNDLE_ORDER = ("version", "segments", "segment_count", "account", "topic",
                 "publish_at", "continue_until")


def compute_bundle_sha(*, segments: list, account: str, topic: str | None,
                        publish_at, continue_until, frozen: list | None = None, media_sources=None, media_manifest=None,
                        not_after=None) -> str:
    """束の `approved_sha`。

    v1 の `compute_approved_sha()` とは**別の入力バイト列**（先頭に
    `thth-bundle-1` が入る）。**v1 の指紋には触れない**ので、いま approved の
    84 本は影響を受けない（Codex 最終条件 5）。
    """
    components = compute_bundle_components(
        segments=segments, account=account, topic=topic, publish_at=publish_at,
        continue_until=continue_until, frozen=frozen, media_sources=media_sources, media_manifest=media_manifest,
        not_after=not_after)
    parts = [components[key] for key in _BUNDLE_ORDER]
    if components.get("media_sources"):
        parts.append("media_sources=" + components["media_sources"])
    if components.get("media_manifest"):
        parts.append("media_manifest=" + components["media_manifest"])
    if components.get("not_after"):
        parts.append("not_after=" + components["not_after"])
    joined = _SEP.join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def segment_sha(text: str) -> str:
    """1 段の本文の指紋。**公開記録に残して、あとから照合する。**"""
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()


# --- はてなの承認の指紋（設計 4.0 S1 §6.1・§7.2） ---------------------------
#
# **v1（`compute_approved_sha()`）にも束（`thth-bundle-1`）にも触れない。** どちらも
# 先頭に版の語を置いた別の入力列なので、同じ材料から v1・束・取り下げの digest と
# 一致することは無い。`FINGERPRINT_VERSION` は SNS の v1 の版で、ここでは上げない
# （v1 の入力は変わらないので、いま approved の原稿の再承認は起きない）。正規化や
# 項目の並びを変えるときは版の語（`thth-hatena-entry-1` → `-2`）を上げ、
# `fingerprint_golden.GOLDEN` の `hatena_entry`／`hatena_bookmark` に新しい版の行を足す。

HATENA_ENTRY_VERSION = "thth-hatena-entry-1"
HATENA_BOOKMARK_VERSION = "thth-hatena-bookmark-1"
HATENA_ENTRY_OPS = ("create", "update", "delete")
HATENA_ENTRY_FORMS = ("full", "summary", "entry")
HATENA_BOOKMARK_OPS = ("add", "delete")
HATENA_BOOKMARK_COMMENT_MAX = 100
HATENA_BOOKMARK_TAGS_MAX = 10

# 指紋に入る順（設計 §6.1 の表の順）。
_HATENA_ENTRY_ORDER = ("version", "account", "blog_id", "op", "entry_id", "base_readback_sha",
                       "title", "categories", "body_sha256", "images", "article", "form",
                       "publish_at", "draft")
# 設計 §7.2 の表の順。
_HATENA_BOOKMARK_ORDER = ("version", "account", "principal", "op", "url", "delivery",
                          "comment", "tags")


def _plain(value, name: str) -> str:
    """区切り（`\\x1f`・`\\x1e`）を含む値は断る——区切りが化けて別の承認と同じ指紋にならない。"""
    text = "" if value is None else str(value)
    if _SEP in text or _SEG in text:
        raise ValueError(f"{name}_has_separator")
    return text


def _sorted_list(values, name: str) -> list:
    if values is None:
        return []
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ValueError(f"invalid_{name}")
    return sorted(s for s in (_plain(v, name).strip() for v in values) if s)


def normalize_hatena_body(text: str) -> str:
    """変換したあとの本文の正規化（設計 §6.2）。改行は `\\n`・各行の末尾の空白と末尾の空白行を落とす。"""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [line.rstrip() for line in lines]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def hatena_body_sha256(text: str) -> str:
    return hashlib.sha256(normalize_hatena_body(text).encode("utf-8")).hexdigest()


def _hatena_images(images) -> str:
    """`path=source_sha256` を path で並べ替えて `\\x1e` 区切り（設計 §6.1 の 10）。"""
    if images is not None and (isinstance(images, (str, dict)) or not isinstance(images, (list, tuple))):
        raise ValueError("invalid_images")
    rows = []
    seen = set()
    for row in images or []:
        if not isinstance(row, dict):
            raise ValueError("invalid_images")
        path = _plain(row.get("path"), "images").strip()
        sha = _plain(row.get("source_sha256"), "images").strip().lower()
        if not path or not sha or "=" in path or path in seen:
            raise ValueError("invalid_images")
        seen.add(path)
        rows.append((path, sha))
    return _SEG.join(f"{path}={sha}" for path, sha in sorted(rows))


def compute_hatena_entry_components(*, account: str, blog_id: str, op: str,
                                    entry_id: str | None, base_readback_sha: str | None,
                                    title: str, categories, body: str, images,
                                    article: str, form: str,
                                    publish_at: str | datetime.datetime) -> dict:
    """はてなブログの配信原稿（`thth-hatena-entry-1`）の 14 項目を正規化した値。

    `blog_id` は**口座の台帳から**渡す（原稿からではない・設計 §5.1）。`body` は
    変換したあとの本文で、指紋には `normalize_hatena_body()` のあとの sha256 だけが入る。
    `images` は `[{"path", "source_sha256"}, …]`（配信の台帳の `images[]` と同じ形）。
    `article_rev`・`delivery` は入れない（設計 §6.1 の末尾）。
    """
    op = _plain(op, "op").strip()
    if op not in HATENA_ENTRY_OPS:
        raise ValueError("invalid_op")
    form = _plain(form, "form").strip()
    if form not in HATENA_ENTRY_FORMS:
        raise ValueError("invalid_form")
    entry = _plain(entry_id, "entry_id").strip()
    base = _plain(base_readback_sha, "base_readback_sha").strip()
    if op == "create" and (entry or base):
        raise ValueError("entry_id_for_create")
    if op != "create" and not entry:
        raise ValueError("entry_id_required")
    blog = _plain(blog_id, "blog_id").strip().lower()
    if not blog:
        raise ValueError("blog_id_required")
    return {
        "version": HATENA_ENTRY_VERSION,
        "account": _plain(account, "account").strip(),
        "blog_id": blog,
        "op": op,
        "entry_id": entry,
        "base_readback_sha": base,
        "title": " ".join(_plain(title, "title").split()),
        "categories": _SEG.join(_sorted_list(categories, "categories")),
        "body_sha256": hatena_body_sha256(_plain(body, "body")),
        "images": _hatena_images(images),
        "article": _plain(article, "article").strip(),
        "form": form,
        "publish_at": _normalize_publish_at(publish_at),
        "draft": "no",
    }


def compute_hatena_entry_sha(**kwargs) -> str:
    """`compute_hatena_entry_components()` の 14 項目をこの順で `\\x1f` 区切りにした sha256。"""
    components = compute_hatena_entry_components(**kwargs)
    joined = _SEP.join(components[key] for key in _HATENA_ENTRY_ORDER)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# --- WordPress の承認の指紋（5.16.0・設計 ショップとWordPressの口 §4） -----------------------
#
# **はてなの `thth-hatena-entry-1` は変えない**（変えると動いている承認がすべて古くなる）。WordPress は別の版の語
# `thth-wp-entry-1` で、出し先のサイトの入口（`site_url`）・公開の状態（`status`）・予約の日時を指紋に入れる——
# 承認のあとに下書きを公開に替える・別のサイトへ向けることはできない。本文は**変換したあとの HTML** の sha256
# （`thth/wp_html.py` の規則が変われば本文が変わり、承認は自然に古くなる）。画像は受けない（後の版）。

WP_ENTRY_VERSION = "thth-wp-entry-1"
WP_ENTRY_STATUSES = ("publish", "draft", "future", "keep")   # future は後の版（原稿の lint が断る）
_WP_ENTRY_ORDER = ("version", "account", "site_url", "blog_id", "op", "entry_id", "base_readback_sha",
                   "title", "categories", "body_sha256", "article", "form", "status", "publish_at")


def compute_wp_entry_components(*, account: str, site_url: str, blog_id: str, op: str,
                                entry_id: str | None, base_readback_sha: str | None,
                                title: str, categories, body: str, article: str, form: str,
                                status: str, publish_at: str | datetime.datetime) -> dict:
    """WordPress の配信原稿（`thth-wp-entry-1`）の 14 項目を正規化した値。

    `status` は作るときの公開の状態（`publish`・`draft`・`future`）。直すときは `keep`（状態を変えない）。
    """
    op = _plain(op, "op").strip()
    if op not in HATENA_ENTRY_OPS:
        raise ValueError("invalid_op")
    form = _plain(form, "form").strip()
    if form not in HATENA_ENTRY_FORMS:
        raise ValueError("invalid_form")
    entry = _plain(entry_id, "entry_id").strip()
    base = _plain(base_readback_sha, "base_readback_sha").strip()
    if op == "create" and (entry or base):
        raise ValueError("entry_id_for_create")
    if op != "create" and not entry:
        raise ValueError("entry_id_required")
    site = _plain(site_url, "site_url").strip().rstrip("/")
    if not site:
        raise ValueError("site_url_required")
    blog = _plain(blog_id, "blog_id").strip().lower()
    if not blog:
        raise ValueError("blog_id_required")
    status = _plain(status, "status").strip()
    if status not in WP_ENTRY_STATUSES or (op == "create") == (status == "keep"):
        raise ValueError("invalid_status")
    return {
        "version": WP_ENTRY_VERSION,
        "account": _plain(account, "account").strip(),
        "site_url": site,
        "blog_id": blog,
        "op": op,
        "entry_id": entry,
        "base_readback_sha": base,
        "title": " ".join(_plain(title, "title").split()),
        "categories": _SEG.join(_sorted_list(categories, "categories")),
        "body_sha256": hatena_body_sha256(_plain(body, "body")),
        "article": _plain(article, "article").strip(),
        "form": form,
        "status": status,
        "publish_at": _normalize_publish_at(publish_at),
    }


def compute_wp_entry_sha(**kwargs) -> str:
    """`compute_wp_entry_components()` の 14 項目をこの順で `\\x1f` 区切りにした sha256。"""
    components = compute_wp_entry_components(**kwargs)
    joined = _SEP.join(components[key] for key in _WP_ENTRY_ORDER)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def compute_hatena_bookmark_components(*, account: str, principal: str, op: str, url: str,
                                       delivery: str, comment: str, tags=None) -> dict:
    """はてなブックマーク（`thth-hatena-bookmark-1`）の 8 項目を正規化した値（設計 §7.2・S4 §6.2）。

    `url` は配信の台帳の `published_url` と**文字どおり**比べるので `.strip()` だけ。
    コメントは改行を空白にして 100 字まで（超えたら断る——黙って切らない）。
    """
    from . import deliveries
    op = _plain(op, "op").strip()
    if op not in HATENA_BOOKMARK_OPS:
        raise ValueError("invalid_op")
    # 4.0 S4 §6.2: `delivery` は空を許す（参照先のブックマーク）。値があれば今までどおり配信 id。
    delivery = _plain(delivery, "delivery").strip()
    if delivery and not deliveries.is_delivery_id(delivery):
        raise ValueError("invalid_delivery")
    url = _plain(url, "url").strip()
    if not url:
        raise ValueError("url_required")
    # 照合に使う正規化を通ること（`invalid_url`）。指紋に入るのは `.strip()` した元の文字列。
    from .hatena_bookmark import canonical_url
    canonical_url(url)
    text = _plain(comment, "comment")
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    if len(text) > HATENA_BOOKMARK_COMMENT_MAX:
        raise ValueError("comment_too_long")
    if op == "add" and not text:
        raise ValueError("comment_required")
    # ブックマークのタグは重複を除く（監査 低-2・台帳と照合の一致のため）。重複の無いタグの指紋は今までと同じ。
    tag_list = sorted(set(_sorted_list(tags, "tags")))
    if len(tag_list) > HATENA_BOOKMARK_TAGS_MAX:
        raise ValueError("too_many_tags")
    return {
        "version": HATENA_BOOKMARK_VERSION,
        "account": _plain(account, "account").strip(),
        "principal": _plain(principal, "principal").strip(),
        "op": op,
        "url": url,
        "delivery": delivery,
        "comment": text,
        "tags": _SEG.join(tag_list),
    }


def compute_hatena_bookmark_sha(**kwargs) -> str:
    """`compute_hatena_bookmark_components()` の 8 項目をこの順で `\\x1f` 区切りにした sha256。"""
    components = compute_hatena_bookmark_components(**kwargs)
    joined = _SEP.join(components[key] for key in _HATENA_BOOKMARK_ORDER)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


HATENA_BOOKMARK_EDIT_VERSION = "thth-hatena-bookmark-edit-1"
# 設計 S4 §21.3 の順。`thth-hatena-bookmark-1`（追加・削除）の 8 項目と golden は変えない。
_HATENA_BOOKMARK_EDIT_ORDER = ("version", "account", "principal", "url", "delivery", "base_comment", "base_tags",
                               "comment", "tags")


def _bookmark_comment(value, name="comment") -> str:
    text = _plain(value, name)
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()


def compute_hatena_bookmark_edit_components(*, account: str, principal: str, url: str, delivery: str,
                                            base_comment: str, base_tags, comment: str, tags) -> dict:
    """ブックマークの直し（`thth-hatena-bookmark-edit-1`・設計 S4 §21.3）の 9 項目。

    コメントとタグの正規化は追加（`compute_hatena_bookmark_components`）と同じ。直しはコメントを空にできる。
    `base_*` は台帳（`sent/bm:`）の今の値。
    """
    from . import deliveries
    delivery = _plain(delivery, "delivery").strip()
    if delivery and not deliveries.is_delivery_id(delivery):
        raise ValueError("invalid_delivery")
    url = _plain(url, "url").strip()
    if not url:
        raise ValueError("url_required")
    from .hatena_bookmark import canonical_url
    canonical_url(url)
    text = _bookmark_comment(comment)
    if len(text) > HATENA_BOOKMARK_COMMENT_MAX:
        raise ValueError("comment_too_long")
    # ブックマークのタグは重複を除く（監査 低-2・台帳と照合の一致のため）。重複の無いタグの指紋は今までと同じ。
    tag_list = sorted(set(_sorted_list(tags, "tags")))
    if len(tag_list) > HATENA_BOOKMARK_TAGS_MAX:
        raise ValueError("too_many_tags")
    return {
        "version": HATENA_BOOKMARK_EDIT_VERSION,
        "account": _plain(account, "account").strip(),
        "principal": _plain(principal, "principal").strip(),
        "url": url,
        "delivery": delivery,
        "base_comment": _bookmark_comment(base_comment, "base_comment"),
        "base_tags": _SEG.join(sorted(set(_sorted_list(base_tags, "base_tags")))),
        "comment": text,
        "tags": _SEG.join(tag_list),
    }


def compute_hatena_bookmark_edit_sha(**kwargs) -> str:
    components = compute_hatena_bookmark_edit_components(**kwargs)
    joined = _SEP.join(components[key] for key in _HATENA_BOOKMARK_EDIT_ORDER)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def approved_fields(prepared, by, at):
    """Identical approval writeback for local two-stage and server human receipt.

    `approved_goal`（設計 3.6.0 §A1）は承認の時点の目的の控え。**指紋ではない**——
    公開の時点の `goal:` と違っても止めず、runs と sent に「目的の変更」として残す
    ための比べる元（`goals.change()`）。
    """
    from . import goals
    fields = {'status':'approved', 'approved_sha':prepared['approved_sha'],
              'approved_at':at, 'approved_by':by, 'revoked_at':None,
              'revoked_by':None, 'revoked_reason':None,
              goals.APPROVED_KEY: goals.approved_value(prepared.get('goal'))}
    if prepared.get('kind') == 'hatena_entry':
        # はてなの配信原稿だけ（設計 4.0 S1 §6.1）: 承認の種類と、2 段目で振った配信 id。
        # SNS の原稿には書かない（既存の書き戻しは 1 バイトも変えない）。
        if not prepared.get('delivery'):
            raise ValueError('delivery_required')
        fields['approved_kind'] = 'hatena_entry'
        fields['delivery'] = prepared['delivery']
    return fields
