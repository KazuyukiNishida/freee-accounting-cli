# -*- coding: utf-8 -*-
"""user_matchers（自動登録ルール）CRUD op のオフラインテスト

ネットワーク・認証を一切使わない。
- 純ロジック（validate / setマージ / actガード / NFC照合 / 重複検知 / index membership）
- API が絡む部分は GETレスポンス形のモック辞書を差し込んで検証（post/put/delete は記録のみ）

実行: python3 test_user_matchers_ops.py
"""
import os
import re
import sys

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, _SCRIPTS)

from freee_client import FreeeClient, _VALID_OPS, _exec_op  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f"  … {detail}" if detail and not cond else ""))


def has(errors, needle):
    return any(needle in e for e in errors)


def new_client(company_id=999):
    """__init__ を通さずインスタンス生成（トークン読込・通信を回避）"""
    c = FreeeClient.__new__(FreeeClient)
    c.company_id = company_id
    return c


# ══════════════════════════════════════════════════════════════
print("=== 0. CLI登録・メソッド存在 ===")
for op in ("bulk_create_user_matchers", "update_user_matchers", "bulk_delete_user_matchers"):
    check(f"_VALID_OPS に {op}", op in _VALID_OPS)
_c = new_client()
for m in ("bulk_create_user_matchers", "update_user_matchers", "bulk_delete_user_matchers",
          "get_user_matchers", "_um_index", "_um_merge_set", "_um_check_names",
          "_um_dup_descriptions", "_um_dup_item_indexes", "_um_tax_usage", "_um_index_by_id",
          "_um_act_block_reason", "_um_compare", "_um_load_name_sets"):
    check(f"method 存在: {m}", hasattr(_c, m))

import inspect  # noqa: E402
sig_post = inspect.signature(FreeeClient.post)
sig_put = inspect.signature(FreeeClient.put)
check("post に query 省略可能引数", "query" in sig_post.parameters
      and sig_post.parameters["query"].default is None, str(sig_post))
check("put に query 省略可能引数", "query" in sig_put.parameters
      and sig_put.parameters["query"].default is None, str(sig_put))
sig_del = inspect.signature(FreeeClient.bulk_delete_user_matchers)
check("bulk_delete_user_matchers は既存bulk_delete系とシグネチャ互換",
      list(sig_del.parameters) == ["self", "ids", "dry_run", "stop_on_error", "verify_get"],
      str(sig_del))


# ══════════════════════════════════════════════════════════════
print("=== 1. validate_before_post(kind='user_matcher') ===")
cli = new_client()
BASE = {
    "act": 1, "active": True, "condition": 0, "description": "ｻｶｲｾｲｶ",
    "entry_side_str": "expense", "priority": 0,
    "tax_name": "共対仕入10%", "account_item_name": "医薬品費",
}
check("正常系 → errors==[]", cli.validate_before_post(dict(BASE), kind="user_matcher") == [],
      str(cli.validate_before_post(dict(BASE), kind="user_matcher")))

