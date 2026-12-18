# AI エージェント向けの手引き

このリポジトリの道具は、AI のコーディングエージェント（Claude Code など）に freee会計の作業をさせ、人が確認表を見て承認する使い方を前提に作っています。エージェントはこのファイルを最初に読んでください。

## 役割の分担

- **エージェントがすること**: 読取、ジョブ JSON の作成、dry_run、確認表の提示、本実行後の読み直し
- **人がすること**: 確認表を見て承認する
- 会計データは人の責任で書き換えます。承認なしの書き込みはしないでください

## 守ること

1. **書き込みは `scripts/freee_client.py run <job.json>` だけで行う。** API を直接叩くスクリプトを新しく書かない（監査ログ・検証・二重登録の防止を通らなくなる）
2. **dry_run の確認表をそのまま人に見せ、はっきりした承認を得てから `--confirm <nonce>` を付ける。** 「登録して」と頼まれていても確認表は省かない。要約や件数だけで済ませない
3. **dry_run の後でジョブを変えたら、dry_run からやり直す。** nonce を使い回さない。指紋が合わずに止まったら、それは正しい動きなので回避しない
4. **`company_id` は毎回ジョブに書く。** 前の作業の事業所を引き継がない。複数の事業所を扱うときは、確認表の事業所名を人に確かめてもらう
5. **エラーが出たら止めて報告する。** 書き込みの再送はしない（途中まで登録されていることがある）。先に読取で実際の状態を確かめる
6. **本実行の後は `scripts/freee_get.py` で読み直し、件数と金額を確かめてから「完了」と言う。** 実行結果の表示だけで完了と報告しない
7. **読取は `scripts/freee_get.py --company-id <ID> <path>` を使う。** 一覧は既定で全件を取る。件数が想定と大きく違うときは、クエリの名前と型を疑う（freee の API は知らないクエリを黙って無視し、全件を返すことがある）
8. **認証ファイル（`~/.config/freee-mcp/config.json`・`tokens.json`）は読まない・表示しない・書き換えない。** 認証で止まったら人に知らせる
9. **科目・税区分・取引先の ID は推測しない。** 先にマスタを読取で取り、同じ種類の既存の取引を1件読んで形を合わせる

## 作業の流れ

```bash
# 1. 状態を読む
python3 scripts/freee_get.py --company-id 1000001 /api/1/deals \
    --query start_issue_date=2026-04-01 --query end_issue_date=2026-04-30 --table

# 2. ジョブ JSON を作り、dry_run する（書き込みはしない）
python3 scripts/freee_client.py run jobs/job.json

# 3. 確認表を人に見せ、承認を待つ

# 4. 承認されたら本実行する
python3 scripts/freee_client.py run jobs/job.json --confirm <nonce>

# 5. 読み直して確かめる
python3 scripts/freee_get.py --company-id 1000001 /api/1/deals --query ... --count
```

読取専用の op（`detect_tsukizure`・`find_lot`）は dry_run と `--confirm` が要りません。

## どこを読むか

| 知りたいこと | 読む場所 |
|---|---|
| op の一覧とジョブ JSON の書き方 | [docs/cli.md](docs/cli.md)「3. ジョブ仕様 JSON」 |
| 承認の仕組み（nonce・指紋） | [docs/cli.md](docs/cli.md)「2. 安全ゲート」 |
| 登録した分をまとめて取り消す | [docs/cli.md](docs/cli.md)「2-2. ロットID」 |
| 口座明細の消込 | [docs/cli.md](docs/cli.md)「reconcile_wallet_txns」と README「消込ジョブの作成」 |
| API の罠（黙って無視される項目など） | [docs/api_tips.md](docs/api_tips.md) |
| エンドポイントの正確な仕様 | `reference/openapi/`（README の手順で取得） |

`docs/cli.md` は長いので、使う op の節だけ読めば足ります。

## 自分の環境に合わせる

事業所ごとの決まり（事業所ID・部門・口座の運用・月次の手順）は、このファイルではなく、使う側のプロジェクトの指示ファイル（`CLAUDE.md` など）に書いてください。このファイルには、どの事業所でも変わらない約束だけを置いています。
