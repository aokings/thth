# 受け入れ: リモート MCP の画面（6.0.0 で入れ・6.0.1 で直した）— 2026-11-29

書いた者: THTH開発 第24。正本はこの書。項目の元は `docs/設計_THTH画面_MCPApps_2026-11-27.md` の §6。

## ここまでに確かめたこと（11/29 朝）

| 項目 | 結果 | 確かめた深さ | 証拠 |
|---|---|---|---|
| 6.0.1 が本番に入った | 済み | 動かして確かめた | VM の `thth/VERSION`=6.0.1。`worker_restart: 6.0.0（843a9ab） -> 6.0.1（9491c63）` 06:11:14。PyPI 6.0.1・registry latest 6.0.1。publish の run 46190447287 success |
| main のレーンの鍵で worker が止まらない | 済み | 動かして確かめた | masaru が 08:10 につなぎ直し、新しい行（`connector-claude-ai-87035c`・writes False・revoked False・期限 2027-11-29）が入った。そのあとも `NRestarts=131`（版の入れ替わりの 1 回だけ）・06:11:19 以降の worker のログに error・traceback・refused は 0 件 |
| 33 口座の検め | 済み | 動かして確かめた | 本番の `/srv/thth/app` で `validate_context`（main・lane あり）が通る。比べとして lane なしでは `resource_outside_root`（6.0.0 の落ち方） |
| AI から `thth_board` の答えが返る | 済み | 動かして確かめた | Claude Code（第24）からコネクタで呼び、pending のあと約 40 秒で `thth_result` が rc 0・workspace main。VM の頼みの印 `state/asmon-kanto-fb/requests/MIFBY0…json` は 08:11:26 に status done・delivered True |
| ② 画面だけの道具が AI の一覧に出ないか | 当たらない | 読んで確かめた | 6.0.x のリモートに画面だけの道具は無い。`_meta.ui` が付くのは `thth_board` だけ（`callback/test/connector.test.mjs:765`）。第24 から見える道具は 10 本で、どれも AI 向け |

## 気づき（直すのは括り 第4 への次の頼み）

1. **board の答えが 60000 字で切れ、画面でも AI でも読めない。** main は 33 口座で、11/29 の board は `truncated: true`・output 60000 字。切れた答えは JSON として読めないので、Worker は文字のまま渡す（`callback/src/mcp.js:253`）。画面の `data()` は output が物（object）のときだけ開くので、文字のままだと「表示できる結果が不足しています」になる見込み（コードを読んだだけ・claude.ai では未確認）。AI の側では `thth_result` の答え（約 6 万 6 千字）が Claude Code の道具の上限を超えて、ファイルに逃がされた。直しの方向の候補: board を口座ごとに小さくする口・要約の形を返す・切るときも JSON の形を保つ。
2. 同意の頁: 「読むだけ」に印を付けても「範囲」の文が変わらない（11/28 夜）。
3. 同意の頁: 印の箱と文の位置がずれる（11/28 夜）。

## 残り（claude.ai の画面で見る・読むだけ）

- ① claude.ai で画面が描かれるか（11/28 夜に枠と待ちの点は描かれた。答えを入れた姿は未確認。気づき 1 のため「不足」の文が出る見込み）
- ③ `structuredContent` が AI に見えるか
- ④ 画面から道具を呼べて待ちが回るか（11/28 夜は答えが返らず確かめられなかった）
- ⑤ スマホの幅と暗い画面
- `/connectors` で取り消して 401（取り消すと、masaru にもう一度つなぎ直してもらうことになる。最後に）

右のブラウザで claude.ai の新しい会話を開いて確かめる。設定の変更・投稿・承認・消すことはしない（本線 11/29）。

## 片づけ（受け入れが済んだら masaru に頼む）

`/srv/thth/private/lane-keys.json.hold-20261128-worker` と `-2`。もう要らない（新しい行で動いている）。`rm` は使えない決まりなので masaru の手で。
