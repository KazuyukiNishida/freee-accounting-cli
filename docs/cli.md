# freee_client.py CLI（ジョブ実行の入口）

> **注意**: これは freee 株式会社とは関係のない**非公式ツール**です。freee会計のデータ（取引・振替伝票・口座明細・マスタ・自動登録ルール）を**書き換えます**。本実行（`--confirm`）の前に、dry_run が出す確認表を必ず自分の目で確かめてください。

一括書込みのたびに使い捨てのスクリプトを書くのをやめ、`scripts/freee_client.py` 1本で
freee会計への一括書込みを賄うための CLI。書込みの内容は**ジョブJSON（データ）**で渡す。

```bash
python3 scripts/freee_client.py run job.json                   # dry_run（確認表を出す）
python3 scripts/freee_client.py run job.json --confirm <nonce> # 本実行
```

検証: `scripts/test_freee_cli.py`（オフラインのモックテスト）

---

## 1. 思想

| 従来 | このCLI |
|---|---|
| FreeeClient を import するアドホックなスクリプトを毎回書く | `freee_client.py run job.json` |
| スクリプトごとに実行許可・レビューが要る | **実行するのは freee_client.py 1本だけ** |
| 使い捨てスクリプトが増え続ける | 増えるのは**データ(JSON)**だけ |
| 確認表を出すかどうかは書き手次第（出さない事故が起きる） | **dry_run → nonce → 確認の構造ゲートで強制** |

ルール（件数・バリデーション・partner_id の維持・監査ログ・「API登録」タグ）は `freee_client.py` に
一元実装し、全ジョブに自動で適用する。

## 2. 安全ゲート

1. `python3 scripts/freee_client.py run job.json`
   → **必ず dry_run**。全件の登録予定を表示し、`job.json.approved`（nonce＋ペイロード指紋）を生成する
2. 確認表を自分の目で確かめる（科目・税区分・金額・日付・取引先・件数）
3. `python3 scripts/freee_client.py run job.json --confirm <nonce>`
   → nonce が一致 **かつ** ペイロード指紋が一致したときだけ本実行。実行後に sidecar（`.approved`）を削除する（使い捨て）

ガード:
- sidecar 無しで `--confirm` → 拒否（dry_run 未実施）
- dry_run 後にジョブの中身（指紋の対象）を変えた → 指紋不一致で拒否（sidecar も消える＝再 dry_run が必要）
- nonce 不一致 → 拒否
- 未対応の op → 拒否
- dry_run で ✗（エラー）が出たジョブ → sidecar を作らない＝本実行できない

**ペイロード指紋に入るもの**:
`op` / `company_id` / `items` / `ids` / `get_kwargs` / `client_filter` / `date_rule` / `kind` /
実行フラグ（`keep_detail_ids` / `allow_bank_payments` / `skip_existing` / `stop_on_error` / `verify_get` / `force_create`）
- `ids` が指紋に入っているので、delete 系で dry_run 後に `ids` を差し替えて別のIDを消すことはできない
- 実行フラグも指紋に入っているので、承認後にフラグを後付けしてブロックを外す（例: `allow_bank_payments`）ことはできない
- `allow_exempt_mismatch` と `no_api_tag` は、**ジョブにキーがあるときだけ**指紋に入る（キーの無いジョブの指紋は変わらない）
- 指紋の対象外は `note`（付帯情報）・`lot_id`（実行インスタンス識別子。2-2 節）・`wait_seconds`（`apply_user_matchers` の待ち時間。書く内容を変えない）

→ 「確認表を出さずに本番書込み」がコードの構造上できない。

**例外: 読取り専用 op（`_READONLY_OPS`）はこのゲートを通さない**
- 対象: `detect_tsukizure` / `find_lot`（今後追加する検出系も同様）
- 条件: **内部で POST/PUT/DELETE を一切呼ばない**（テストが回帰で確認）
- 理由: ゲートは「確認表に出した内容 == 実際に書き込む内容」を担保する仕組みで、
  書込みが無い op には守る対象が無い。sidecar を作ると ①検出結果を見るだけで `.approved` が
  生まれて承認済みの書込みジョブと混ざる ②2回 run しないと結果が出ない、という害だけが残る
- 挙動: 指紋も sidecar も作らず1回の run で完結。`--confirm` を付けても無視して実行。
  書込み op のゲートは一切変わらない

## 2-2. ロットID（管理番号）— 実行単位の追跡・取消

一括登録したレコードに「どの実行分か」を残す。**一括登録した数十件が誤りと判明したとき、その分だけを狙って取り消せる**ようにするための識別子。

**形式**: `L{YYYYMMDD}-{nonce}` 例 `L20260729-3f9a1b2c`
承認ゲートの nonce をそのまま流用する＝**承認1回とレコード群が1対1**で対応する。

| 対象 op | 付与先 |
|---|---|
| `bulk_create_deals` | `ref_number`（freee Web UI の取引検索「管理番号」で引ける）。**既に値が入っている item は上書きしない** |
| `bulk_create_journals` | `ref_number`（deal と同じ規則・既存値は上書きしない） |
| `bulk_create_wallet_txns` / `bulk_create_transfers` | 対象外（付与先フィールドが無い。採番もしない） |
| `reconcile_wallet_txns` | 差額取引 `adjustment_deal.ref`（管理番号）。**差額取引が1件でもあるジョブだけ**採番（差額なしの消込は新レコードを作らない）。監査ログ bulk_lot は `kind=deal`＝`find_lot kind=deal` で引ける |
| `reset_wallet_txns` | 対象外（採番しない） |
| `create_deal_from_wallet_txns` | 明細から作る取引の `ref`（管理番号）。**常に**採番（必ず新しい取引を作る）。既に `ref` がある item は上書きしない。監査ログ bulk_lot は `kind=deal` |
| `apply_user_matchers` / `ignore_wallet_txns` | 対象外（apply が作る取引はルール側の内容で、管理番号を載せる口が無い） |
| `create_transfer_from_wallet_txns` | 対象外（振替に管理番号が無い。job 直下の `lot_id` は rc=2）。作った振替の ID は `<job>.result.json` と監査ログ `event=created_ids`（`kind=transfer`）に残す |
| `bulk_update_masters` | **常に**採番するが、マスタには載せる欄が無い。監査ログ bulk_lot 行（`op=bulk_update_masters`・`kind=items` 等・`changes` に旧値と新値）と `<job>.result.json` に残す。`find_lot` では引けない＝取消は result.json の `undo_job`（§3） |

- 古いバージョンでは振替伝票（MJ）のロットIDを `details[].description` の末尾に ` [L2026....]` として追記していた。
  その形式の MJ ロットも下記 `find_lot` が自動でフォールバックして拾う
- ロットID（`L{YYYYMMDD}-{nonce8}`＝18文字）は管理番号の上限20文字に収まる。item 側で管理番号を指定した場合はそちらが優先＝
  その item にはロットIDが載らない（監査ログの ids には載る）
- **振替伝票（MJ）の同日連番**: freee は振替伝票の「**日付 × 伝票番号（ref_number）**」を一意として扱い、
  同じ組み合わせの2本目を 400「日付 … と伝票番号 … の組み合わせが同じ伝票がすでに存在します。」で拒否する
  （deal の管理番号にこの制約は無い。同じ日付の MJ を複数本まとめて登録すると2本目以降が落ちる＝実測）。そこで `bulk_create_journals` だけ、
  **同じ issue_date の2本目以降にロットIDの末尾へ2文字の36進連番**を付ける:
  1本目 `L20261104-abcd1234`／2本目 `L20261104-abcd123401`／3本目 `…02`… `…zz`（20文字ちょうど）。
  日付が変われば数え直し。同日 1,296本（1本目＋01〜zz）を超えたら dry_run で ✗（ジョブを分ける）。
  手書きの ref_number がある item は連番も付けない（数えない）。deal・reconcile・create_deal は連番なし
- `bulk_create_journals` の dry_run は **同一ジョブ内の「issue_date × ref_number（付与後の値）」の重複を ✗**（手書き同士・
  手書きとロットIDの衝突も）。手書き ref の item だけ、`GET /manual_journals?start_issue_date=end_issue_date=その日&ref_number=<ref>`
  （前方一致の絞込）で freee 側の同日・同番号の既存伝票を引き、**完全一致があれば ✗**（id を表示）。取得失敗は警告のみ。
  dry_run の各行末尾に付与後の `ref_number=…` を出す

- ロットIDは dry_run 時点で確定し、確認表と sidecar に出る。**本実行は sidecar の値を使う**＝確認表に出したIDと実際に登録されるIDが必ず一致
- `--lot-id <ID>` で明示指定も可（既存ロットへの追加投入・再実行時）。本実行で承認時と違うIDを渡すと中止
- job.json に `"lot_id": "..."` を書いてもよい（優先順: `--lot-id` > `job.lot_id` > 自動採番）
- **ロットIDはペイロード指紋に含まない**（含めると `--lot-id` の有無で指紋がズレて確認ゲートが誤発火する。指紋＝「何を登録するか」、ロットID＝「どの承認1回か」で層が違う）
- 本実行の完了時に **監査ログ `logs/audit_YYYY-MM.jsonl` へロット単位で1行**追記される（明細ごとには出ない。保存先はローカル設定 `audit_log_dir` で変えられる）:
  ```json
  {"ts":"...","source":"freee_client","event":"bulk_lot","lot_id":"L20260729-3f9a1b2c",
   "kind":"deal","company_id":1000001,"count":42,"ids":[...],"total_amount":123456,"job":"..."}
  ```

### 取消手順（ロット単位）
1. **正本＝監査ログ**: `logs/audit_YYYY-MM.jsonl` の `event=bulk_lot` 行（`lot_id` で引く）の `ids` / `kind` / `count`。
   item 側で管理番号を指定していた分も含め、**登録できたIDが漏れなく載る**のはここだけ
2. **freee 側で引く＝`find_lot`（読取り専用 op・GETのみ・確認ゲートなし）**:
   ```json
   {"op": "find_lot", "company_id": 1000001, "lot_id": "L20260729-3f9a1b2c", "kind": "journal",
    "start_issue_date": "2026-04-01", "end_issue_date": "2027-03-31"}
   ```
   - `kind`（必須）: `journal` / `deal`（監査ログ bulk_lot 行の `kind`）。`start_issue_date` / `end_issue_date` は任意
     （ロットIDの日付は**登録日**で発生日ではない＝既定は全期間。件数が多い事業所は発生日で絞ると GET が減る）
   - **journal**: ① `GET /manual_journals?ref_number=<lot_id>`（管理番号の**前方一致**）
     → 管理番号が **lot_id そのもの、または lot_id＋2文字の36進連番（`01`〜`zz`）**のものだけ採用
     （ロットIDは固定長18文字＝「先頭が lot_id・残りがちょうど連番2文字」で判定。別ロット・手書き番号は拾わない）
     ② **0件なら旧方式に自動フォールバック**＝一覧を走査して備考に `[lot_id]` を含む MJ を拾う。どちらで見つけたかを表示する
   - **deal**: `GET /deals` に管理番号の絞込は無い → 一覧を取って `ref_number` 完全一致で絞る
   - 出力: 見つけたレコード（id・発生日・金額）と、そのまま使える取消ジョブの例
     `{"op": "bulk_delete_manual_journals", "company_id": …, "ids": [...]}`。**件数を監査ログの count と照合**してから使う
   - 未知キー・`kind` 不正・`lot_id` 欠落は rc=2（綴り違いを黙って全期間走査しない）
3. 見つけた `ids` で `bulk_delete_manual_journals` / `bulk_delete_deals` のジョブを作り、通常どおり dry_run → 確認 → `--confirm`
4. **人が画面から追う**: freee Web UI の取引検索・振替伝票の「管理番号」欄にロットIDを入力

（`client_filter` の `{"field":"ref_number","op":"contains",…}` は `shift_issue_date` 等の filter 用で、
`bulk_delete_*` は `ids` しか受け付けない。取消は上記 1〜3 で行う）

## 3. ジョブ仕様 JSON

### bulk_create_deals / bulk_create_journals / bulk_create_wallet_txns
```json
{
  "op": "bulk_create_deals",
  "company_id": 1000001,
  "note": "決算整理 未登録分",
  "stop_on_error": false,
  "items": [
    {"type":"expense","issue_date":"2026-03-31",
     "details":[{"account_item_id":6000001,"tax_code":21,"amount":50000}],
     "partner_id":7000001}
  ]
}
```
- `items` は freee API の deal/journal/wallet_txn の body そのまま
- company_id・「API登録」タグは自動付与。validate_before_post（事前バリデーション）も自動
- **ロットID（管理番号）が自動採番される** → 2-2 節
- **journal の item にも管理番号 `ref_number` を書ける**（`manualJournalCreateParams.ref_number`・
  maxLength 20。20文字超は deal と同じく dry_run で error）。書いた item にはロットIDが載らない