b = dict(BASE); b.pop("priority")
check("priority 欠落 → 必須エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "priority が必要"))

b = dict(BASE); b["act"] = 7
errs = cli.validate_before_post(b, kind="user_matcher")
check("act=7 → API非対応でブロック", has(errs, "freee API 非対応") and has(errs, "Web UI"), str(errs))
for a in (5, 6, 8, 9):
    b = dict(BASE); b["act"] = a
    check(f"act={a} → ブロック",
          has(cli.validate_before_post(b, kind="user_matcher"), "freee API 非対応"))
for a in (0, 1, 2, 3, 4, 10, 11, 12):
    b = dict(BASE); b["act"] = a
    if a in (0, 1):
        b["tax_name"], b["account_item_name"] = "共対仕入10%", "医薬品費"
    check(f"act={a} → 通る", not has(cli.validate_before_post(b, kind="user_matcher"), "非対応"))
b = dict(BASE); b["act"] = 99
check("act=99 → 不正",
      has(cli.validate_before_post(b, kind="user_matcher"), "act=99 は不正"))

b = dict(BASE); b["condition"] = 9
check("condition=9 → 不正",
      has(cli.validate_before_post(b, kind="user_matcher"), "condition=9 は不正"))
b = dict(BASE); b["entry_side_str"] = "out"
check("entry_side_str='out' → 不正",
      has(cli.validate_before_post(b, kind="user_matcher"), "entry_side_str"))
b = dict(BASE); b["active"] = "true"
check("active が文字列 → bool必須エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "bool が必要"))
b = dict(BASE); b["priority"] = "0"
check("priority が文字列 → 整数必須エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "整数が必要"))

b = dict(BASE); b.pop("tax_name")
check("act=1 で tax_name 欠落 → 必須エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "tax_name は act=0,1"))
b = dict(BASE); b.pop("account_item_name")
check("act=1 で account_item_name 欠落 → 必須エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "account_item_name は act=0,1"))
b = dict(BASE); b["act"] = 4; b.pop("tax_name"); b.pop("account_item_name")
check("act=4(無視) は tax_name/account_item_name 不要",
      cli.validate_before_post(b, kind="user_matcher") == [])

b = dict(BASE); b["qualified_invoice_setting"] = "yes"
check("qualified_invoice_setting 不正値 → エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "qualified_invoice_setting"))
b = dict(BASE); b["qualified_invoice_setting"] = "depends_on_partner"
check("depends_on_partner で partner_name 無し → エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "partner_name の指定が必須"))
b["partner_name"] = "テスト薬品"
check("depends_on_partner + partner_name → OK",
      not has(cli.validate_before_post(b, kind="user_matcher"), "partner_name の指定が必須"))

b = dict(BASE); b["company_id"] = 999
check("body に company_id → query 誘導エラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "query"))
b = dict(BASE); b["account_item_id"] = 123
errs = cli.validate_before_post(b, kind="user_matcher")
check("IDフィールド account_item_id → 未知フィールドエラー",
      has(errs, "未知のフィールド") and has(errs, "名前ベース"), str(errs))
b = dict(BASE); b["keyword"] = "ｻｶｲ"
check("keyword → 未知フィールドエラー",
      has(cli.validate_before_post(b, kind="user_matcher"), "未知のフィールド"))

# 既存 kind への影響がないこと（回帰）
check("kind='deal' は従来どおり動く",
      has(cli.validate_before_post({"type": "expense"}, kind="deal"), "issue_date が必要"))


# ══════════════════════════════════════════════════════════════
print("=== 2. _um_act_block_reason（純関数） ===")
check("act=1 → None", FreeeClient._um_act_block_reason(1) is None)
check("act=None → None（必須チェック側で扱う）", FreeeClient._um_act_block_reason(None) is None)
check("act=7 → 理由文字列", "非対応" in (FreeeClient._um_act_block_reason(7) or ""))
check("act=13 → 不正", "不正" in (FreeeClient._um_act_block_reason(13) or ""))


# ══════════════════════════════════════════════════════════════
print("=== 3. _um_merge_set（GET現行→setマージ→PUT body） ===")
CURRENT = {
    "id": 63000001, "act": 1, "active": True, "condition": 0,
    "description": "ﾛｳﾄﾞｳｷｼﾞﾕﾝｷﾖｸ", "entry_side_str": "income", "priority": 10,
    "tax_name": "課税売上", "tax_code": 21, "account_item_name": "その他の医業収益",
    "partner_name": None, "item_name": None, "section_name": "なかはら",
    "walletable": "テスト銀行", "min_amount": None, "max_amount": None,
    "default_tag_names": ["API登録"],
    # PUT body に載せてはいけない読取専用フィールド
    "updated_at": "2026-07-01T00:00:00+09:00", "user_name": "担当者A",
    "last_updated_user_id": 1, "corrected_wallet_txn_count": 12,
    "suggested_tax_name": "課税売上", "origin_deal_id": None,
    "walletable_bank_name": "テスト銀行",
}
body, diff, notes = FreeeClient._um_merge_set(CURRENT, {"tax_name": "非課売上"})
check("diff は変更キーのみ", diff == {"tax_name": ("課税売上", "非課売上")}, str(diff))
check("body に新値が入る", body.get("tax_name") == "非課売上")
check("body は全量再送（現行の他フィールドを保持）",
      body.get("description") == "ﾛｳﾄﾞｳｷｼﾞﾕﾝｷﾖｸ" and body.get("priority") == 10
      and body.get("section_name") == "なかはら" and body.get("act") == 1)
check("読取専用/派生フィールドは body に載らない",
      not ({"id", "tax_code", "updated_at", "user_name", "last_updated_user_id",
            "corrected_wallet_txn_count", "suggested_tax_name",
            "walletable_bank_name", "origin_deal_id"} & set(body)), str(sorted(body)))
check("null フィールドは除去される（partner_name/item_name/min_amount）",
      not ({"partner_name", "item_name", "min_amount", "max_amount"} & set(body)),
      str(sorted(body)))
check("active=False は保持される（null除去に巻き込まれない）",
      FreeeClient._um_merge_set({**CURRENT, "active": False}, {})[0].get("active") is False)
check("default_tag_names は保持", body.get("default_tag_names") == ["API登録"])

body2, diff2, notes2 = FreeeClient._um_merge_set(CURRENT, {"tax_name": None})
check("set に null → 無視（diffに出ない）", diff2 == {}, str(diff2))
check("set に null → notes で警告", any("null" in n for n in notes2), str(notes2))
check("set に null → 現行値のまま", body2.get("tax_name") == "課税売上")

body3, diff3, _ = FreeeClient._um_merge_set(CURRENT, {"tax_name": "課税売上"})
check("同値のsetは diff に出ない（変更なし判定用）", diff3 == {}, str(diff3))
check("同値でも body には入る", body3.get("tax_name") == "課税売上")

body4, diff4, _ = FreeeClient._um_merge_set(CURRENT, {"account_item_id": 500})
check("未知キーは黙って捨てず body に残す（validatorが弾く）",
      body4.get("account_item_id") == 500)
check("未知キーも diff に出る", "account_item_id" in diff4)
check("未知キー入り body は validate でブロック",
      has(cli.validate_before_post(body4, kind="user_matcher"), "未知のフィールド"))

body5, diff5, _ = FreeeClient._um_merge_set(CURRENT, {"description": "ﾘｿｸ", "condition": 0})
check("複数キーのsetで変更分だけ diff", set(diff5) == {"description"}, str(diff5))


# ══════════════════════════════════════════════════════════════
print("=== 4. NFC照合（_um_check_names） ===")
import unicodedata  # noqa: E402

NFD_NAME = unicodedata.normalize("NFD", "テスト部門プラザ")
NFC_NAME = unicodedata.normalize("NFC", "テスト部門プラザ")
check("テストデータ: NFD != NFC（前提確認）", NFD_NAME != NFC_NAME)

name_sets = {
    "account_items": {"医薬品費", "その他の医業収益"},
    "partners": {"テスト薬品"},
    "items": {"源泉所得税"},
    "sections": {NFC_NAME, "なかはら"},
    "walletables": {"テスト銀行"},
    "tags": {"API登録"},
}
errs, warns = FreeeClient._um_check_names(
    {"account_item_name": "医薬品費", "section_name": NFD_NAME}, name_sets)
check("NFD入力でもNFC正規化して一致 → エラーなし", errs == [], str(errs))

errs, warns = FreeeClient._um_check_names({"account_item_name": "医薬品日"}, name_sets)
check("未登録の勘定科目名 → エラー（停止）",
      has(errs, "account_item_name") and has(errs, "未登録"), str(errs))
errs, _ = FreeeClient._um_check_names({"partner_name": "テスト薬品(株)"}, name_sets)
check("未登録の取引先名 → エラー", has(errs, "partner_name"), str(errs))
errs, _ = FreeeClient._um_check_names({"item_name": "源泉税"}, name_sets)
check("未登録の品目名 → エラー", has(errs, "item_name"), str(errs))
errs, _ = FreeeClient._um_check_names({"section_name": "しんじょう"}, name_sets)
check("未登録の部門名 → エラー", has(errs, "section_name"), str(errs))

errs, warns = FreeeClient._um_check_names({"walletable": "テスト銀行(本店)"}, name_sets)
check("未登録の口座名 → 警告（エラーにしない）",
      errs == [] and has(warns, "walletable"), f"errs={errs} warns={warns}")
errs, warns = FreeeClient._um_check_names(
    {"default_tag_names": ["API登録", "自動登録"]}, name_sets)
check("未登録のメモタグ名 → 警告", errs == [] and has(warns, "自動登録"), str(warns))
errs, warns = FreeeClient._um_check_names({"account_item_name": "医薬品費"}, {})
check("マスタ未取得（0件）→ 照合スキップ警告・エラーにしない",
      errs == [] and has(warns, "照合をスキップ"), f"errs={errs} warns={warns}")
errs, warns = FreeeClient._um_check_names({"act": 4, "description": "x"}, name_sets)
check("名前フィールド無し → errors/warnings とも空", errs == [] and warns == [])


# ══════════════════════════════════════════════════════════════
print("=== 5. description重複検知・tax_name実績・index membership ===")
INDEX = [
    {"id": 101, "description": "ｻｶｲｾｲｶ", "act": 1, "tax_name": "共対仕入10%",
     "active": True, "corrected_wallet_txn_count": 30},
    {"id": 102, "description": "ﾘｿｸ", "act": 1, "tax_name": "共対仕入10%",
     "active": True, "corrected_wallet_txn_count": 12},
    {"id": 103, "description": "ｹｰｴｽｹｰ", "act": 7, "tax_name": None,
     "active": True, "corrected_wallet_txn_count": 3},
    {"id": 104, "description": "ｵﾘｿｸ", "act": 1, "tax_name": "課対仕入10%",
     "active": False, "corrected_wallet_txn_count": 0},
]
dups = FreeeClient._um_dup_descriptions("ｻｶｲｾｲｶ", INDEX)
check("description重複を検知", [d["id"] for d in dups] == [101], str(dups))
check("重複なし → []", FreeeClient._um_dup_descriptions("ﾆﾎﾝﾘﾝｼﾖｳ", INDEX) == [])
check("自分自身は除外できる（update用）",
      FreeeClient._um_dup_descriptions("ﾘｿｸ", INDEX, exclude_id=102) == [])
check("exclude_id は文字列/整数混在でも効く",
      FreeeClient._um_dup_descriptions("ﾘｿｸ", INDEX, exclude_id="102") == [])
nfd_desc = unicodedata.normalize("NFD", "ｻｶｲｾｲｶ")
check("NFC正規化して重複判定",
      [d["id"] for d in FreeeClient._um_dup_descriptions(nfd_desc, INDEX)] == [101])
check("description が空 → []", FreeeClient._um_dup_descriptions(None, INDEX) == [])

# 同一ジョブ内（items 同士）の重複検知（2026-07-31 追加）
#   index は loop 前に1回取得するだけなので items 同士の重複は _um_dup_descriptions では拾えず、
#   2件目が freee の400「既にマッチするルールが存在します」で半端に停止していた。
job_dups = FreeeClient._um_dup_item_indexes(
    [{"description": "ｻｶｲｾｲｶ"}, {"description": "ﾘｿｸ"}, {"description": "ｻｶｲｾｲｶ"}])
check("_um_dup_item_indexes は重複itemの1-based indexを返す",
      job_dups == {("ｻｶｲｾｲｶ", None, ""): [1, 3]}, str(job_dups))  # 2026-11-12〜 キー=(description, entry_side_str, walletable)
check("重複なし → {}",
      FreeeClient._um_dup_item_indexes([{"description": "a"}, {"description": "b"}]) == {})
check("_um_dup_item_indexes も NFC正規化して判定（濁点分離を同一視）",
      list(FreeeClient._um_dup_item_indexes(
          [{"description": "ガス代"},
           {"description": unicodedata.normalize("NFD", "ガス代")}]).values()) == [[1, 2]])
check("description 無し・非dict は無視",
      FreeeClient._um_dup_item_indexes(
          [{"description": None}, "x", {}, {"description": ""}]) == {})

check("tax_name 使用実績カウント", FreeeClient._um_tax_usage("共対仕入10%", INDEX) == 2)
check("tax_name 実績0件（新税区分名の可能性）",
      FreeeClient._um_tax_usage("非課売上", INDEX) == 0)
check("tax_name None → 0", FreeeClient._um_tax_usage(None, INDEX) == 0)

by_id = FreeeClient._um_index_by_id(INDEX)
check("index membership: 存在", 101 in by_id and by_id[101]["description"] == "ｻｶｲｾｲｶ")
check("index membership: act=7 も index には出る（per-id GETは400）", 103 in by_id)
check("index membership: 不在", 999 not in by_id)
check("index membership: 壊れた行は無視",
      FreeeClient._um_index_by_id([{"id": None}, "x", {"id": "5"}]) == {5: {"id": "5"}})


# ══════════════════════════════════════════════════════════════
print("=== 6. _um_compare（送信body vs 応答） ===")
check("一致 → []", FreeeClient._um_compare({"a": 1, "b": "x"}, {"a": 1, "b": "x", "c": 9}) == [])
check("相違を検出", has(FreeeClient._um_compare({"a": 1}, {"a": 2}), "a: 送=1 実=2"))
check("default_tag_names は順序非依存",
      FreeeClient._um_compare({"default_tag_names": ["A", "B"]},
                              {"default_tag_names": ["B", "A"]}) == [])
check("default_tag_names の欠落は検出",
      FreeeClient._um_compare({"default_tag_names": ["A", "B"]},
                              {"default_tag_names": ["A"]}) != [])


# ══════════════════════════════════════════════════════════════
print("=== 7. モックAPIでの結合テスト（通信なし） ===")


class MockAPI:
    """GET/POST/PUT/DELETE を差し込むモック。呼び出しを全部記録する。"""

    def __init__(self, index_rows, show_rows=None):
        self.index_rows = [dict(r) for r in index_rows]
        self.show_rows = {r["id"]: dict(r) for r in (show_rows or index_rows)}
        self.calls = []

    # ---- 差し込み用 ----
    def get(self, path, query=None):
        self.calls.append(("GET", path, dict(query or {})))
        if path == "/api/1/user_matchers":
            q = query or {}
            active = q.get("active")
            rows = (self.index_rows if active == "all"
                    else [r for r in self.index_rows if r.get("active")])
            off, lim = q.get("offset", 0), q.get("limit", 100)
            return {"data": rows[off:off + lim]}
        m = re.match(r"^/api/1/user_matchers/(\d+)$", path)
        if m:
            rid = int(m.group(1))
            row = self.show_rows.get(rid)
            if row is None:
                raise RuntimeError("API エラー 404: not found")
            if row.get("act") in (5, 6, 7, 8, 9):
                raise RuntimeError("API エラー 400: 指定されたアクション(act)は"
                                   "このAPIでサポートされていません")
            return dict(row)
        raise AssertionError(f"想定外のGET: {path}")

    def post(self, path, body, query=None):
        self.calls.append(("POST", path, dict(query or {}), dict(body)))
        new = dict(body)
        new["id"] = 900 + len([c for c in self.calls if c[0] == "POST"])
        return new

    def put(self, path, body, query=None):
        self.calls.append(("PUT", path, dict(query or {}), dict(body)))
        rid = int(path.rsplit("/", 1)[1])
        self.show_rows[rid].update(body)
        for r in self.index_rows:
            if r["id"] == rid:
                r.update(body)
        return dict(self.show_rows[rid])

    def delete(self, path, query=None):
        self.calls.append(("DELETE", path, dict(query or {})))
        rid = int(path.rsplit("/", 1)[1])
        self.show_rows.pop(rid, None)
        self.index_rows = [r for r in self.index_rows if r["id"] != rid]
        return {}

    def of(self, method):
        return [c for c in self.calls if c[0] == method]


SHOW = [
    {"id": 101, "act": 1, "active": True, "condition": 0, "description": "ｻｶｲｾｲｶ",
     "entry_side_str": "expense", "priority": 0, "tax_name": "課対仕入10%",
     "tax_code": 138, "account_item_name": "医薬品費", "section_name": "なかはら",
     "walletable": "テスト銀行", "partner_name": None, "updated_at": "2026-07-01",
     "corrected_wallet_txn_count": 30, "user_name": "担当者A"},
    {"id": 102, "act": 1, "active": True, "condition": 0, "description": "ﾘｿｸ",
     "entry_side_str": "expense", "priority": 0, "tax_name": "課対仕入10%",
     "account_item_name": "支払利息", "updated_at": "2026-07-01",
     "corrected_wallet_txn_count": 12, "user_name": "担当者A"},
    {"id": 103, "act": 7, "active": True, "condition": 0, "description": "ｹｰｴｽｹｰ",
     "entry_side_str": "expense", "priority": 0, "tax_name": None,
     "corrected_wallet_txn_count": 3, "user_name": "担当者A"},
]
NAME_SETS = {
    "account_items": ["医薬品費", "支払利息"], "sections": ["なかはら"],
    "walletables": ["テスト銀行"], "tags": ["API登録"], "partners": ["テスト薬品"],
    "items": [],
}


def build(company_id=999, rows=None):
    api = MockAPI(rows or SHOW)
    c = new_client(company_id)
    c.get, c.post, c.put, c.delete = api.get, api.post, api.put, api.delete
    c.load_context = lambda needs: {n: [{"id": i + 1, "name": nm}
                                       for i, nm in enumerate(NAME_SETS.get(n, []))]
                                    for n in needs}
    return c, api


print("--- 7-1. get_user_matchers（ページング・active=all・キーは data） ---")
c, api = build()
rows = c.get_user_matchers()
check("index 全件取得", [r["id"] for r in rows] == [101, 102, 103], str([r["id"] for r in rows]))
check("active=all を既定で送る（無効ルールも見る）",
      api.of("GET")[0][2].get("active") == "all", str(api.of("GET")[0]))
check("company_id は query に載る", api.of("GET")[0][2].get("company_id") == 999)
c2, api2 = build(rows=[dict(SHOW[0], id=1000 + i) for i in range(250)])
check("100件超はページングして全件取れる", len(c2.get_user_matchers()) == 250)
check("ページングは offset=0,100,200,(200件未満で終了)",
      [c[2].get("offset") for c in api2.of("GET")] == [0, 100, 200], str(api2.of("GET")))

print("--- 7-2. update_user_matchers dry_run（差分表・書込みなし） ---")
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {"tax_name": "共対仕入10%"}}], dry_run=True)
check("dry_run で PUT を出さない", api.of("PUT") == [])
check("dry_run 結果に diff",
      res[0]["diff"] == {"tax_name": {"old": "課対仕入10%", "new": "共対仕入10%"}}, str(res))
check("dry_run は success=None（ゲート通過扱い）", res[0]["success"] is None)
check("tax_name の使用実績を確認表に出す（新税区分名は0件）",
      res[0]["tax_usage"] == 0, str(res[0]))
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {"tax_name": "支払利息"}}], dry_run=True)
check("使用実績のある値は件数が出る（ダミー: 実績0でない）",
      isinstance(res[0]["tax_usage"], int), str(res[0]))
c, api = build()
res = c.update_user_matchers([{"id": 102, "set": {"tax_name": "課対仕入10%"}}], dry_run=True)
check("同値setは変更なしスキップ（tax実績の判定に巻き込まれない）",
      res[0].get("skipped") is True, str(res[0]))
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {"priority": 5}}], dry_run=True)
check("名前フィールドを変更しない update は空の照合警告を出さない",
      not res[0].get("warnings"), str(res[0].get("warnings")))

