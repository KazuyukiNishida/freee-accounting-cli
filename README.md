# freee会計 API 一括操作 CLI（非公式）

freee会計の API で、取引・振替伝票・口座明細・マスタ・自動登録ルールの一括登録・修正・削除と、口座明細の消込を行う Python の道具です。
書き込みは必ず次の順で進みます。

```
ジョブ JSON を書く → dry_run（確認表を出す。書き込みはしない） → 確認表を自分の目で確かめる → --confirm <nonce> で本実行
```

> **非公式ツールです。** freee株式会社とは関係がなく、同社の承認・サポートを受けたものではありません。「freee」は freee株式会社の商標です。

> **無保証です。** 会計データを書き換える道具です。使うことで生じた結果について、作者は責任を負いません（MIT ライセンス）。
> 本実行の前に、必ず dry_run の確認表を見てください。最初は動作確認用の事業所で試すことをおすすめします。

## AI エージェントと使う

この道具は、AI のコーディングエージェント（Claude Code など）にジョブの作成と dry_run までを任せ、人が確認表を見て承認する使い方を前提に作っています。エージェントが守る約束は [AGENTS.md](AGENTS.md) にまとめました（Claude Code は `CLAUDE.md` 経由で自動的に読みます）。人が手で使う場合も、手順は同じです。

## 入っているもの

| パス | 役割 |
|---|---|
| `scripts/freee_client.py` | API クライアント兼 CLI。`run <job.json>` でジョブを実行（既定は dry_run）。`selftest` で疎通確認 |
| `scripts/freee_get.py` | 読取（GET）専用の道具。`--company-id` 必須・一覧は既定で全件取得・クエリ名と型を OpenAPI で確かめてから送る |
| `monitoring/scripts/` | 月次の残高・未処理チェック（GET のみ）。`run_check.py`（チェック本体）・`build_config.py`（対象事業所の設定生成）・`build_dashboard.py`（静的 HTML の一覧）・`export_pairs.py` / `pairs_to_reconcile_job.py`（消込待ちの組を消込ジョブ JSON に変換） |
| `docs/cli.md` | ジョブ JSON の書き方と各 op（操作）の仕様 |
| `docs/api_tips.md` | freee会計 API の仕様の罠・注意点の覚え書き |
| `local_config.example.json` | ローカル設定ファイルの雛形 |
| `scripts/test_*.py`・`tests/`・`monitoring/scripts/test_*.py` | テスト（freee API には接続しない） |

## 必要なもの

- **Python 3.10 以上**（型注釈に `int | None` を使っているため。3.11 で全テストが通ることを確認。3.9 では読み込みの時点で止まります）
- 外部ライブラリは不要です（標準ライブラリだけで動きます）
- macOS / Linux を想定しています。トークン更新の排他に `fcntl` を使い、無い環境（Windows）では排他なしで動きます（未検証）
- freee会計の API を使えるアカウントと、freee のアプリ（Client ID / Client Secret）

## 認証（トークンの置き場所）

`freee_client.py` は次の2つのファイルを読みます（場所は固定です）。

| ファイル | 中身（コードが読むキー） |
|---|---|
| `~/.config/freee-mcp/config.json` | `clientId`・`clientSecret` |
| `~/.config/freee-mcp/tokens.json` | `access_token`・`refresh_token`・`expires_at`（ミリ秒の UNIX 時刻）・`token_type` |

- アクセストークンの期限が切れていると、`refresh_token` で `https://accounts.secure.freee.co.jp/public_api/token` から新しいトークンを取り、`tokens.json` を書き換えます（一時ファイルに書いてから差し替え）。複数のプロセスが同時に更新しないよう、同じフォルダの `tokens.refresh.lock` で排他します。
- このディレクトリ名と形式は、MCP サーバー「freee-mcp」が保存する設定・トークンと同じものです。freee-mcp で認証済みなら、そのまま共有して使えます。
- freee-mcp を使わない場合は、freee の開発者向けページでアプリを作って Client ID / Client Secret を得て、OAuth 2.0（認可コード）でトークンを取り、上の形式で2つのファイルを自分で作ってください。最初のトークンを取る機能はこの道具にはありません。
- これらのファイルは秘密情報です。リポジトリに入れないでください。

## ローカル設定ファイル（任意）

事業所ごとの値や保存先は、リポジトリの外の JSON に置きます。無くても既定値で動きます。

```bash
mkdir -p ~/.config/freee-mcp
cp local_config.example.json ~/.config/freee-mcp/local_config.json
# 値を自分の環境に合わせて書き換える（"_" で始まるキーは説明で、読まれない）
```

- 探す順は ① 環境変数 `FREEE_LOCAL_CONFIG` が指すファイル → ② `~/.config/freee-mcp/local_config.json` です。① を指定してファイルが無いときは警告を出し、② には進まずに設定なしで動きます。
- 主な項目:
  - `api_tag_ids`: 事業所ID → メモタグ「API登録」のタグID。書き込む明細にはこのタグが自動で付きます。表に無い事業所は `GET /api/1/tags` で名前「API登録」を探します。見つからなければ警告を出し、タグなしで続けます
  - `audit_log_dir`: 監査ログ（`audit_YYYY-MM.jsonl`）の保存先。既定はリポジトリ直下の `logs/`
  - `selftest_company_id`: `selftest` で読む事業所
  - `monitoring.seed_company_id`・`monitoring.inactive_names`: 月次チェックの設定生成（`build_config.py`）用

## 最初の一歩

以下の `1000001` はダミーの事業所IDです。自分の事業所IDに置き換えてください。

### 1. 読取で疎通を確かめる