- journal は**同日2本目以降のロットIDに連番**が付く・同一ジョブ内／freee 既存との「日付×管理番号」重複は dry_run で ✗
  （2-2 節）。確認表: `[2/4] DRY-RUN journal 2026-07-31 amount=10,000 ref_number=L20261112-abcd123401`

#### dry_run の表示（deal は2行目に貸借合計・1行目末尾に type）

```
  [1/2] DRY-RUN deal 2026-07-01 amount=100,000 type=expense
        借方 150,000 / 貸方 50,000 / 差引 100,000 （3明細）
  [2/2] DRY-RUN deal 2026-02-27 amount=50,000 type=income
        貸方（収益側） 50,000 / 借方 0 / 差引 50,000 （1明細）
```

- **deal の POST は `entry_side` を使わず、貸借を `amount` の符号で表す**。符号の意味は deal の
  type に対する「通常側／反対側」:
  - **expense**: 正値＝借方（費用側）/ 負値＝貸方 → `借方 <正値合計> / 貸方 <負値の絶対値合計>`
  - **income**: 正値＝貸方（収益側）/ 負値＝借方（源泉差引等）→ `貸方（収益側） <正値合計> / 借方 <負値の絶対値合計>`
  - 差引＝正値合計−負値合計（符号付き）＝ deal の amount
  - `amount`（＝差引）だけでは「反対側の行がちゃんと入っているか」が確認表に出ないため、2行目で貸借を分けて出す
- **1行目の先頭 `DRY-RUN deal <date> amount=<n>` の並びは変えない**（type は末尾に足しただけ）。
  dry_run 出力を正規表現 `DRY-RUN deal (\d{4}-\d{2}-\d{2}) amount=([\d,]+)` でパースする利用側スクリプトがありうるため、表示を変えるときはこの互換を崩さないこと
- **GET 応答は `amount` が常に正値で、貸借は `entry_side`** ＝ POST と逆。検証スクリプトを
  書くときは GET 側を `entry_side` で判定すること（ここを取り違えると、正しく登録された deal を「全行借方」と誤読する）
- journal / wallet_txn / transfer の表示はこの2行目を持たない（deal のみ）

#### `allow_bank_payments`（bank_account × payments の opt-in 解除）

`bulk_create_deals` **専用**の job 直下フラグ（他の bulk_create_* には存在しない）。

```json
{"op": "bulk_create_deals", "company_id": 1000001,
 "allow_bank_payments": true,
 "note": "消込待ち明細を削除済み。deals+payments で登録し直す",
 "items": [{"type":"expense","issue_date":"2026-06-01",
            "details":[{"account_item_id":6000001,"tax_code":136,"amount":10000}],
            "payments":[{"date":"2026-06-01","from_walletable_type":"bank_account",
                         "from_walletable_id":4000001,"amount":10000}]}]}
```

- **既定（フラグ無し）は全件ブロック**。銀行明細が取り込まれている口座に payments 付きで POST すると、既存の **status=1（消込待ち）明細が孤児として残ったまま** status=2 明細が新たに生成され、自動経理ルールが後日その孤児を再登録して**本当の二重計上**になる。この既定は妥当なので外さない
- `true` にできるのは **対象口座の status=1 明細を先に削除（`bulk_delete_wallet_txns`）してある場合だけ**。この事前確認は**利用者の責任**（CLI は自動チェックしない。理由は下記）
- `true` のとき dry_run 確認表の冒頭に赤字警告を出す:
  `⚠ bank_account payments を明示許可（opt-in）: 対象口座の消込待ち明細(status=1)が残っていないことを事前確認すること（残存があると孤児化＝二重計上リスク）`
- **status=1 件数の自動表示はしない**。`GET /wallet_txns` に status クエリが無く全件スキャンが必要で dry_run が重くなりすぎるため、警告文で代替する
- フラグは**ペイロード指紋に含まれる**＝dry_run 後に後付けしてブロックを外すことはできない
- 既存の消込待ち明細（status=1）と既存の未決済 deal を紐づける＝**消込**は
  `POST /wallet_txns/{id}/reconcile` で行う → op `reconcile_wallet_txns`（下記）。payments 付き deal 作成と違い
  **明細は増えない**（二重明細にならない）。このフラグで payments を付けるのは「明細を消してから作り直す」ときだけ

#### dry_run で止める「本実行で400」型の検証

dry_run は ✓ なのに本実行で freee が400を返し、承認のやり直しになる2つの型を validate（dry_run）で止める。
対象 op: `bulk_create_deals` / `bulk_update_deals`（既存 deal と**マージした後**の値で判定）/
`edit_deal_details`・`edit_deal_details_inplace`（item で上書きした後の値で判定）。
管理番号の20文字検証は MJ（`bulk_create_journals` / `edit_manual_journal_details`）にも適用
（MJ は job の `ref` を見ない＝`ref_number` のみ）。

| 検証 | エラー文（例） | 回避 |
|---|---|---|
| 管理番号 `ref_number`（job で `ref` と書いた場合も）が **20文字超**（全角も1文字・NFCで数える） | `ref_number（管理番号）が 25文字: '…'。freee は20文字以内…` | 説明は備考 `description` へ。ロットID（18文字）は ref が空のときだけ付くので超えない |
| **決済期日 `due_date` < 発生日 `issue_date`** | `決済期日 2026-09-18 が発生日 2026-09-25 より前（freee は400で拒否）。先払い（出金日が発生日より前）なら due_date を外す` | 先払い（支給日前の前倒し振込等）は due_date を付けない |

- `bulk_update_deals` は「既存 issue_date × 新 due_date」「新 issue_date × 既存 due_date」のどちらでも検出する
  （issue_date と due_date を同じ item で同時に直せば通る）

#### インボイス経過措置の税区分チェックと `allow_exempt_mismatch`（税額に直結）

免税事業者等からの課税仕入れの控除割合は**課税仕入れの日**で決まる。
validate が明細の `tax_code` の割合（控80/控70/控50/控30）と `issue_date` の期間を突合し、**合わなければ error**:

| 期間（`_EXEMPT_RATE_PERIODS`） | 正しい割合 |
|---|---|
| 2023-10-01〜2026-09-30 | 控80 |
| 2026-10-01〜2028-09-30 | 控70 |
| 2028-10-01〜2030-09-30 | 控50 |
| 2030-10-01〜2031-09-30 | 控30 |
| 上記の期間外（開始前・2031-10-01 以後） | 経過措置コードは使えない（error） |

- エラー文は正しいコードを提示する: `details[0]: issue_date 2026-10-01 の経過措置は控70。tax_code 189（控80）→ 対応コード 234（同じ区分の控70）を使う`
- **両方向とも error**（10月以後の控80の入れ忘れも、9月以前に控70を使うのも誤り）
- 対象 op: `bulk_create_deals` / `bulk_create_journals` / `edit_deal_details` / `edit_deal_details_inplace` /
  `bulk_update_deals`（**発生日を動かすと既存明細の控NNも再判定**）/ `edit_manual_journal_details` /
  `bulk_create_user_matchers` / `update_user_matchers`（下記「3op 共通の注意」）・
  `reconcile_wallet_txns` の差額取引・`create_deal_from_wallet_txns`
- コード→割合は **静的表**（`_EXEMPT_CODE_TABLE`。183〜230=控80/控50の交互・231〜254=控70・255〜278=控30。
  税区分コードは全事業所共通）を一次とし、`load_context(["taxes"])` を呼んだ後は API の `name`（`*_exempt_NN`）で上書きする
  （将来番号が増えても name から追従）。validate の中で API は叩かない
- 割合の境界日を直すときは `freee_client.py` 冒頭の `_EXEMPT_RATE_PERIODS` だけを書き換える
- **`shift_issue_date`（`patch_deals`）は検証しない**（validate を通らない op。日付ずらしは計上日と課税仕入日が
  ずれる典型＝機械的に error にすると誤検知になる）。9月→10月へずらすときは控NNを目視確認する

job 直下の **`"allow_exempt_mismatch": true`** で error を赤字表示だけにできる（opt-in。**計上日と課税仕入日が違う
正当な例外**用。例: 9月の課税仕入れを10月に計上する月ズレ補正）。

```json
{"op": "bulk_create_deals", "company_id": 1000001,
 "allow_exempt_mismatch": true,
 "note": "9/28 仕入（課税仕入日=9月・控80）を10月計上。仕入日は納品書で確認済み",
 "items": [{"type": "expense", "issue_date": "2026-10-01",
            "details": [{"account_item_id": 6000001, "tax_code": 189, "amount": 10000}]}]}
```
- `true` のとき確認表の冒頭に赤字で `⚠ 経過措置の割合不一致を明示許可（allow_exempt_mismatch）…`、
  各行に `⚠ 経過措置の割合不一致を allow_exempt_mismatch で許容: …（正しいコード）` を出す
- 経過措置以外のエラー（due_date・ref 文字数等）は opt-in でも消えない
- ペイロード指紋に入る＝dry_run でエラーを見た後に後付けして承認済み nonce で通すことはできない

### bulk_create_transfers（口座間の資金移動）

**新形式（推奨）＝振替先を `to_walletables[]` で指定**（1つの振替元から最大50口座へ）:
```json
{
  "op": "bulk_create_transfers",
  "company_id": 1000001,
  "note": "資金移動用口座→各拠点の小口へ",
  "items": [
    {"date": "2026-10-27",
     "from_walletable_type": "wallet", "from_walletable_id": 4000001,
     "to_walletables": [
       {"type": "wallet", "id": 4000002, "amount": 30000, "description": "A拠点 小口"},
       {"type": "wallet", "id": 4000003, "amount": 20000, "description": "B拠点 小口"}
     ]}
  ]
}
```
**旧形式（単一振替先・freee 側で deprecated だが当面そのまま通る）**:
```json
{"date": "2026-06-22", "amount": 100000,
 "from_walletable_type": "wallet", "from_walletable_id": 4000001,
 "to_walletable_type": "wallet", "to_walletable_id": 4000004, "description": "本店→現金"}
```
- `items` は freee API の transfer body（`transferParams`）そのまま。**必須は `date` / `from_walletable_type` /
  `from_walletable_id`**（company_id は CLI が自動付与）＋振替先（新形式 or 旧形式のどちらか）
- **新形式の行のキーは `type` / `id` / `amount`（必須）＋任意 `description` / `partner_id` / `section_id` / `item_id` /
  `tag_ids` / `segment_1〜3_tag_id`**。`walletable_type` / `walletable_id` ではない（書くと「未知のキー」で error）
- 旧形式の `amount` / `to_walletable_type` / `to_walletable_id` / `description` は freee が deprecated
  （「将来廃止予定」・時期未発表）としている。**新形式と同時に書くと error**（freee の仕様。備考は各行の `description` へ）
- validate（dry_run）が見るもの: date 書式・振替元の必須と区分・新形式は行数1〜50・各行の type/id/amount（amount は
  正の整数）・**同じ振替先口座の重複行**・振替元と同じ口座の行。旧形式は amount 正整数・from≠to
- walletable_type / 各行の type は `bank_account` / `credit_card` / `wallet` のいずれか（validate で弾く）
- 「API登録」タグは付与しない（details が無い。スキーマには `from_tag_ids`・各行 `tag_ids` があるが未対応）
- **同期口座ブロック**: 振替元・振替先（旧形式の to_walletable_type、**新形式は各行の
  `type`**）に `bank_account` / `credit_card` が含まれると validate がエラーで止める。同期口座が絡む資金移動を API で先に登録すると、後から取り込まれる銀行明細が孤児化するため（正しくは明細側から登録する＝`create_transfer_from_wallet_txns` や自動登録ルール）。**非同期の銀行/カード口座と確認済みの場合のみ** item に `"allow_sync_walletable": true` を付けて解除（item 単位で振替元・全行に効く。このフィールドは POST 前に自動除去される）
- dry_run の表示:
  - 新形式: `DRY-RUN transfer 2026-10-27 amount=50,000 wallet:4000001 → [wallet:4000002=30,000, wallet:4000003=20,000]`
    （amount は行の合計。振替先を全行列挙）
  - 旧形式: `DRY-RUN transfer <date> amount=… <from> → <to>`
- 監査ログの要約に新形式は `to_walletables_count` / `to_walletables_total` が残る

### bulk_create_masters（品目/取引先/メモタグ/部門の一括新規作成）
```json
{
  "op": "bulk_create_masters",
  "company_id": 1000001,
  "kind": "items",
  "note": "案件別品目の新規作成",
  "skip_existing": true,
  "stop_on_error": false,
  "items": [{"name": "業務委託"}, "文字列も可(nameに正規化)"]
}
```
- `kind`: `items` / `partners` / `tags` / `sections` のいずれか（それ以外は rc=2）
- `items`: dict のリスト（`name` 必須）。文字列を渡すと `{"name": 文字列}` に正規化
- **name は NFC 正規化してから POST**（macOS 由来の NFD（濁点分離）が混じると、見た目が同じ重複マスタが作られるため）
- `skip_existing`（既定 true）: 実行前に対象マスタ一覧を全件 GET し、NFC 正規化した既存 name と照合。同名が既存なら **POST せずスキップ**（`スキップ(既存) name=… id=…` 表示、失敗扱いにしない）
- company_id 自動付与・POST は監査ログに自動記録
- dry_run は各 item を `DRY-RUN POST <kind> name=… （新規 / 既存id=…）` で表示。確認ゲートは他 op と同じ

