# 案: privacy と terms の文（monban の秘密の入力・T2 の媒体の控え）（2026-11-29・叩き台）

書いた人: THTH開発 第25。公開の頁の文なので、**masaru が見て「よい」と言うまで頁（`callback/public/`）は直さない**。直したら Worker の deploy で出る（次の版と一緒）。

出所:
- monban のレビューの 7（[返事_THTHからmonbanへ_秘密の入力口の設計案のレビュー](返事_THTHからmonbanへ_秘密の入力口の設計案のレビュー_2026-11-29.md)）。
- 括り 第5 の T2（main `bfd73d02`・`5ce11512`）。

書き方は、崩れる約束を書かず、データと目的で書く決まりに合わせた（「通りません」と言い切らず、どういう作りかを書く）。

## 1. privacy「秘密の入力」の段落（置き換え）

今の文（日本語）:

> コネクタの道具には、SNS の token やパスワードのような秘密を入れる欄がありません。THTH が monban を通して秘密を求めるときは、秘密は monban.me の頁で入力し、会話と THTH の記録を通りません。値は持ち主の家（monban を通して受け取るサーバー）で復号します。

案（日本語）:

> コネクタの道具には、SNS の token やパスワードのような秘密を入れる欄がありません。THTH が monban を通して秘密を求めるときは、秘密を monban.me の頁で入力します。頁は値をブラウザの中で持ち主の家（monban を通して受け取るサーバー）の公開鍵で暗号にしてから送ります。monban.me は復号の鍵を持たないので、会話と THTH の記録には値が載らない作りです。値は持ち主の家で復号し、THTH の受け口（`thth secret accept`）に渡します。受け口は、種類によっては形だけを検めて置きます。monban.me には、求めの種類・アカウントとオーナーの名前・状態などを、求めが終わってから 24 時間置きます。暗号にした値は、家に渡すまで（最長 5 分）置きます。monban は接続元の IP アドレスを残しません。

今の文（英語）:

> The connector's tools have no field for secrets such as platform tokens or passwords. When THTH asks for a secret through monban, the secret is entered on a page on monban.me and does not pass through the conversation or THTH's records; the value is decrypted at the owner's house (the server that receives it through monban).

案（英語）:

> The connector's tools have no field for secrets such as platform tokens or passwords. When THTH asks for a secret through monban, the secret is entered on a page on monban.me. The page encrypts the value in the browser with the public key of the owner's house (the server that receives it through monban) before sending it. monban.me does not hold the key to decrypt it, so the value is not carried in the conversation or in THTH's records. The value is decrypted at the owner's house and handed to THTH's receiver (`thth secret accept`), which, for some kinds, checks only its form before placing it. monban.me keeps the kind of request, the account and owner names, the state and similar details for 24 hours after the request ends, and the encrypted value until it is handed to the house (at most 5 minutes). monban does not keep the connecting IP address.

monban の担当が作り（monban main 8cf13ca）と照らした（11/29 #10495）:
- 暗号にするのは家の公開鍵で、monban.me は復号の鍵を持たない（合っている）。
- 24 時間は求めが終わってから数える。暗号文は、家が受け取った時・取り消した時・5 分の期限のどれか早い時に消える。
- 残る物はほかに、家の名前・欄の名前・答えの符丁の一覧・時刻・封の指紋（暗号文の SHA-256・値は戻せない）がある。そのため「など」と書いた。
- 「受け口が確かめてから置く」は、形しか検めない 3 種では言い過ぎ。そのため「受け口に渡す・種類によっては形だけ」にした。
- IP は Cloudflare の回数の上限が数えるだけで、monban は残さない。Cloudflare 自身の扱いは Cloudflare の文による。

## 2. privacy「レーンの鍵」の段落（1 文を足す）

足す場所は、「運営者のサーバーは、鍵の SHA-256 のハッシュ・…を、その括りのファイル（`private/lane-keys.json`）に…置きます。」の直後。

案（日本語）:

> 鍵を出すときに媒体を指定したとき（`--medium`）は、その媒体がその括りの物かを運営者のサーバーが確かめ、鍵のハッシュと媒体の名前を同じ括りの別のファイル（`private/lane-media.json`）に置きます。媒体の名前は、鍵がどの道具（hub・h2d）を通れるかを決めるためだけに使います。

案（英語）:

> When a medium is given as the key is made (`--medium`), the operator's server checks that the medium belongs to the workspace and keeps the key's hash and the medium's name in another file of the same workspace (`private/lane-media.json`). The medium's name is used only to decide which tools (hub, h2d) the key may reach.

T1 が出るまでは「どの道具を通れるか」の道具が無いので、この段落は T1 と同じ版で出すのがよい。

## 3. terms「認証情報」の箇条（受け取り方を足す）

今の文（日本語）:

> 認証情報（SNSの token と Bluesky の App Password）は、認可の流れか標準入力で受け取り、運営者のサーバーのオーナーだけが読めるファイルに置き、ログと画面の出力では伏せます。チャットやコマンドの引数を通さず、THTH の道具が LLM のセッションに返すこともありません。

案（日本語）:

> 認証情報（SNSの token と Bluesky の App Password など）は、認可の流れ、標準入力、または monban.me の入力の頁（暗号にして持ち主の家に渡す）で受け取ります。運営者のサーバーのオーナーだけが読めるファイルに置き、ログと画面の出力では伏せます。チャットやコマンドの引数で受け取る口は作っておらず、THTH の道具は認証情報を LLM のセッションに返しません。

今の文（英語）:

> Credentials (platform tokens and Bluesky App Passwords) are received through the authorization flow or from standard input, kept in owner-only files on the operator's server, and redacted from logs and printed output. They are not passed through chats or command arguments, and THTH's tools do not return them to LLM sessions.

案（英語）:

> Credentials (such as platform tokens and Bluesky App Passwords) are received through the authorization flow, from standard input, or on the input page on monban.me (encrypted and handed to the owner's house). They are kept in owner-only files on the operator's server and redacted from logs and printed output. THTH has no way to receive them through chats or command arguments, and THTH's tools do not return them to LLM sessions.

## 4. 出す時期

- 1 と 3 は、monban の秘密の入力口が本番で動き出す版で出す。それより前に出すと、まだ無い道を書くことになる。
- 2 は T1 と同じ版で出す。
- どれも Worker の deploy で出る。審査の間に出してよいかは、頁の文だけの変更なので審査員の道は変わらない見込み【推】。

## 5. masaru に見てほしいこと

文の中身（言い方・載せる数字）がこれでよいか。直す所があれば、この書に書き込むか、会話で言ってください。
