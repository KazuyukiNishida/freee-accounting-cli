"""Tier1/Tier2 スモークテスト (API呼び出しなし)
   - validate_before_post: 各kindでエラー検出
   - detect_duplicates: ローカル重複検出
   - bulk_create_*: dry_runでバリデーション+プレビュー
"""
import os
import sys

# リポジトリ直下の scripts/ を import 元にする
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

# FreeeClient をtoken無しで使うためにモック化
import freee_client

class MockFreeeClient(freee_client.FreeeClient):
    """token読み込み回避用"""
    def __init__(self, company_id):
        self.company_id = company_id
        # _load_config / _load_tokens をスキップ

    @property
    def _access_token(self):
        return "DUMMY"


# タグ登録済の事業所として扱う（作り物の値を表に足す＝タグ解決の GET を起こさない）
freee_client.API_TAG_IDS[1000009] = 5000109
client = MockFreeeClient(company_id=1000009)

# === Test 1: validate_before_post (deal正常) ===
print("=" * 50)
print("Test 1: validate(deal正常)")
errs = client.validate_before_post({
    "issue_date": "2026-04-30",
    "type": "expense",
    "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 21}]
}, kind="deal")
print(f"  errors: {errs}")
assert errs == [], f"期待: 空配列 / 実際: {errs}"
print("  ✓ OK")

# === Test 2: validate(item_id=0問題) ===
print("\nTest 2: validate(item_id=0)")
errs = client.validate_before_post({
    "issue_date": "2026-04-30", "type": "expense",
    "details": [{"account_item_id": 1, "item_id": 0, "amount": 1000}]
}, kind="deal")
print(f"  errors: {errs}")
assert any("item_id" in e for e in errs)
print("  ✓ OK (item_id検出)")

# === Test 3: validate(entry_side credit + amount正値 → 警告) ===
print("\nTest 3: validate(entry_side credit + amount正値)")
errs = client.validate_before_post({
    "issue_date": "2026-04-30", "type": "expense",
    "details": [{"account_item_id": 1, "amount": 1000, "entry_side": "credit"}]
}, kind="deal")
print(f"  errors: {errs}")
assert any("credit" in e for e in errs)
print("  ✓ OK (entry_side警告)")

# === Test 4: validate(bank_account×payments) ===
print("\nTest 4: validate(bank_account×payments)")
errs = client.validate_before_post({
    "issue_date": "2026-04-30", "type": "expense",
    "details": [{"account_item_id": 1, "amount": 1000}],
    "payments": [{"from_walletable_type": "bank_account", "amount": 1000}]
}, kind="deal")
print(f"  errors: {errs}")
assert any("bank_account" in e for e in errs)
print("  ✓ OK (二重計上検出)")

# === Test 5: validate(journal両側tax_code必須) ===
print("\nTest 5: validate(journal tax_code欠落)")
errs = client.validate_before_post({
    "issue_date": "2026-04-30",
    "details": [
        {"entry_side": "debit", "account_item_id": 1, "amount": 1000, "tax_code": 21},
        {"entry_side": "credit", "account_item_id": 2, "amount": 1000},  # tax_code欠落
    ]
}, kind="journal")
print(f"  errors: {errs}")
assert any("tax_code" in e for e in errs)
print("  ✓ OK (tax_code欠落検出)")

# === Test 6: detect_duplicates ===
print("\nTest 6: detect_duplicates")
mock_deals = [
    {"id": 1, "issue_date": "2026-04-01", "partner_id": 100, "amount": 5000, "ref_number": "A"},
    {"id": 2, "issue_date": "2026-04-01", "partner_id": 100, "amount": 5000, "ref_number": "B"},  # 重複
    {"id": 3, "issue_date": "2026-04-02", "partner_id": 100, "amount": 5000, "ref_number": "C"},
    {"id": 4, "issue_date": "2026-04-03", "partner_id": 200, "amount": 3000, "ref_number": "D"},
]
dups = client.detect_duplicates(deals=mock_deals)
print(f"  重複候補: {len(dups)}件")
for d in dups:
    print(f"    {d}")
assert len(dups) == 1
assert dups[0]["count"] == 2
print("  ✓ OK")

# === Test 7: bulk_create_deals (dry_run) ===
print("\nTest 7: bulk_create_deals (dry_run)")
items = [
    {"issue_date": "2026-04-30", "type": "expense",
     "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 21}]},
    {"issue_date": "2026-04-30", "type": "income",
     "details": [{"account_item_id": 2, "amount": 5000, "tax_code": 21}]},
    # 不正: item_id=0
    {"issue_date": "2026-04-30", "type": "expense",
     "details": [{"account_item_id": 1, "item_id": 0, "amount": 1000}]},
]
results = client.bulk_create_deals(items, dry_run=True)
ok_dr = sum(1 for r in results if r.get("dry_run"))
ng = sum(1 for r in results if r.get("success") is False)
print(f"  dry-run: {ok_dr} / 失敗: {ng}")
assert ok_dr == 2
assert ng == 1
print("  ✓ OK (バリデーション失敗1件除外、2件dry-run通過)")

# === Test 8: bulk_create_journals (dry_run) ===
print("\nTest 8: bulk_create_journals (dry_run)")
items = [
    {"issue_date": "2026-04-30", "details": [
        {"entry_side": "debit", "account_item_id": 1, "amount": 1000, "tax_code": 21},
        {"entry_side": "credit", "account_item_id": 2, "amount": 1000, "tax_code": 21},
    ]},
]
results = client.bulk_create_journals(items, dry_run=True)
assert results[0].get("dry_run")
print("  ✓ OK")

print("\n" + "=" * 50)
print("全テスト通過")
