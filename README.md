# rss-curator(完全無料版)

RSSの新着記事をLLMで評価し、読む価値があると判定された記事だけをSlackに通知します。
[catatsuyさんの記事](https://zenn.dev/catatsuy/articles/ae2dcf867e7404)の構成を、
**月額0円**で動くように置き換えたものです。

| 役割 | 使うもの | 費用 |
|---|---|---|
| 定期実行 | GitHub Actions(パブリックリポジトリ) | 無料 |
| 状態保存 | `state` ブランチ上のJSON | 無料(サーバー・DB不要) |
| 判定・紹介文 | Gemini API 無料枠 | 無料(カード登録不要) |
| 通知 | Slack Incoming Webhook | 無料 |

## 仕組み

1. `feeds.yaml` のRSSから新着記事を取得
2. 本文を抽出してMarkdown化(trafilatura)
3. `criteria.md` の条件に照らして、Geminiが3段階評価の確率 p0/p1/p2 を出す
4. スコア = p1 + 2×p2 を計算し、閾値(既定 1.2)以上なら
5. 「読むと何が分かるか」の箇条書き(3〜5項目)を生成してSlackに通知
6. 処理済み記事のIDは `state` ブランチの `processed.json` に保存

## セットアップ

### 1. リポジトリを作る

このフォルダをそのままGitHubの**パブリック**リポジトリとしてpushします。

```sh
git init
git add .
git commit -m "init"
gh repo create rss-curator --public --source . --push
```

### 2. Gemini APIキーを取得(無料)

1. [Google AI Studio](https://aistudio.google.com/) にGoogleアカウントでログイン
2. 「Get API key」からAPIキーを作成(支払い情報の登録は不要)

※ 無料枠ではGoogleが入力データをサービス改善(学習)に使うことがあります。
処理するのは公開ブログ記事なので通常は問題になりませんが、承知の上で使ってください。

### 3. Slack Incoming Webhookを作る

1. https://api.slack.com/apps で「Create New App」→「From scratch」
2. 「Incoming Webhooks」を有効化し、通知したいチャンネルにWebhookを追加
3. `https://hooks.slack.com/services/...` のURLを控える

### 4. GitHubにSecretsを登録

リポジトリの Settings → Secrets and variables → Actions → New repository secret で:

- `GEMINI_API_KEY`: 手順2のAPIキー
- `SLACK_WEBHOOK_URL`: 手順3のURL

### 5. 設定を自分用に書き換える

- `feeds.yaml`: 購読したいRSSのURLを並べる
- `criteria.md`: 読みたい記事の条件を自然言語で書く(ここが精度のすべて)

### 6. 初回実行

Actionsタブ → `curate` → 「Run workflow」で手動実行します。
**初回はその時点の既存記事をすべて既読として登録するだけ**で、通知はしません
(過去記事の洪水を防ぐため)。2回目以降の実行から、新着だけが判定されます。

あとは放っておけば、JSTの7時・13時・19時に自動実行されます
(時刻は `.github/workflows/curate.yml` のcronで変更可能)。

## 精度の改善(元記事の運用方法)

- 閾値は `SCORE_THRESHOLD`(既定 1.2)。ゆるくしたいなら下げる
- 通知されなかった記事のスコアは Actions のログと `state` ブランチの
  `processed.json` に残るので、「読みたかったのに通知されなかった記事(偽陰性)」と
  「通知されたが読む価値がなかった記事(偽陽性)」を探して `criteria.md` を直す
- スコアが高すぎる/低すぎる記事をLLMに分析させてプロンプトを直すのも有効

## ローカルでのテスト

```sh
pip install -r requirements.txt
export GEMINI_API_KEY=...
DRY_RUN=1 python main.py   # Slackに送らず標準出力に表示
```

## 主な設定(環境変数)

| 変数 | 既定値 | 意味 |
|---|---|---|
| `GEMINI_MODEL` | `gemini-flash-latest` | 使うモデル。無料枠のあるFlash系を指定 |
| `SCORE_THRESHOLD` | `1.2` | 通知する最低スコア(0〜2) |
| `MAX_ARTICLES_PER_RUN` | `15` | 1回の実行で判定する最大記事数 |
| `MAX_AGE_DAYS` | `3` | これより古い記事は判定せず既読化 |
| `SLEEP_BETWEEN_CALLS` | `7` | API呼び出し間の待ち秒数(無料枠のRPM対策) |
| `DRY_RUN` | - | `1` でSlackに送らず標準出力へ |

## 無料枠の範囲で収まる理由

- Gemini無料枠はおおよそ 10 RPM / 250 リクエスト/日(モデルにより異なる)
- 記事1本 = 判定1回 + (通知する場合のみ)紹介文1回 ≒ 1〜2リクエスト
- 1日3回実行 × 15記事 = 最大でも100リクエスト程度で、枠内に収まります
- レート制限(429)に当たった場合は自動でリトライし、ダメなら残りを次回に回します