#### 類似名ガード（包含関係）と `force_create`

`partners` / `items` では、完全一致でなくても **NFC 正規化後に「新規 name ⊂ 既存 name」または
「既存 name ⊂ 新規 name」** の既存マスタがあれば **1件も作成せずエラー停止**する（rc=1）。

```
  ⚠ 類似名の既存partnersあり — 1件。作成を中止しました（1件も登録していません）
  [1/1] ✗ name=株式会社サンプル商事 は既存と包含関係にあります
        既存候補: id=7000001 name=サンプル商事
  → 既存マスタを使う（作成不要）か、名称を見直すこと。
    意図的に別マスタとして作る場合のみ job直下に "force_create": true （指紋が変わるため再dry_runが必要）
```

- 防ぎたいのは、既存の取引先「サンプル商事」があるのに「株式会社サンプル商事」を新規作成し、付け替え・削除の二度手間になる型。
  `skip_existing` は**完全一致のみ**で、部分一致は素通りする
- **対象は partners / items のみ**。`tags` / `sections` は「本店」「4月」等の短い共通語が多く包含が
  日常的に起きるため対象外（誤検知が多いと警告全体が読まれなくなる）
- 比較は**2文字以上**の name 同士のみ（1文字は何にでも包含されるため除外）
- 既存候補は **id・name を最大5件**提示（超過分は「他 N件（計M件）」）。戻り値の `similar` には全件入る
- **完全一致は従来どおり skip**（エラーではない）。`skip_existing: false` のときの同名作成もブロックしない
- **dry_run でも止まる**＝承認前に潰せる。止まった dry_run は sidecar（承認 nonce）を発行しないので、
  そのまま `--confirm` することはできない
- 解除は job 直下 `"force_create": true`（kind を問わず job 単位で全 item に適用）。このフラグは
  **ペイロード指紋に含まれる**＝dry_run で類似名エラーを見てから後付けして承認を通すことはできない
- 既存一覧の GET に失敗したときは警告のみで作成に進む（ガードはスキップ）

### bulk_update_masters（品目/メモタグ/部門の名称・ショートカットを一括更新）

`PUT /api/1/items/{id}`（`tags` / `sections` も同じ形）。**既存マスタ**の名称（と shortcut1・shortcut2・code）を id 指定で書き換える。
新規作成は上の `bulk_create_masters`。
```json
{
  "op": "bulk_update_masters",
  "company_id": 1000001,
  "kind": "items",
  "note": "定期預金の品目名に名義を入れる",
  "stop_on_error": false,
  "items": [
    {"id": 8100001, "name": "定期預金A（代表者名義）", "old_name": "定期預金A"},
    {"id": 8100002, "shortcut1": "ﾃｲｷB"}
  ]
}
```
- `kind`: `items` / `tags` / `sections`。**`partners` は未対応（rc=2）**＝`PUT /partners/{id}` は OpenAPI が「PATCH 相当」と書きつつ
  `country_code`・`transfer_fee_handling_side` に「指定しない場合は JP / payer になります」とあり、省略時の挙動が実測なしでは決められない
  （取引先の振込設定を黙って書き換える恐れ）
- job 直下の有効キー: `op` / `company_id` / `note` / `kind` / `items` / `stop_on_error` / `lot_id`。**未知キーは rc=2**（`no_api_tag` も不可）
- `items` の各要素（**未知キーは ✗**。`_old_name` のようなメモ用キーも通らない）:

  | キー | 必須 | 内容 |
  |---|---|---|
  | `id` | ○ | 更新するマスタの ID（正の整数。ジョブ内で重複不可） |
  | `name` | | 新しい名称。NFC 正規化して送る。30文字以内・前後の空白は ✗ |
  | `old_name` | | **照合用の旧名（任意・付けることを勧める）**。freee 上の現在名と違えば ✗＝ID の取り違えを dry_run で止める |
  | `shortcut1` / `shortcut2` | | 20文字以内 |
  | `code` | | items・sections のみ。20文字以内・半角英数字とハイフン・アンダースコア。コードを使う設定の事業所だけ（下記） |
  | `long_name` | | sections のみ。255文字以内 |

  `name` と任意項目のどれも無い item は ✗。**値を空（未設定）に戻す指定はできない**（null・空文字は ✗。Web UI で行う）
- **指定の無い項目は既存値を引き継ぐ**: freee の PUT は shortcut1・shortcut2・code を**省略すると null に更新する**（OpenAPI 明記）。
  op が各 id を `GET /api/1/<kind>/{id}` で読み、ジョブに無い項目は既存値を付け直して送る（既存が未設定なら送らない）。
  sections の long_name・parent_id は省略すれば freee 側で維持される＝op は触らない
- **同名は dry_run で止まる**: 新しい名称が ① 別 id の既存マスタ（全件 GET・NFC で比較）② 同じジョブの別 item と同じなら ✗。
  相手もこのジョブで改名する「玉突き」（A→B と B→C）は未対応＝ジョブを2本に分けて順に流す。
  包含関係（類似名）は止めない（既存マスタの改名であり、重複マスタを新設しないため）。
  **既存一覧の GET に失敗したら中止**する（create と違い素通りさせない）
- **既に新しい値になっている item は `スキップ(変更なし)`**（失敗扱いにしない＝途中で止まったジョブをそのまま流し直せる）
- 現在名が NFD（濁点分離）で、同じ表記の NFC を `name` に指定した場合は「変更あり」として送る（NFD 混入の是正に使える。確認表に
  「見た目は同じ・NFD → NFC の正規化」と出る）。同じ表記の NFC が別 id に既にあるときは同名で ✗（重複マスタの統合は改名ではできない）
- `code` を指定したのに GET の応答に `code` キーが無い事業所（コードを使わない設定）は ✗（送っても保存されないため、送る前に止める）
- `tags` の「API登録」は改名できない（✗。CLI がこのタグを名前で探すため）
- dry_run の確認表（1件でも ✗ があれば sidecar を出さない＝`--confirm` できない）:
  ```
  [bulk_update_masters items] 2件 / company_id=1000001 / dry_run=True
    ※ ジョブに指定の無い shortcut1/shortcut2/code は PUT で省略すると null になるため、既存値（null 以外）を付け直して送る
    [1/2] DRY-RUN PUT items id=8100001  name: 定期預金A → 定期預金A（代表者名義）
            引継ぎ: shortcut1='ﾃｲｷA'
    [2/2] DRY-RUN PUT items id=8100002  name: 定期預金B（変更なし）
            変更: shortcut1 None → 'ﾃｲｷB'
    → 結果: ✓0 ✗0 skip=0 dry-run=2
  ```
- 本実行: 全 item を検査し直し、**1件でも ✗ なら1件も PUT しない**（dry_run 後に freee 側が変わったとき）。
  PUT 後はレスポンスの値が送った値と一致するかを見る（違えば ✗）。400 / 404 / 409 は本文を出して次へ（`stop_on_error` で停止）、
  401 / 403 / 429 / 5xx・通信断は全体停止（リトライしない）。途中で止めたときは残り件数を出す
- **ロットIDと取消**: マスタにはロットIDを載せる欄が無い。代わりに ① 監査ログの `event=bulk_lot` 行
  （`op=bulk_update_masters`・`kind`・`ids`・`changes`＝id ごとの旧値と新値）② `<job>.result.json`（1件ごとの before / after）に残す。
  **取消は result.json の最新 run の `undo_job`** をジョブファイルにして通常どおり dry_run → 確認 → `--confirm`
  （旧名へ戻す items が入っている。`old_name` に新名が入るので、取消の前に誰かが改名していれば止まる）。
  空だった shortcut・code に新しく値を入れた分は op で空に戻せない＝`undo_manual` に列挙される
  （Web UI で消す。戻せる変更が1つも無ければ `undo_job` は null）。
  送信後の照合で ✗ になった item も書き換わってはいるので `undo_job` と監査ログ（`unverified_ids`）に載る。`find_lot` はマスタを引けない
- 実測状況: dry_run は実データで確認済み（品目の改名、改名済みは全件スキップ）。`PUT /api/1/items/{id}` に `{company_id, name}` で改名できることは別途実測済み。
  **op 経由の本実行（PUT）・既存 shortcut / code の引継ぎ・tags・sections は未実測**（OpenAPI 準拠・モックテストのみ）
  ＝初めて使う kind や、shortcut・code が入っているマスタは **1件のジョブで確かめてから**本数を増やす

### 既存の編集系で「API登録」タグを付けない — `no_api_tag`

既存の取引・振替伝票を PUT する op は、既定で全明細に「API登録」タグを足す（`_inject_api_tag`）。手入力の明細の備考だけを
直す場合などにメモタグ欄が新たに埋まって困るとき（提出済みの元帳と一致させる等）は、job 直下に **`"no_api_tag": true`**。
- 有効な op: `edit_deal_details` / `edit_deal_details_inplace` / `bulk_update_deals` / `edit_manual_journal_details` /
  `shift_issue_date`（`_inject_api_tag` を通る PUT 経路の全部）。既存の `tag_ids` はそのまま再送＝タグは増えも減りもしない
- **新規作成系（`bulk_create_*`・`reconcile_wallet_txns` の差額取引・`create_deal_from_wallet_txns`）とその他の op で `true` は rc=2**
  （API で作ったものには目印のタグを必ず付ける）。`false` の明示はどの op でも可。bool 以外は rc=2
- dry_run・本実行とも冒頭に `API登録タグ: 付与しない（no_api_tag）` を1行出す。指紋に入る（キーがあるときだけ）

### edit_deal_details（既存 deal の明細を総入替）
```json
{
  "op": "edit_deal_details",
  "company_id": 1000001,
  "note": "手入力分の科目修正",
  "items": [
    {"deal_id": 2000001,
     "details": [
       {"account_item_id": 6000001, "tax_code": 2, "amount": 100000, "entry_side": "debit"},
       {"account_item_id": 6000002, "tax_code": 2, "amount": 50000,  "entry_side": "debit"}
     ]},
    {"deal_id": 2000002,
     "partner_id": 7000001,
     "details": [{"account_item_id": 6000002, "tax_code": 2, "amount": 10000, "entry_side": "debit"}]}
  ]
}
```
- 各 deal を **GET→merge→PUT** で安全に更新（partner_id・issue_date・type を継承）
- `payments` は送信対象から除外（PUT で payments を送ると既存の決済を上書きし、銀行同期を壊すため）
- 読取専用フィールド（id/company_id/txn_number/amount/due_amount/type/ref_number/status/created_at/updated_at/...）は自動除去
- 各 detail から古い `id` を自動除去（`keep_detail_ids` で変更可・下記）
- 「API登録」タグ自動付与・validate_before_post 自動
- **明細は validate の後に dealUpdateParams.details のキーだけに絞る**: `*_id` があれば `*_code` を落とし、
  `entry_side`・`*_code`・`partner_name` 等の PUT に無いキーを落とす（GET 応答をコピーして作った明細でも送れる）。
  **金額・vat は変換しない**（符号付きで渡す約束のまま＝二重変換しない。`entry_side:"credit"`＋正値は validate が止める）。
  **`*_code` だけの指定（対応する `*_id` なし）は error**（dealUpdateParams に `*_code` は無い＝ID で指定する）
- 本実行後 `GET /deals/{id}` で **details_count と Σ(符号付き) を verify**。不一致は警告（success=True, verified=False）
- **Σ表示は両側とも符号付き合計**: `Σ(符号付き): 100,000→100,000 [不変]`。GET 応答由来の側を `entry_side`×`type` から符号復元してから比較・表示する（`expense`×`credit`行 / `income`×`debit`行 が負値）。金額が動くときだけ `[差分 +2,000]` のように差分を出す
  - 符号を無視した単純合計（借方+貸方）と符号付き合計を並べると、複合仕訳では毎回「金額が半減した」ように見えて正常ケースでも ⚠ が出続け、本当の異常を見逃す。そのため両側を符号付きにそろえている
  - **verify の合否判定も符号付き同士の比較**＝正常ケースで ⚠ は出ない。⚠ が出たら本物の不整合
  - 送信側 `details` は利用者が書いた符号付き（負値規約）なので**変換しない**。変換対象は GET 応答由来の側だけ