print("--- 7-3. update_user_matchers 本実行（全量再送・PUT後verify） ---")
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {"tax_name": "共対仕入10%"}}], dry_run=False)
put_calls = api.of("PUT")
check("PUT が1回", len(put_calls) == 1, str(len(put_calls)))
sent = put_calls[0][3]
check("PUT の company_id は query", put_calls[0][2].get("company_id") == 999, str(put_calls[0][2]))
check("PUT body に company_id を入れない", "company_id" not in sent)
check("PUT body は全量再送（description/priority/section_name 等を維持）",
      sent.get("description") == "ｻｶｲｾｲｶ" and sent.get("priority") == 0
      and sent.get("section_name") == "なかはら" and sent.get("act") == 1, str(sent))
check("PUT body に変更値", sent.get("tax_name") == "共対仕入10%")
check("PUT body に読取専用を混ぜない",
      not ({"id", "tax_code", "updated_at", "user_name",
            "corrected_wallet_txn_count"} & set(sent)), str(sorted(sent)))
check("PUT body に null を残さない", all(v is not None for v in sent.values()))
check("PUT後に GET verify している", len([c for c in api.of("GET")
                                          if c[1] == "/api/1/user_matchers/101"]) >= 2)
check("verify 成功", res[0]["success"] is True and res[0]["verified"] is True, str(res))

