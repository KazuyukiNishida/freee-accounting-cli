# -*- coding: utf-8 -*-
"""validate_before_post のオフラインテスト（transfer分岐 + income deal 鏡像バグ検出）

ネットワーク・認証を一切使わないため、FreeeClient は __new__ で生成して
インスタンスメソッドだけを呼ぶ（__init__ はトークン読込を伴うので通さない）。
実行: python3 test_validator_transfers.py
"""
import sys
import os

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, _SCRIPTS)

from freee_client import FreeeClient, _VALID_OPS  # noqa: E402

# __init__ を通さずインスタンス生成（ネットワーク・トークン読込を回避）
client = FreeeClient.__new__(FreeeClient)

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f"  … {detail}" if detail and not cond else ""))


def has(errors, needle):
    return any(needle in e for e in errors)


print("=== 1. transfer 正常系 ===")
ok_body = {
    "company_id": 1000001,
    "date": "2026-06-22",
    "amount": 200000,
    "from_walletable_type": "bank_account",
    "from_walletable_id": 1234,
    "to_walletable_type": "wallet",
    "to_walletable_id": 5678,
    "description": "本店→現金",
    # 2026-07-29 同期口座ブロック追加後: bank_account を使う正常系は明示解除が必要
    "allow_sync_walletable": True,
}
errs = client.validate_before_post(ok_body, kind="transfer")
check("transfer 正常系(allow_sync_walletable) → errors==[]", errs == [], f"errors={errs}")

print("=== 1b. 同期口座ブロック（2026-07 実害の再発防止） ===")
b = dict(ok_body); b.pop("allow_sync_walletable")
errs = client.validate_before_post(b, kind="transfer")
check("bank_account×フラグなし → 同期口座ブロック",
      has(errs, "同期口座が絡む資金移動のAPI先行は禁止"), f"errors={errs}")
b = dict(ok_body); b.pop("allow_sync_walletable")
b["from_walletable_type"] = "wallet"; b["to_walletable_type"] = "credit_card"
errs = client.validate_before_post(b, kind="transfer")
check("credit_card×フラグなし → 同期口座ブロック",
      has(errs, "同期口座が絡む資金移動のAPI先行は禁止"), f"errors={errs}")
b = dict(ok_body); b.pop("allow_sync_walletable")
b["from_walletable_type"] = "wallet"; b["to_walletable_type"] = "wallet"
errs = client.validate_before_post(b, kind="transfer")
check("wallet→wallet×フラグなし → ブロックされない(非同期はAPI OK)",
      errs == [], f"errors={errs}")

print("=== 2. transfer 異常系 ===")

# 2-1. date 欠落
b = dict(ok_body); b.pop("date")
errs = client.validate_before_post(b, kind="transfer")
check("date欠落 → 'date が必要'", has(errs, "date が必要"), f"errors={errs}")

# 2-2. date 書式不正
b = dict(ok_body); b["date"] = "2026/06/22"
errs = client.validate_before_post(b, kind="transfer")
check("date書式不正(2026/06/22) → 'date フォーマット不正'",
      has(errs, "date フォーマット不正"), f"errors={errs}")

# 2-3. amount=0
b = dict(ok_body); b["amount"] = 0
errs = client.validate_before_post(b, kind="transfer")
check("amount=0 → 'amount は正の整数が必要'",
      has(errs, "amount は正の整数が必要"), f"errors={errs}")

# 2-3b. amount 負値も弾く（念のため）
b = dict(ok_body); b["amount"] = -1
errs = client.validate_before_post(b, kind="transfer")
check("amount=-1 → 'amount は正の整数が必要'",
      has(errs, "amount は正の整数が必要"), f"errors={errs}")

# 2-4. amount が文字列
b = dict(ok_body); b["amount"] = "200000"
errs = client.validate_before_post(b, kind="transfer")
check("amount='200000'(文字列) → 'amount は正の整数が必要'",
      has(errs, "amount は正の整数が必要"), f"errors={errs}")

# 2-4b. amount が bool（True は int のサブクラスなので明示除外されているか）
b = dict(ok_body); b["amount"] = True
errs = client.validate_before_post(b, kind="transfer")
check("amount=True(bool) → 'amount は正の整数が必要'",
      has(errs, "amount は正の整数が必要"), f"errors={errs}")

# 2-5. walletable_type が enum 外
b = dict(ok_body); b["from_walletable_type"] = "bank"
errs = client.validate_before_post(b, kind="transfer")
check("from_walletable_type='bank'(enum外) → 不正エラー",
      has(errs, "from_walletable_type=bank 不正"), f"errors={errs}")

# 2-6. from == to （同一口座）
b = dict(ok_body)
b["to_walletable_type"] = "bank_account"
b["to_walletable_id"] = 1234
errs = client.validate_before_post(b, kind="transfer")
check("from==to 同一口座 → '資金移動になりません'",
      has(errs, "から と to が同一口座") or has(errs, "同一口座"), f"errors={errs}")

# 2-7. to_walletable_id 欠落
b = dict(ok_body); b.pop("to_walletable_id")
errs = client.validate_before_post(b, kind="transfer")
check("to_walletable_id欠落 → 'to_walletable_id が必要'",
      has(errs, "to_walletable_id が必要"), f"errors={errs}")
# 欠落時に from==to 判定が誤発火していないこと
check("to_walletable_id欠落 → 同一口座エラーは誤発火しない",
      not has(errs, "同一口座"), f"errors={errs}")

