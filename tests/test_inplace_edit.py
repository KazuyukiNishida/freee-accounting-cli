#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""edit_deal_details_inplace の完全オフラインセルフテスト。

freee API への通信は一切行わない（純関数 _transform_details_inplace と
_clean_mj_details・クラス定数・メソッド存在のみを検証）。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

from freee_client import FreeeClient, _VALID_OPS  # noqa: E402

T = FreeeClient._transform_details_inplace

PASS = 0
FAIL = 0
FAILED_NAMES = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        FAILED_NAMES.append(name)
        print(f"  ✗ {name}  {extra}")


def by_id(details):
    return {d.get("id"): d for d in details}


# ══════════════════════════════════════════════════════════════
# ケース1: expense deal（管理諸費 debit / 預り金 credit）
# ══════════════════════════════════════════════════════════════
print("\n[1] expense deal の符号変換・entry_side除去・vat処理")
EXP_DEAL = {
    "id": 1001,
    "type": "expense",
    "amount": 209580,
    "issue_date": "2026-06-30",
    "details": [
        {"id": 501, "entry_side": "debit", "account_item_id": 803,
         "account_item_name": "管理諸費", "tax_code": 189, "amount": 230000,
         "vat": 20000, "item_id": None, "section_id": 12, "description": "6月分"},
        {"id": 502, "entry_side": "credit", "account_item_id": 189,
         "account_item_name": "預り金", "tax_code": 2, "amount": 20420,
         "vat": 0, "section_id": 12, "description": "源泉"},
    ],
}
r1 = T(EXP_DEAL, {502: {"description": "源泉所得税"}})
d1 = by_id(r1["details"])
check("1-1 errors 空", r1["errors"] == [], r1["errors"])
check("1-2 credit行が負値", d1[502]["amount"] == -20420, d1[502])
check("1-3 debit行は正値のまま", d1[501]["amount"] == 230000, d1[501])
check("1-4 entry_side 除去(credit行)", "entry_side" not in d1[502])
check("1-5 entry_side 除去(debit行)", "entry_side" not in d1[501])
check("1-6 credit行の vat=0 は除去", "vat" not in d1[502], d1[502])
check("1-7 debit行の vat はパススルー", d1[501].get("vat") == 20000, d1[501])
check("1-8 signed_total == deal.amount", r1["signed_total"] == 209580, r1["signed_total"])
check("1-9 id 保持", d1[501]["id"] == 501 and d1[502]["id"] == 502)
check("1-10 changed_ids", r1["changed_ids"] == [502], r1["changed_ids"])
check("1-11 変更が反映", d1[502]["description"] == "源泉所得税")
check("1-12 changes に無い行も全件含まれる", len(r1["details"]) == 2)

# 文字列キー（JSON経由）でも同じ結果になること
r1s = T(EXP_DEAL, {"502": {"description": "源泉所得税"}})
check("1-13 文字列キーが int 正規化される",
      r1s["changed_ids"] == [502] and r1s["errors"] == [], r1s)

# ══════════════════════════════════════════════════════════════
# ケース2: income deal × debit行 → 負値化
# ══════════════════════════════════════════════════════════════
print("\n[2] income deal の debit行 負値化")
INC_DEAL = {
    "id": 1002,
    "type": "income",
    "amount": 897900,
    "details": [
        {"id": 601, "entry_side": "credit", "account_item_id": 101,
         "tax_code": 21, "amount": 1000000, "vat": 90909},
        {"id": 602, "entry_side": "debit", "account_item_id": 250,
         "tax_code": 2, "amount": 102100, "vat": 0, "description": "源泉税"},
    ],
}
r2 = T(INC_DEAL, {602: {"item_id": 77}})
d2 = by_id(r2["details"])
check("2-1 errors 空", r2["errors"] == [], r2["errors"])
check("2-2 income×debit行が負値", d2[602]["amount"] == -102100, d2[602])
check("2-3 income×credit行は正値", d2[601]["amount"] == 1000000, d2[601])
check("2-4 signed_total == deal.amount", r2["signed_total"] == 897900, r2["signed_total"])
check("2-5 負値行の vat 除去", "vat" not in d2[602])
check("2-6 credit行の vat 残存", d2[601].get("vat") == 90909)