print("--- 7-4. act=5〜9 は update でブロック（show GET すら投げない） ---")
c, api = build()
res = c.update_user_matchers([{"id": 103, "set": {"tax_name": "共対仕入10%"}}], dry_run=True)
check("act=7 は success=False でブロック", res[0]["success"] is False, str(res))
check("act=7 ブロック理由に Web UI 案内", "Web UI" in res[0]["error"], str(res[0]))
check("act=7 に per-id GET(show) を投げない（400回避）",
      not [c for c in api.of("GET") if c[1] == "/api/1/user_matchers/103"], str(api.of("GET")))
check("act=7 は PUT も投げない", api.of("PUT") == [])

print("--- 7-5. update の異常系 ---")
c, api = build()
res = c.update_user_matchers([{"id": 777, "set": {"priority": 5}}], dry_run=True)
check("index に無いID → エラー", res[0]["success"] is False and "存在しない" in res[0]["error"])
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {}}], dry_run=True)
check("set 空 → エラー", res[0]["success"] is False)
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {"tax_name": "課対仕入10%"}}], dry_run=True)
check("変更なし → スキップ（PUTしない）",
      res[0].get("skipped") is True and api.of("PUT") == [], str(res))
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {"account_item_name": "医薬品日"}}],
                             dry_run=True)
