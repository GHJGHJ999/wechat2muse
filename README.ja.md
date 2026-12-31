# wechat-ilink-muse-bridge

[![CI](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/gfydfhcf/wechat-ilink-muse-bridge)](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md) | [日本語](README.ja.md)

**Muse（Meta のパーソナル AI アシスタント）を WeChat に接続します。**

Tencent 公式の iLink / ClawBot プロトコル（`ilinkai.weixin.qq.com`）をベースにしています。
一度 QR コードで認証すれば、Muse が WeChat 上でリアルタイムにあなたとチャットできるようになります。
あなたがメッセージを送れば数秒で返信し、さらにプロアクティブな通知
（配達、サーバーアラート、リマインダーなど）をプッシュすることもでき、
アプリ + WeChat の 2 チャネル体制を実現します。

コアクライアント `ilink.py` はフレームワークに依存しません。単体で取り出せば
最小構成の iLink クライアントとして使えます。リポジトリには 2 種類のロングポーリングドライバーも同梱されています。
スタンドアロンの `daemon.py` と、本番環境で使われている Muse hook 構成です。

<p align="center">
  <img src="docs/demo-chat-1.jpg" alt="実際の使用例：日常のチャットと動画の送信" width="300">
  <img src="docs/demo-chat-2.jpg" alt="実際の使用例：授業のプッシュ通知と日次ダイジェスト" width="300">
  <br><em>実際の使用スクリーンショット：毎日のプッシュ通知、日常のチャット、動画の送信（機密情報は伏せています）</em>
</p>

## コミュニティによる改編