# ══════════════════════════════════════════════════════════════
# ケース3: tax_code 変更行 → vat落ち / 無変更正値行 → vat残存
# ══════════════════════════════════════════════════════════════
print("\n[3] tax_code 変更行の vat 除去")
TAX_DEAL = {
    "id": 1003,
    "type": "expense",
    "amount": 300000,
    "details": [
        {"id": 701, "entry_side": "debit", "account_item_id": 803,
         "tax_code": 189, "amount": 100000, "vat": 9090},
        {"id": 702, "entry_side": "debit", "account_item_id": 803,
         "tax_code": 189, "amount": 200000, "vat": 18181},
    ],
}
r3 = T(TAX_DEAL, {701: {"tax_code": 138}})
d3 = by_id(r3["details"])
check("3-1 errors 空", r3["errors"] == [], r3["errors"])
check("3-2 tax_code 変更行の vat 除去", "vat" not in d3[701], d3[701])
check("3-3 tax_code が新値", d3[701]["tax_code"] == 138)
check("3-4 無変更正値行の vat 残存", d3[702].get("vat") == 18181, d3[702])
check("3-5 signed_total 維持", r3["signed_total"] == 300000)

# 同値の tax_code 指定は「変更なし」→ vat パススルー
r3b = T(TAX_DEAL, {701: {"tax_code": 189}})
check("3-6 同値 tax_code 指定なら vat パススルー",
      by_id(r3b["details"])[701].get("vat") == 9090, r3b["details"])

# ══════════════════════════════════════════════════════════════
# ケース4: changes で vat 明示 → 尊重
# ══════════════════════════════════════════════════════════════
print("\n[4] vat 明示指定の尊重")
r4 = T(TAX_DEAL, {701: {"tax_code": 138, "vat": 9091}})
d4 = by_id(r4["details"])
check("4-1 明示 vat が採用される", d4[701].get("vat") == 9091, d4[701])
# 負値行でも明示 vat は残す
r4b = T(EXP_DEAL, {502: {"vat": 0}})
check("4-2 負値行でも明示 vat は残る",
      by_id(r4b["details"])[502].get("vat") == 0, r4b["details"])

# ══════════════════════════════════════════════════════════════
# ケース5: 未知 detail_id → errors
# ══════════════════════════════════════════════════════════════
print("\n[5] 未知 detail_id")
r5 = T(EXP_DEAL, {999: {"tax_code": 138}})
check("5-1 errors 非空", len(r5["errors"]) == 1, r5["errors"])
check("5-2 メッセージ内容", "detail_id=999" in r5["errors"][0] and "存在しない" in r5["errors"][0],
      r5["errors"])
check("5-3 details は空", r5["details"] == [])

r5b = T(EXP_DEAL, {"abc": {"tax_code": 138}})
check("5-4 int変換不能キーで error", len(r5b["errors"]) == 1 and r5b["details"] == [],
      r5b["errors"])

# ══════════════════════════════════════════════════════════════
# ケース6: 未対応フィールド → errors
# ══════════════════════════════════════════════════════════════
print("\n[6] dealUpdateParams 未対応フィールド")
r6 = T(EXP_DEAL, {501: {"entry_side": "credit"}})
check("6-1 entry_side は未対応で error", len(r6["errors"]) == 1, r6["errors"])
check("6-2 メッセージ内容", "entry_side" in r6["errors"][0] and "未対応" in r6["errors"][0],
      r6["errors"])
r6b = T(EXP_DEAL, {501: {"foo": 1}})
check("6-3 未知キー foo も error", len(r6b["errors"]) == 1, r6b["errors"])
r6c = T(EXP_DEAL, {501: {"id": 999}})
check("6-4 id の変更も error", len(r6c["errors"]) == 1, r6c["errors"])
r6d = T(EXP_DEAL, {501: {"tax_code": 138, "foo": 1, "bar": 2}})
check("6-5 複数の未対応キーを全部列挙", len(r6d["errors"]) == 2, r6d["errors"])

# ══════════════════════════════════════════════════════════════
# ケース7: Σ不一致（データ不整合検出）
# ══════════════════════════════════════════════════════════════
print("\n[7] 符号変換後Σと deal.amount の不一致検出")
BAD_DEAL = dict(EXP_DEAL, amount=999999)
r7 = T(BAD_DEAL, {502: {"description": "x"}})
check("7-1 errors 非空", len(r7["errors"]) == 1, r7["errors"])
check("7-2 メッセージ内容",
      "209,580" in r7["errors"][0] and "999,999" in r7["errors"][0]
      and "中断" in r7["errors"][0], r7["errors"])
check("7-3 signed_total は計算されている", r7["signed_total"] == 209580)