check("未登録の科目名 → 停止（サイレント新規作成の防止）",
      res[0]["success"] is False and has(res[0]["errors"], "未登録"), str(res))
c, api = build()
res = c.update_user_matchers([{"id": 101, "set": {"condition": 9}}], dry_run=True)
check("不正 condition → validate で停止", res[0]["success"] is False, str(res))

print("--- 7-6. bulk_create_user_matchers ---")
c, api = build()
NEW = {"act": 1, "active": True, "condition": 0, "description": "ﾆﾎﾝﾘﾝｼﾖｳ",
       "entry_side_str": "expense", "priority": 0, "tax_name": "共対仕入10%",
       "account_item_name": "医薬品費", "section_name": "なかはら",
       "walletable": "テスト銀行", "default_tag_names": ["API登録"]}
res = c.bulk_create_user_matchers([dict(NEW)], dry_run=True)
check("create dry_run は POST しない", api.of("POST") == [])
check("create dry_run は success=None", res[0]["success"] is None, str(res))
check("dry_run で tax_name 実績を出す（0件警告用）", "tax_usage" in res[0])

c, api = build()
res = c.bulk_create_user_matchers([dict(NEW)], dry_run=False)
check("POST 1回", len(api.of("POST")) == 1)
check("POST の company_id は query", api.of("POST")[0][2].get("company_id") == 999)
check("POST body に company_id を入れない", "company_id" not in api.of("POST")[0][3])
check("POST 成功で id を拾う", res[0]["success"] is True and res[0]["id"] == 901, str(res))

