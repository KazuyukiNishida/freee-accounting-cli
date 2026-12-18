# freee API ハマりポイント集

> このドキュメントは freee株式会社の公式資料ではなく、freee会計 API の利用者が実測で確かめた注意点の覚え書きです。
> API の仕様は変わります。正は freee 公式の API リファレンスと OpenAPI スキーマ（[freee/freee-api-schema](https://github.com/freee/freee-api-schema)）です。
> 本文の日付は「その日に確認した」という意味で、以後の仕様変更で変わっている可能性があります。

freee 会計 API を使う際に遭遇しやすい問題と対処法をまとめたもの。本文中の ID・金額はすべてダミー。
CLI（`scripts/freee_client.py`）の op・ジョブ JSON の書き方は `docs/cli.md` を参照。

---

## 0. ref_number（管理番号）は deal・MJ の両方にある（2026-10-21 訂正）

- `dealCreateParams` / `dealUpdateParams` / `deal` に **`ref_number`（管理番号・string）が存在**。スキーマに maxLength の記載は無いが、**実際は20文字以内**（超えると400「管理番号は20文字以内で入力してください。」実測）。実データでは空のことが多い＝自由に使える
- **振替伝票（MJ）にも 2026-07-03 から `ref_number`（maxLength 20）が追加**された。作成・更新の body で指定でき、一覧の取得では `ref_number` で前方一致の絞込ができる
  - ⚠️ 手元の OpenAPI スキーマが古い版（2026-05 頃）のままだと「MJ には ref_number が無い」と誤判断する。**スキーマは定期的に最新へ更新してから確認する**
  - **CLI のロットIDは 2026-10-27 から MJ も `ref_number` に載せる**（deal と同じ規則・既存値は上書きしない）。
    それ以前の MJ ロットは `details[].description` 末尾の ` [L…]` にしか無い＝取消は `find_lot` op が備考へ自動フォールバック
  - GET 応答の MJ `ref_number` は**未設定なら null**（スキーマの記載。deal は実データで空文字だった）
  - ⚠️ **MJ は「日付 × 管理番号（伝票番号）」が一意**（実測: 同じ issue_date・同じ ref_number の2本目が
    400「日付 YYYY-MM-DD と伝票番号 L…… の組み合わせが同じ伝票がすでに存在します。」）。deal の管理番号には
    この制約が無い（同じロットIDで同日に複数登録できる）。→ CLI は 2026-11-12 から MJ の同日2本目以降のロットIDに
    2文字の36進連番（`…01`〜`…zz`・20文字ちょうど）を付け、dry_run で同一ジョブ内／freee 既存との重複を ✗ にする
- 振替（`transferParams`）・口座明細（wallet_txns）に管理番号は無い
- **検索性**:
  - MJ: `GET /api/1/manual_journals?ref_number=…` は**前方一致**の絞込（2026-10-26 版）。完全一致が要るときは結果を手元で絞る
  - deal: `GET /api/1/deals` に管理番号の絞込は**無い**（2026-10-26 版）→ 一覧を取って手元で `ref_number` を絞る。
    `client_filter`（`deal.get(f)` でトップレベルのみ参照）でも効く。`description` は明細内なので client_filter では拾えない
  - freee Web UI の取引検索にも「管理番号」欄がある（実機確認済み）
- → この性質を利用して**一括登録のロットID**を `ref_number` に載せる（`docs/cli.md` のロットIDの節。取消は `find_lot`）

## 0-2. MJ 明細の `*_id` と `*_code` は同時に送れない（2026-10-27 追記）
- `manualJournalCreate/UpdateParams.details[]` は 2026-06-03 から `account_item_code` / `item_code` / `section_code` /
  `segment_1〜3_tag_code` を「ID の**代わりに**」指定できる（事業所のコード利用設定が有効な場合）。各 `*_id` の説明は
  「`*_code` と同時に指定できません」。**GET 応答にもコードが載る**ため、GET→PUT でそのまま送ると両方指定になる
  （取引先 `partner_id`/`partner_code` の両方指定で 400 になることを実測）
- GET 応答だけにある表示用キー（PUT に送らない）: `partner_name` / `partner_long_name` / `item_name` / `section_name` /
  `tag_names` / `segment_1〜3_tag_name`
- CLI の `edit_manual_journal_details` は両方を自動処理（`_MJ_ID_CODE_PAIRS` / `_MJ_DETAIL_STRIP_FIELDS`）
- deal の PUT（`dealUpdateParams.details[]`）には `*_code` 自体が無い（GET 応答 `deal.details[]` には7組とも載る・
  新規作成 `dealCreateParams.details[]` は MJ と同じく「ID の代わりにコード」可で同時指定不可）。
  **2026-10-27 から CLI の deal の PUT 経路はすべて明細をホワイトリスト（`_DEAL_DETAIL_PUT_ALLOWED`＝dealUpdateParams.details
  のキー全部）で絞る**: `edit_deal_details_inplace` / `bulk_update_deals`（従来から）に加え、`patch_deals` /
  `shift_issue_date` / `edit_deal_details_bulk` も `_deal_details_for_put` を通す（*_id があれば *_code を落とす→
  entry_side・*_code 等の GET 専用キーを落とす）。**コードだけの指定は PUT では error**（黙って落とすと「変えたつもりで
  変わらない」ため）
- MJ の新規作成（`bulk_create_journals`）で `*_id` と `*_code` を同時指定すると validate が dry_run で error
  （どちらを使うつもりか分からないので自動では落とさない。更新経路は従来どおり ID を採用してコードを落とす）

---

## 0-3. 税区分の一覧は事業所別 `taxes/companies/{company_id}` が正（2026-11-12 追記）
- `GET /api/1/taxes/codes` は**廃止予定**で、OpenAPI の説明に「API利用上の非推奨税区分（課税、非課税、不課税、輸出等、未選択、課税8%）は返りません」。
  実測（2026-11-12・2事業所）: `taxes/codes` 223件・`taxes/companies/{id}` 229件。**差は companies 側だけにある
  0 未選択・1 課税・3 非課税・4 輸出等・20 不課税・126 課税8%** の6件（codes だけにあるものは0件。共通コードの name / name_ja は全件同一）
- **20 不課税は available=true**（会費・寄付・保険金で普通に使う）＝`taxes/codes` で実在確認すると正しい指定を弾いてしまう。
  CLI の tax_code 実在確認は 2026-11-12 から `taxes/companies` を母集合にした
- `available` は「事業所の設定（税区分の使用設定および税率別の表示設定）を反映…false の税区分は freee会計の画面上の税区分の選択肢に
  表示されません」＝画面の選択肢の設定。229件中 201件が false（経過措置コード等）なので、CLI は false を**警告どまり**にしている
- パラメータは path の company_id と `display_category` / `available`（絞込）だけ＝ページング無し。応答行は code / name / name_ja / display_category / available

## 1. partner_name が常に null

**現象**: `GET /api/1/deals` のレスポンスに `partner_name` フィールドはあるが、常に null。

**対処**:
```
1. GET /api/1/partners?company_id=1000001&offset=0 で全取引先を取得
2. partner_id をキーにした辞書を作成
3. deals の partner_id で引いて名前を取得
```

**ページネーション**:
- `offset` パラメータを使う（0, 50, 100, ...）
- `limit` のデフォルトは 50
- `page` パラメータは使わないこと（無限ループになる）

---

## 2. ID の型が不安定

**現象**: `partner_id` や `account_item_id` が API によって int で返ったり str で返ったりする。

**対処**: 比較する前に必ず同じ型にキャストする。
```
レスポンスの JSON を解析する際に注意。
数値比較する場合は int() / Number() 等で統一する。
```

---

## 3. deals のページネーション

**パラメータ**:
- `offset`: 何件目から取得するか（デフォルト: 0）
- `limit`: 取得件数（デフォルト: 20、最大: 100）

**全件取得のパターン**:
```
offset=0&limit=100 → 100件返ってきたら
offset=100&limit=100 → 次の100件
100件未満が返ってきたら終了
```

### マスタ系 GET には limit/offset が無いものがある（2026-10-27）
- 2026-10-26 版 OpenAPI の GET parameters で確認:
  - **ページング無し**（1回で全件・limit/offset は無視される）: `account_items` / `walletables` / `sections` / `taxes/codes`（parameters 自体が無い）/ `taxes/companies/{id}`
  - **ページングあり**: `partners` / `items` / `tags`（limit 最大3000）・`segments/{id}/tags`（最大500）・`banks`（最大500）
- ページング無しのものに offset ループを回すと**毎回同じ全件が返り、「len==limit なら続きあり」が永遠に成立**する。
  旧 `load_context` はこれで安全弁（offset>5000）まで約50回 GET していた（実測: account_items 約200件が約1万件に・
  taxes も同様に重複）。**2026-10-27 修正**: リソース表 `_LOAD_CONTEXT_MAP` にページング有無を持たせ、
  無いものは1回 GET。ありのものも「先頭 id が前ページと同じ／新しい行が0件」で打ち切り・id で重複除去
- `get_all()` も limit/offset を付けて回す汎用経路なので、**ページング無しのエンドポイントには使わない**（素の `get()` を1回）

---

## 4. walletable の制約

walletables API で取得できるのは:
- `bank_account`: 銀行口座
- `credit_card`: クレジットカード
- `wallet`: 現金

取得**できない**もの:
- 買掛金
- 未払金
- その他の負債勘定

→ payments の `from_walletable_type` / `from_walletable_id` には
  口座（bank_account・credit_card・wallet）しか指定できない。負債勘定は指定できない。

---

## 5. deal の PUT 更新時の注意

### details は全件送る
- PUT で details を送ると、送った内容で**完全に上書き**される
- 既存の details を一部だけ変更したい場合も、全件を含める

### payments は送らない（買掛金計上の場合）
- payments を含めずに PUT すると、既存の payments はそのまま残る
- payments を含めて PUT すると上書きされるリスクがある
- 買掛金計上では issue_date だけ変更すればよいので payments は触らない

### partner_id を必ず含める（重要）
- partner_id を省略すると**確実にnullで上書きされて取引先が消える**
- 既存の partner_id をそのまま含めること（省略不可）
- 実際に、partner_id を省略した PUT で複数件の取引先が消え、再修正が必要になった例がある

### entry_side: "credit" は PUT/POST 両方で無視される（重大）
- PUT/POST で `entry_side: "credit"` を指定しても、**全行が debit として登録される**
- **回避策**: credit 行の amount を**負の値**（例: -10000）で送る（entry_sideは省略可）
- → freee が正しく `entry_side: "credit"` として認識し、amount は正の値で保存される
- 給料取引の PUT・POST の両方で発生を確認

### entry_side: "debit" も income deal では無視される（鏡像パターン）
- **income deal** で `entry_side: "debit"` + 正値を指定しても、**全行が credit として登録される**（上記 expense×credit の鏡像）
- 実測: 収入取引で源泉税を借方計上しようとした行が credit 扱いになった
- **回避策は同じ**: 借方計上したい行の amount を**負の値**で送る（entry_side は省略）
- `validate_before_post(kind="deal")` が income×debit×正値を事前検出してブロックする（expense×credit と同様）

### dealUpdateParams.details[] に entry_side は存在しない（＝貸借は符号で表す）
- OpenAPI を確認すると `dealUpdateParams.details[]` の有効プロパティは
  `id / tax_code / account_item_id / amount / item_id / section_id / partner_id / tag_ids /
  segment_1〜3_tag_id / description / vat` のみ。**`entry_side` というプロパティ自体が無い**
- 上記「entry_sideが無視される」の正体はこれ。**負値=控除・マイナス行**が唯一の貸借表現
- GET応答は逆に `entry_side`+**正値**で返るため、**GET→PUT のラウンドトリップには符号変換が必要**
  （GETの details をそのまま PUT すると貸方行が借方になり金額が壊れる）
- 変換規則: expense deal × `entry_side="credit"` 行 / income deal × `entry_side="debit"` 行 → amount を負値化
- 検証実績: ある事業所の1期分の全 deals（数千件）で
  `deal.amount == Σ(expense: debit=+/credit=−, income: credit=+/debit=−)` が成立（不一致0件・実測）
- `details[].id` のセマンティクス: **指定=既存行を更新 / 無指定=新規行を追加 /
  details に含まれない既存行=削除**。一部だけ直したいときも「全行送る」のはこのため
- 実装: `freee_client.py` の `edit_deal_details_inplace_bulk`（差分指定で符号変換とΣ検証を内蔵）。
  **`patch_deals` / `shift_issue_date` も 2026-10-27 から同じ規則で変換**（`_deal_details_for_put`。entry_side の付いた行
  だけ変換＝符号付きで渡した行は触らない・-abs なので二重に反転しない。明細が GET のままなら Σ==deal.amount を検証し、
  合わなければ PUT しない）。それ以前の `shift_issue_date` は GET 明細を entry_side＋正値のまま送っていた
  （複合仕訳の貸方行が借方化する潜在バグ。単一行 deal では顕在化しない）

### GET の `receipts` と PUT の `receipt_ids` は別物（証憑が外れる罠）
- GET応答の `receipts` は**オブジェクト配列**だが、`dealUpdateParams` にこのプロパティは無い。
  PUTの正規プロパティは **`receipt_ids`（integer配列）**
- GET応答をそのまま PUT に流用すると `receipts` は黙って捨てられ、`receipt_ids` も無い
  → **既存の証憑添付が外れる**（dealUpdateParams トップレベルは
  issue_date/type/company_id/due_date/partner_id/partner_code/ref_number/details/receipt_ids）
- 対策: `receipts` を strip したうえで `receipt_ids = [r["id"] for r in receipts]` を明示的に継承する。
  `freee_client.py` は `edit_deal_details_bulk` / `edit_deal_details_inplace_bulk` / `patch_deals` の
  3経路で自動継承し、PUT後 verify で証憑件数の脱落も検知する
- 同様に `deal_origin_name` / `accruals` も GET応答専用（PUTでは strip）

### 0税率の税区分に `vat` を指定すると400の可能性
- OpenAPI `details[].vat` の注記: 「税額不要な税区分（0税率）では**指定できません**」
- 預り金・対象外（tax_code=2 等）の行は GET で `vat: 0` が返るため、
  **GET値をそのまま往復させると 400 を招く**。0/None の vat は送らないこと
- `tax_code` を変更した行の旧 vat も誤額になる → 送らず freee の自動計算に委ねるのが安全
  （手動で端数調整した正値 vat のみパススルーする）

---

## 6. 日付フォーマット

- freee API の日付は `YYYY-MM-DD` 形式（ISO 8601）
- タイムゾーンは JST（ただし API では日付のみで時刻は扱わない）

---

## 7. レートリミット

- freee API のレートリミット: 3,000 リクエスト/時間
- 月次処理（数十件程度）では問題にならない
- 年度一括処理の場合は多少気をつける（取引100件×2回=200リクエスト程度）

---

## 8. エラーコード

| ステータス | 意味 | よくある原因 |
|-----------|------|-------------|
| 400 | Bad Request | パラメータ不正、必須項目不足 |
| 401 | Unauthorized | トークン期限切れ |
| 403 | Forbidden | 権限不足（アプリの権限設定を確認） |
| 404 | Not Found | deal_id が存在しない |
| 429 | Too Many Requests | レートリミット超過 |
| 500 | Internal Server Error | freee 側の障害 |

- 書込み（POST/PUT/DELETE）で 400/429/500 が返ったときに自動リトライすると、実は登録されていて二重登録になることがある。書込みは自動リトライせず、GET で実状態を確かめてから判断する

---

## 9. item_id（品目）のクリア

- deal PUT で item_id をクリアするには **item_id を省略** する
- `0` や `null` を指定するとエラーになる

---

## 10. 消込（通帳明細→取引紐付け）は 2026-10-26 から API あり（CLI の op を使う）

**「消込は API 非対応」は 2026-10-26 で失効**。freee が消込系7本を公開した
（告知 https://developer.freee.co.jp/accounting/accounting-improvement/8614 ・Non-Breaking）。

| API | 用途 | CLI |
|---|---|---|
| `POST /api/1/wallet_txns/{id}/reconcile` | 既存の消込待ち明細 × 既存の未決済 deal を紐づける（差額は `adjustment_deal` で新規取引） | **`reconcile_wallet_txns`** |
| `POST /api/1/wallet_txns/{id}/reset` | 消込済み・無視 → 未消込（消込の取消） | **`reset_wallet_txns`** |
| `POST /api/1/wallet_txns/{id}/create_deal` | 明細から新しい取引を作って消込（`deal_lines` 合計＝明細金額） | **`create_deal_from_wallet_txns`**（2026-10-27〜） |
| `POST /api/1/user_matchers/apply` | 指定明細に未適用の自動登録ルールを一括適用（**非同期**） | **`apply_user_matchers`**（2026-10-27〜） |
| `POST /api/1/wallet_txns/{id}/ignore` | 明細を「無視」に（消込済みは不可＝先に reset） | **`ignore_wallet_txns`**（2026-10-27〜） |
| `…/create_transfer`・`…/create_private_deal` | 明細から振替・プライベート取引（法人は役員貸借）を作る | `create_transfer` は `create_transfer_from_wallet_txns`（`docs/cli.md`） |

- **company_id は body だけ**。7本とも parameters は path の `id` のみで、クエリに `company_id` が付くと
  400「[company_id] 定義されていないクエリパラメータです」。`FreeeClient._request` は既定でクエリに company_id を
  自動付与するので、`client.post(path, body, company_query=False)` で送る（op は内部でそうしている）。
  パス末尾を `?` で終える回避は使わない
- 制約: `sum(deals.amount) + sum(adjustment_deal.deal_lines.amount) == 明細金額`。`deals[].amount` は正の整数、
  `deal_lines[].amount` は符号付き・0不可（明細の入出金区分と符号で貸借が決まる）。`adjustment_deal.issue_date` は明細日以前（省略で明細日）
- 同一パラメータの再送は冪等。明細が別取引で消込済み／取引が別明細で決済済みは **409**（リトライしない）
- 明細の `status`: 1=消込待ち / 2=消込済み / 3=無視 / 4=消込中 / 6=対象外。reconcile は 1 だけ、reset は 2・3 だけが対象
- **プラン限定アプリ**: 法人アドバンス／エンタープライズ・個人プレミアムのみ。プラン外は `not_available_plan_limited_app`
  （**スキーマ上は 401**、告知では 403）。2026-10-27 時点の実測では、試した範囲で止められた事業所は無かった（将来止まりうる）→ CLI は本文の code で全体停止し Web UI を案内
- 実測（reconcile・1件）: 応答 `{wallet_txn_id, deal_ids, new_deal_id: null}`／明細 status 1→2／
  deal unsettled→settled・残0／決済行は**日付＝明細日・口座＝明細の口座**／**明細は増えない**
- 実測（reconcile・数十件＝1対1とまとめ入金〔差額取引あり〕の混在）: 差額取引（new_deal_id）は adjustment_deal の符号どおりに登録される
  （負の amount → expense の取引〔例: 支払手数料・借方〕／正の amount → income の取引〔例: 売上高・貸方〕）。
  issue_date・partner・tax_code は指定どおり、`tag_ids` に指定タグ、`ref_number` にロットID、status settled・決済行は明細日×明細の口座
  （決済行にはタグが付かない）。複数 deal（最大5件）は各件 settled・残0・決済行は明細日。同日同口座の明細は増えない
- 出金明細も実測済み: bank_account の出金 ↔ expense deal、**credit_card の明細** ↔ expense deal。
  いずれも明細 status 1→2・deal settled・残0・決済行は明細日×明細の口座（credit_card の決済行は from_walletable_type=credit_card）
- reset（実測）: reset 送信で明細 status 2→1、紐づいていた deal は **settled→unsettled・残 0→明細金額・決済行 1件→0件**
  ＝消込が完全に取り消される（決済行は消える）。reset 後に同じ deal へ `reconcile_wallet_txns` で再消込できる。
  差額取引（adjustment_deal で作った deal）が reset 後に残るかは未実測
- **未実測**: wallet 口座（非同期）の明細・差額ありの消込の reset
- **create_deal（2026-10-27 スキーマ確認・op 化）**: body は `company_id`・`issue_date`（明細日以前・省略で明細日）・`ref`（20文字）・`partner_id`・
  `deal_lines[]`。行は adjustment_deal と同じ walletTxnDealLine で **`*_code` が無い**（dealCreateParams と違い ID でしか指定できない・
  additionalProperties=false）。`amount` は符号付き（明細の入出金区分と符号で貸借）。応答 `{"deal_ids": [...]}`（配列）。
  エラー応答に 409 の記載は無い。**既存の未決済 deal がある明細に使うと二重計上**（それは reconcile）→ op は同額の未決済 deal を赤字警告
- **user_matchers/apply**: body `company_id`・`wallet_txn_ids`（1〜1000）。parameters 無し＝クエリに company_id を付けない。
  **非同期**（応答 `{}` の時点では未完了）→ op は 3秒間隔で再GETして status の変化を待つ。事業所に無い明細IDが1件でも混ざると**全体が400**、
  未消込以外はスキップ。消込型ルール（act=7）は金額が近い順で古い deal に当たる → 適用後に「古い月の取引に誤って消し込まれていないか（月ズレ）」を点検する
- **ignore**: body `company_id` のみ・応答は本文なし。既に無視は冪等200、消込済みは不可（先に reset）
- `GET /api/1/user_matchers` の `active` は **enum `active`/`inactive`/`all`**（`"true"` は無い。型違いはサイレント無視の恐れ）。
  `GET /api/1/wallet_txns` には今も **`status` パラメータが無い**（2026-10-26 版）＝消込待ちの抽出は全件取得→クライアント側で `status == 1`

変わらないこと:
- `POST /api/1/deals/{id}/payments`（や payments 付き deal 作成）は **新しい wallet_txn を作成** する → 銀行インポート済み明細と二重になる。
  既存明細との紐づけは reconcile で行う
- 銀行同期された wallet_txn は DELETE 不可
- `DELETE /api/1/deals/{id}/payments/{payment_id}` で明細から消し込んだ支払行は消せない（400「明細から消し込んだ支払行のため削除できません。」
  実測）。外すのは `reset_wallet_txns`（API）か Web UI（自動で経理→登録済み→取消）
- Web UI 手順（プラン外の事業所・API に無い操作）: 口座明細 → 登録待ち → 既存取引に紐付け

### 10-2. 明細からの取引作成・無視・自動登録ルール適用の実測（2026-10-27〜11）
- create_deal（実測・出金明細1件）: `deal_lines` 1行（例: 雑費・課対仕入10%・+明細金額）→ 応答 `deal_ids=[2000001]`。GET: expense・明細日・明細金額・settled・
  partner・ref=ロットID・明細行 vat 自動計算・debit・tag_ids=指定タグ・決済行は明細日×明細の口座。明細 status 1→2。同日同口座の明細は増えない。
  タグ（例: 「API登録」）は事前に `POST /api/1/tags` で作っておく（タグが無い事業所は CLI では警告どまりなので先に作る）
- ignore/reset（実測・同じ明細）: ignore で status 1→3、`reset_wallet_txns` で 3→1 に戻る（その後 create_deal に使えた）
- apply（実測・ルール非該当の明細）: POST 200（応答 `{}`）。60秒待ち＋数分後の再GETでも status 1 のまま＝**該当する自動登録ルールが無い明細には何も起きない**。
  同期時にルールが発火するため、status=1 で残っている明細は原則ルール非該当。apply の出番は「新しいルールを作った後の既存明細」
- apply（実測・ルールが当たる明細。act=3「振替を登録」を作成した直後）: 数件は約9秒・再GET3回、約200件は約6秒・再GET2回で**全件 status 1→2**。
  `GET /transfers` の合計が明細の合計と一致（向き・金額・日付も明細どおり）＝数秒で反映、`wait_seconds` 既定60で足りる。act=0/1/7 の所要時間は未実測
- user_matchers は **description が同じでも entry_side（入金/出金）が違えば別ルールとして作成できる**（400 にならない）
  → CLI の同一ジョブ内重複の警告は description×entry_side×walletable が全部同じときだけ

---

## 11. 同期しない口座（wallet タイプ）は決済済み取引として直接登録できる（重要）

**原則**: `POST /api/1/deals/{id}/payments` は銀行インポート済み口座では二重計上になるため使わない。

**例外（これが正しい使い方）**: freee と銀行同期していない口座（`type: wallet` の現金口座）は、インポートによる wallet_txn が存在しないため、payments を含めて登録しても二重にならない。

**→ 手動管理の現金口座は、deal POST 直後に `POST /api/1/deals/{id}/payments` で即決済済みにするのが正しい。**

**判断フロー**:
```
口座のtype確認（GET /api/1/walletables）
├── type: bank_account → 銀行同期あり → payments は使わず未決済で登録し、明細と消込（§10 reconcile）
└── type: wallet       → 手動管理    → POST /api/1/deals/{id}/payments で決済済み登録OK
```

**例（現金売上・ID と金額はダミー）**:
```python
# 1. deal を POST（貸方行は amount を正の値で。income deal の売上行は credit 扱いになる）
r = requests.post(f'{BASE}/api/1/deals', headers=HEADERS, json={
    'company_id': COMPANY_ID,               # 例: 1000001
    'issue_date': '2025-03-31',
    'type': 'income',
    'amount': 10000,
    'details': [{ 'account_item_id': ACCOUNT_ITEM_ID, 'tax_code': TAX_CODE,
                  'amount': 10000, 'tag_ids': [TAG_ID] }],
})
deal_id = r.json()['deal']['id']

# 2. 現金口座（wallet）で決済済みにする
requests.post(f'{BASE}/api/1/deals/{deal_id}/payments', headers=HEADERS, json={
    'company_id': COMPANY_ID,
    'from_walletable_type': 'wallet',
    'from_walletable_id': 4000001,  # 現金口座
    'date': '2025-03-31',
    'amount': 10000,
})
```
※ 自作スクリプトから直接叩く例として示している。CLI（`freee_client.py`）を使えば監査ログ・バリデーションが自動で付く。

---

## 12. PUT /deals/{id} で optional フィールドの null送信が拒否される（2026-05-20確認）

**現象**: 2026-05-20 頃から、PUT `/api/1/deals/{id}` に `due_date: null` を含めると 400 で拒否される。
> `due_date は null を指定することはできません。`

GETで取得した既存dealには due_date/partner_id/ref_number 等が null で含まれることがあり、そのまま body にして PUT すると弾かれる。同日の早い時間には同じ形の PUT が通っていたため、freee 側の検証強化と推定。

**OpenAPI（一次情報）**: `dealUpdateParams.properties` で nullable が明示されているのは `receipt_ids` のみ。他のフィールドは null送信不可。

**対処**:
top-level だけでなく **details 内の `item_id`/`section_id`/`description`/`tag_ids` 等の null も同様に拒否**される。
そのため `freee_client.py` に**再帰 null-strip** (`_strip_none(obj)`) を実装し、書込み系の body に PUT/POST 直前で適用している。

新規 op を追加する際も、同じ経路を通せば自動で守られる。`json.dumps` で body を組み立てて直接叩くと、この対策が効かない。

**注意**: 「明示的に null をセットして既存値をクリアする」操作は freee API では受け付けない（少なくとも deal の optional fields は）。null は省略と等価扱いされる。クリアしたい場合は別エンドポイント or 不可。

## 13. 自動登録ルール（user_matchers）は API で投入できる（2026-05-29追記）

**POST/PUT/DELETE `/api/1/user_matchers`** で投入できる。CSV・Web UI での手作業より、件数が多くても API ループで足りる。
- **`condition` の値（OpenAPI仕様＋稼働中のルール100本超で実証・2026-05-29訂正）**: `0=部分一致 / 1=前方一致 / 2=後方一致 / 3=完全一致 / 4=指定なし`。銀行摘要は番号・スペースが毎回変わるので**原則 `condition=0`（部分一致）**。
  - ⚠️ 「3=部分一致」と書かれた資料があれば**誤り**（3は完全一致＝銀行摘要にマッチせずサイレント失敗）。実際に稼働して大量の明細を登録してきたルールは全て condition=0 だった。condition=3 で投入したルールがあれば要再点検
- **GETのレスポンスはトップレベルキー `data`**（`user_matchers`ではない。取り違えると0件と誤認する）。`limit` の上限は **100**（200はバリデーションエラー）→ offsetでページング
- **必須フィールド(POST)**: `act, active, condition, description, entry_side_str, priority`。`act=1`で取引を自動登録、`act=0`で推測のみ。科目は `account_item_name`（IDでなく名前）、税区分は `tax_name`
- **マッチ条件文字列は `description` フィールド**（説明文兼マッチ文字列）。取引の備考に入れたい文字は別フィールド `deal_description`
- **免税事業者は「課対仕入（控80）10%」がPOST拒否**（「この税区分は指定できません」400）→ **「課対仕入10%」を使う**（控80はインボイス経過措置=課税事業者用）
- **2026-10-01 以後の仕入れに「控80」のルールを残さない**（経過措置が80%→70%。次節「インボイス経過措置の税区分」）
- **新規ルールは同期時にしか発火せず、既存の未処理(登録待ち)明細には遡及適用されない**（`rule_matched`定義「登録時に適用」）。既存の登録待ち明細を片付けるには、ルール作成後に **CLI op `apply_user_matchers`**（`POST /api/1/user_matchers/apply`・2026-10-26 公開・非同期・§10）で明細IDを指定して適用する。Web UI「自動で経理」での一括適用はプラン限定で API が使えない事業所だけ
- 投入前に既存 `user_matchers` を GET して**重複除外**してから POST（「既にマッチするルールが存在します」400で弾かれる。description完全一致の重複が対象）
- `account_item_id` / `tag_ids` / `partner_id` / `section_id` は事前GETでID解決必須（user_matchersは名前指定だが他APIはID）
- `act=5〜9` は API で作成できない（実測。Web UI でしか作れない）

## 14. インボイス経過措置の税区分（控80→控70・2026-10-01切替）（2026-10-21 追記）
- 免税事業者等（適格請求書発行事業者以外）からの課税仕入れの控除割合は、**課税仕入れの日で決まる**: 〜2026-09-30 は80% ／ **2026-10-01〜2028-09-30 は70%** ／ 2028-10-01〜50% ／ 2030-10-01〜30% ／ 2031-10-01〜控除不可。一の免税事業者等からの課税仕入れの年間合計が1億円を超える部分は対象外（国税庁「インボイス制度に関するお知らせ 令和8年度税制改正特集」令和8年9月）
- freee は 2026-07-16 に税区分「控70」「控30」を追加。税区分コードは複数の事業所で同じ番号だった（2026-10-21 実測。GET `/api/1/taxes/companies/{id}?display_category=tax_10_e70` 等）。`available`（使えるか）は事業所で違う（例: 非対仕入（控70）が false の事業所と true の事業所がある）

| 税区分 | 控80（〜2026-09-30） | **控70（2026-10-01〜）** |
|---|---|---|
| 課対仕入 10% | 189 | **234** |
| 共対仕入 10% | 205 | **242** |
| 課対仕入 8%（軽） | 187 | **233** |
| 共対仕入 8%（軽） | 203 | **241** |

- 上のコードは実測値。使う前に自分の事業所で `taxes/companies/{id}` を引いて確かめる
- `非対仕入`・`仕返` 系は事業所の設定によって `available:false` のことがある（POST前に `available` を確認）
- 自動登録ルール（user_matchers）の `tax_name` に「課対仕入（控80）10%」等を指定したルールは、**日付で自動的に控70へは切り替わらない前提で扱う**（freee側の自動切替は未確認）。10月以後の仕入れに当たるルールは控70へ差し替える
- 取引の発生日（issue_date）で割合が決まるので、9月以前の仕入れの修正（ずらし・差替）では控80のまま正しい。日付だけ見て一律置換しない
- **CLI は 2026-10-27 から validate で突合する**: deal/MJ は明細の控NNと issue_date の期間、自動登録ルールは tax_name の控NNと実行日の割合が合わなければ dry_run で error（正しいコードを提示）。計上日と課税仕入日が違う正当な例外だけ job直下 `allow_exempt_mismatch: true`。`shift_issue_date` は検証しないので、ずらしで月をまたぐときは目視（詳細 `docs/cli.md`）

## 15. POST直前プリフライトの定型化
CLI の dry_run と本実行(`--confirm`)の間に**別のプロセス・別の担当者が同じジョブを実行しうる**（複数人・複数端末で同じ事業所を触る環境の構造的リスク）。実際に二重計上を寸前で回避した例がある。
- **`--confirm` 前にプリフライト**: ①対象partnerの当期MJ/deal件数が想定どおり（新規なら0）であること ②対象科目のPL/BS残高が登録前の値であること をGETで確認してから実行
- **dry_run で作られた承認用の控えファイルが消えている＝既に本実行された証拠**。「nonce失効→再dry_run」と機械的に判断すると二重計上に直行する。消えていたらまずfreeeの実残高を見る
- `bulk_create_journals` の dry_run が表示する `amount=` は **Σ(借方+貸方)＝実額の2倍**。確認表と突合するときは借方のみで再集計する（例: 表示 20,000 は実額 10,000）
- 監査ログ `logs/audit_YYYY-MM.jsonl`（ローカル設定 `audit_log_dir` で変更可）に POST の時刻・作業ディレクトリ・成否が残るので、実行済みかの一次確認はここを見る

## 16. manual_journals も limit=100 を守る
`GET /api/1/manual_journals` を **limit=500 で取得すると一部がサイレント欠落する**ことを実測した（1期分の取得で十数件が消えた）。wallet_txnsと同じ罠。**limit=100＋月別ループで取得し、件数を月別に照合**すること。1回のGETの結果を母集団として集計すると税区分点検・残高突合が静かに狂う。
- OpenAPI 上の limit 最大は 500（2026-10-26 版）。上の欠落は実測であり、スキーマの上限内でも起きる点に注意
- **CLI の `get_manual_journals()` は 2026-10-27 から既定 limit=100**（旧既定 500）。ページングは `get_all()` に一本化
  （戻り値は従来どおり全件・`limit`/`offset` の明示も可・limit>500 は ValueError）

## 17. 資金移動(transfers)は「同期口座が絡むか」で入口が変わる
- **銀行の未登録明細を「無視」にするのは原則ナシ**（明細を消すと後から追えない）。無視せざるを得ない状況を作らないことが先決
- **同期口座（銀行・カード）が from/to に入る資金移動を API の `bulk_create_transfers` で先に作ってはいけない**。銀行明細が孤児化し、「無視」するしか無くなる
  - dealは明細から「取引の消込」で既存dealに紐付く導線があるので API 先行でOK。**transfersにはその導線が無い**のが違い
  - 明細から振替を作るなら `POST /api/1/wallet_txns/{id}/create_transfer`（CLI `create_transfer_from_wallet_txns`）か、自動登録ルール（act=3）＋ apply を使う
- **別の形＝「口座間移動用」の walletable（残高0の手動口座）を経由する**
  - 入口: 銀行明細 → 口座間移動用（**明細側から登録＝自動登録ルール/Web UI/create_transfer**。これで明細が status=2 で消化される）
  - 出口: 口座間移動用 → 小口等（**明細が絡まないので API でOK**）
  - 結果: 口座間移動用は±0
- `bulk_create_transfers` は非同期口座間（小口現金・手動口座どうし）では必要。CLI の `bulk_create_transfers` は from/to に同期口座（bank_account・credit_card）が入ると dry_run で error にする（同期口座ガード。非同期口座と確認済みのときだけ job 直下 `allow_sync_walletable: true`）
- **transfers由来の明細は `wallet_txns` API に現れない**（BSには反映される）。残高検証は必ず **trial_bs** で行う。wallet_txnsで見ると「0件＝未計上」と誤判定する
- transfersはdetailsが無く**メモタグが付かない**ので、`description` 末尾に「（API登録）」等を入れて手動登録と区別する
  （新形式では各行の `description`。※2026-10-26 版スキーマには `from_tag_ids` と各行 `tag_ids` が載っている＝タグ付与は将来対応の余地）
- **振替先の指定は `to_walletables[]` が正（2026-10-27 追記）**: 単一振替先の `amount` / `to_walletable_id` /
  `to_walletable_type` / `description` は 2026-07-17・07-27 に deprecated（「将来廃止予定」）。新形式は
  `to_walletables: [{type, id, amount, description?, partner_id?, section_id?, item_id?, tag_ids?, segment_N_tag_id?}]`
  （1〜50行）。**行の口座キーは `type` / `id`**（`walletable_type` / `walletable_id` ではない）。旧項目との同時指定は不可。
  必須は `company_id` / `date` / `from_walletable_id` / `from_walletable_type` だけになった。
  CLI の `bulk_create_transfers` は両形式を受け付け、同期口座ガードは新形式の各行 `type` にも効く（`docs/cli.md`）

## 18. 一覧GETの新しい絞込（2026-10-26 版スキーマ・2026-10-27 追記）
- `GET /api/1/deals`: `min_due_amount`（未決済残高 due_amount の下限・**赤伝＝マイナス残は除外**）、`accruals=with`（債権債務行を応答に含める）。
  月次末の「未決済0件確認」で端数を除いた確認に使える
- `GET /api/1/manual_journals`: `ref_number`（管理番号の前方一致）
- `GET /api/1/wallet_txns`: `sort_type=created_at_desc`（明細の作成日時の降順。未指定は取引日の降順）
- `GET /api/1/account_items`: `keyword`（科目コード・科目名・ショートカット1/2 の部分一致。空白区切りで AND）
- ⚠ freee は**未知のクエリパラメータをサイレント無視して全件返す**。CLI でパラメータ名を事前検査しているのは
  `get_manual_journals`（`_MJ_QUERY_PARAMS`）と読取専用の `scripts/freee_get.py`（OpenAPI で検査）。`get_deals` / `get_all` には名前の検査が無い＝綴りは自分で確認する

## 19. 仕訳帳CSV（GET /api/1/journals）の完了statusは `uploaded`
- 非同期生成のポーリングで **`completed` を待つと無限ループ**する。完了は **`status=uploaded`**
- CSVは既定 **cp932・ヘッダなし・25列**（[3]取引日 [4]借方科目 [5]借方取引先/補助 [7]借方税区分 [8]借方金額 [10]貸方科目 [11]貸方取引先/補助 [13]貸方税区分 [14]貸方金額 [16]摘要）
- 複合仕訳は諸口を挟んだ複数行に分割され、片側が「科目空欄・金額0」で出る＝異常ではない
- `deals` を issue_date でフィルタすると**前期発生・当期決済が漏れる**。資金の再構成・通帳との1行照合は仕訳帳CSVが確実
- `walletable_balance`（with_balance）は**取得時点の残高**（翌期の仕訳も含む）。期末BS検証は `trial_bs`（fiscal_year, end_month）の closing_balance を使う

## 20. wallet_txns に `status` クエリパラメータは存在しない
- OpenAPI の query は company_id / walletable_type / walletable_id / start_date / end_date / entry_side / offset / limit のみ。**`status` は応答スキーマにしかない**
- `?status=1`（整数）を付けても**サイレント無視で全件返る**（実測: statusパラメータ有無で先頭100件のID列が完全一致・status=2 が多数混入）。「文字列だとダメ＝整数ならOK」ではない。**そもそもパラメータが存在しない**
- 未処理明細の抽出は全件offsetページング→**クライアント側で `status == 1` フィルタ**が唯一の方法
- 併せて: **transfers由来の明細は wallet_txns API に現れない**（§17 参照）

## 21. trial_pl の closing_balance は期首からの累計
- `start_month=end_month=M` を指定しても closing_balance は**単月にならず期首からの累計**（実測: 通期指定と6月単月指定が同値）
- **単月額 = closing_balance − opening_balance**（credit_amount − debit_amount と一致することを確認済み）
- trial_bs は単月指定で opening=月初残 / closing=月末残 → **前月末比は1リクエストで取れる**
- `fiscal_year` は「**期首が属する暦年**」（7月開始の2025-07〜2026-06期 → fiscal_year=2025。複数事業所で実測確認）

## 22. deal には判明している決済期日 due_date を入れる
- 通帳明細・振込データ・引落日など**支払日/入金日が判明している deal は、未決済でも due_date（決済期日）をセットする**のが望ましい。期日が freee 上での銀行突合・消込レビューの照合キーになる
- bulk_create_deals のジョブ生成時に組み込む（発生日と同日でも省略しない）。給与など「発生20日・支払月末」型は実際の振込日を入れる
- 後から入れようとすると PUT /deals/{id} の完全置換（details 再構築）が必要でリスクが高い。最初から入れるのが正
- **例外: 出金日/入金日が発生日より前（先払い。支給日計上の賞与を前倒しで振り込んだ等）の場合は due_date を付けない**。freee は `due_date < issue_date` を400「決済期日が発生日より前の日付になっているため登録できません」で拒否する（実測。スキーマに記載なし）。CLI は dry_run 段階でエラーにする（2026-10-27〜）

## 23. freee_client.py を改修したら test_freee_cli.py を必ず同時更新
- 本体に新しい kwargs を足したのにテスト側の FakeClient が未追従 → `python3 test_freee_cli.py` が **TypeError で途中停止**し、**以降のテストが1件も走らない**状態になったことがある（承認ゲートの検証がまとめて実行されていなかった）
- 途中停止は「失敗0件」に見えるので気づきにくい。**必ず最終行の「チェック件数」を見る**
- 再発防止に **シグネチャ突合のガード**がある: `inspect.signature` で FakeClient 全メソッドを本体と突合し、追随漏れを即NG化。`_VALID_OPS` の全opにFake実装があるかも検査する
- 改修フロー: ①`freee_client.py` 改修 ②`test_freee_cli.py` 追随＋新opのテスト追加 ③`python3 test_freee_cli.py` が最後まで走りNG0 ④`python3 freee_client.py selftest`（GET1本のみ・書込みなし）

## 24. 年度締め済みの期の deal は PUT できない
- `PUT /api/1/deals/{id}` が 400 `現在選択している会計年度の期首日以前の取引を編集することができません。発生日を期首日以降にするか、年度締めを巻き戻してください。` で拒否される。摘要だけの変更でも同じ。
- **年度締めの巻き戻しはAPIに無い**＝Web UI（設定→事業所の設定→年度締め）で巻き戻し→再dry_run→PUT→再締め。dry_run は通る（GETは可）ので、締め済みかは dry_run では検知できない。
- **締め済みかは GET で分かる**（2026-12-04 確認）: `GET /api/1/companies/{id}?details=true` の `fiscal_years[]` に `is_closed`（年度締め）・`month_end_date`（月締め）・`temp_month_end_date` がある。まだ作られていない次の期は一覧に出ない（その場合でも、次の期の日付の取引は登録できた）。書込みの前にこれで止めるのが安全

## 25. 税抜経理の期の突合と trial_pl の部門指定
- **税抜経理（tax_account_method=2）の期は deal 明細の `amount` が税込、`reports/trial_pl`・`trial_bs` は税抜**。明細積上げとレポートを突合するときは `amount − vat` で帳簿計上額に直す（直さないと明細が1/11多く出る）。税込経理（=0）の期は amount のまま一致する
- `reports/trial_pl` に `section_ids` を渡すと 400。部門絞込は `section_id`（単数）で1部門ずつ取る。`breakdown_display_type=section` の内訳と section_id 個別指定は一致する（検算に使える）
- 削除済み部門を `section_id` に指定すると 400「存在しないかすでに削除された部門」＝残高なしの根拠にできる

## 26. 明細（wallet_txn）の取引内容は変えられない／画面の「取引登録解除」は取引ごと消す
- 口座明細の `description`（元帳CSVの「取引内容」列）は API に更新口が無い（GET/POST/DELETE のみ）。手入力（「手」印）の明細も画面に編集ボタンは無い。変えるなら **明細を削除→作り直し→再消込**。
- **Web 画面の明細詳細「取引登録解除」は、自動で経理で明細から作った取引を削除する**（実測: 明細から作った経費の取引が消えた）。API の `POST /wallet_txns/{id}/reset` は決済行を外して取引を未決済に戻すだけで取引は残る（`docs/cli.md` の reset_wallet_txns）。**登録済み明細をやり直すときは画面の解除ではなく reset を使う**。
- 取引の復元は `POST /wallet_txns/{id}/create_deal`（company_id は body のみ・partner_id と ref は任意）。CLI の `create_deal_from_wallet_txns` は API登録タグと管理番号（ロットID）を付けるので、提出済みの元帳と列まで合わせたいときは、タグ・管理番号を付けずに API を直接叩く選択肢もある。
- 既存取引の PUT で、管理番号 `ref_number` が null のものは空文字 `""` に変わる（実測）。
- 元帳CSV（Shift_JIS）と API の description を突合するときは「～」をそろえる: CSV を cp932 で読むと U+FF5E、freee 内部は通常 U+301C（「〜」）だが U+FF5E のまま入っている明細もある。出力時はどちらも 0x8160 になるので、比較の前に両側を同じ文字に寄せる（そろえないと偽の不一致が出る）。