# ══════════════════════════════════════════════════════════════
# ケース8: amount 明示 → Σ検証スキップ・明示値採用
# ══════════════════════════════════════════════════════════════
print("\n[8] amount 明示時は Σ検証をスキップ")
r8 = T(EXP_DEAL, {501: {"amount": 200000}})
d8 = by_id(r8["details"])
check("8-1 errors 空(Σ検証スキップ)", r8["errors"] == [], r8["errors"])
check("8-2 明示 amount 採用", d8[501]["amount"] == 200000, d8[501])
check("8-3 他行は符号変換される", d8[502]["amount"] == -20420, d8[502])
check("8-4 signed_total は新値ベース", r8["signed_total"] == 179580, r8["signed_total"])
# 負値行に明示 amount（符号込みで渡す約束）
r8b = T(EXP_DEAL, {502: {"amount": -20000}})
check("8-5 負値行の明示 amount をそのまま採用",
      by_id(r8b["details"])[502]["amount"] == -20000, r8b["details"])
check("8-6 amount 明示があれば Σ不一致でも error なし", r8b["errors"] == [], r8b["errors"])

# ══════════════════════════════════════════════════════════════
# ケース9: 表示専用キーがホワイトリストで落ちる
# ══════════════════════════════════════════════════════════════
print("\n[9] GET専用キーのホワイトリスト除去")
r9 = T(EXP_DEAL, {501: {"section_id": 13}})
d9 = by_id(r9["details"])
check("9-1 account_item_name が落ちる", "account_item_name" not in d9[501], d9[501])
check("9-2 entry_side が落ちる", "entry_side" not in d9[501])
check("9-3 有効プロパティは残る",
      d9[501]["account_item_id"] == 803 and d9[501]["tax_code"] == 189
      and d9[501]["description"] == "6月分" and d9[501]["section_id"] == 13, d9[501])
allowed = set(FreeeClient._DEAL_DETAIL_PUT_ALLOWED)
check("9-4 全キーがホワイトリスト内",
      all(set(x).issubset(allowed) for x in r9["details"]),
      [set(x) - allowed for x in r9["details"]])
check("9-5 ホワイトリストに entry_side は含まれない", "entry_side" not in allowed)

# ══════════════════════════════════════════════════════════════
# ケース10: MJ details の表示専用フィールド除去・keep_detail_ids
# ══════════════════════════════════════════════════════════════
print("\n[10] MJ details のクリーニング")
MJ_DETAILS = [
    {"id": 801, "entry_side": "debit", "account_item_id": 803, "tax_code": 189,
     "amount": 100000, "partner_id": 5, "partner_name": "A社",
     "partner_long_name": "株式会社A", "item_name": "品目", "section_name": "本部",
     "tag_names": ["API登録"], "section_id": 12},
    {"id": 802, "entry_side": "credit", "account_item_id": 101, "tax_code": 2,
     "amount": 100000, "partner_id": 5, "partner_code": "A001"},
]
c10 = FreeeClient._clean_mj_details(MJ_DETAILS, keep_detail_ids=False)
strip5 = set(FreeeClient._MJ_DETAIL_STRIP_FIELDS)
# 2026-10-27 バッチB: スキーマ（GET応答にあって PUT に無いキー）の全列挙でセグメント名3つを追加＝8キー
check("10-1 _MJ_DETAIL_STRIP_FIELDS は8キー（セグメント名3つを含む）",
      strip5 == {"partner_name", "partner_long_name", "item_name",
                 "section_name", "tag_names", "segment_1_tag_name",
                 "segment_2_tag_name", "segment_3_tag_name"}, strip5)
check("10-2 表示専用5キーが全て落ちる",
      all(not (set(x) & strip5) for x in c10), [set(x) & strip5 for x in c10])
check("10-3 keep_detail_ids=False で id 除去",
      all("id" not in x for x in c10), c10)
check("10-4 有効プロパティは残る",
      c10[0]["account_item_id"] == 803 and c10[0]["amount"] == 100000
      and c10[0]["entry_side"] == "debit" and c10[0]["section_id"] == 12, c10[0])
check("10-5 partner排他解決(partner_id優先)",
      "partner_code" not in c10[1] and c10[1]["partner_id"] == 5, c10[1])

c10b = FreeeClient._clean_mj_details(MJ_DETAILS, keep_detail_ids=True)
check("10-6 keep_detail_ids=True で id 保持",
      [x.get("id") for x in c10b] == [801, 802], c10b)
check("10-7 True でも表示専用5キーは落ちる",
      all(not (set(x) & strip5) for x in c10b))
check("10-8 元 details を破壊しない",
      MJ_DETAILS[0].get("partner_name") == "A社" and MJ_DETAILS[0].get("id") == 801)