c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, description="ｻｶｲｾｲｶ")], dry_run=True)
check("description重複を警告（エラーにはしない）",
      res[0]["success"] is None and res[0]["dup_ids"] == [101], str(res))

c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, description="ｻｶｲｾｲｶ")], dry_run=True)
check("既存重複でも POST 対象から外さない（警告のみ・確認表は出る）",
      res[0]["dry_run"] is True, str(res))

# 同一ジョブ内の description 重複も dry_run で警告する（2026-07-31 追加・エラーにはしない）
c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, description="ﾆﾎﾝﾘﾝｼﾖｳ"),
                                   dict(NEW, description="ﾆﾎﾝﾘﾝｼﾖｳ")], dry_run=True)
check("ジョブ内重複を検知して相手のitem番号を返す",
      [r["dup_job_indexes"] for r in res] == [[2], [1]], str(res))
check("ジョブ内重複はエラーにしない（success=None のまま）",
      all(r["success"] is None for r in res), str(res))
check("ジョブ内重複でも POST しない（dry_run）", api.of("POST") == [])
c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, description="ﾆﾎﾝﾘﾝｼﾖｳ"),
                                   dict(NEW, description="ﾆﾎﾝﾘﾝｼﾖｳ2")], dry_run=True)
check("重複しない items では警告なし",
      [r["dup_job_indexes"] for r in res] == [[], []], str(res))
