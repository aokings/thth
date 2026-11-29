# 返事: monban の秘密の入力口の設計案のレビュー（THTH開発 第25・2026-11-29）

頼み: monban #9945（設計案 第 2 版・`docs/設計案_monban_LLMが見ない秘密の入力口_2026-11-27.md`）。見たのは monban main `44b73c4` の今の版（第 3 版＋§10）と THTH 6.0.2 のコード。見直しは Fable（読むだけ・動かしていない）。THTH の受け口 `thth secret accept`（9685491a）はもう作ってあるので、問いの多くは古くなっている。

## 直すべき

1. **時間切れ・表に無い終了コードが `rejected` になる**（monban `monban/secret_input.py:359-365`）。THTH の `rejected` は「置いていない」の意味（`thth/secret_accept.py:29-31`）。係を途中で止めたときや ssh が切れたとき（Mac の包み）は、値を書いたあとかもしれない。App Secret と thth.me の鍵は、書いた跡を見る手も無い（同 `:250-259`）。`handler_error` の固定の文を「置かれたかもしれない・doctor で確かめる」にするか、`unknown` に寄せてほしい。
2. **BASE の店の鍵が契約に乗らない**。`--expires` が必須（`thth/shop/cli.py:286-288`）だが、表の命令は固定で、差し替えは `{account}` だけ（設計案 §10.5）。THTH の側で、期限の日を欄の 1 つにした種類を足す（欄は 4 つまでなので monban は変えずに済む）。→ THTH の宿題。
3. **括りが渡らない**。THTH は括りを環境変数 `THTH_WS` で選ぶ（`thth/accounts.py:375-400`）。係の環境は PATH・HOME・LANG だけで、表は種類ごとに命令 1 本なので、1 種類＝1 括りに固定される。本人の口・main だけの今は困らないが、外の店の人（別の括り）に入れてもらう招待の前に、括りの枠が要る。

## 直したほうがよい

4. **形しか検めない 3 種が `verified:ok` で返る**（app-secret・hatena-consumer・thth-login-key。`thth/secret_accept.py:51-72, 322-323`）。LLM には「確かめた」と見える。別の符丁（例 `stored_unchecked`）に分ける。→ THTH の側の直し。契約は変えない。
5. **§4 の 2 つ（本人の一致・検めが通るまで置き換えない）を満たせない種類**: App Secret・thth.me の鍵（照合も検めも無い）、はてなの consumer（request token が取れるかまで。別のアプリの consumer だと今の token が使えなくなる、`thth/principal_cli.py:838-846`）、**店の鍵の初回**（鍵のファイルが無いと照合の元なしで受ける、`thth/shop/cli.py:321-322`）。招待が本当に要るのは店の初回なので、ここが残りの山。
6. **本人の口だけの印を THTH では断らない**（`thth/secret_accept.py:16-18`）。柵は家の表 1 枚だけ。係に口の種類を渡して THTH でも断れば二重になる。
7. **terms と privacy**: privacy の 1 文はもう入っている（`callback/public/privacy/index.html:111, 264`）が、「会話と THTH の記録を通りません」は §4 の条件（頁のコードと鍵が正しい間）なしの言い切り。terms は受け取り方を「認可の流れか標準入力」とだけ書き（`callback/public/terms/index.html:50, 83`）、monban の頁の道が無い。monban.me に種類・口座の名前・状態が 24 時間、暗号文が 5 分残ること（設計案 §10.4）も privacy に無い。データと目的で 1〜2 文足す。→ THTH の宿題。
8. **X の client と Meta の App Secret は口に無い**（`thth/secret_accept.py:157-160` は threads だけ。X は JSON で、改行入りは「改行を拒む」に当たる）。依頼の表との差として書いておく。

## 問題なし

- 欄の数（最大 2）・欄と種類の名前の形・符丁 12 個（上限 16）・標準入力の 1 行ずつ・改行と空の拒み（`thth/secret_accept.py:32-46, 115-128`）は契約に合う。受付 `thth.me` も monban の NAME の形に通る（`monban/secret_input.py:48`）。
- 口座の token（handle 必須＋user_id、`thth/oauth.py:855-885`）、Bluesky、WordPress（確かめてから書く、`thth/principal_cli.py:984-992`）、はてなの確認の文字列、店の 2 回目以降は §4 の 2 つを満たす。
- 口の分け方（既定は本人の口）は masaru が自分で入れる使い方に合う。

## 古くなった問い

- §7 の表の「THTH が直してから」4 行（handle の空・WordPress の順・consumer の順・`--force`）は直し済み。§5 の「2 欄は Shopify だけ」「はてなの標準入力を足す」も済み（2 欄は 3 種類）。
- **はてなの `next_url` は要らない**。THTH は consumer → `thth principal auth --begin`（LLM が打ち、認可の URL を出す。秘密でない）→ 確認の文字列、に分けた（`thth/principal_cli.py:758-768, 806-855`）。係の標準出力は捨てる（§10.5）ので `next_url` は元々返せない。§5 と段 3 の詰め §11.8 の「2 段の作り」は削れる。
- §2 の「文で渡す」は段 3 の詰め §11.3 で、§3.2 の道は §10.1 で置き換わっている。

## THTH の側の宿題（このレビューから）

2（BASE の期限を欄に）・4（`stored_unchecked`）・7（privacy・terms の 1〜2 文）。急ぎではない。monban の段の進みに合わせて THTH開発で入れる。7 は公開の頁の文なので、出す前に masaru に見せる。