print("=== 3. income deal の entry_side='debit' 無視バグ検出 ===")

income_debit = {
    "company_id": 1000004,
    "type": "income",
    "issue_date": "2026-06-19",
    "details": [
        {"account_item_id": 111, "tax_code": 21, "amount": 102, "entry_side": "debit"},
    ],
}
errs = client.validate_before_post(income_debit, kind="deal")
check("income + entry_side='debit' + 正値 → 検出",
      has(errs, "income deal で entry_side='debit' は無視されます"), f"errors={errs}")

income_neg = {
    "company_id": 1000004,
    "type": "income",
    "issue_date": "2026-06-19",
    "details": [
        {"account_item_id": 111, "tax_code": 21, "amount": -102},
    ],
}
errs = client.validate_before_post(income_neg, kind="deal")
check("income + 負値amount(entry_side省略) → errors==[]", errs == [], f"errors={errs}")

income_credit = {
    "company_id": 1000004,
    "type": "income",
    "issue_date": "2026-06-19",
    "details": [
        {"account_item_id": 222, "tax_code": 21, "amount": 500, "entry_side": "credit"},
    ],
}
errs = client.validate_before_post(income_credit, kind="deal")
check("income + entry_side='credit' 正値(正規の売上計上) → 誤検出しない",
      errs == [], f"errors={errs}")

print("=== 4. リグレッション: expense × credit の既存チェック ===")

expense_credit = {
    "company_id": 1000004,
    "type": "expense",
    "issue_date": "2026-06-19",
    "details": [
        {"account_item_id": 333, "tax_code": 21, "amount": 100, "entry_side": "credit"},
    ],
}
errs = client.validate_before_post(expense_credit, kind="deal")
check("expense + entry_side='credit' + 正値 → 既存チェックが検出",
      has(errs, "expense deal で entry_side='credit' は無視されます"), f"errors={errs}")

# expense × debit は正常（新チェックが expense に波及していないこと）
expense_debit = {
    "company_id": 1000004,
    "type": "expense",
    "issue_date": "2026-06-19",
    "details": [
        {"account_item_id": 333, "tax_code": 21, "amount": 100, "entry_side": "debit"},
    ],
}
errs = client.validate_before_post(expense_debit, kind="deal")
check("expense + entry_side='debit' 正値(正規) → 誤検出しない", errs == [], f"errors={errs}")

print("=== 5. CLI _VALID_OPS への2op反映 ===")
check("_VALID_OPS に bulk_create_transfers",
      "bulk_create_transfers" in _VALID_OPS, f"_VALID_OPS={sorted(_VALID_OPS)}")
check("_VALID_OPS に bulk_delete_transfers",
      "bulk_delete_transfers" in _VALID_OPS, f"_VALID_OPS={sorted(_VALID_OPS)}")
check("bulk_create_transfers メソッドが存在",
      callable(getattr(FreeeClient, "bulk_create_transfers", None)))
check("bulk_delete_transfers メソッドが存在",
      callable(getattr(FreeeClient, "bulk_delete_transfers", None)))

print("=== 6. _bulk_create dry-run 表示（transfer の from→to 付記） ===")
# dry_run 分岐は post() の手前で return するためネットワークに触れない。
# company_id だけ手で植えて呼ぶ（__init__ 未実行のため属性が無い）。
client.company_id = 1000001
import io
import contextlib

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    dr = client.bulk_create_transfers([dict(ok_body)], dry_run=True)
out = buf.getvalue()
print(out.rstrip())
check("dry-run transfer が成功(1件・dry_run=True)",
      len(dr) == 1 and dr[0].get("dry_run") is True, f"results={dr}")
check("dry-run 表示に from→to が出る",
      "bank_account:1234" in out and "wallet:5678" in out and "→" in out, f"out={out!r}")
check("dry-run 表示に amount がカンマ区切りで出る",
      "amount=200,000" in out, f"out={out!r}")

# deal の dry-run 表示には extra が付かない（リグレッション）
buf2 = io.StringIO()
with contextlib.redirect_stdout(buf2):
    client.bulk_create_deals([{
        "type": "expense", "issue_date": "2026-06-19",
        "details": [{"account_item_id": 333, "tax_code": 21, "amount": 100}],
    }], dry_run=True)
out2 = buf2.getvalue()
# 末尾の「→ 結果: …」サマリ行にも → が含まれるので、DRY-RUN行だけを取り出して判定する
dryline = next((ln for ln in out2.splitlines() if "DRY-RUN" in ln), "")
# 2026-10-27: deal は1行目の末尾に type を明示（収入dealの貸借表示の読み違い防止）。
#             transfer の from→to は付かない（先頭の並びは従来どおり）
check("deal の dry-run 表示は従来どおり(extra が付かない)",
      dryline.strip() == "[1/1] DRY-RUN deal 2026-06-19 amount=100 type=expense",
      f"dryline={dryline!r}")

print()
n_pass = sum(1 for _, ok, _ in results if ok)
n_fail = len(results) - n_pass
print(f"────────── サマリ: {n_pass}/{len(results)} PASS / {n_fail} FAIL ──────────")
if n_fail:
    for name, ok, detail in results:
        if not ok:
            print(f"  FAIL: {name}  {detail}")

# assert で最終判定
assert n_fail == 0, f"{n_fail}件 FAIL"
print("全件 PASS")