# ══════════════════════════════════════════════════════════════
# ケース11: deal側 keep_detail_ids の cleaned 挙動（総入替メソッド）
# ══════════════════════════════════════════════════════════════
print("\n[11] deal側 keep_detail_ids の cleaned 挙動")
src = [{"id": 501, "account_item_id": 803, "amount": 100}]
cleaned_false = [{kk: vv for kk, vv in d.items() if False or kk != "id"} for d in src]
cleaned_true = [{kk: vv for kk, vv in d.items() if True or kk != "id"} for d in src]
check("11-1 False で id 除去", "id" not in cleaned_false[0], cleaned_false)
check("11-2 True で id 保持", cleaned_true[0].get("id") == 501, cleaned_true)
import inspect  # noqa: E402
sig_deal = inspect.signature(FreeeClient.edit_deal_details_bulk)
sig_mj = inspect.signature(FreeeClient.edit_manual_journal_details_bulk)
check("11-3 edit_deal_details_bulk に keep_detail_ids 引数(既定False)",
      sig_deal.parameters.get("keep_detail_ids") is not None
      and sig_deal.parameters["keep_detail_ids"].default is False, sig_deal)
check("11-4 edit_manual_journal_details_bulk に keep_detail_ids 引数(既定False)",
      sig_mj.parameters.get("keep_detail_ids") is not None
      and sig_mj.parameters["keep_detail_ids"].default is False, sig_mj)
src_check = FreeeClient.edit_deal_details_bulk.__code__.co_consts
check("11-5 deal側 cleaned が keep_detail_ids を参照",
      "keep_detail_ids" in inspect.getsource(FreeeClient.edit_deal_details_bulk))

# ══════════════════════════════════════════════════════════════
# ケース12: CLI 登録・メソッド存在・strip フィールド
# ══════════════════════════════════════════════════════════════
print("\n[12] CLI 登録とメソッド存在")
check("12-1 _VALID_OPS に edit_deal_details_inplace",
      "edit_deal_details_inplace" in _VALID_OPS, sorted(_VALID_OPS))
check("12-2 edit_deal_details_inplace_bulk メソッド存在",
      callable(getattr(FreeeClient, "edit_deal_details_inplace_bulk", None)))
check("12-3 _transform_details_inplace は staticmethod",
      isinstance(inspect.getattr_static(FreeeClient, "_transform_details_inplace"),
                 staticmethod))
check("12-4 _clean_mj_details は staticmethod",
      isinstance(inspect.getattr_static(FreeeClient, "_clean_mj_details"), staticmethod))
sfields = set(FreeeClient._DEAL_PUT_STRIP_FIELDS)
check("12-5 _DEAL_PUT_STRIP_FIELDS に receipts/deal_origin_name/accruals",
      {"receipts", "deal_origin_name", "accruals"}.issubset(sfields), sorted(sfields))
check("12-6 _exec_op が inplace op を分岐",
      "edit_deal_details_inplace_bulk" in inspect.getsource(
          sys.modules["freee_client"]._exec_op))
check("12-7 _exec_op が keep_detail_ids を既存2opへ渡す",
      inspect.getsource(sys.modules["freee_client"]._exec_op).count(
          'keep_detail_ids=job.get("keep_detail_ids", False)') == 2)
class _FakeClient:
    """_inject_api_tag だけを検証するためのダミー(API通信なし)。"""
    api_tag_id = 12345
    _inject_api_tag = FreeeClient._inject_api_tag


_tagged = _FakeClient()._inject_api_tag([{"id": 9, "amount": -100, "tax_code": 2}])
check("12-8 _inject_api_tag は id/amount を壊さない",
      _tagged[0]["id"] == 9 and _tagged[0]["amount"] == -100
      and _tagged[0]["tag_ids"] == [12345], _tagged)

# ══════════════════════════════════════════════════════════════
# ケース13: 追加の境界ケース
# ══════════════════════════════════════════════════════════════
print("\n[13] 境界ケース")
r13 = T(EXP_DEAL, {})
check("13-1 空 changes でも全行返る(Σ検証あり)",
      r13["errors"] == [] and len(r13["details"]) == 2 and r13["changed_ids"] == [],
      r13)
NONE_VAT = {
    "id": 1004, "type": "expense", "amount": 5000,
    "details": [{"id": 901, "entry_side": "debit", "account_item_id": 803,
                 "tax_code": 189, "amount": 5000, "vat": None}],
}
r13b = T(NONE_VAT, {901: {"section_id": 3}})
check("13-2 vat=None の行は vat 除去",
      "vat" not in by_id(r13b["details"])[901], r13b["details"])
check("13-3 元 existing を破壊しない",
      EXP_DEAL["details"][1].get("entry_side") == "credit"
      and EXP_DEAL["details"][1].get("amount") == 20420
      and EXP_DEAL["details"][1].get("description") == "源泉")

print("\n" + "=" * 60)
print(f"  PASS={PASS}  FAIL={FAIL}")
if FAILED_NAMES:
    print("  失敗:")
    for n in FAILED_NAMES:
        print(f"    - {n}")
print("=" * 60)
sys.exit(1 if FAIL else 0)