```bash
# 勘定科目の件数だけ出す
python3 scripts/freee_get.py --company-id 1000001 /api/1/account_items --count

# 期間を絞って取引を表で出す
python3 scripts/freee_get.py --company-id 1000001 /api/1/deals \
    --query start_issue_date=2026-04-01 --query end_issue_date=2026-04-30 --table
```

`freee_get.py` は OpenAPI スキーマ（後述）でパスとクエリを確かめるので、**先にスキーマを置いてください**。スキーマが無いと `--no-spec` を付けても動かず、「freee に届きません: FileNotFoundError」と表示して終了コード 1 で止まります（freee には何も送っていません）。

### 2. ジョブを dry_run する

```json
{
  "op": "bulk_create_deals",
  "company_id": 1000001,
  "note": "テスト登録",
  "items": [
    {"type": "expense", "issue_date": "2026-03-31", "partner_id": 7000001,
     "details": [{"account_item_id": 6000001, "tax_code": 21, "amount": 10000}]}
  ]
}
```

```bash
python3 scripts/freee_client.py run jobs/job.json
```

- dry_run は書き込みをしません。ただし検証のために GET を送ることがあります（認証が必要です）
- 確認表の最後に nonce（確認用の文字列）が出ます。ジョブの隣に `job.json.approved` が作られ、dry_run 時のジョブの指紋が記録されます

### 3. 確認表を確かめてから本実行する

```bash
python3 scripts/freee_client.py run jobs/job.json --confirm <nonce>
```

- dry_run の後でジョブの中身（`items`・`ids`・実行フラグなど。`note` と `lot_id` は除く）を変えると指紋が合わず、本実行は止まります。もう一度 dry_run からやり直してください
- 書き込みは監査ログに残ります。消込系などの op は、結果をジョブの隣の `job.json.result.json` にも保存します
- 実行後は `freee_get.py` で件数・金額を読み直して確かめてください

各 op（一括作成・明細の入替・ヘッダ更新・削除・自動登録ルール・日付ずらし・消込・消込の取消など）の書き方は [docs/cli.md](docs/cli.md) を見てください。

## OpenAPI スキーマの入手（同梱していません）

`freee_get.py` と一部のテストは、freee 公式の OpenAPI スキーマを次の場所から読みます。

```
reference/openapi/v2020_06_15/open-api-3/api-schema.json
```

公式リポジトリ [freee/freee-api-schema](https://github.com/freee/freee-api-schema) をこの場所に取得してください。

```bash
git clone --depth 1 https://github.com/freee/freee-api-schema.git reference/openapi
```

`reference/` は `.gitignore` 済みです。スキーマは更新されるので、ときどき取り直してください。

## テスト

テストは freee API に接続しません（クライアントを偽物に差し替えて動かします）。手元のローカル設定を読まないよう、`FREEE_LOCAL_CONFIG` に存在しないパスを渡して実行することをおすすめします。

```bash
export FREEE_LOCAL_CONFIG=/nonexistent/none.json
python3 scripts/test_freee_cli.py
python3 scripts/test_freee_get.py
python3 monitoring/scripts/test_pairs_to_reconcile_job.py
for f in tests/test_*.py; do python3 "$f" || echo "NG: $f"; done
```

- それぞれ終了コード 0 が合格です
- `scripts/test_freee_cli.py` と `scripts/test_freee_get.py` は OpenAPI スキーマが必要です。無いときは「SKIP（未実行）」と表示して終了コード 0 で終わります（合格ではありません）

## 月次チェック（monitoring/）

GET だけを使い、未処理の口座明細・未決済の取引などを事業所ごとに点検します。

```bash
python3 monitoring/scripts/build_config.py --dry   # 対象事業所の設定を作る前の確認（書き出さない）
python3 monitoring/scripts/build_config.py         # monitoring/config/companies.json を作る
python3 monitoring/scripts/run_check.py --dry      # 取得計画だけ表示（API を呼ばない）
python3 monitoring/scripts/run_check.py --company-id 1000001
python3 monitoring/scripts/build_dashboard.py      # monitoring/dashboard/index.html を作る（API は呼ばない）
```

- `build_config.py` は、ローカル設定の `monitoring.seed_company_id` の事業所で接続中の全事業所の一覧を取ります
- 取得データ・生成物（`monitoring/config/`・`data/`・`dashboard/`・`logs/`）は `.gitignore` 済みです

### 消込ジョブの作成

`run_check.py` が見つけた「口座明細と未決済取引の組」を、`reconcile_wallet_txns` のジョブ JSON に変換します。消込そのものは通常のジョブと同じく dry_run → `--confirm` で行います。

```bash
python3 monitoring/scripts/export_pairs.py
python3 monitoring/scripts/pairs_to_reconcile_job.py --company-id 1000001 --out jobs/reconcile.json
python3 scripts/freee_client.py run jobs/reconcile.json
```

## 安全のための作り

- 書き込みは dry_run → nonce → `--confirm` の順でしか実行できません。dry_run 後にジョブを書き換えると止まります
- `company_id` はジョブごとに必須です
- 登録した明細にはメモタグ「API登録」とロットID（管理番号）が付くので、後から一括で探したり取り消したりできます（[docs/cli.md](docs/cli.md)「ロットID」）
- 書き込みの API 呼び出しは監査ログ（JSON Lines）に記録されます
- 書き込みでエラーが出ても自動で再送しません（二重登録を防ぐため）

## サポート

個人の業務のために作った道具を、参考になればと公開しています。質問への回答・不具合の修正・機能追加は約束できません。freee の API 仕様の変更で動かなくなることがあります。

## ライセンス

[MIT](LICENSE)