- 上書きしたい項目（`partner_id`/`issue_date`/`due_date`/`ref_number`/`receipt_ids`）は item 内に明示記述（既定は既存値を継承）
- **証憑（receipt_ids）を自動継承**: GET 応答の `receipts`（オブジェクト配列）は dealUpdateParams に無く、
  PUT の正規プロパティは `receipt_ids`（integer 配列）。そのままだと証憑が外れるため、
  既存 `receipts` の id を `receipt_ids` に変換して自動継承する（item 側で `receipt_ids` 明示があれば優先）
- job 直下の `"keep_detail_ids": true`（既定 false）で **details[].id を保持し既存行を in-place 更新**する。
  OpenAPI: id 指定=既存行更新 / 無指定=新規追加 / details に含まれない既存行=削除。
  渡す details が GET 結果由来の正しい id を持つ場合のみ true にすること。
  一部フィールドだけ直したいなら次の `edit_deal_details_inplace` を使う方が安全

### edit_deal_details_inplace（既存 deal の明細を差分指定で in-place 編集）
```json
{
  "op": "edit_deal_details_inplace",
  "company_id": 1000001,
  "note": "税区分の是正（課対仕入10%→非課税）",
  "items": [
    {"deal_id": 2000001,
     "changes": {
       "9000001": {"tax_code": 138},
       "9000002": {"section_id": 12, "item_id": 77}
     }},
    {"deal_id": 2000003,
     "changes": {"9000003": {"description": "決済手数料（非課税）"}}}
  ]
}
```
- 用途: **税区分の是正・部門/品目の付替など「既存明細の一部フィールドだけ直す」**ケース。
  明細全量を書き直す `edit_deal_details` と違い、`changes` で変えたいフィールドだけ渡す
- `changes` のキーは **detail_id**。JSON では文字列になるが **int に正規化される**（`"9000001"` でも `9000001` でも可）
- 変更対象外の行も自動で全行 PUT に含める（dealUpdateParams は details 全行必須＝含まれない行は削除されるため）
- **符号変換を内蔵**: GET 応答は `entry_side`+正値だが、dealUpdateParams.details[] に `entry_side` は無く
  貸借は amount の符号で表す。expense×credit 行 / income×debit 行 は自動で負値化する
- **Σ検証**: `changes` に `amount` を1つも明示しない限り、符号変換後Σ と `deal.amount` の一致を検証。
  不一致ならその item は中断（データ不整合の検出）。`amount` を明示する場合は**符号込み**で渡すこと
- **vat の自動判断**: 明示しない限り、(a)tax_code 変更行 (b)符号変換（負値）行 (c)既存 vat が 0/None の行 は
  `vat` を送らず freee の自動計算に委ねる（0税率区分への vat 指定は400、tax_code 変更後の旧 vat は誤額）。
  無変更の正値行のみ vat をパススルー（手動の端数調整を保護）
- `changes` に指定できるのは dealUpdateParams.details[] の有効プロパティのみ
  （tax_code / account_item_id / amount / item_id / section_id / partner_id / tag_ids /
  segment_1〜3_tag_id / description / vat）。`entry_side` 等を指定するとエラーで中断
- 証憑は `edit_deal_details` と同じく `receipt_ids` へ自動継承（item 内 `receipt_ids` 明示で上書き可）
- dry_run 表示: `DRY-RUN deal_id=… 変更明細N行/M行 Σ(符号付き)=旧→新 証憑R件継承` ＋ 変更行ごとに旧→新
- 本実行後 verify は4点: ①details 件数 ②Σ(符号付き) ③変更フィールドの実値 ④**証憑件数（脱落検知）**

### bulk_update_deals（既存 deal の**ヘッダ項目だけ**を部分更新）

```json
{
  "op": "bulk_update_deals",
  "company_id": 1000001,
  "note": "銀行支払済み deal への決済期日の後付け",
  "stop_on_error": true,
  "items": [
    {"deal_id": 2000001, "due_date": "2025-12-11"},
    {"deal_id": 2000002, "due_date": "2026-01-28", "partner_id": 7000001}
  ]
}
```

- 用途: **登録後にヘッダ項目だけ直す**（`due_date` の後付け・`issue_date` の訂正・`partner_id` の付与・`ref_number` の付与）。決算期の定番作業
- 受け付けるのは `deal_id` ＋ **`due_date` / `issue_date` / `partner_id` / `ref_number` / `receipt_ids` のみ**（1つ以上必須）。それ以外のキーはエラー
- **`details` / `changes` は受け付けない**。指定するとエラーで「明細の総入替なら `edit_deal_details`、一部フィールドの修正なら `edit_deal_details_inplace`」と案内する
- **ヘッダ項目に `null` を書いた item はエラーで拒否**（`{"deal_id": N, "due_date": null}` 等）。
  freee は **null による値のクリアを受け付けない**（PUT body から落ちて「省略＝変更しない」になる）。
  拒否しないと dry_run の確認表だけが `due_date: '2026-08-31'→None` と**クリアできるかのように**表示され、
  実際は何も変わらない＝「確認表＝実際に書き込む内容」の担保が崩れるため。**クリアが必要なら Web UI で**。
  エラー文: `due_date: null によるクリアはfreee API非対応（nullは無視され「省略＝変更しない」になる）。クリアが必要な場合はWeb UIで`。
  拒否は GET 前の item 検証段階で行い、`stop_on_error=false` なら他の item は続行する
  （`update_user_matchers` の `set` の null は「無視して継続」＝全量再送のマージ元なので扱いが異なる）
- なぜ専用 op が要るか: `PUT /deals/{id}` は **API 仕様上 `details` が必須**（`dealUpdateParams` required = company_id/issue_date/type/details）。ヘッダだけの PATCH は freee 側に存在しない。しかも GET 応答は `entry_side`+正値、PUT は amount の符号で貸借を表すため、GET 結果をそのまま渡すと**貸方行が借方に化ける**。この変換を利用側が毎回自前で書くと事故のもとになる
- 内部動作: `GET /deals/{id}` → 既存明細を `_transform_details_inplace` で**符号変換・detail_id 保持のまま全行そのまま再送**（行の作り直しなし＝ in-place）→ ヘッダ項目を上書き → PUT
- **不変条件**: 送信前に `Σ(符号付きdetails) == 既存 deal.amount` を必ず検証し、不一致ならその item を中断する。**明細を1行も変えない op なので金額が動いたら必ずデータ異常**
- 読取専用フィールドの除去 / 再帰的な null 除去 / 「API登録」タグ付与 / `payments` 除外 / 証憑 `receipt_ids` 自動継承（item 側で `receipt_ids` を明示すればそちらを優先）は他 op と同じ
- dry_run 表示: `DRY-RUN deal_id=… 変更: {due_date: None→'2026-01-28'} Σ(符号付き)=100,000 [不変] 証憑2件継承`（変更ヘッダの old→new を全部出す）
- 本実行後 verify は4点: ①**ヘッダ変更値の一致** ②details 件数 ③Σ(符号付き) ④証憑件数（脱落検知）
- validate は**既存 deal とマージした後**の値で走る: `ref_number` 20文字超・`due_date` < `issue_date`・
  `issue_date` を動かした結果の経過措置コード（控NN）の不一致はいずれも dry_run でエラー

