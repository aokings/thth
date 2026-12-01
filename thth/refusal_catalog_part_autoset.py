"""断りの目録の項目（オートセット・`publish_by`・6.2.0・`thth/autoset.py`）。thth/refusal_catalog.py が読む。

設計 `docs/設計_オートセット_2026-12-01.md` §5-7・§8-4。原則 `docs/原則_前向きな断り.md`: なぜ・どうすれば通るか・
どうすればもっと良くなるか。
"""
from __future__ import annotations

_C = ("cli",)
_SINCE = "6.2.0"
_APPROVE = "thth approve <原稿> --by <名前>"
_JITTER = "thth account set <口座> post_jitter_minutes 25 --by <名前>"
_SHOW = "thth autoset <口座>"
_REPLACE = "thth autoset <口座> --replace"
_WITHDRAW = "thth withdraw <原稿> --by <名前>"


def _entry(why, fix, command, better, kind="refusal"):
    return {"kind": kind, "why": why, "fix": fix, "command": command, "better": better, "doors": _C,
            "since": _SINCE}


ENTRIES = {
    "autoset_and_publish_at": _entry(
        "原稿に publish_at（時刻）と publish_by（出し切り日）の両方が書いてあり、時刻を人が決めるのか THTH が置くのかが"
        "1 つに決まりません。片方を足しただけで前の承認が生き残る形を作らないため、出さずに要確認にしています。",
        "時刻を決めて出すなら publish_by（と publish_from・gap_days）を消して publish_at だけを残し、THTH に置かせるなら"
        "publish_at を消してください。直したら承認し直します。",
        _APPROVE,
        "告知や行事の当日のように時刻に意味がある原稿は publish_at、連載のように期間の内でよい原稿は publish_by と"
        "分けて書くと、1 段目の文がそのまま読めます。"),
    "autoset_by_invalid": _entry(
        "publish_by・publish_from が JST の日付（例 2026-12-14）として読めないか、publish_from が publish_by より後か、"
        "出し切り日がもう過ぎています（承認は「その日まで」に出す約束なので、過ぎた期間では承認しません）。",
        "publish_by を今日より後の日付（YYYY-MM-DD）に、publish_from はそれより前か同じ日にして、もう一度 thth approve "
        "の 1 段目から打ってください。",
        _APPROVE,
        "出し切り日に 1〜2 日の余りを持たせると、口座が止まった日があっても残りの日に置き直せます。"),
    "autoset_gap_invalid": _entry(
        "gap_days が 1〜14 の整数でないか、reply_to_file の無い原稿か、publish_by の無い原稿に書いてあります。"
        "1 版目の gap_days は「問いの翌日に答え」（返信の原稿）だけに使います。",
        "gap_days を 1〜14 の整数にし、reply_to_file で問いの原稿を指した返信の原稿にだけ書いてください"
        "（publish_by も書きます）。返信でない続き物は原稿の名前の順で並びます。",
        _APPROVE,
        "答えを翌日に出したい組だけに gap_days: 1 を書くと、ほかの返信は根の数分後に続けて出ます。"),
    "autoset_jitter_off": _entry(
        "この口座は揺らぎがオフ（post_jitter_minutes が 0）です。オートセットのスイッチは揺らぎの 1 つだけなので、"
        "揺らぎがオフの口座では THTH は時刻を置きません。",
        "揺らぎをオンにするなら口座の post_jitter_minutes を 1 以上にしてください。時刻を決めて出すなら、原稿の"
        "publish_by を publish_at に書き換えます。",
        _JITTER,
        "post_jitter_minutes を 20〜30 分にすると、時刻つきの原稿も毎日同じ分に並ばなくなります。"),
    "autoset_not_for_hatena": _entry(
        "はてなブログの口座の原稿に publish_by が書いてあります。記事は配信の台帳と指紋が別で、公開の時刻は人が"
        "決める物として扱うので、オートセットの外にしています。",
        "記事の原稿は publish_by を消して publish_at（+09:00 付きの時刻）で書き、承認し直してください。",
        _APPROVE,
        "記事を告知する SNS の原稿（announces）の側を publish_by で書くと、告知の時刻だけを THTH に散らせます。"),
    "autoset_bundle_unsupported": _entry(
        "スレッド連投（thth: 2）の原稿に publish_by が書いてあります。連投は段の続け方（continue_until）と時刻が"
        "結び付いているので、1 版目のオートセットの外にしています。",
        "連投は publish_by を消して publish_at と continue_until で書いてください。段ごとに分けて 1 本ずつの原稿にすれば、"
        "publish_by で THTH に置かせられます。",
        "thth lint <原稿>",
        "続けて読ませたい組は、1 本目を根にして reply_to_file で返信の原稿にすると、根の数分後に続けて置かれます。"),
    "autoset_window_too_small": _entry(
        "束の本数が、期間（publish_from〜publish_by）に置ける本数を超えています。口座の 1 日の上限"
        "（daily_max_posts）・最短の間隔・夜の時間を守ると、入り切らない分が出ます。1 本も承認していません。",
        "1 段目に出た「入る最も早い出し切り日」まで publish_by を延ばすか、本数を置ける数までに減らして、もう一度"
        "thth approve の 1 段目から打ってください。",
        _APPROVE,
        "1 段目の「より良くするには」の日付にすると、平均の 1.5 倍の日も上限に当たらず、少ない日と多い日を作れます。"),
    "autoset_gap_unreachable": _entry(
        "gap_days の答えを、問いを置いた日から gap_days 日後に置くと、出し切り日を越えます。期限を越えては置かないので、"
        "1 本も承認していません。",
        "publish_by を gap_days 日ぶん後ろへ延ばすか、gap_days を小さくして、もう一度 thth approve の 1 段目から"
        "打ってください。",
        _APPROVE,
        "問いの原稿の名前を束の前のほうに付けると、早い日に置かれて答えの日が期間に入ります。"),
    "autoset_deadline_passed": _entry(
        "オートセットの原稿の出し切り日（publish_by の日の夜の始まり）を過ぎました。承認は「その日までに出す」なので、"
        "過ぎた分は出しません（原稿は承認済みのまま・口座は止めません）。",
        "延ばすなら原稿の publish_by を先の日付に書き換えて、thth approve で承認し直してください。もう出さないなら"
        "thth withdraw で閉じます。",
        _APPROVE,
        "口座が止まる日を見込んで出し切り日に 1〜2 日の余りを持たせると、残りの日に置き直せて期限を過ぎません。"),
    "autoset_tight": _entry(
        "オートセットの束が、出し切り日までに置き切れない見込みです（口座の止まり・出す直前の関門・夜で、置ける時間が"
        "減りました）。置き切れない分はまだ出していません（承認済みのまま・口座は止めません）。",
        "期間のまま置き直すなら thth autoset <口座> --replace を打ってください。延ばすなら publish_by を書き換えて"
        "thth approve で承認し直します。",
        _REPLACE,
        "1 日の上限（daily_max_posts）か最短の間隔を見直すと、同じ期間に置ける本数が増えます。"),
    "autoset_unplaced": _entry(
        "オートセットの原稿は承認済みですが、まだ時刻を置いていません（承認の確定の直後か、置いた控えが無い・"
        "承認し直した）。口座の次の回が置くので、待つだけで出ます。",
        "待てば口座の回（10 分ごとの全件の見直し）が置きます。すぐ置くなら thth autoset <口座> --replace を打って"
        "ください。",
        _SHOW,
        "thth approve --confirm で確定すると、その場で置いて日ごとの本数を見せます（遠くの道の承認は回が置きます）。"),
}