- [wechat-ilink-grokbot-bridge](https://github.com/JiahaoZhang2001/wechat-ilink-grokbot-bridge)（JiahaoZhang2001）— Grok Bot 向けの改編版：`ilink.py` はそのままに driver 層だけを追加し、署名付き webhook で Grok Bot を起こして返信させる

## Muse 内でのクイックデプロイ

Muse に次の一文を送ってください。

```
Use wechat-ilink-muse-bridge to connect WeChat to you: https://github.com/gfydfhcf/wechat-ilink-muse-bridge
```

Muse はリポジトリのルートにある [`AGENTS.md`](AGENTS.md) に従って、すべて自分でデプロイします。
あなたが WeChat を手に取る必要があるのは、QR コードをスキャンするステップの 1 回だけです。

ログイン後、オーナーを紐付けるために **10 分以内に bot へ最初のメッセージを送る** よう求められます。
最初の送信者が Owner になり、4 部構成のウェルカムメッセージを受け取ります
（4 つ目ではリリースリマインダーの購読について尋ねられます）。時間内に誰もメッセージを送らなかった場合は、
再度リマインドされ、紐付けウィンドウが再び開かれます。

デプロイ後に知っておくと良い日常的なフローが 1 つあります。**新しい送信者の承認** です。
許可リスト外の人（たとえば、あなた自身の 2 つ目の WeChat アカウント）からのメッセージは無視されますが、
送信者の id は承認キューである `data/unknown_senders.json` に記録されます。
その人を許可するには、Muse とのメインチャットでそう伝えるだけです。Muse が保留中の id を
検出回数とともに一覧表示して確認を求め、承認されたものを `owner.json` に追加します。
これは次回のポーリングから有効になります。承認はメインチャットからのみ行え、
WeChat の会話内からは決して行えません。このロックにより、見知らぬ人が言葉巧みに許可リストへ入り込むことを防いでいます。

## 機能

- **公式プロトコル、QR コードログイン** — リバースエンジニアリングや
  個人アカウントのハックは不要です。すべて Tencent 公式の iLink チャネル上で動作します
- **リアルタイムのロングポーリング** — サーバーは各 `getupdates` リクエストを
  最大 35 秒保持し、メッセージが届いた瞬間に返すため、遅延は数秒です
  （この分野のプロジェクトはどれもロングポーリングを行っていますが、このリポジトリのパラメーターと
  バックオフ戦略はそのままコピーして使えます）
- **連投メッセージの統合** — ユーザーが立て続けに複数のメッセージを送ると、
  iLink はそれらを複数のレスポンスに分割します。このリポジトリは **送信前の再確認** を行います。
  返信を作成した後、実際に送信する前にもう一度キューを確認し、新しいものがあれば
  統合して文脈に沿って答えます。連投 1 回につき返信は 1 回です。**調査した SDK でこれを行っているものはありません**。
  メッセージごとに返信する bot は機械的に感じられ、古い文脈に
  返信してしまいます
- **画像・ファイル・動画の送信** — `getuploadurl` → AES-128-ECB 暗号化 → CDN
  アップロード → メディアアイテム付きの `sendmessage`。画像、ファイル、動画に
  対応しており、返信モードとプロアクティブモードの両方で使えます。プロトコルには落とし穴
  （2 つの enum/エンコーディングの不一致）があり、コードコメントに記載しています
- **「入力中…」インジケーター** — 返信の作成中に点灯します
  （`getconfig` で `typing_ticket` を取得し、`sendtyping` で切り替えます。チケットは
  9 分間キャッシュされます。daemon モードでは、バッチの処理が終わるまで（最長 5 分）
  5 秒ごとに更新し続けるので、一瞬だけ光って消えることはありません）。
  これにより、ユーザーは bot が動いていることを確認できます
- **プロアクティブプッシュ** — ドキュメント化されていませんが、キャッシュした
  `context_token` を使った `sendmessage` でユーザーに先にメッセージを送れます
  （キャッシュしたトークンが古い場合は、トークンなしでのフォールバック再試行を行います）
- **再開可能なメディアダウンロード** — 画像やファイルは暗号化された CDN 経由で届きます。
  中断されたダウンロードは HTTP Range + 指数バックオフによる再試行で再開します
  （弱いネットワークでは、画像全体をやり直すと 90% のところで失敗することがよくあります）
- **重複送信なし** — 失敗した送信をむやみに再試行することはありません（サーバーは
  まれにメッセージを受け付けたのに受領確認を落とすことがあり、むやみに再試行すると
  ユーザーに 2 通届いてしまいます）
- **受信メッセージの重複排除** — サーバーはまれに同じメッセージを再配信します。
  poll は `message_id` でフィルタリングする（直近 2000 件をディスクに永続化）ため、1 つのメッセージに
  2 回返信することはありません
- **Owner 許可リスト** — `owner.json` に記載された送信者だけが bot を
  起こせます（コードで強制。1 つのブリッジは一度に 1 つの WeChat
  アカウントにしか接続できません。複数アカウントはそれぞれ別インスタンスで）。
  それ以外の人はポーリング時に破棄され、キューに入ることも
  エージェントを起こすこともありません。その id は手動レビュー用の承認キューに入ります。
  許可リストが設定されていない場合、デフォルトで全員が拒否されます
- **クローズドループのアラート** — 悪いニュース *も* 良いニュースも伝えます。トークンの期限切れは
  1 回報告された後、1 時間ごとに報告されます。ポーリングの失敗は 10 分間連続した場合にのみ
  アラートします（揺らぎで騒ぎ立てることはありません）。復旧は通知されます。10 分以上
  停止したワーカーはキューが回収され、フラグが立てられます
- **health セルフチェック** — `ilink.py health` は、ログイン経過時間、ライブのトークン
  プローブ、キューの滞留、最後のポーリングエラーを 1 つのコマンドで表示し、
  監視用に終了コード 0/1/2 を返します
- **トークン期限切れの通知は 1 回だけ** — 期限切れになるとマーカーファイルが書き込まれ、
  ユーザーには再スキャンをちょうど 1 回だけ依頼します
- **引用メッセージの復元** — WeChat でメッセージを引用して質問すると、
  bot は引用元（テキストまたはファイル）を参照できます。poll は
  サーバーの引用参照と、id から元メッセージへのローカルキャッシュ
  （30 日 / 1 万件、bot 自身のメッセージを含む）を保持します。キャッシュが存在する前の
  メッセージは後から復元できません。サーバーには
  id で取得するエンドポイントがないためです
- **購読制のアップデートリマインダー + 一言でインストール** —
  `version-check` は upstream の最新 Release を照会します。Owner は
  「订阅」と返信して購読し、通知は購読した Owner にのみ
  バージョンごとに 1 回届きます。「安装更新」と返信すると新しいリリースを
  バックグラウンドでインストールします（まずすべてを検証してから入れ替え、失敗時はロールバックし、
  状態ファイルには触れません）
- **死活監視ウォッチドッグ** — hook は実行のたびにハートビートを touch します。
  `ilink.py watchdog` は 30 分経過すると古いと判定し、15 分ごとの
  cron が最初の検出と復旧を報告します。繰り返しの古い状態は
  通知しません。ブリッジを意図的に停止している間は、メンテナンスフラグで通知を止められます
- **運用コマンド** — `rollback`（最新の .bak-* バックアップから
  復元）、`stats`（オフラインのスナップショット、サーバー呼び出しなし）、`preflight`
  （ログイン前の環境チェック）、`smoke-test`（エンドツーエンドのセルフチェック）、
  `prune-media`（メディアの保持期間クリーンアップ）、`rotate-chatlog`（月次の
  チャットログのアーカイブ）。下のチートシートを参照してください
- **より速く、より堅牢なコア（1.4）** — 送信台帳と引用キャッシュを SQLite に移行
  （1 回の送信コストが台帳のサイズに比例しなくなりました）、HTTP keep-alive の
  接続プール、worker がバッチを認領してから約 50 ms でポーリングを再開し、ロングポーリングの
  最中でも即座に停止できる daemon、すべてのタイマーを単調時計に。どの書き込み点で
  プロセスが落ちても、返信は失われず重複もしません。数値と、100 倍に届かなかった
  箇所についての率直な説明は、下の「性能と信頼性（1.4）」にあります
- **公式クライアントにより近く（1.5）** — すべてのリクエストに、公式クライアントが
  宣言する身元（`iLink-App-Id` / `iLink-App-ClientVersion` ヘッダー、
  `base_info.bot_agent`）を付けます。QR ログインは公式の流れに沿います（コードの取得は
  POST、スマホに表示される確認用の数字、別データセンターへのリダイレクト、
  「バインド済み」）。ログインが返したホストは以降の呼び出しに使われます
  （ドメインの許可リスト付き）。`ilink.py login --new` は QR コードの取得とスキャン待ちを
  1 つのコマンドで行うので、出力がパイプのエージェントでもログインできます。
  どこが公式の挙動で、どこがこのプロジェクトの拡張で、どこが実機で未確認かは
  [`docs/PROTOCOL.md`](docs/PROTOCOL.md) を参照してください
- **1 つのコマンドで回答を送り切る（1.5）** — `ilink.py reply`：複数の吹き出し、
  テキストと画像 / ファイルの混在、1 つのプロセス・1 本の接続、キューの再確認
  （新しいメッセージがあれば終了コード 4 になり、Muse がまとめて答え直します）、
  終了時に「入力中…」を自動で止めます。クラッシュ後に同じ内容で再実行しても
  重複しません。長いテキストは公式クライアントと同じ方式（1 通 4000 文字、UTF-16 単位）で
  段落・文の区切りで分割し、コードフェンスは分割をまたぐときに閉じて開き直します
- **追い質問がより速く、任意の即時コマンド（1.5）** — 待機中の worker はキューを
  0.25 秒ごとに確認します（以前は最大 5 秒）。任意の `/ping`、`/status`、`/help`、
  `/echo` はブリッジ自身が答えます。worker は起こされず、トークンも消費せず、
  Muse が忙しい・停止中でも疎通を確認できます（デフォルトは無効。下の「1.5」と
  「既知の制限事項」を参照）
- **無効なアドレスで止まらない（1.5）** — 新しい接続は、ホストのアドレスを 1 つずつ順に
  試し、それぞれにリクエスト全体のタイムアウト（ポーリングや送信は 40 秒）を与えていたため、
  無効なアドレスが 1 つあるだけでメッセージがその分だけ遅れていました。接続フェーズに
  上限（10 秒、`ILINK_CONNECT_TIMEOUT`）を設け、複数のアドレスを持つ名前は RFC 8305 の方式で
  競争させます。250 ミリ秒後に次のアドレスを開始し、前のものが失敗したら直ちに開始し、
  最初に応答したものを使います。すでに開いている接続には影響しません。
  `ILINK_CONNECT_HEDGE=0` で従来の動作に戻せます
- **人間らしい返信、磨き上げ済み** — 返信は人間がメッセージを打つように読めます。
  長い文は短い文に分け、結論を先に、その後に
  詳細を、テンプレート的な言い回しを使わず平易な言葉で書きます。自然に区切れる内容は
  2〜3 個の短い吹き出し（反応、本題、質問）として送り、1 つの文を複数の吹き出しに分けることはありません。
  感情が急に切り替わることはなく、間が空いた後も会話を自然に
  再開します。各返信は、トーン、長さ、言葉選び、構成、感情の率直さについて
  セルフチェックされます。複雑な技術的
  内容では長い文を保つこともあり、短文のデフォルトが正確さより
  優先されることはありません。`AGENTS.md` の配信に関する条項を参照してください

## 送信メッセージの Markdown レンダリング

bot が送るテキストメッセージは、WeChat クライアントによって Markdown として
レンダリングされます。事前にプレーンテキストへ変換する必要はありません（Android 版 WeChat クライアントで
3 回のライブテストにより確認済み、2026-10-25）。

レンダリングされるもの：複数レベルの見出し、太字、斜体（`*...*` と `_..._` の両方が
使え、`***...***` は太字斜体）、インラインコード、コードブロック（
言語ラベル、コピーボタン、シンタックスハイライト付き）、箇条書き /
番号付き / ネストしたリスト、リンク、表、取り消し線、引用、
水平線。

レンダリングされないもの：タスクリスト（`[ ]` / `[x]` がそのまま付いた箇条書きに
なります）、画像構文（alt テキストだけが残り、画像は表示されません。画像を送るには
`send-image` / `proactive-image` を使ってください）、数式（`$`
区切り文字が取り除かれ、内容は数式ではなくそのまま表示されます）。

斜体は中国語のテキストでは気づきにくいため、英語で確認しました。
上記の結果は Android 版 WeChat クライアントでのものです。他のクライアント /
バージョンでは異なる場合があります。

## 類似プロジェクトとの違い

GitHub にはすでに多くの iLink プロジェクトがあります。ライブラリとして使うことを想定した SDK
（[corespeed-io/wechatbot](https://github.com/corespeed-io/wechatbot)、
[epiral/weixin-bot](https://github.com/epiral/weixin-bot)）や、
WeChat をコーディングツールのリモコンにする Claude Code ブリッジ
（[crazynomad/weixin-claude-bot](https://github.com/crazynomad/weixin-claude-bot)）
などです。

このリポジトリが接続するのは **パーソナルアシスタントである Muse そのもの** です。長期記憶、目標、
リマインダーを持ち、自ら進んで報告してくるアシスタントであり、
コーディング CLI や素の LLM API ではありません。そのため焦点はライブラリ設計ではなく、**本物のアシスタントが
WeChat 上で暮らすときにぶつかる落とし穴** にあります。連投の統合、
重複送信の防止、1 回だけ通知するトークン期限切れ、そして再配信はあっても
メッセージを黙って失うことのない at-least-once キューです。自由に参考にしてください。

## アーキテクチャ

```
WeChat ──> iLink server ──getupdates long poll──> ilink.py poll
                                                       │ new messages to disk
                                                       ▼
                                               pending queue ──> assistant/worker
                                                       │ merge bursts, compose reply
                                                       ▼
                                               ilink.py send ──> WeChat
Proactive push: any program ──> ilink.py proactive (cached context_token) ──> WeChat
```

ポーリングドライバーは 2 つあります（hook ドライバーが本番グレードのもので、
`daemon.py` はサンプルドライバーです）。同時に動かせるのは 1 つだけで、
現在は共有ドライバーロック
（hook 状態ディレクトリ内の `ilink-driver.lock`）によって強制されています。最初のドライバーが勝ち、
後から来たものは静かに引き下がります。daemon は
hook のハートビートが新しい場合は起動を拒否し、ロックを取得できない hook の実行は
ポーリングもウェイクもせずに終了します。

| ドライバー | 最適な用途 | エントリーポイント |
| --- | --- | --- |
| スタンドアロン daemon（サンプル） | 任意のサーバー / VPS | `daemon.py` |
| Muse hook | Muse ランタイム（本番で使用） | `examples/muse-hook/` |

> 注：`daemon.py` は **サンプルドライバー** で、プロトコルと
> 最小限の実行可能なループを示すために書かれています。処理後にのみコミットするため、
> 連投の途中でクラッシュやハンドラーの例外が起きるとバッチが再配信されます
> （at-least-once、重複の可能性あり）。本番グレードの配信は
> 保証しません。本番グレードの配信（ディスク上の永続キュー、クラッシュ
> リカバリー、クローズドループのアラート）が必要な場合は、hook ドライバーを使ってください。

## 本番構成：hook + daemon（ハイブリッド）とメンテナンスディスパッチャー

上記は 2 つのドライバーの一般的な説明です。こちらが実際に本番で動いている
組み合わせです（2026 年 12 月〜）：

**ハイブリッドの分担**：`ilink.py daemon` が常駐ポーリングを行います
（systemd サービス `ilink-daemon`、`Restart=always`）。ポーリング、
バッチの保存、typing の点灯、カーソルのコミットだけを行い、worker の
起動も返信もしません。hook（`ilink-watch.sh`、約 5 秒ごと）は daemon
のハートビートが新しい間（<60 秒）はポーリングをスキップし、worker の
起動、アラート、セルフチェックだけを行います。daemon が死んだ場合
（ロックが空いていれば）、hook がそのラウンドのポーリングを引き継ぎ
ます。daemon がロックを持ったままハートビートが古くなった場合は、
`daemon_stale` のアラートを出すだけで引き継ぎはしません。ロールバックは
daemon の停止（`systemctl stop ilink-daemon`）とディスパッチャーの
削除だけで、hook は次のラウンドから自動的にポーリングを再開します。

**共有ドライバーロック**：`ilink-driver.lock`（状態ディレクトリ内）が
「どちらか一方」を強制します。先に起動したドライバーが勝ち、後から来た
方は静かに譲ります。`ilink-watch.lock` は hook 自身の重複実行を防ぐ
だけのもので、ドライバーロックとは役割が異なります。ロックを共有する
ためには、両方のドライバーが同じ状態ディレクトリを指す必要があります。

**メンテナンスディスパッチャー**：ブリッジの 8 つの定期メンテナンス
ジョブを 1 つの cron エントリにまとめました（`ilink-dispatch`、
`examples/muse-hook/ilink-dispatch.sh` を 2 分ごとに実行）。keeper は
毎ラウンド、pending ウォッチドッグと warm-typing は 5 分ごと、死活監視
ウォッチドッグは 15 分ごと、リマインダー巡回は 15 分ごと、スナップ
ショットは毎時、メモリマージは毎日 07:54、chatlog ローテーションは
毎月 1 日です。ディスパッチャーは「いつか、どれを実行するか、実行結果
の集計」だけを行い、サブタスクのロジックを再実装しません。頭を使う
タスクは期限が来ると `DUE:<task>` を出力し、エージェントが実行した後
`--mark-done <task>` でタイムスタンプを更新します。あるサブタスクが
失敗しても残りのラウンドは止まりません（`DISPATCH_FAIL` を出力して
続行します）。新規デプロイではこの cron だけを作ってください。8 つ
のジョブを別々に作らないこと。既存のデプロイは `AGENTS.md` §2.5 に
従って移行します（まずディスパッチャーを作り、1 ラウンド動くことを
確認してから、古い 8 つのジョブを削除します）。

**keeper**（`ilink-keeper.sh`、ディスパッチャーが毎ラウンド呼び出し）：
unit が消えていたら home のバックアップから復旧して起動し、inactive
なサービスを起動します。バッチが pending に 60 秒以上残り、誰も
認領せず、warm worker もいない場合は、cron の出力経由で
`KEEPER_WAKE` をアラートします。`ilink-daemon-off` にタッチすると
復旧を一時停止できます。systemd unit のテンプレートは
`examples/muse-hook/ilink-daemon.service` です。編集済みのコピーを
データディレクトリのそばに置いてください。`/etc` は VM の置き換えで
消えるため、失った unit は keeper / cron アンカーがバックアップから
復旧します。

**systemd の egress に関する注意**：systemd サービスは agent shell
のプロキシ環境を引き継がないため、daemon は直接 egress が必要です。
同じマシンで hook や手動コマンドのポーリングは正常なのに、ポーリングが
`POLL_ERROR:<urlopen error [SSL: WRONG_VERSION_NUMBER] wrong version number>`
で失敗し続ける場合、プロキシ環境が unit に届いていません。対処は二つあります。
unit に認証なしプロキシの環境変数を明示する（`Environment=https_proxy=http://<認証なしプロキシ>`、
http/https の大文字・小文字 4 行。パスワード付きのプロキシ URL を unit に
書いてはいけません）、あるいは agent shell から daemon を起動し（nohup
バックグラウンドプロセス）、ディスパッチャーが毎ラウンド冪等な起動スクリプトで
保活する（issue #25 参照。`ilink-daemon-off` にタッチすると keeper の
systemd unit 復旧を止められ、二つの駆動が競合しません）。

詳細は `examples/muse-hook/README.md` と `AGENTS.md` §2、§2.5、§4 を参照してください。

## 1.5：公式クライアントにより近く、Muse との会話をより快適に

1.5 は 2 つのことを行います。**ブリッジの通信上の挙動を Tencent 公式クライアント
（`Tencent/openclaw-weixin`）に近づける**ことと、**「あなたがメッセージを送る → Muse が
作業する → 答える」という流れを滑らかにする**ことです。どこが公式の挙動で、どこが
このプロジェクトの拡張で、どこが実機で未確認かを 1 項目ずつ示した表は
[`docs/PROTOCOL.md`](docs/PROTOCOL.md) にあります。

**体感できること**

| 体感 | 仕組み |
|---|---|
| 追い質問が早く拾われる | 待機中の worker はキューを 0.25 秒ごとに確認します（以前は最大 5 秒）。`reply` は 1 つのプロセス・1 本の接続ですべての吹き出しを送ります |
| 「入力中…」が一瞬で消えない | daemon がバッチの処理が終わるまで 5 秒ごとに更新します（最長 5 分、その後は自動で取り消し） |
| 長い回答が切り捨てられず、拒否もされない | `reply` は公式クライアントの 1 通 4000 文字（UTF-16 単位）で、段落や文の区切りで分割します。分割をまたぐコードフェンスは閉じて開き直します |
| 古い質問への的外れな回答がない | `reply` は送信前に自分でキューを再確認します。新しいメッセージがあれば終了コード 4 になり、Muse がまとめて答え直します |
| Muse が忙しい・停止中でも疎通確認できる | 任意の `/ping`、`/status`、`/help`、`/echo`：ブリッジが答え、worker は起こされず、トークンも消費しません |

**通信の整合性**：すべてのリクエストに公式クライアントが宣言する身元
（`iLink-App-Id`、`iLink-App-ClientVersion`、`base_info.bot_agent`。
`ILINK_CLIENT_IDENTITY=0` で 1.5 以前の通信形式に戻せます）を付けます。QR ログインは
公式の流れに沿います（コード取得は POST、スマホに表示される数字、別データセンターへの
リダイレクト、「バインド済み」）。ログインが返したホストは以降の呼び出しに使います
（ドメインの許可リスト付き）。`-14` は `ret` / `errcode` / `code` のどれにあっても有効です。
公式の `notifystart` / `notifystop` も追加しました。

**新しいコマンド**

```bash
python3 ilink.py login --new         # 1 コマンド：QR 画像のパスを表示し、スキャンを待つ（パイプでも使えます）
python3 ilink.py login --new --verify-pin   # 同上。ただしサーバーにスマホの PIN 確認を強制するよう求めます（`qrcode` でも可）
python3 ilink.py login-pin <数字>     # スマホに数字が表示されたら、待機中の login に渡します
python3 ilink.py reply <owner_id> --key <message_id> <<'EOF'   # 1 回で答え切る：複数の吹き出し、テキスト + メディア
1 つ目
<<<bubble>>>
2 つ目
<<<image:/path/to/chart.png>>>
EOF
python3 ilink.py notify start|stop   # 公式の開始/停止通知を手動で送ります（ベストエフォート）
python3 ilink.py health              # api: / features: / QR login: の 3 行も表示されます（判定は変わりません）
```

**新しいスイッチ**（すべて任意）

| 環境変数 | デフォルト | 効果 |
|---|---|---|
| `ILINK_INSTANT_COMMANDS` | 無効 | `1` で `/ping` `/status` `/help` `/echo` を有効にします |
| `ILINK_TYPING_KEEPALIVE` / `ILINK_TYPING_MAX_SECS` | 5 / 300 | 「入力中」の更新間隔（2〜60 秒、`0` / `off` で無効）/ 1 バッチで点灯し続ける最長秒数 |
| `ILINK_REPLY_TEXT_LIMIT` | 4000 | `reply` が送る 1 通のテキストの最大長（500〜20000、UTF-16 単位） |
| `ILINK_NOTIFY_LIFECYCLE` | 無効 | `1` で daemon が起動/停止時に `notifystart` / `notifystop` を送ります |
| `ILINK_WARM_POLL` / `ILINK_WARM_HEARTBEAT` | 0.25 / 5 | 待機中の worker がキューを確認する間隔 / マーカーを更新する間隔（秒） |
| `ILINK_CLIENT_IDENTITY` | 有効 | `0` で 1.5 以前の通信形式に戻します |
| `ILINK_LOGIN_VERIFY_PIN` | 無効 | `1` でログイン時にスマホの PIN 確認を強制するようサーバーに求めます（公式クライアントの `verifyPin` 相当）。WeChat はバインド時に PIN を求める予定と案内しています |
| `ILINK_BIND_SCANNER_ONLY` | 無効 | `1` で `bind` の受付窓口を、ログイン時に QR をスキャンしたアカウントだけに限定します。ほかの送信者のメッセージは承認待ちに入ります。スキャンしたアカウント ID が記録されていない場合は窓口を開かず拒否します（`BIND_NO_SCANNER`） |
| `ILINK_CONNECT_TIMEOUT` | 10 | 新しい接続の確立（TCP、https では TLS も）に許す秒数、1–60。リクエスト自体のタイムアウトは変わりません |
| `ILINK_CONNECT_HEDGE` | 有効 | `0` でアドレスを 1 つずつ、リクエスト全体のタイムアウトで試す従来の動作に戻します |

**率直な説明**：1.5 で新しくなった通信上の挙動はすべて、**スクリプト化した偽サーバーに
対してのみテストしており、本物の iLink サーバーにはつないでいません**。公式の挙動は
Tencent のドキュメントとソースに従って実装しました。4000 文字を超えるテキスト、
`notifystart` / `notifystop`、更新された「入力中…」にサーバーがどう反応するかは、実機でしか
分かりません。[`docs/PROTOCOL.md`](docs/PROTOCOL.md) の末尾に 6 ステップの実機チェックリスト
があり、どの項目にも無効化スイッチがあります。テストについては、1,478 件のテスト
スイート全体が Python 3.10〜3.13 で通っており、新機能ごとにミューテーションテストも
行いました（`ilink.py` に 390 か所以上の欠陥を意図的に注入し、挙動が変わるものは 1 つ残らず
少なくとも 1 つのテストが失敗することを確認しています。等価なものは手作業で見分けました）。「どう検証したか」の差分テストはリクエスト
ヘッダーも比較するようになり、元の 1.3.3 と 1.4.0 の両方に対して、クライアント識別を
有効にした場合と `ILINK_CLIENT_IDENTITY=0` の場合の 2 回ずつ実行しました。後者では
旧来の通信形式に戻ることを確認しており、わざとスイッチを壊したコピーではこの実行が
失敗します。クラッシュテスト（`bench/chaos.py`）も 1.5 のツリーで再実行し、`reply` を
そのすべてのクラッシュ点（68 か所）で強制終了する場面を新たに加えました。合計 244 か所の
クラッシュ点と、200 件ずつの SIGKILL ストームを 3 回実行して、失われた返信も重複した返信も
ありませんでした。

## 性能と信頼性（1.4）

1.4 ではブリッジの土台（状態の保存、ネットワーク層、daemon のメインループ、
クラッシュからの復旧）を作り直しました。目標はただ 1 つ、**外から見た挙動は
1 バイトも変えず、より速く、より堅牢にする**ことです。「変わっていない」ことは
信用ではなく対照実験で確認しています（下の「どう検証したか」を参照）。

### 何を変えたか

- **送信台帳と引用キャッシュを SQLite に移行**（`send_ledger.db`、`quote_cache.db`。
  WAL + `synchronous=FULL`）。1.3 は返信 1 通ごとに台帳全体（キーを最長 30 日保持）を
  メモリに読み込み、1 行を変えて全体を書き直していたため、コストは台帳の
  サイズに比例して増えていました。今は該当する 1 つのキーだけを読み書きし、
  コストは一定です。古い JSON ファイルは初回利用時に一度だけ取り込まれ
  （元のファイルは `.migrated` に改名され、削除はされません）、`ilink.py rollback` は
  古いコードに戻す前にデータベースを古い JSON に書き戻します。
  `ilink.py ledger-dump [--key <id>]` は台帳を古い JSON の形で出力します（調査とロールバック用）。
- **HTTP keep-alive の接続プール**：常駐 daemon の poll / typing / commit は
  毎回ハンドシェイクせず 1 本の（TLS）接続を使い回します（リクエストあたりの新規接続数 1.0 → 0.06）。
- **「入力中…」をクリティカルパスから外す**：インジケーターは飾りにすぎませんが、1.3 はその
  2 回のネットワーク往復（`getconfig` + `sendtyping`）をバッチの保存とカーソルのコミットの間に
  挟んでいたため、回線が遅いとメッセージごとに待たされていました。今はバックグラウンドの
  スレッドが送り、メインループは通常どおりコミットします（回線 RTT 40 ms でカーソルのコミットが
  213.6 → 15.4 ms）。
- **反応の速い daemon**：worker がバッチを認領してから約 50 ms でポーリングを再開します
  （1.3 は 2 秒固定で待っていました）。SIGTERM / SIGINT は約 35 秒のロングポーリングの
  最中でも即座に終了させます（その回はまだ何も取得していないので、放棄しても
  失うものはありません）。1.3 はポーリングが戻るまで待っていましたが、
  `systemctl restart` はもう待ちません。
- **「どれだけ経ったか」はすべて単調時計で測定**：10 分のバインドウィンドウ、ログイン待ち、
  再試行の予算、daemon 各所のタイムアウト。NTP の補正や VM の再開による壁時計の
  ジャンプで、バインドウィンドウが伸びたり縮んだりすることはもうありません。
  `AGENTS.md` の「決して広げない」を、コードが保証するようになりました。
- **クラッシュ安全性**：すべての fsync、rename、リクエスト送信・応答受信、SQLite コミットの
  前後でプロセスを強制終了しても、返信は失われず重複もしません（再試行は同じ
  `client_id` を使います）。強制終了された書き込みプロセスが残した `*.tmp-<pid>-*` の
  一時ファイルは、daemon の起動時に掃除されます（ログに `SWEPT_TMP`）。
- **不正な入力でも落ちない**：サーバーが返す形の崩れた JSON、メッセージ中の孤立した
  サロゲート、UTF-8 として不正な argv / stdin — 1.3 は Python のトレースバックを出すか
  黙ってデータを落としていましたが、今はすべてきれいに処理します。送信側には
  `SEND_TEXT_INVALID` が加わりました（`SEND_TEXT_EMPTY` / `SEND_TEXT_LOOKS_LIKE_FLAG` と
  同じ仲間：送信せず、再試行せず、`refused` の監査行を 1 行残すだけ）。

### 実測

環境：WSL2 / ext4 / Python 3.10 / 12 コア。ローカルのモックサーバーが相手で（本物の
iLink サーバーには決してつなぎません）、1.3.3 と 1.4 を同じマシンで同じスクリプト
（`bench/`）により交互に実行しました。ホット状態 ＝ 送信台帳 1 万 5 千キー、引用キャッシュ
1 万件、既読 ID 2000 件（本番規模）。

| シナリオ | 1.3.3 | 1.4 | 高速化 |
| --- | ---: | ---: | ---: |
| メッセージ到着 → ディスクに保存（daemon、直結） | 61.1 ms | 5.5 ms | 11× |
| メッセージ到着 → カーソルをコミット（回線 RTT 40 ms） | 213.6 ms | 15.4 ms | 14× |
| メッセージ到着 → カーソルをコミット（直結） | 73.6 ms | 16.5 ms | 4.5× |
| 「入力中…」の点灯（直結 / RTT 40 ms） | 65.2 / 205.1 ms | 8.2 / 52.6 ms | 8× / 3.9× |
| `poll` + `commit` 1 ラウンド | 65–72 ms | 9.3–10.0 ms | 6.6–7.7× |
| CLI の `ilink.py send`、台帳 1.5 万キー | 346.5 ms | 95.0 ms | 3.6× |
| 同、10 万キー | 1504 ms | 92.6 ms | 16× |
| 同、50 万キー | 7320 ms | 100.3 ms | 73× |
| プロセス内の 1 回の send、台帳 1.5 万キー | 267 ms | 3.0 ms | 88× |
| 同、10 万キー | 1461 ms | 3.1 ms | 477× |
| 同、50 万キー | 7188 ms | 3.3 ms | 2200× |
| `ilink.py send` のピークメモリ、50 万キー | 656 MiB | 35 MiB | 18.6× |
| 2000 件のバースト着地 | 80.6 ms | 58.0 ms | 1.4× |
| 32 MiB のファイル送信 / 受信 | 241 / 212 ms | 179 / 168 ms | 1.4× / 1.3× |
| コールドスタート（プロセス起動 + import） | 68.2 ms | 71.4 ms | 同等 |

持続負荷（`bench/soak.py`：90 秒、平均 4 件/秒に加えて 30 秒目に 50 件のバースト、
回線 RTT 20 ms。410 件すべてに返信、違反ゼロ）：

| 指標 | 1.3.3 | 1.4 | 高速化 |
| --- | ---: | ---: | ---: |
| メッセージ → worker が認領可能に、p50 / p99 | 1292 / 5592 ms | 22 / 277 ms | 58× / 20× |
| メッセージ → カーソルをコミット、p50 / p99 | 1370 / 5668 ms | 19 / 192 ms | 73× / 30× |
| メッセージ → 返信が届く、p50 / p99 | 1527 / 5840 ms | 177 / 435 ms | 8.6× / 13× |
| daemon の CPU / メッセージ | 10.5 ms | 4.5 ms | 2.3× |
| worker の CPU / 返信 | 303 ms | 84 ms | 3.6× |
| 接続数 / リクエスト数 | 214 / 214 | 327 / 977 | — |

### 100 倍に届かなかった箇所と、その理由

100 倍を超えたのは、**状態のサイズとともに増えるコスト**です（台帳が大きいほど 1.3 は遅くなり、
1.4 は変わりません。10 万キーからはプロセス内の送信が 100 倍以上速くなります）。
**daemon の反応遅延**は（中央値で）58〜73 倍になりました。それ以外は下限にぶつかっています。
1 つずつ、言い訳をでっち上げずに書きます。

- **CLI の `ilink.py send` 1 回（約 93 ms）**：そのうち約 70〜80 ms は Python インタープリターの
  起動、標準ライブラリの import、この 1 万行近い単一ファイルスクリプトのコンパイルです。
  1.3 も同じだけ払っています（コールドスタートは 68 ms 対 71 ms で同等）。アルゴリズム部分は
  「台帳に比例」から一定に変わったため、台帳が大きいほど効果は大きくなりますが
  （1.5 万：3.6×、10 万：16×、50 万：73×）、本番で一般的な 1〜2 万キーの規模では
  上限はプロセスの起動です。これ以上は常駐サービスやバイトコードキャッシュが必要で、
  「単一ファイル、`update-to` で丸ごと置き換え」というデプロイの約束を壊すため、行いませんでした。
- **永続的なコミット（`poll` + `commit` ≈ 10 ms）**：1 回の永続コミットには少なくとも 3 回の
  fsync（ステージング → 既読 ID → カーソル）が必要で、1 回あたり 1.2〜3.5 ms かかります。
  これより下げるには「先にディスクへ書き、それからカーソルを進める」という
  メッセージを失わない保証を手放すことになるため、行いません。
- **メディア転送（1.3〜1.4 倍）**：ボトルネックは AES-128-ECB と md5 の帯域で、Python のコードではありません。
- **2000 件のバースト（1.4 倍）**：JSON のパースとバッチごとの永続化です。
- **遅い回線での「入力中…」（3.9×）**：表示する前に `getconfig` で `typing_ticket` を
  取得する必要があり、そのネットワーク往復 1 回はプロトコルが決めています。
- **エンドツーエンドの返信（8.6×）**：下限は worker の `ilink.py send` プロセス 1 回（約 160 ms）と
  ネットワークの往復です。
- **1 回きりのコスト**：古い JSON 台帳は初回利用時に取り込まれ、1 キーあたり約 12 µs
  （10 万キーで約 1 秒、50 万キーで約 6 秒。その間メモリは台帳のサイズに応じて増えます）。1 度だけです。

### どう検証したか

- **ユニットテスト**：932 件（`python3 -m unittest discover -s tests`）。Linux ですべて成功。
- **差分テスト**（`bench/differential.py`）：同じスクリプト化されたセッション（すべてのコマンド、
  すべてのエラー経路、各種のサーバー障害）を 1.3.3 と 1.4 の両方に対して実行し、標準出力、
  終了コード、ネットワーク上のリクエスト列、ディスクに残る状態を項目ごとに比較します。
  19 シナリオのうち 17 は完全に一致し、2 つは記録された理由付きの差異のみです
  （`ALLOWED` リスト、1 行につき 1 つの理由）。これは 1.4 リリース時の比較で、1.5 以降は
  ハーネスがリクエストヘッダーも比較するため、1.4 の記録済みの差異がもう 1 つ見えます
  （keep-alive プールは urllib の `Connection: close` を送らなくなりました）。1.5 自体の
  比較は上の「1.5」の節にあります。不正入力のシナリオでは、1.3.3 は 53 ステップ中
  32 で契約を破り（トレースバック、黙ってデータを落とす、監査行を残さない…）、1.4 は 0 です。
- **クラッシュテスト**（`bench/chaos.py`）：すべてのクラッシュ点（送信 21、旧リリースの台帳上での
  送信と移行 31、プロアクティブ 21、ファイル送信 27、コミット 8、daemon の 1 ラウンド 66、
  計 174）でコマンドを強制終了し、さらにランダムな SIGKILL ストーム（daemon と送信プロセスを
  ランダムに kill し、サーバーはランダムにパケットを落とす / 500 を返す / 応答を握りつぶす /
  `ret=-2` を返す。1 回 200 件。CPU と同期ディスク書き込みでマシンを飽和させた場合を含む）を
  実行します。失われた返信は 0、重複した返信も 0 です。
- **ソークとスケーリング**（`bench/soak.py`、`bench/scaling.py`）：90 秒の持続負荷で 410/410 に返信、
  違反ゼロ、daemon のメモリ傾きは 0 KiB/分。台帳は 1 千〜50 万キーまで掃引しました。
- **テスト自体も締め上げました**：新しいテスト群とハーネスのそれぞれにミューテーションテスト
  （使い捨てのコピーに欠陥を注入し、テストが捕まえられるかを見る）を実施し、
  93 件の欠陥すべてが捕捉されました。

これらのハーネスの使い方と運用ルールは `CONTRIBUTING.md`（「Performance and robustness harnesses」）にあります。

## クイックスタート

```bash
pip install -r requirements.txt

# 1. QR login, in one command: prints a QR image path (scan it with
#    WeChat), then waits for the scan. If the phone shows verification
#    digits, hand them over with `ilink.py login-pin <digits>`.
python3 ilink.py login --new           # session saved to data/session.json
#    The old two steps, `qrcode` + `login <qrcode-id>`, still work, but
#    `qrcode` prints only a prefix of the id when its output is piped (the
#    id is a login credential, on purpose) — use --new in scripts.

# 2. Bind the owner (required): open the 10-minute binding window, then
#    send the bot any message. The first sender becomes the Owner and
#    gets a four-part welcome confirming the binding (the fourth asks
#    about subscribing to release reminders); on BIND_TIMEOUT
#    just run the command again to reopen the window.
python3 ilink.py bind

# 3. Start long polling (--echo is a demo handler: parrots everything back)
python3 daemon.py --echo

# Now send the bot a couple of WeChat messages in a row —
# you'll get a single merged reply
```

LLM に返信を書かせたい場合（OpenAI 互換の任意の API：OpenAI、
DeepSeek、Qwen、Moonshot、ローカルの Ollama など）は、代わりに `--llm` モードを使います。
設定はすべて環境変数で行います。

```bash
LLM_API_KEY=sk-... python3 daemon.py --llm
# optional: LLM_BASE_URL (default https://api.openai.com/v1),
#           LLM_MODEL (default gpt-4o-mini), LLM_SYSTEM_PROMPT
```

`--llm` はサンプルハンドラーです。ユーザーごとに直近 10 件のメッセージを文脈として保持し、
標準ライブラリのみを使います。ツールと長期記憶を備えたエージェント構成については、
`examples/muse-hook/` を参照してください。

Docker でも動きます。このルートは主に **自分の
VPS / NAS でのセルフホスティング** 向けで、スタンドアロンの `daemon.py` をサーバー上で常時稼働させ、
Muse 環境から独立して動かします。（Muse 内でのデプロイは上記の
AGENTS.md のルートを使います。Docker は不要で、そもそも Muse のサンドボックスには通常
Docker がありません。）セッションとメディアは `./data` ボリュームに永続化されます。

```bash
docker compose run --rm bot python3 ilink.py login --new   # QR login, once
docker compose run --rm bot python3 ilink.py bind          # message the bot within 10 min to bind the owner
docker compose up -d                                       # --echo by default
```

コマンドのチートシート：

```bash
python3 ilink.py login --new [wait_secs]                # log in in one command: QR image, then wait for the scan (default 300 s)
python3 ilink.py login-pin <digits>                     # hand the digits the phone shows to a waiting login
python3 ilink.py bind                                   # bind the owner (10-min window, first sender wins)
python3 ilink.py poll                                   # fetch one round of new messages (JSON)
python3 ilink.py reply <user_id> --key <id> -           # answer in several bubbles at once (body via stdin; `<<<bubble>>>` splits, `<<<image:PATH>>>` sends a picture)
python3 ilink.py send <user_id> <context_token> -       # reply (body via stdin)
python3 ilink.py proactive <user_id> -                  # proactive push (body via stdin)
python3 ilink.py typing <user_id> <start|stop>          # show/cancel "typing…"
python3 ilink.py notify <start|stop>                    # the official start/stop notification (best effort; the daemon sends it only with ILINK_NOTIFY_LIFECYCLE=1)
python3 ilink.py send-image <user_id> <ctx> <image>     # reply with an image
python3 ilink.py send-file <user_id> <ctx> <file>       # reply with a file
python3 ilink.py send-video <user_id> <ctx> <video>     # reply with a video
python3 ilink.py proactive-image <user_id> <image>      # proactively push an image
python3 ilink.py proactive-file <user_id> <file>        # proactively push a file
python3 ilink.py proactive-video <user_id> <video>      # proactively push a video
python3 ilink.py version-check [--notify]              # check upstream latest Release (--notify: subscribed owners only)
python3 ilink.py subscribe <owner_id>                  # opt in to update reminders
python3 ilink.py unsubscribe <owner_id>                # opt out of update reminders
python3 ilink.py update-to <tag> [--hook-dir <dir>]    # install a Release tag (two-phase, rolls back on failure)
python3 ilink.py rollback [--hook-dir <dir>]           # restore from the newest .bak-* backup
python3 ilink.py watchdog [--max-age-mins N]           # hook heartbeat watchdog (default 30 minutes)
python3 ilink.py stats                                 # offline snapshot (no server calls)
python3 ilink.py ledger-dump [--key <id>]              # print the send ledger in the old JSON shape (inspection / rollback)
python3 ilink.py preflight                             # pre-login environment check
python3 ilink.py rotate-chatlog                        # archive past-month chatlog lines
python3 ilink.py prune-media [--dry-run]               # media retention cleanup (default 30 days + 500MB)
python3 ilink.py smoke-test [--no-send]                # end-to-end self-check
```

データディレクトリのデフォルトは `./data/` で、
`ILINK_DATA_DIR` 環境変数で上書きできます。

## 既知の制限事項（注意書きを先に）

- **音声メッセージの送信は動作しません（upstream の制限、公式対応待ち）**：
  bot は音声メッセージを *受信* できます（WeChat の文字起こし付き）が、
  *送信* したものは iLink チャネルによってサーバー側で黙って破棄されます。
  API は成功を返しますが、メッセージがクライアントに表示されることはありません。このプロジェクトと複数の
  独立した SDK で再現しています。これは Tencent のチャネルの制限であり、
  この実装の問題ではありません。Tencent の公式リポジトリで要望が出されています
  （Tencent/openclaw-weixin #91、#282）が、未実装のままです。SILK
  パイプライン一式は引き続き同梱されていますが、`send-voice` /
  `proactive-voice` は無効化されています：チャネルは音声を黙って
  破棄するのに API は成功を返すため、開放したままでは偽の成功に
  なります；チャネルが対応次第、再有効化します。
  それまでの間も、音声はファイルまたは動画メッセージとして届けることができます。
- **ツール呼び出しの進捗メッセージは届きません（プロトコルでは定義されているが、
  チャネルが無視する）**：iLink プロトコルにはこれらが定義されています。
  メッセージタイプ 11（`tool_call_start_item`）と 12
  （`tool_call_result_item`）です。Tencent の公式プラグインは、モデルが
  ツールを呼び出すたびにこれを送信し（ツール名と completed/failed/blocked ステータスを含む
  開始メッセージと結果メッセージ）、WeChat 上で「ツール X を呼び出し中…」という
  進捗として表示されることを意図しています。テスト結果（2026 年 10 月）：
  公式の `reply-progress-sender.ts` が構築するのとまったく同じ形で送信し、
  エンベロープも公式の `send.ts` とフィールド単位で一致させました
  （message_type=2、message_state=2、run_id ありとなしの両方を試行）。
  サーバーは 2 回とも HTTP 200 を返しましたが、ボディは
  空で message_id もありませんでした。同じエンベロープでプレーンテキストを送ると
  通常どおり message_id が返りました。結論：サーバーはこのアイテムタイプに対して
  メッセージを作成しないため、クライアントには表示するものがありません。
  これはチャネルが受け付けていないのであって、クライアントが
  表示に失敗しているのではありません。音声の送信（API は成功を返すが、クライアントには
  表示されない）とは異なり、ツールの進捗はその 1 段階前で失敗します。メッセージが
  まったく作成されないのです。現時点で回避策はありません。ワーカーが作業中の間は、
  「入力中…」インジケーターが唯一の進捗シグナルです。
- **引用付きの送信は動作しません（チャネル側、テスト済み）**：bot は
  あなたが引用したメッセージを復元できます（ローカルの引用キャッシュ）が、
  自ら引用付きの返信を送ることはできません。テスト結果（2026 年 10 月 26 日）：
  受信側で見られる 2 つの形
  （ネストした `message_item.msg_id` とフラットな `msg_id`）の両方で sendmessage に `ref_msg` を追加しました。
  サーバーは 2 回とも message_id を返して配信しましたが、WeChat ではどちらも
  上に引用元のないプレーンなメッセージとして表示されました。3 つの独立した SDK の
  sendmessage 構造にも引用フィールドは存在しません。結論：
  送信メッセージのスキーマには引用という概念がそもそもなく、
  書式の問題ではありません。受信と送信は非対称です。受信時の完全な
  引用は引用元の msg_id だけを持ち（svr_id は svr_id しか持たない参照のための
  フォールバック検索にすぎません）、送信側には対応する
  フィールドがありません。そのため、このプロジェクトは引用付きの送信を実装しておらず、
  元のテキストをメッセージ本文に貼り付けて引用を装うこともしません。
- **セッションの有効期間は不確定です**：初期のコミュニティ報告では
  およそ 24 時間とされていましたが、本番環境ではここでの 1 回のログインが
  60 日以上有効なままでした（2026 年 12 月）。アカウントによって異なる可能性があります。期限切れになると、人間が
  QR コードを再スキャンする必要があります（このリポジトリが実装しているのは「1 回だけ通知」のみで、
  再スキャンは依然として手動です）。
- **プロアクティブプッシュはキャッシュした context_token に依存し、約 1 日で期限切れになります**：トークンは受信メッセージと一緒にしか届かず、TTL は公式に記載されていません。本番環境での実測は約 1 日です（正確な 24 時間ではありません）。期限切れになるとプロアクティブプッシュは失敗します（`ret=-2`）。トークンなしでのフォールバック再試行も、空のカーソルでの `getupdates` による新しいトークンの取得も、どちらもテスト済みで効果がありません。回復するには、オーナーが WeChat で何かメッセージを送り、次のポーリングでトークンが更新されるのを待つしかありません。再スキャンは不要です。
- **bot が見られるのは bot 宛てのメッセージだけです**：iLink は別個の bot
  アイデンティティです。メインアカウントのメッセージ、連絡先、
  モーメンツを見ることはできません。公式プロトコルにはそのようなエンドポイントがそもそもありません。
  それ以外を謳うものは、リバースエンジニアリングされたプロトコルを使っています（アカウント凍結のリスクあり）。
- **送信元のネットワークは安定している必要があります**：国境をまたぐ回線では
  ロングポーリングの接続がときどき切断されます。クライアントはバックオフして
  再接続する必要があります（ここでは対応済みです。ログの `POLL_ERROR` 行はよくあるもので、
  無害です）。
- **アップデート：コードは自動アップグレードされますが、契約（AGENTS.md）はされません**：
  リリースリマインダーを購読すると、新しいリリースのたびに概要付きの WeChat
  通知が届き、「安装更新」と返信すると新しい
  ilink.py と hook スクリプトがバックグラウンドでインストールされます（まずすべてを検証し、
  次にすべてを入れ替え、失敗時はロールバックし、状態ファイルには決して
  触れません）。ただし、AGENTS.md は現在自動アップグレードできず、手動で
  変更する必要があります。リリースで契約が変更されるたびに、
  アップデーターは新しい AGENTS.md をデプロイ先ディレクトリの AGENTS.md.new に
  参考としてダウンロードし、アップデート後のメッセージでそのことを
  明示します。インストールされるのはリリースタグだけで、main の最新コードや
  任意の URL からインストールされることはありません。
- **チャット内のスラッシュコマンド：基本は未実装、唯一の例外はデフォルトで無効**：
  Telegram と違い、WeChat は `/` を入力してもコマンドメニューを表示しません。
  スラッシュコマンドは発見の入り口がない単なるプレーンテキストにすぎません。
  bot は LLM なので、自然言語ですでに同じ意図をカバーできます（「調子はどう？」、
  「さっき言ったことは忘れて」）。正確に実行しなければならない操作
  （購読/購読解除/アップデートのインストール）は、スラッシュの代わりに
  キーワードの完全一致を使います。唯一の例外は 1.5 から使える 4 つの任意の診断
  コマンド（`/ping`、`/status`、`/help`、`/echo`。`ILINK_INSTANT_COMMANDS=1` のときだけ
  有効）です。これらの価値は、Muse が忙しいときや停止中でも答えられることにあり、
  それは LLM にはできません。メッセージ全体がこの 4 つのどれかと完全に一致する必要があり、
  余計な語・引用・メディアを含むものは、これまでどおり Muse に渡されます。
- **1.5 で新しくなった通信上の挙動は、本物のサーバーでは検証されていません**：
  身元ヘッダー、QR ログインの PIN とリダイレクト、`notifystart` / `notifystop`、
  4000 文字での分割、5 秒ごとの「入力中」更新は、公式プラグインのドキュメントと
  ソースに従って実装し、スクリプト化した偽サーバーに対してテストしたもので、
  本物の iLink サーバーにはつないでいません。4000 文字を超えるテキストをサーバーが
  どう扱うかは文書化されておらず、`notifystart` / `notifystop` がサーバー側で何かを
  するのか、スマホの「入力中」が自力でどれだけ点灯し続けるのかも不明です。
  どの項目にも無効化スイッチがあります。[`docs/PROTOCOL.md`](docs/PROTOCOL.md) を参照してください。
- **「入力中」の更新は daemon モードだけ**：hook のみの構成には常駐プロセスがなく
  更新できないため、長い回答では今までどおり一瞬しか点灯しません
  （`reply` は送信完了時にそれを取り消します）。
- **プラットフォーム：Linux / macOS（POSIX）が対象で、Windows では一部しか動きません**：
  ドライバーロックなどのファイルロックは `fcntl` を必要としますが、ネイティブの
  Windows にはありません。ロックは縮退し、`ilink.py daemon` は起動を拒否します
  （`DAEMON_LOCK_ERROR`）。テストスイートにも POSIX 前提のテストが約 50 件あります。
  Windows では WSL を使うか、`qrcode` / `login` のような 1 回きりのコマンドの実行場所
  としてのみ使ってください。`.gitattributes` が全てのテキストファイルを LF に固定する
  ため、Windows でクローンしても（`core.autocrlf=true` のままでも）shell スクリプトは
  bash でそのまま動きます。CI は Linux のみ（Python 3.10 / 3.11 / 3.12）です。

## インシデントログ：bot が「--key」を送った夜

2026 年 10 月 27 日 00:11、オーナーは寝る前に bot におやすみを言いました
（「a 醇我涂完了，我要睡觉了，晚安」— 夜のケアが終わったので、もう寝ます）。
bot は「涂完就好，晚安，好好睡」（よくできました、
おやすみなさい、ぐっすり眠ってね）と返信するつもりでした。実際に届いたのはこれです。

  <img src="docs/key-incident.jpg" alt="オーナーのおやすみに対して bot が「--key」と返信したスクリーンショット" width="300">

何が起きたか：ワーカーが送信コマンドを組み立てる際に `-` のテキストプレースホルダーを
落としたため、重複排除フラグ `--key` がテキストの位置に入り込みました。
そして、テキストについて何も検証していなかったブリッジは、
それをそのまま送信しました。その後に追加されたガード：send/proactive は
API を呼び出す前にテキストを検証するようになり、空のテキストや
`--` で始まるテキストは即座に拒否され、拒否されたことだけがログに記録されます。不正な形式の
呼び出しは、フラグをメッセージとして届けるのではなく、はっきりと失敗するようになりました。

## セキュリティに関する注意

`data/session.json` は **ログイン認証情報** であり、パスワードと同等です。
ローカルに保管してください。すでに `.gitignore` に入っていますが、**決してコミットしたり共有したりしないでください**。
チャットログと連絡先キャッシュも同様です。

**Owner 許可リスト（コードで強制）**：`data/owner.json` の `owner_ids`
が、bot を起こせる唯一の送信者の集合です（`owner_id` がプライマリー
です）。注意：1 つのブリッジは一度に 1 つの WeChat アカウントにしか
接続できません。`owner_ids` に複数アカウントを書いても 2 つ目は
オンラインになりません。2 つ目でスキャンすると 1 つ目が切断されます。
複数アカウントはそれぞれ別インスタンスで。それ以外の人のメッセージは
ポーリング時に破棄されます。キューに入ることも、エージェントを起こすことも、
連絡先キャッシュに書き込まれることも、メディアがダウンロードされることもありません。送信者の id は
手動承認のために `data/unknown_senders.json` に記録されるだけです。
`owner.json` がまったくない場合は **全員が拒否されます**。まずクイック
スタートのステップ 2（`bind`）を完了してください。紐付けウィンドウはセットアップ時の
10 分間だけのものです。無人のまま開けっ放しにしないでください。

## 謝辞

人間らしい返信の磨き上げは、以下のプロジェクトからアイデアを借りています（コードは借りていません）。
誤ってコピーだと思われないよう、*取り入れなかった* 部分も記載しています。

- [ElmerAlan-an/human_chat_operit](https://github.com/ElmerAlan-an/human_chat_operit) — 短い口語的な文、返信のセルフチェックリスト、繰り返しの防止。スラッシュコマンドの仕組みとペルソナのロールプレイは採用していません
- [oaa529/zhichi](https://github.com/oaa529/zhichi) — リアリズムエンジンのメッセージ分割、入力のリズム、感情の連続性。意図的なタイプミスや言い直しは採用していません
- [huihuihenqiang/WeClone-llm](https://github.com/huihuihenqiang/WeClone-llm) — 1 文ずつの返信。句読点で機械的に分割する方式（句読点を取り除いてしまう）は採用していません
- [Napus-BackendDev/GenieAi-ChatBOT](https://github.com/napus-backenddev/genieai-chatbot/blob/HEAD/CLAUDE.md) — ディスパッチャーにおける区切り文字ベースの吹き出し分割と、長さに応じた間。間の段階はまだ実装しておらず、参考のみです
- [freestylefly/openclaw-wechat](https://deepwiki.com/freestylefly/openclaw-wechat/4.5-reply-dispatcher) — Reply Dispatcher のチャンク分割と配信タイミング
- [molang163/chinese-natural-reply](https://github.com/molang163/chinese-natural-reply) — 結論を先に、平易な言葉で、防御的な予防線を張らない
- [speak-human-tw](https://www.typingmind.com/skills/raymondhou0917-speak-human-tw) — まず事実、次に言い回しから AI っぽさを取り除き、最後に人間らしい味付けを加える
- [Treasure-hub-agent/ai-with-u](https://github.com/Treasure-hub-agent/ai-with-u) — 時間の空白の認識：一晩や数日空いた後も自然に再開する
- [kroxchan/xinyi](https://github.com/kroxchan/xinyi) — 感情ステートマシン（感情が急に切り替わらない、ネガティブなトーンはゆっくり薄れる、段階的に移行する）と 5 つの観点による本物らしさのセルフチェック。特定の人物を学習する / チャット履歴を復号するアプローチは採用していません

プロトコル自体は Tencent 公式の iLink / openclaw-weixin
エコシステムに由来します。WeChat の復号、デスクトップの自動化、チャット履歴による
ファインチューニングでのクローン作成は、いずれも意図的に使用していません。

## ライセンス

MIT