c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, description="ｻｶｲｾｲｶ"),
                                   dict(NEW, description="ｻｶｲｾｲｶ")], dry_run=True)
check("既存重複(dup_ids)とジョブ内重複(dup_job_indexes)は併存",
      res[0]["dup_ids"] == [101] and res[0]["dup_job_indexes"] == [2], str(res[0]))

c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, act=7)], dry_run=True)
check("act=7 の新規作成はブロック", res[0]["success"] is False, str(res))

c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, company_id=12345)], dry_run=True)
check("body の company_id が別法人 → 停止",
      res[0]["success"] is False and "不一致" in res[0]["error"], str(res))
c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, company_id=999)], dry_run=True)
check("body の company_id が同一 → 除去して継続", res[0]["success"] is None, str(res))

c, api = build()
res = c.bulk_create_user_matchers([dict(NEW, account_item_name="医薬品日")], dry_run=True)
check("未登録科目名の新規作成 → 停止", res[0]["success"] is False, str(res))

print("--- 7-7. bulk_delete_user_matchers（index membership 判定） ---")
c, api = build()
res = c.bulk_delete_user_matchers([101, 103, 777], dry_run=True)
check("delete dry_run は DELETE しない", api.of("DELETE") == [])
check("per-id GET(show) を使わない（act=5〜9の不在誤判定を回避）",
      not [x for x in api.of("GET") if re.match(r"^/api/1/user_matchers/\d+$", x[1])],
      str(api.of("GET")))