### edit_manual_journal_details（既存 manual_journal の明細を総入替）
```json
{
  "op": "edit_manual_journal_details",
  "company_id": 1000001,
  "note": "振替伝票の科目修正",
  "items": [
    {"manual_journal_id": 2500001,
     "details": [
       {"entry_side": "debit",  "account_item_id": 6000001, "tax_code": 21, "amount": 10000},
       {"entry_side": "credit", "account_item_id": 6000002, "tax_code": 21, "amount": 10000}
     ]}
  ]
}
```
- deal 版と同じ GET→merge→PUT→verify 構造。OpenAPI `manualJournalUpdateParams` 準拠
- **manual_journal は type を持たない**。issue_date/adjustment/receipt_ids/**ref_number（管理番号）** を既存から継承
- detail 必須: account_item_id（または account_item_code）/ amount / entry_side / tax_code。**借貸バランス(Σdebit==Σcredit)必須**（validate で弾く）
- **detail の `*_id` と `*_code` は排他**（両方送ると400）。`*_id` があれば対応する `*_code` を自動除去
  （`partner` / `account_item` / `item` / `section` / `segment_1〜3_tag`。
  PUT でコード指定ができ、GET 応答にもコードが載るため、GET 結果を流用すると両方指定になる。
  `*_id` が無い（null）行のコードはそのまま送る＝コードだけの指定は正規の使い方。`tax_code` は対象外）
- 読取専用（id/txn_number）の除去・古い detail-id の除去・再帰的な null 除去・「API登録」タグ付与
- **detail の表示専用フィールドを自動除去**: `partner_name` / `partner_long_name` / `item_name` /
  `section_name` / `tag_names` / `segment_1_tag_name` / `segment_2_tag_name` / `segment_3_tag_name` は
  GET 応答にあるが `manualJournalUpdateParams.details[]` に無い（GET 結果をそのまま details に流用しても弾かれない）
- 上書きしたい場合のみ item 内に `issue_date`/`adjustment`/`receipt_ids`/`ref_number` を明示（`_MJ_HEADER_UPDATABLE`）。
  `ref_number` は20文字以内（超えると dry_run で error）。GET 応答で未設定の管理番号は `null` ＝旧値は `None` と表示
- **dry_run にヘッダ変更の旧→新を表示**（`bulk_update_deals` と同形式）:
  `DRY-RUN mj_id=… 変更: {issue_date: '2026-07-31'→'2026-08-31'} details 2→2件, 借…/貸… → 借…/貸…`。
  ヘッダを指定しない item はヘッダ変更の表示なし。`null` を書いたヘッダは送信されない（「省略＝変更しない」）ので
  旧→None とは見せず `（issue_date の null 指定は無視＝変更しない）` と出す（issue_date は既存値のまま送る）
- 本実行後 verify は **件数・借貸バランス・ヘッダ変更値の一致**（`receipt_ids` は順序非依存・`ref_number` は null と "" を同一視）。不一致は `⚠ issue_date: 期待…≠実際…`
- job 直下の `"keep_detail_ids": true`（既定 false）で **details[].id を保持し既存行を in-place 更新**する。
  OpenAPI: id 指定=既存行更新 / 無指定=新規追加 / details に含まれない既存行=削除。
  GET 結果由来の正しい id を渡す場合のみ true にすること

### bulk_delete_deals / bulk_delete_manual_journals / bulk_delete_wallet_txns / bulk_delete_transfers（一括削除）
```json
{
  "op": "bulk_delete_deals",
  "company_id": 1000001,
  "note": "誤登録 deal の削除",
  "ids": [2000001, 2000002, 2000003],
  "verify_get": true,
  "stop_on_error": false
}
```
- MCP サーバ経由で1件ずつ削除すると、応答待ちのタイムアウトで直列に詰まり数件でも数十分かかることがある（実測）。本 CLI は同じ直列処理だが MCP を介さないため正常な応答速度で終わる
- `ids`: 削除対象 ID の list[int]（必須・非空）
- `verify_get`（既定 true）: dry_run 時に GET で存在確認 → 不在なら skip 表示。誤入力の検知用
- 確認表（dry_run）→ 確認 → `--confirm` で本実行 のゲートは他 op と同じ
- 同じパターンで `bulk_delete_manual_journals` / `bulk_delete_wallet_txns` / `bulk_delete_transfers` も使える
- `bulk_delete_transfers`（資金移動の削除）も `ids` のみ。`GET /api/1/transfers/{id}` で存在 verify できる

### bulk_create_user_matchers / update_user_matchers / bulk_delete_user_matchers（自動登録ルール）

**共通**: `company_id` は**クエリパラメータ**として CLI が自動で載せる。**items の body に company_id は書かない**
（書いた場合、実行対象と同一 ID なら除去して継続・**別の事業所の ID なら停止**）。

#### 新規作成
```json
{
  "op": "bulk_create_user_matchers",
  "company_id": 1000001,
  "note": "口座別の利息ルール",
  "items": [
    {
      "act": 1, "active": true, "condition": 0,
      "description": "ｵﾘｿｸ",
      "entry_side_str": "expense", "priority": 0,
      "walletable": "サンプル銀行 本店",
      "account_item_name": "支払利息", "tax_name": "対象外",
      "section_name": "本店",
      "default_tag_names": ["API登録"]
    }
  ],
  "stop_on_error": false
}
```
- 必須6項目: `act` / `active` / `condition` / `description` / `entry_side_str` / `priority`
- `condition` は **0=部分一致が原則**（OpenAPI: 0=部分/1=前方/2=後方/3=完全/4=指定なし。3=完全一致にすると銀行摘要にほぼ当たらないルールになる）
- dry_run は**全フィールド表**＋ description 重複警告 ＋ tax_name の使用実績
- description 重複警告は **2系統**（どちらも警告のみでエラーにしない。同じ description でも条件違いで
  許容される可能性を否定できないため。freee が400を返せば「エラー時停止・自動リトライなし」で止まる）
  - **既存ルールとの重複**: `⚠ description重複: 既存 id=[8000001] と同一。…`（結果の `dup_ids`）
  - **同一ジョブ内 items 同士の重複**: `⚠ description重複(同一ジョブ内): item [2] と同一。…`（結果の `dup_job_indexes`）。
    既存一覧は loop 前に1回引くだけなので、items 同士の重複は dry_run で予告しないと、2件目が freee の400
    「既にマッチするルールが存在します」で**半端に走って停止**する。
    **判定は description・`entry_side_str`・`walletable`（口座）が全部同じときだけ**（NFC・walletable 未指定は空として比較）。
    description が同じでも入金/出金違いは別ルールとして作成できる（実測）

#### 更新（税区分の一括是正など）
```json
{
  "op": "update_user_matchers",
  "company_id": 1000001,
  "note": "個別対応方式・共通対応へ統一",
  "items": [
    {"id": 8000001, "set": {"tax_name": "非課売上"}},
    {"id": 8000002, "set": {"tax_name": "共対仕入10%"}}
  ],
  "stop_on_error": false
}
```
- `set` は**変更したいフィールドだけ**。CLI が `GET 現行 → set マージ → null 除去して全量再送 → PUT` を行う
  （PUT の部分送信で他フィールドが NULL 化する事故を構造的に防ぐ）
- **`set` の値に null を書いても無視される**（freee の PUT では値のクリアができない）。消したいときは Web UI
- dry_run は**変更前→変更後の差分表（変更キーのみ）**。変更が無い item は「スキップ(変更なし)」
- 本実行は PUT 直後に再 GET し、**変更キー＝新値／非変更キー＝旧値**を全フィールド照合

#### 削除
```json
{
  "op": "bulk_delete_user_matchers",
  "company_id": 1000001,
  "note": "使われていないルール・重複ルールの削除（棚卸し）",
  "ids": [8000001, 8000002],
  "verify_get": true,
  "stop_on_error": false
}
```
- 存在確認は **一覧 GET の membership**（`verify_get` が true のとき）。
  per-id GET は `act=5〜9` で400になり「不在」と誤判定するため使わない（他の bulk_delete_* とはここが違う）
- dry_run の確認表に `description` / `act` / `tax_name` / 発火実績（`corrected_wallet_txn_count`）を出す
- 実行後は一覧を1回だけ再取得して消失を verify

#### 3op 共通の注意
- **`act` 5〜9（消込系 auto_scrub 等）は API 非対応**。create/update は dry_run 段階でブロックする。
  DELETE も 400（実測）＝**Web UI 専用**。棚卸しで見つけたら「Web UI 作業」として切り出す
- 名前ベースのフィールドは NFC 正規化して既存マスタと突合する。
  `account_item_name`/`partner_name`/`item_name`/`section_name` の**未登録名はエラーで停止**（サイレントな新規マスタ作成の防止）。
  `walletable`/`default_tag_names` は警告どまり。マスタが0件/取得失敗なら「照合スキップ」の警告を出す
- `tax_name` は既存ルールでの使用実績件数を表示。**実績0件は赤字警告**（新しい税区分名もあり得るのでエラーにはしない）
- **インボイス経過措置**: ルールは日付を持たないため、`tax_name` の「控NN」（または `*_exempt_NN`）を
  **実行日（今日）の割合**と突合し、合わなければ error（例: 2026-10-27 に `課対仕入（控80）10%` → `'課対仕入（控70）10%' に差し替える`）。
  `update_user_matchers` は set で触らない既存 `tax_name` も対象（控80のまま有効なルールは10月以後の明細を誤った割合で登録するため）。
  **`active: false` のルールは対象外**（控80ルールの無効化は止めない）。正当な例外（9月以前の明細専用ルール等）は job 直下 `allow_exempt_mismatch: true`
- `description` 重複は確認表に警告。freee が400「既にマッチするルールが存在します」で拒否することがある。
  **400が返ったら自動リトライせず停止・報告**

### shift_issue_date（日付ずらし・名前付き戦略）
```json
{
  "op": "shift_issue_date",
  "company_id": 1000001,
  "note": "決算期末へずらし",
  "get_kwargs": {"type":"expense","start_issue_date":"2026-04-01","end_issue_date":"2026-04-30"},
  "client_filter": [{"field":"partner_id","op":"in","value":[7000001,7000002]}],
  "date_rule": {"kind":"fixed","date":"2026-03-31"}
}
```
- `get_kwargs`: `get_deals` へ渡すサーバー側フィルタ
- `client_filter`: 取得後の簡易述語 `[{field,op,value}]`（op: eq/ne/in/lt/gt/contains）
- `date_rule.kind`: `fixed`{date} / `fiscal_year_end`{date} / `month_end_of_issue`
- partner_id の維持・全明細の送信は patch_deals が自動で担保する
- **明細の整形（`_deal_details_for_put`）**: GET 応答の明細（`entry_side`＋正値・`*_code` 付き）を
  そのまま送らない。expense×credit 行／income×debit 行を負値に変換し（`edit_deal_details_inplace` と同じ規則・
  vat も同じ規則で負値行・vat 0 の行は送らない）、`*_code`・`entry_side` 等の PUT に無いキーを落とす。detail-id は保持。
  変換後 Σ ≠ `deal.amount` の deal は **PUT せず ✗**（dry_run でも ✗）。GET 明細を素通しすると、
  コード利用設定の事業所や複合仕訳（貸方行あり）で 400／金額崩れになりうるため
- dry_run の「変更」は `issue_date` 等の実際の差分だけ（明細の整形・証憑の継承は変更と表示しない）

### detect_tsukizure（定額 deal 消込の「月ズレ」検出・**読取り専用**）

自動登録ルール（消込型）や手作業の消込で、毎月同額の口座明細が**別の月の deal に充当される**（月ズレ）のを検出する。

```json
{
  "op": "detect_tsukizure",
  "company_id": 1000001,
  "note": "月末 0件確認",
  "months_back": 6
}
```

```bash
# 読取り専用 op なので dry_run/nonce/--confirm は不要。1回で結果が出る
python3 scripts/freee_client.py run job_detect_tsukizure.json
python3 scripts/freee_client.py run job_detect_tsukizure.json > tsukizure_202609.txt   # 残したいときはリダイレクト
```

**なぜ確認ゲートを通さないのか**: ゲートは
「確認表に出した内容 == 実際に書き込む内容」を `_payload_fingerprint` + sidecar で担保する仕組み。
この op は **GET のみ・freee への書込みゼロ**なので守る対象が無い（2節の「例外」）。
監査ログにも書かない（他の GET と同じ扱い）。

検出3系統（**検出のみ・修正はしない**）:

| 系統 | 見るもの | 条件（既定値） | 意味 |
|---|---|---|---|
| **S1** | wallet_txn | status=1（未処理）が基準日から**30日以上前**で、同口座・同 entry_side・同額・摘要正規化キー一致の**より新しい status=2** が存在 | 古い月の明細が**取り残された**（最も強い証拠。既知の取り残し事例を全件検出することを実データで確認済み） |
| **S2** | deal（settled） | `決済日 − 決済期日 ≧ 20日`。期日なしは (partner,金額) 群の `決済日−発生日` **中央値+20日**（群3本以上） | 新しい明細が**古い月の deal に充当**された跡 |
| **S3** | deal（unsettled） | 同 partner・同額の未決済が**2本以上** | 次の同期・ルール一括適用で**取り違える予備軍** |

ジョブ JSON で上書きできるキー（**未知キーは rc=2 で停止**＝綴り違いを既定値で黙って走らせない）:
`months_back`(6) / `as_of`（既定=今日。報告書の再現等に使う）/ `s1_min_days`(30) /
`s1_small_amount`（1000。これ未満は別枠表示＝振込手数料等のノイズ）/ `s2_days`(20) /
`s2_recurring_min`(3) / `s3_min_deals`(2) / `deal_type`（"expense"｜"income"｜"both"）/
`show_small`(true) / `limit_rows`(60)

- **rc は取得成否のみ**（検出件数では変わらない）。件数は stdout のサマリ行を読む。
  機械判定したい場合は `results[0]["summary"]`（`FreeeClient.detect_tsukizure()` を Python から直接呼ぶ）
- リクエスト数の目安: 同期口座数×期間ページ数 + deal + partner ＝ 1事業所あたり20〜40リクエスト（5口座・明細約700件・deal 約700件の例）
- **月次の「0件確認」に組み込む**と効く。S1 が1件でも出たら消込のやり直しが必要＝試算表を確定させる前に潰す
- **閾値を動かして件数を合わせてはいけない**。出た候補は1件ずつ通帳・請求書で裏取りする
- 検出の限界（意図した挙動）: 金額が毎月変わるもの・口座をまたぐもの・
  摘要が毎月変わるもの（「◯月分」が摘要先頭12文字に入る型）・期間外に始まったズレの起点は拾えない

### find_lot（ロットIDで登録済みレコードを探す・**読取り専用**）

ロット単位の取消の下準備。仕様・出力・フォールバックは **2-2節「取消手順」**。
```json
{"op": "find_lot", "company_id": 1000001, "lot_id": "L20261027-abcd1234", "kind": "journal"}
```
- 有効キー: `lot_id`（必須）/ `kind`（必須・`journal`｜`deal`）/ `start_issue_date` / `end_issue_date`。未知キーは rc=2
- detect_tsukizure と同じく `_READONLY_OPS`（GET のみ・sidecar を作らない・1回の run で完結）
- Python から: `FreeeClient(cid).find_lot(lot_id, "journal")` → `results[0]["ids"]` / `["method"]`
  （`ref_number`＝管理番号で一致 / `description`＝旧方式の備考で一致 / `none`＝該当なし）

### reconcile_wallet_txns（口座明細 × 未決済取引の消込）

`POST /api/1/wallet_txns/{id}/reconcile` で、消込待ちの明細（status=1）と既存の未決済 deal を紐づける。
消込の候補を見つける道具は何を使ってもよいが、**書込みはこの op（dry_run → 確認 → `--confirm`）で行う**＝人の確認は残る。

```json
{"op": "reconcile_wallet_txns", "company_id": 1000001, "stop_on_error": false,
 "note": "6-8月 1対1の消込",
 "items": [
   {"wallet_txn_id": 3000001, "deals": [{"deal_id": 2000001, "amount": 50000}]},
   {"wallet_txn_id": 3000002,
    "deals": [{"deal_id": 2000002, "amount": 60000}, {"deal_id": 2000003, "amount": 20000},
              {"deal_id": 2000004, "amount": 20000}],
    "adjustment_deal": {"partner_id": 7000001,
                        "deal_lines": [{"account_item_id": 6000003, "tax_code": 136, "amount": -660,
                                        "description": "振込手数料（先方差引）"}]}}]}
```
- ジョブは手で書かず、`monitoring/scripts/run_check.py --company-id <id>`（候補の抽出）→ `monitoring/scripts/export_pairs.py`（pairs.json）→
  `monitoring/scripts/pairs_to_reconcile_job.py --company-id <id> --out <job.json>`（pairs.json → ジョブ・GET のみ）で作れる。
  op の中で pairs.json は読まない（確認表＝実際に書く内容を指紋で担保するため）
- `deals[].amount` は**その明細で決済する金額**（正の整数）。`adjustment_deal` は差額（振込手数料・過入金）を新しい取引として作るとき（任意）。
  `deal_lines[].amount` は**符号付き・0不可**（明細の入出金区分と符号で貸借が決まる。入金明細の先方差引手数料は負）
- 制約（API）: `sum(deals.amount) + sum(adjustment_deal.deal_lines.amount) == 明細金額`
- job 直下の有効キー: `op` / `company_id` / `note` / `items` / `stop_on_error` / `allow_exempt_mismatch` / `lot_id`。未知キーは rc=2
- items の有効キー: `wallet_txn_id` / `deals` / `adjustment_deal`。adjustment_deal: `issue_date` / `ref` / `partner_id` / `deal_lines`。
  行: `account_item_id` / `tax_code` / `amount` / `description` / `section_id` / `item_id` / `tag_ids` / `vat` /
  `segment_1〜3_tag_id` / `tax_entry_method` / `partner_id`（OpenAPI の additionalProperties=false に合わせ、未知キーは ✗）

**dry_run で見るもの（すべて GET で検証。✗ が1件でもあれば sidecar を作らない＝本実行できない）**
- 明細（単体 GET）: `status == 1`（2=消込済み / 3=無視 / 4=消込中 / 6=対象外 は ✗）。日付・入出金・金額・口座（名前）・摘要を表示
- 各 deal（単体 GET）: `status == "unsettled"`・`due_amount >= amount`・**向きの一致**（入金明細↔income／出金明細↔expense）・
  **発生日 `issue_date` <= 明細日**（後だと消込 API が400「発生日は決済日以降に設定できません」。1明細×複数 deal は deal ごとに判定。
  表示: `✗ deal 2000001 発生日 2026-09-25 が明細日 2026-09-18 より後（消込APIは400）→ bulk_update_deals で発生日を明細日以前へ直してから`。
  支給日で計上した deal を、支給日より前に前倒しで振り込んだケースで起きる）。
  科目・消込額・取引額・残・取引先・決済期日を表示
- 合計式（上の制約）。ずれていれば差額を表示
- adjustment_deal: `issue_date` 省略時は**明細日**を入れて送る／明細日より後は ✗／`partner_id` 必須（取引先は原則必ず設定する方針）／
  各行 `account_item_id`・`tax_code`・`amount`（0不可）必須（tax_code は API では省略可だが、省略＝科目の既定税区分＝推測になるので必須にした）／
  科目・取引先・税区分の実在確認／「API登録」タグを自動付与（重複なし）／`ref` が無ければロットID（20文字以内）／
  インボイス経過措置（控80/控70…）× issue_date の割合チェック（`allow_exempt_mismatch` で警告のみにできる・deal と同じ）
- ジョブ内で同じ明細・同じ deal が重複 → 関係する全 item を ✗

確認表の例（値はダミー）:
```
  [1/8] DRY-RUN reconcile wallet_txn=3000002 2026-03-30 入金 99,340 bank_account:4000001（サンプル銀行 本店 普通） 「振込　ｻﾝﾌﾟﾙｼｮｳｼﾞ」
        ← deal 2000002 income 売上高 消込 60,000（取引 60,000・残 60,000）サンプル商事 期日 2026-03-30
        ← deal 2000003 income 売上高 消込 20,000（取引 20,000・残 20,000）サンプル商事 期日 2026-03-30
        ← deal 2000004 income 売上高 消込 20,000（取引 20,000・残 20,000）サンプル商事 期日 2026-03-30
        ← adjustment 2026-03-30 partner 7000001（サンプル商事）: 支払手数料 −660 tax136「課対仕入10%」（振込手数料（先方差引）） [API登録・ref=L20261027-abcd1234]
        合計 deals 100,000 + 差額 −660 = 99,340 ＝ 明細 99,340 ✓
```

**本実行（`--confirm`）**
- 各 item を送る直前に **dry_run と同じ検証をやり直す**（pairs.json は時間とともに古くなる。明細 status=1 の再確認を含む）。✗ ならその item は送らない
- `POST /api/1/wallet_txns/{id}/reconcile`。**company_id は body だけ**（クエリに付くと400「[company_id] 定義されていないクエリパラメータです」
  → `post(..., company_query=False)` で `_request` の自動付与を止めている）
- 送信後 GET で検証: 明細 `status == 2`／各 deal の残額が消込額だけ減る（全額なら `settled`）／決済行（payments）に
  **日付＝明細日・口座＝明細の口座**の行がある／`new_deal_id` があればその取引を GET して科目・金額・ref を表示。
  合わなければ success=True のまま `verified=False`（赤字警告・結果表とサマリに「検証NG」）
- 最後に結果表と、取消用の `reset_wallet_txns` ジョブ例を表示

**エラー時の挙動（自動リトライはしない）**

| 応答 | 扱い |
|---|---|
| 409（明細が別取引で消込済み／取引が別明細で決済済み） | ✗「既に消込済み」として報告し次へ（`stop_on_error` に従う） |
| 400 / 404 | 本文をそのまま表示して次へ（`stop_on_error` に従う） |
| 本文に `not_available_plan_limited_app`（プラン限定アプリ） | **全体停止**。「この事業所は Web UI で消込」と案内 |
| 401 / 403 / 429 / 5xx / 通信断 | **全体停止**（続けても同じ失敗／送れたか不明）。5xx 等は現在の明細 status を表示 → dry_run をやり直して現状確認 |

- プラン限定: freee の告知では「消込 API を使うアプリはプラン限定アプリ（法人アドバンス／エンタープライズ・個人プレミアム）」。
  **スキーマ上は 401 の code**（告知では 403）なので、番号でなく本文の code で判定している。実測した範囲では
  止められた事業所は無かった（アプリ側の指定次第で将来止まりうる）

**結果の保存 `<ジョブJSON>.result.json`**（本実行のみ・1件ごとに追記保存＝途中で落ちても済んだ分が残る）
```json
{"op": "reconcile_wallet_txns", "company_id": 1000001, "job": "<job.json>",
 "runs": [{"run_id": "20261027T…", "ts": "…", "lot_id": "L…|null",
           "items": [{"index": 1, "wallet_txn_id": 3000001, "deal_ids": [2000001], "amounts": [50000],
                      "new_deal_id": null, "success": true, "posted": true, "verified": true, "ts": "…"}]}]}
```
- 同じジョブを再実行しても過去の run は消さない（追記）。読めないファイルは消さずに `.corrupt-<時刻>` へ退避して作り直す
- 監査ログ: POST ごとに通常どおり1行（要約に `reconcile_deal_ids`・`adjustment` を残す）。差額取引を作ったら
  `event=bulk_lot`（`kind=deal`・ids＝new_deal_id 群）も1行＝`find_lot kind=deal` で引ける

**ロットID**: 差額取引（adjustment_deal）が1件でもあるジョブだけ採番する（その管理番号 `ref` に載せる。指定済みの ref は上書きしない）。
差額なしの消込は新しいレコードを作らない＝載せる先が無いので採番しない。

**導入の進め方**: まず **1対1・差額なし**から始め、差額あり（adjustment_deal）は1件で確かめてから広げるとよい。

**実測で確認できていること**:
- 1対1・まとめ入金（1明細×複数 deal・最大5件）・差額取引ありで ✗0。差額取引（new_deal_id）は adjustment_deal の符号どおりに登録される
  （`amount −660` → expense 660 支払手数料・借方／`amount +1` → income 1 売上高・貸方）。issue_date・partner・tax_code は指定どおり、
  `tag_ids` に「API登録」、`ref_number` にロットID、status settled・決済行は明細日×明細の口座（決済行にはタグが付かない）。
  複数 deal は各件 settled・残0。同日同口座の明細は増えない
- 出金明細: bank_account の出金 ↔ expense deal、**credit_card の明細** ↔ expense deal。いずれも明細 status 1→2・deal settled・残0・
  決済行は明細日×明細の口座（credit_card の決済行は from_walletable_type=credit_card）

**未実測**: wallet（非同期口座・総合振込/小口）の明細・Web UI での見え方・差額ありの消込の reset。

### reset_wallet_txns（消込の取消）

`POST /api/1/wallet_txns/{id}/reset`（消込済み・無視 → 未消込）。reconcile の取消用。
```json
{"op": "reset_wallet_txns", "company_id": 1000001, "ids": [3000001],
 "result_json": "job_reconcile_1to1.json.result.json"}
```
- job 直下の有効キー: `op` / `company_id` / `note` / `ids`（必須）/ `stop_on_error` / `result_json`（任意）。未知キーは rc=2。ロットIDは採番しない
- dry_run: 各明細を GET。status 2（消込済み）/ 3（無視）→ 対象。1 →「既に未消込」で skip。4（消込中）/ 6（対象外）ほか → ✗（Web UI で確認）。
  ids の重複・非整数も ✗
- 本実行: 送る直前に再 GET → POST（**クエリなし・body に company_id**）→ 送信後 GET で `status == 1` を確認
- `result_json`（reconcile の `.result.json`）を指定すると、その明細の**関連取引（紐づけた deal・差額取引 new_deal_id）の
  status・残額・決済行を reset 前後で並べる**。結果は reset ジョブの `.result.json` にも保存する（前後の記録つき）
- エラー: 400（仕訳が承認済み・非同期処理中）/ 404 / 409 は本文を出して次へ。プラン限定・401/403・429・5xx は全体停止
- **実測**: reset で明細 status 2→1、紐づいていた deal は **settled→unsettled・残額が元に戻り・決済行が消える**＝消込が完全に取り消される。
  reset 後に同じ deal へ `reconcile_wallet_txns` で再消込できる。
  差額取引（adjustment_deal で作った deal）が reset 後に残るかは未実測。それまでは reset 後に関連取引の前後表示と Web UI で状態を確かめてから次の操作をする
  （残る場合は `find_lot kind=deal` → `bulk_delete_deals` で消す）

### create_deal_from_wallet_txns（明細から取引を作って消込）

`POST /api/1/wallet_txns/{id}/create_deal` で、消込待ちの明細（status=1）から**新しい取引を作り、その明細で決済（消込）**する。
**既存の未決済 deal があるならこれではなく `reconcile_wallet_txns`**（create_deal で作ると二重計上）。

```json
{"op": "create_deal_from_wallet_txns", "company_id": 1000001, "note": "8/27 清掃費",
 "items": [
   {"wallet_txn_id": 3000001, "partner_id": 7000001,
    "deal_lines": [{"account_item_id": 6000004, "tax_code": 136, "amount": 10000}]},
   {"wallet_txn_id": "<入金明細ID>", "partner_id": "<取引先ID>", "issue_date": "<明細日以前・省略で明細日>",
    "deal_lines": [{"account_item_id": "<売上高>", "tax_code": 129, "amount": 50000},
                   {"account_item_id": "<支払手数料>", "tax_code": 136, "amount": -660,
                    "description": "振込手数料（先方差引）"}]}]}
```
（1件目は出金明細の1行、2件目は入金明細で手数料を差し引く符号混在の雛形）
- job 直下の有効キー: `op` / `company_id` / `note` / `items` / `stop_on_error` / `allow_exempt_mismatch` / `lot_id`。未知キーは rc=2
- items の有効キー: `wallet_txn_id`（必須）/ `partner_id`（必須）/ `deal_lines`（必須・1行以上）/ `issue_date`（省略で明細日）/
  `ref`（省略でロットID）/ `allow_no_partner`（既定 false）
- 行（walletTxnDealLine＝reconcile の adjustment_deal と同じ）: `account_item_id`・`tax_code`・`amount`（必須）／`description` /
  `section_id` / `item_id` / `tag_ids` / `vat` / `segment_1〜3_tag_id` / `tax_entry_method` / `partner_id`（内訳行ごとの取引先個別指定の
  事業所だけ）。**`*_code`（account_item_code 等）は API に無い**＝✗（ID で指定する）。本体の `partner_code` も ✗
- `amount` は**符号付き・0不可**: 明細と同じ向きの行は正、差し引く行は負（入金明細なら 正＝貸方（収入）・負＝借方（手数料差引等）／
  出金明細なら 正＝借方（費用）・負＝貸方）。**`sum(deal_lines.amount) == 明細金額`**（API の制約）
- 取引先: `partner_id` 必須（取引先は原則必ず設定する方針）。どうしても特定できない明細だけ `allow_no_partner: true` ＋ 各行の `description` に理由
  （行に `partner_id` がある行は理由不要）。`allow_no_partner: true` と `partner_id` の両方は ✗（意図が読めない）

**dry_run で見るもの（すべて GET。✗ が1件でもあれば sidecar を作らない）**
- 明細（単体 GET）: `status == 1`（2/3/4/6 は ✗）。日付・入出金・金額・口座名・摘要を表示
- 合計式・`issue_date <= 明細日`（省略時は明細日を入れて送る）・`ref` 20文字以内（無ければロットID）
- 各行: account_item_id／tax_code（API は省略可だが省略＝科目の既定税区分＝推測になるので必須）／amount 0不可・型・
  科目・取引先・税区分（行で使えば部門・品目）の**実在確認**（マスタは `load_context`）・「API登録」タグを自動付与。
  **税区分の母集合は事業所別 `GET /api/1/taxes/companies/{company_id}`**: 共通マスタ `taxes/codes`（廃止予定）は
  「API利用上の非推奨税区分（課税・非課税・不課税・輸出等・未選択・課税8%）は返りません」（OpenAPI）＝**20 不課税**が無く、
  正しい指定を ✗ にしてしまう。`available=false`（画面の選択肢に出ない設定）は**警告のみ**。
  事業所別が取れなければ実在確認をしない（共通マスタで代用しない）。経過措置（控NN）の判定は `taxes/codes` の name
- インボイス経過措置（控80/控70…）× issue_date（`allow_exempt_mismatch` で警告のみにできる・deal と同じ）
- **同じ向き・同額の未決済 deal が既にあれば赤字警告**（✗ にはしない。既存取引の入金/支払なら reconcile が筋＝二重計上の防止。
  `GET /deals?status=unsettled&type=…` を向きごとに1回）
- 「API登録」タグが無い事業所は赤字警告（作る取引にタグが付かない。本実行の前に freee でタグを作るか `POST /api/1/tags`）
- ジョブ内で同じ明細が重複 → 関係する全 item を ✗

確認表の例（値はダミー）:
```
  [1/1] DRY-RUN create_deal wallet_txn=3000001 2026-08-27 出金 10,000 bank_account:4000001（サンプル銀行） 「ｻﾝﾌﾟﾙｾｲｿｳ」
        → 新しい取引 expense 発生日 2026-08-27（明細日） partner 7000001（サンプル清掃） ref=L20261027-abcd1234 決済＝この明細（明細日・明細の口座）
          行1 雑費 +10,000（借方） tax136「課対仕入10%」
        合計 deal_lines 10,000 ＝ 明細 10,000 ✓
        ⚠ この事業所に「API登録」タグが無い → 作る取引にタグが付かない（本実行の前に freee でタグを作るか POST /api/1/tags）
```

**本実行（`--confirm`）**
- 各 item を送る直前に dry_run と同じ検証をやり直す（✗ ならその item は送らない）→ `POST …/create_deal`（**クエリなし・body に company_id**）
- 応答 `{"deal_ids": [...]}`（配列。複数になるケースは未実測＝そのときは各件を検証して表示）
- 送信後 GET で検証: 明細 `status == 2`／各取引の type（＝明細の向き）・発生日・取引先・管理番号・`settled`・残0・
  決済行（**明細日×明細の口座×取引額**）／内訳行（科目・税区分・**符号付き金額**）が送信どおり／「API登録」タグ／取引額の合計＝明細金額。
  合わなければ success=True のまま `verified=False`（赤字・結果表とサマリに「検証NG」）
- エラー: 400 / 404 / 409 は本文を出して次へ（`stop_on_error` に従う。スキーマ上 409 の記載は無い）。プラン限定・401/403・429・5xx・通信断は
  **全体停止**（5xx 等は現在の明細 status を表示＝2 なら取引が作られている）。自動リトライなし
- `<job>.result.json`（reconcile と同じ形）: `items[]` に `wallet_txn_id`・`deal_ids`・`issue_date`・`partner_id`・`amount`・`ref`・成否・`verified`。
  run に `lot_id`。監査ログに `event=bulk_lot`（`kind=deal`・ids＝作った取引）
- **取消（要実測）**: ① `reset_wallet_txns` で明細を未消込へ ② 作った取引が残っていれば `bulk_delete_deals`（`find_lot kind=deal` でも引ける）。
  reset で取引が消えるか・未決済で残るかは未実測（reconcile の reset は決済行が消えて deal は未決済に戻った）。結果表に①②のジョブ例を出す
- **実測で確認できていること**: 出金明細1件・1行の取引で、応答 `deal_ids` 1件、GET で expense・発生日＝明細日・settled・ref＝ロットID・
  明細行 debit・vat 自動計算・`tag_ids`＝「API登録」・決済行＝明細日×明細の口座。明細 status 1→2。同日同口座の明細は増えない
- 未実測: deal_ids が複数になるケース・reset 後の取引の扱い・wallet（非同期口座）の明細

### create_transfer_from_wallet_txns（明細から口座振替を作って消込）

`POST /api/1/wallet_txns/{id}/create_transfer`（operationId `create_wallet_txn_transfer`）で、消込待ちの明細（status=1）から
**口座振替（資金移動）を作り、その明細で消し込む**。同期口座の明細を消して作り直す（孤児化リスク）ことも、`bulk_create_transfers`（同期口座ブロック）を使うことも要らなくなる。
作りは `create_deal_from_wallet_txns` と同じ。

```json
{"op": "create_transfer_from_wallet_txns", "company_id": 1000001, "note": "小口との振替",
 "items": [
   {"wallet_txn_id": 3000001,
    "transfer_from_line": {"walletable_type": "wallet", "walletable_id": 4000002},
    "transfer_to_lines": [{"walletable_type": "bank_account", "walletable_id": 4000001, "amount": 20000,
                           "description": "窓口小口 → 銀行 現金の預け入れ"}]},
   {"wallet_txn_id": 3000002,
    "transfer_from_line": {"walletable_type": "bank_account", "walletable_id": 4000001},
    "transfer_to_lines": [{"walletable_type": "wallet", "walletable_id": 4000003, "amount": 10000,
                           "description": "銀行 → 小口 立替の精算"}]}]}
```
（1件目＝入金明細、2件目＝出金明細）
- **形は API の body のまま**（OpenAPI・additionalProperties=false）。`bulk_create_transfers` の `type`/`id`・`to_walletables` とは**キー名が違う**
  （`walletable_type`/`walletable_id`・`transfer_to_lines`）。書き違えると ✗ で正しいキーを案内する
- job 直下の有効キー: `op` / `company_id` / `note` / `items` / `stop_on_error`。未知キー（`lot_id` を含む）は rc=2
- items の有効キー: `wallet_txn_id`（必須）/ `transfer_from_line`（必須）/ `transfer_to_lines`（必須・1行以上）/ `charge_lines`（任意）
  - `transfer_from_line`: `walletable_type`・`walletable_id`（必須）/ `walletable_tags`。**金額・摘要の項目は無い**（振替先＋手数料の合計で決まる）
  - `transfer_to_lines[]`: `walletable_type`・`walletable_id`・`amount`（正の整数）（必須）/ `description`（1024字）/ `walletable_tags`。同一口座の重複は不可。
    **`description` の末尾に「（API登録）」を自動で付けて送る**（既に末尾にあれば付けない・省略時は「（API登録）」だけ・付けて1024字を超えたら ✗）
  - `walletable_tags`: `item_id` / `section_id` / `partner_id` / `tag_ids` / `segment_1〜3_tag_id`（ID のみ。`*_code` は無い）。
    **ジョブに書いたものをそのまま送る（「API登録」タグは足さない）**。少なくとも `tag_ids` は振替に保存されない（実測）。部門・品目・取引先が保存されるかは未実測
  - `charge_lines[]`（手数料等）: `account_item_id`・`amount`（正の整数）・`line_type`（`paid`＝支払手数料等／`received`＝受取利息等）（必須）・
    `tax_code`（API は省略可だが **CLI では必須**＝推測させない）/ `vat`（税込経理の事業所では不可）/ `description` / `item_id` / `section_id` /
    `partner_id` / `tag_ids` / `segment_1〜3_tag_id`
  - **振替日の項目は無い**（振替日＝明細日。実測済み・送信後 GET でも確かめる）。`date` / `issue_date` を書くと ✗
- 金額の制約（OpenAPI description）: 振替元の出金額 ＝ `sum(transfer_to_lines.amount)` ＋ `sum(paid)` − `sum(received)`
  - **出金明細**: 振替元＝明細の口座、振替元の出金額 == 明細金額
  - **入金明細**: `transfer_to_lines` に明細の口座の行を入れ、その行の `amount` == 明細金額（振替元＝相手口座）
- **「API登録」の目印は振替先の各行の摘要末尾「（API登録）」**: 振替にはメモタグが保存されない（`walletable_tags.tag_ids` に入れて送っても GET の `to_walletables[].tag_ids` は `[]`＝実測）ため

**dry_run で見るもの（すべて GET。✗ が1件でもあれば sidecar を作らない）**
- 明細（単体 GET）: `status == 1`（2/3/4/6 は ✗）。日付・入出金・金額・口座名・摘要を表示
- 向き（出金→振替元＝明細の口座／入金→振替先に明細の口座・振替元が明細の口座なら ✗）と上の金額式（ずれは差額を表示）
- 口座の実在: 振替元・振替先とも **`walletables` の type と id の組**で確認（id が同じでも type が違えば ✗）
- 振替元と同じ口座が振替先にある・振替先の重複 → ✗
- 手数料行: 科目・税区分（事業所別 `taxes/companies`）の実在、タグの取引先・部門・品目の実在（使うときだけマスタを読む）
- 手数料行の `tag_ids` には「API登録」タグを自動付与する
  （手数料行のタグが保存されるかは**未実測**＝送信後検証の条件にはしない。タグの無い事業所で手数料行があれば赤字警告）
- 相手口座が `bank_account` / `credit_card` なら赤字警告（相手側にも明細が来る口座なら二重にならないか確認。相手側の扱いは未実測）
- **同じ日・明細の口座が絡む・同額の振替が既にあれば赤字警告**（`GET /transfers?start_date=end_date=明細日`。二重登録の防止）
- ジョブ内で同じ明細が重複 → 関係する全 item を ✗

確認表の例（値はダミー）:
```
  [1/2] DRY-RUN create_transfer wallet_txn=3000001 2026-02-12 入金 20,000 bank_account:4000001（サンプル銀行 本店 普通） 「ＡＴＭ」
        → 振替 2026-02-12（明細日） wallet:4000002（窓口小口） → bank_account:4000001（サンプル銀行 本店 普通）★ 20,000 金額 20,000 手数料 なし 摘要「窓口小口 → 銀行 現金の預け入れ（API登録）」
        明細の口座の行 20,000 ＝ 明細 20,000 ✓（振替元の出金 20,000＝振替先 20,000）
  [2/2] DRY-RUN create_transfer wallet_txn=3000002 2026-02-27 出金 10,000 bank_account:4000001（サンプル銀行 本店 普通） 「ネツト　サンプル」
        → 振替 2026-02-27（明細日） bank_account:4000001（サンプル銀行 本店 普通）★ → wallet:4000003（小口） 10,000 金額 10,000 手数料 なし 摘要「銀行 → 小口 立替の精算（API登録）」
        振替元の出金 10,000（振替先 10,000）＝ 明細 10,000 ✓
```
（`★`＝明細の口座。手数料行があれば `手数料1 支払 支払手数料 110 tax136「課対仕入10%」（振込手数料）` の行が続く）

**本実行（`--confirm`）**
- 各 item を送る直前に dry_run と同じ検証をやり直す（✗ ならその item は送らない）→ `POST …/create_transfer`（**クエリなし・body に company_id**＝`company_query=False`）
- 応答 `{"wallet_txn_id", "transfer_ids": [...]}`（実測ではいずれも1件。複数のときは各件を検証して表示）
- 送信後 GET で検証: 明細 `status == 2`／各振替（`GET /transfers/{id}`）の振替日＝明細日・振替元＝送信・振替先の口座と金額（`to_walletables`）・
  **振替先の各行の摘要（`to_walletables[].description`＝「（API登録）」込み）**が送信どおり。トップレベルの `description`（各行を「, 」で結合・将来廃止予定）は見ない。
  メモタグは振替に保存されないので検証の条件にしない。合わなければ success=True のまま `verified=False`（赤字・結果表とサマリに「検証NG」）。
  手数料行の計上先（取引か振替か）と手数料行のタグが保存されるかは未実測＝手数料つきは Web UI でも確かめる
- エラー: 400 / 404 / 409 は本文を出して次へ（`stop_on_error` に従う）。プラン限定・401/403・429・5xx・通信断は**全体停止**
  （現在の明細 status を表示＝2 なら振替が作られている）。自動リトライなし
- `<job>.result.json`: `items[]` に `wallet_txn_id`・`transfer_ids`・`date`・`amount`・送った `transfer_from_line` / `transfer_to_lines` / `charge_lines`・成否・`verified`。
  run の `lot_id` は null。監査ログ: POST ごとに通常の1行（要約に `transfer_from`・`transfer_to`・`charge_lines`）＋作った振替の ID を
  `event=created_ids`（`op=create_transfer_from_wallet_txns`・`kind=transfer`・`ids`・`wallet_txn_ids`）で1行
- **取消**: ① `reset_wallet_txns`（ids＝明細ID。reset は status 2 の明細なら作り方を問わず受ける。`result_json` は reconcile 用なので付けない）
  ② reset 後に振替が残っていれば `bulk_delete_transfers`（ids＝result.json の `transfer_ids`）。reset で振替が消えるか残るかは**未実測**。
  結果表に①②のジョブ例を出す。順番は①→②（振替を先に消すと、明細の紐づけ先が無くなった状態の扱いが未実測）
- 実測済み: 振替日＝明細日・transfer_ids は1件（入金・出金の各1件で確認）・振替にメモタグは保存されない
- 未実測: 手数料行（charge_lines の計上先・tag_ids が保存されるか）・相手口座が同期口座のときの相手側の明細・reset 後に振替が残るか

### apply_user_matchers（自動登録ルールの一括適用・非同期）

`POST /api/1/user_matchers/apply` で、指定した消込待ちの明細に**未適用の自動登録ルール**を一括適用する。
同期時にルールが発火するため、status=1 で残っている明細は原則ルール非該当。apply の出番は「**新しいルールを作った後の既存明細**」。
```json
{"op": "apply_user_matchers", "company_id": 1000001, "ids": [3000001, 3000002], "wait_seconds": 60}
```
- job 直下の有効キー: `op` / `company_id` / `note` / `ids`（必須・1〜1000件）/ `wait_seconds`（既定 60・0〜600 の整数秒）。未知キーは rc=2
  （**`stop_on_error` は受けない**＝全件を1回の POST で送るので意味が無い）。ロットIDは採番しない
- `wait_seconds` は送信後に待つ時間だけ＝書き込む内容を変えないので**指紋に入れない**（dry_run 後に変えても承認済みのまま）
- dry_run: 各明細を GET。`status == 1` 以外は ✗（API は黙ってスキップするが、意図しない指定を止める）／404 は ✗
  （**事業所に無い明細IDが1件でも混ざると API は全体が400**）／ids の重複・非整数は ✗。
  `GET /api/1/user_matchers?active=active`（スキーマの enum は active/inactive/all。`"true"` は無い）で**有効ルール数を act 別に表示**し、
  消込型（act=7「未決済取引の消込を登録」）があれば赤字で警告
- 本実行: 送る直前に同じ検証をやり直し、**✗ が1件でもあれば1件も送らない**（確認表と違う集合を送らない。dry_run をやり直す）→
  `POST /api/1/user_matchers/apply`（**クエリなし**・body `{"company_id", "wallet_txn_ids"}`）→ 応答 `{}`。
  **非同期**なので 3秒間隔で、まだ変化していない明細だけを再 GET し、`wait_seconds` まで status の変化を待つ（全件変化したら打切り。
  `wait_seconds: 0` は待たずに1回だけ GET）
- 結果表（明細ごと）: `2=ルールで消込/登録済み`／`1のまま（該当ルールなし／推測型ルール／処理中）`／`3=無視`／`4=消込中`／`6=対象外`。
  1のままの件数を赤字で警告（act=0「推測」等は status を変えない）。最後に必ず
  「**消込型ルール（act=7）は金額が近い順で古い未決済 deal に当たりうる → `detect_tsukizure` を流す**」とジョブ例を出す
- エラー: プラン限定・401/403・429・5xx・通信断は全体停止、400 は本文を表示（どちらも1回の POST なので全件 ✗）。各明細の現在の status を1回だけ表示
- `<job>.result.json`: `runs[].items[]` に `wallet_txn_id`・`status_before`・`status_after`・`changed`・`rule_matched`、run に `wait_seconds`・`waited_seconds`
- 取消: ルールで作られた取引・消込は op 側では追えない（どの deal になったかは明細 GET に出ない）。外すなら `reset_wallet_txns`
  （消込の取消）＋作られた取引の削除（act=3 なら作られた振替の削除）
- **実測**:
  - 該当する自動登録ルールが無い明細は、POST 200（応答 `{}`）のあと数分待っても status 1 のまま＝何も起きない
  - act=3「振替を登録」ルールを `bulk_create_user_matchers` で作った直後に適用: 2件は9秒、約200件は6秒で全件 status 1→2。
    作られた振替の向き・金額・日付は明細どおり＝**ルールが当たる明細は数秒で反映**し、`wait_seconds` 既定 60 で足りる
  - 未実測: act=0/1（取引）・act=7（消込）の所要時間と status の変わり方

確認表の例（値はダミー）:
```
  [自動登録ルール] 有効 50件（act=1「取引を登録」40 / act=3「振替を登録」4 / act=4「無視する取引を登録」1 / act=5「取引テンプレートを推測」2 / act=6「未決済取引の消込を推測」1 / act=7「未決済取引の消込を登録」2）
  ⚠ 消込型ルール（act=7「未決済取引の消込を登録」）が 2件 — 金額が近い順に古い未決済 deal に当たりうる。適用後に detect_tsukizure を流すこと
  [1/2] DRY-RUN apply wallet_txn=3000001 2026-10-15 入金 30,000 bank_account:4000001（サンプル銀行 本店 普通） 「AD」 status 1（消込待ち） → ルール適用の対象
  [2/2] DRY-RUN apply wallet_txn=3000002 2026-10-01 入金 200,000 bank_account:4000001（サンプル銀行 本店 普通） 「ｺｳﾌﾘ 2ｹﾝ」 status 1（消込待ち） → ルール適用の対象
  → 結果: 対象 2件（1回の POST でまとめて送る） ✗0 dry-run=2
```

### ignore_wallet_txns（明細を「無視」にする）

`POST /api/1/wallet_txns/{id}/ignore`。取引を登録しない明細（同一口座内の振替の片側・二重取込など）を「無視」にする。
```json
{"op": "ignore_wallet_txns", "company_id": 1000001, "ids": [3000001]}
```
- job 直下の有効キー: `op` / `company_id` / `note` / `ids`（必須）/ `stop_on_error`。未知キーは rc=2。ロットIDは採番しない
- dry_run: 各明細を GET。status 1 → 対象／3（無視）→「既に無視」で skip／**2（消込済み）→ ✗（API で無視できない。先に `reset_wallet_txns`）**／
  4・6 ほか → ✗。ids の重複・非整数も ✗
- 本実行: 送る直前に再 GET → POST（**クエリなし・body に company_id**）→ 送信後 GET で `status == 3`。結果は `<job>.result.json`
- エラー: 400 / 404 / 409 は本文を出して次へ。プラン限定・401/403・429・5xx は全体停止
- 取消: `reset_wallet_txns`（3→1）。結果表にジョブ例を出す
- 実測: ignore で status 1→3、`reset_wallet_txns` で 3→1 に戻る（その後 create_deal に使えた）。未実測: 4/6 明細への送信

## 4. 使い方（標準フロー）

```bash
# 1. dry_run（読み取りのみ・確認表を出力）
python3 scripts/freee_client.py run job_xxx.json
#   → 出力された確認表を自分の目で確かめる（科目・税区分・金額・日付・取引先・件数）

# 2. 確かめたら本実行（dry_run 出力の nonce を渡す）
python3 scripts/freee_client.py run job_xxx.json --confirm <nonce>

# 3. 実行後は GET で件数・金額・partner_id を確かめる

# 疎通確認（ローカル設定 selftest_company_id の事業所を GET）
python3 scripts/freee_client.py selftest
```

- ジョブJSONはどこに置いてもよい。ジョブの隣に sidecar `<job>.approved`（dry_run 成功時）と `<job>.result.json`（消込系などの本実行結果）ができる
- 事業所ごとの値（事業所別の「API登録」タグID・監査ログの保存先・selftest の事業所など）はローカル設定ファイルに置く。
  雛形は `local_config.example.json`（置き場所と読み込み順は README と雛形の説明を参照）
- エラーが出たら自動リトライせず止まる設計。400/429/500 を機械的に再送すると重複登録になりうるため、原因を見てからジョブを直して dry_run からやり直す

## 5. 対応範囲と限界

- 対応 op: `bulk_create_deals` / `bulk_create_journals` / `bulk_create_wallet_txns` / `bulk_create_transfers` /
  `bulk_create_masters` / `bulk_update_masters` / `shift_issue_date` /
  `edit_deal_details` / `edit_deal_details_inplace` / `bulk_update_deals` / `edit_manual_journal_details` /
  `bulk_delete_deals` / `bulk_delete_manual_journals` / `bulk_delete_wallet_txns` / `bulk_delete_transfers` /
  `bulk_create_user_matchers` / `update_user_matchers` / `bulk_delete_user_matchers` /
  `detect_tsukizure`（読取り専用）/ `find_lot`（読取り専用）/
  `reconcile_wallet_txns` / `reset_wallet_txns` / `create_deal_from_wallet_txns` / `apply_user_matchers` / `ignore_wallet_txns` /
  `create_transfer_from_wallet_txns`
- 消込（matching）: freee の公開 API（`POST /wallet_txns/{id}/reconcile` ほか）で行う。
  既存の消込待ち明細 × 既存の未決済 deal の消込とその取消は `reconcile_wallet_txns` / `reset_wallet_txns`（dry_run → 確認 → `--confirm`）。
  明細から取引を作る（`create_deal_from_wallet_txns`）・ルール一括適用（`apply_user_matchers`）・無視（`ignore_wallet_txns`）・
  明細から振替にする（`create_transfer_from_wallet_txns`）も op がある（実測の範囲は §3 の各節）。
  **未対応＝Web UI**: プラン限定（`not_available_plan_limited_app`）の事業所、プライベート取引にする（`create_private_deal`）
- 消込系の API は **company_id を body だけで受け、クエリに付くと400**。Python から直接叩くときは
  `client.post(path, {"company_id": cid, ...}, company_query=False)`（パス末尾を `?` で終える回避は使わない）
- `load_context()`: `account_items` / `walletables` / `sections` / `taxes` は OpenAPI 上 limit/offset を持たず全件が返る。
  これらに offset ループを回すと、同じ全件を安全弁に当たるまで何十回も取り直してしまう。
  そのためリソース表 `_LOAD_CONTEXT_MAP` にページング有無を持たせ、無いものは limit/offset を付けず1回だけ GET する。
  ページングあり（partners / items / tags・1ページ100件）も「先頭 id が前ページと同じ」「新しい行が0件」で打ち切り、
  id で重複を除く。ログに `account_items: 196件（GET 1回）` のように GET 回数を出す。
  消込 op（`_wt_context`）は partners を limit=3000 で取る都合で直接 GET する
- deal の書込み op の使い分け: 新規=`bulk_create_deals` / **ヘッダだけ直す**=`bulk_update_deals` / 明細の一部フィールドを直す=`edit_deal_details_inplace` / 明細を総入替=`edit_deal_details`
- マスタの書込み op の使い分け: 新規=`bulk_create_masters`（items / partners / tags / sections）/ **既存の名称・ショートカット・コードを直す**=`bulk_update_masters`（items / tags / sections）
- 未対応: `POST /deals/{id}/payments`（未決済 deal への一括決済登録）
- user_matchers の限界: **act=5〜9（消込系）は API 非対応＝Web UI 専用**。値の null クリアも不可（PUT で受け付けない）。優先度（`priority`）の一括並べ替えは1件ずつ `update_user_matchers` で行う（CSV インポートは全削除が前提になるため使わない）
- マスタ更新の限界（`bulk_update_masters`）: **取引先（partners）は未対応**（PUT の省略時挙動が未実測）。値を空に戻す（null クリア）・
  改名の玉突き（A→B と B→C を1ジョブで）・部門の親子関係（parent_id）・使用する/しない（available）の切替・**マスタの削除**は op なし（Web UI）
- 未対応: 任意ロジックの patch_deals（filter_fn/mutator_fn が Python）
  → 必要なら名前付き戦略（`shift_issue_date` の `date_rule` のようなもの）を `freee_client.py` に追加する。アドホックなスクリプト直書きには戻さない
- 書込み前のチェックは `freee_client.py` 内蔵の validate_before_post が担う（書込みは本 CLI に寄せ、チェックを二重実装しない）

### 一覧GETの全件取得 — `get_all()`

書込み op ではなく **Python から読むとき**の共通経路。素の一覧 GET を叩きたい場合はこれを使う。
コマンドで読むだけなら **`scripts/freee_get.py --company-id <id> <path> [--query k=v ...]`**（中でこの `get()`／`get_all()` を使う読取専用の道具。一覧は既定で全件・クエリ名と型を OpenAPI で確かめて知らないものは送らない・`--table`／`--count`／`--out`）。

```python
from freee_client import FreeeClient
c = FreeeClient(company_id=1000001)
rows = c.get_all("/api/1/wallet_txns", "wallet_txns",
                 params={"walletable_type": "bank_account", "walletable_id": 4000001,
                         "start_date": "2026-03-01", "end_date": "2026-03-31"},
                 limit=100)   # offset を 0,100,200… と自動で回して全件連結
```

- **`get()` は1ページしか返さない。返却件数が `limit` と同数なら続きがある**（freee はエラーを
  出さずサイレントに切る）。全件が必要な調査＝残高照合・未処理明細の洗い出し・**「該当なし」判定**
  では必ず `get_all()` を使うこと。単発 GET の結果で「0件＝該当なし」と言うのが事故の型
  （実在する明細を「見つからない」と誤判定する）
- **`get()` 側に「len==limit なら警告」は実装していない**。汎用 GET の応答形は
  多様でどのキーがリストかの特定が不安定＝誤警告が出て警告全体が信用されなくなるため、
  ドキュメントと `get_all` の docstring で誘導する方針
- `limit` の最大値は**エンドポイントごとに OpenAPI で確認**（wallet_txns/deals=100・
  manual_journals=500・partners/items/tags=3000）。最大値超の値を渡すと freee 側で丸められ、
  `len(page)==limit` が永遠に成立せず**1ページで打ち切られる＝取りこぼす**
- `params` に `limit` を入れると ValueError（引数との二重指定を黙って飲まない）。`params` の
  `offset` は「開始位置」として使われる
- 安全弁: `offset > 50000` で警告を出して打切り（無限ループ・暴走 GET 防止）。打切りが出たら
  期間・口座で絞って取り直す
- `get_deals()` / `get_user_matchers()` はページング済み。そのまま使ってよい。
  `get_manual_journals()` は内部で `get_all()` を使い既定 limit=100
- **ページング無しのエンドポイント（account_items / walletables / sections / taxes）に `get_all()` を使わない**
  （limit/offset が無視され同じ全件が返り続ける）。素の `get()` を1回