check("index GET は1回だけ（全件ページング）", len(api.of("GET")) == 1, str(api.of("GET")))
check("act=7 を『不在』と誤判定しない",
      res[1]["exists"] is True and res[1]["api_unsupported_act"] is True, str(res[1]))
check("存在しないIDはスキップ",
      res[2].get("skipped") is True and res[2]["exists"] is False, str(res[2]))
check("確認表用に description/act/tax_name を返す",
      res[0]["description"] == "ｻｶｲｾｲｶ" and res[0]["act"] == 1
      and res[0]["tax_name"] == "課対仕入10%", str(res[0]))

c, api = build()
res = c.bulk_delete_user_matchers([101, 102], dry_run=False)
check("DELETE 2回", len(api.of("DELETE")) == 2)
check("DELETE の company_id は query", api.of("DELETE")[0][2].get("company_id") == 999)
check("削除後verify（index再取得）で消失確認",
      all(r.get("verified") is True for r in res if r.get("success")), str(res))

c, api = build()
res = c.bulk_delete_user_matchers([101], dry_run=True, verify_get=False)
check("verify_get=False なら index を引かない", api.of("GET") == [], str(api.of("GET")))


# ══════════════════════════════════════════════════════════════
print("=== 8. CLI ディスパッチャ（_exec_op）経由 ===")
c, api = build()
rc = _exec_op(c, "update_user_matchers",
              {"company_id": 999, "items": [{"id": 101, "set": {"priority": 5}}]},
              dry_run=True)
check("_exec_op update_user_matchers dry_run → rc=0", rc == 0, f"rc={rc}")
c, api = build()
rc = _exec_op(c, "update_user_matchers",
              {"company_id": 999, "items": [{"id": 103, "set": {"priority": 5}}]},
              dry_run=True)
check("_exec_op act=7 ブロック → rc=1（sidecarが作られない）", rc == 1, f"rc={rc}")
c, api = build()
rc = _exec_op(c, "bulk_create_user_matchers",
              {"company_id": 999, "items": [dict(NEW)]}, dry_run=True)
check("_exec_op bulk_create_user_matchers dry_run → rc=0", rc == 0, f"rc={rc}")
c, api = build()
rc = _exec_op(c, "bulk_delete_user_matchers",
              {"company_id": 999, "ids": [101]}, dry_run=True)
check("_exec_op bulk_delete_user_matchers dry_run → rc=0", rc == 0, f"rc={rc}")
c, api = build()
rc = _exec_op(c, "update_user_matchers", {"company_id": 999, "items": []}, dry_run=True)
check("items 空 → rc=2", rc == 2, f"rc={rc}")
c, api = build()
rc = _exec_op(c, "bulk_delete_user_matchers", {"company_id": 999, "ids": []}, dry_run=True)
check("ids 空 → rc=2", rc == 2, f"rc={rc}")


# ══════════════════════════════════════════════════════════════
ng = [r for r in results if not r[1]]
print("\n" + "=" * 60)
print(f"合計 {len(results)}件 / PASS {len(results) - len(ng)} / FAIL {len(ng)}")
for name, _, detail in ng:
    print(f"  FAIL: {name}  {detail}")
sys.exit(1 if ng else 0)
