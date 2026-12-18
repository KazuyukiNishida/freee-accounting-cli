#!/usr/bin/env python3
"""freee_client.py CLI ディスパッチャの検証。
本番freeeは叩かず FreeeClient をFakeに差し替えてゲート全経路を確認。"""
import contextlib
import importlib.util
import io
import json
import inspect
import os
import sys
import tempfile
import unicodedata

# 一部の検証は freee 公式の OpenAPI スキーマ（freee/freee-api-schema）と突き合わせる。
# スキーマは公開版には同梱していない（README「OpenAPI スキーマの入手」の手順で reference/openapi/ に置く）。
_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "reference", "openapi",
                            "v2020_06_15", "open-api-3", "api-schema.json")
if not os.path.isfile(_SCHEMA_PATH):
    print("SKIP（未実行）: OpenAPI スキーマ reference/openapi/v2020_06_15/open-api-3/api-schema.json が無い。"
          "README の手順で置いてから実行してください")
    sys.exit(0)

# 検証対象は「このテストと同じディレクトリの freee_client.py」。
# 絶対パス直書きだとチェックアウト先・worktree・別マシンで別実体を検証してしまう。
SPEC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "freee_client.py")
spec = importlib.util.spec_from_file_location("freee_client", SPEC)
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)

# 事業所→API登録タグの表（本来はローカル設定 api_tag_ids）に、テスト用の作り物を足す。
# ローカル設定の有無で結果が変わらないようにするため（実在の事業所ID・タグIDはテストに書かない）。
TEST_API_TAG_IDS = {1000001: 5000101, 1000005: 5000105, 1000007: 5000107}
fc.API_TAG_IDS.update(TEST_API_TAG_IDS)

ok_all = True
_counts = {"ok": 0, "ng": 0}
_ng_names = []

# fc.FreeeClient は後段(セクション3)で FakeClient に差し替わる。
# freee_client.py 内の staticmethod は module global の `FreeeClient` を参照するため
# (例: _um_merge_set → FreeeClient._strip_none)、実ロジック検証は差し替え前に置くこと。
_RealFreeeClient = fc.FreeeClient


def chk(name, cond):
    global ok_all
    ok_all &= bool(cond)
    _counts["ok" if cond else "ng"] += 1
    if not cond:
        _ng_names.append(name)
    print(("✅" if cond else "❌") + " " + name)


# ── 1. 純関数 ──
a = {"op": "x", "company_id": 1, "items": [{"a": 1}], "note": "hello"}
b = {"op": "x", "company_id": 1, "items": [{"a": 1}], "note": "DIFFERENT note"}
c = {"op": "x", "company_id": 1, "items": [{"a": 2}]}
chk("指紋: noteは無視され同一", fc._payload_fingerprint(a) == fc._payload_fingerprint(b))
chk("指紋: items変化で変わる", fc._payload_fingerprint(a) != fc._payload_fingerprint(c))

pf = fc._build_client_filter([{"field": "type", "op": "eq", "value": "expense"},
                              {"field": "partner_id", "op": "in", "value": [1, 2]}])
chk("client_filter eq+in 一致", pf({"type": "expense", "partner_id": 2}) is True)
chk("client_filter eq不一致", pf({"type": "income", "partner_id": 2}) is False)

df1 = fc._build_date_fn({"kind": "fixed", "date": "2026-03-31"})
chk("date_fn fixed", df1({"issue_date": "2025-01-01"}) == "2026-03-31")
df2 = fc._build_date_fn({"kind": "month_end_of_issue"})
chk("date_fn 月末", df2({"issue_date": "2026-02-10"}) == "2026-02-28")
try:
    fc._build_date_fn({"kind": "bogus"})
    chk("date_fn 未知kindで例外", False)
except ValueError:
    chk("date_fn 未知kindで例外", True)


# ── 2. edit_deal_details_bulk 直接検証 (実FreeeClient + Stub HTTP) ──
class StubClient(fc.FreeeClient):
    """実FreeeClientをStubHTTPで動かす(認証/通信スキップ)"""
    def __init__(self, company_id):
        self.company_id = company_id
        self.calls = []
        self._request_handler = None

    def _request(self, method, path, query=None, body=None, company_query=True):
        # query も記録する(user_matchers は company_id を query に載せるのが正・要検証)
        # company_query も記録する(消込系は False＝クエリに company_id を付けないのが正・2026-10-27)
        self.calls.append({"method": method, "path": path, "body": body, "query": query,
                           "company_query": company_query})
        if self._request_handler:
            return self._request_handler(method, path, query, body)
        return {}


existing = {
    "deal": {
        "id": 999, "company_id": 1000001,
        "type": "expense", "issue_date": "2026-03-31",
        "partner_id": 12345, "ref_number": "X-1",
        "due_amount": 0, "status": "settled", "amount": 5000,
        "details": [
            {"id": 11, "account_item_id": 100, "amount": 5000, "entry_side": "debit", "tax_code": 21}
        ],
        "payments": [{"id": 77, "from_walletable_type": "bank_account", "amount": 5000}],
    }
}
new_details = [
    {"id": 11, "account_item_id": 200, "amount": 3000, "entry_side": "debit", "tax_code": 21},
    {"account_item_id": 300, "amount": 2000, "entry_side": "debit", "tax_code": 21},
]
after = {"deal": {"id": 999, "issue_date": "2026-03-31", "amount": 5000,
                   "details": [{"account_item_id": 200, "amount": 3000},
                               {"account_item_id": 300, "amount": 2000}]}}


def make_seq_handler(sequence):
    """GET連続呼び出しで sequence の順に応答するハンドラ"""
    state = {"i": 0}

    def h(method, path, query, body):
        if method == "GET":
            r = sequence[min(state["i"], len(sequence) - 1)]
            state["i"] += 1
            return r
        if method == "PUT":
            return after
        return {}
    return h


# (EA) 正常編集
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([existing, after])
r = sc.edit_deal_details_bulk([{"deal_id": 999, "details": new_details}])
chk("EA: success=True", r[0].get("success") is True)
chk("EA: verified=True (count/Σ一致)", r[0].get("verified") is True)
put_call = next(c for c in sc.calls if c["method"] == "PUT")
chk("EA: PUT body から payments 除外", "payments" not in put_call["body"])
chk("EA: PUT body の partner_id 継承", put_call["body"].get("partner_id") == 12345)
chk("EA: PUT body の issue_date 継承", put_call["body"].get("issue_date") == "2026-03-31")
chk("EA: PUT body read-only除去(status/amount/due_amount/id/payments・OpenAPI準拠)",
    all(k not in put_call["body"] for k in ("status", "amount", "due_amount", "id", "payments")))
chk("EA: PUT body の type 継承(OpenAPI required)",
    put_call["body"].get("type") == "expense")
chk("EA: PUT body の ref_number 継承(OpenAPI optional)",
    put_call["body"].get("ref_number") == "X-1")
chk("EA: detailsから stale 'id' 除去",
    all("id" not in d for d in put_call["body"]["details"]))
chk("EA: 各detailにAPI登録タグ付与(1000001=5000101)",
    all(5000101 in d.get("tag_ids", []) for d in put_call["body"]["details"]))

# (EB) details空 → 拒否
sc = StubClient(1000001)
r = sc.edit_deal_details_bulk([{"deal_id": 999, "details": []}])
chk("EB: 空detailsは拒否", r[0].get("success") is False and "details" in r[0].get("error", ""))
chk("EB: HTTP呼び出しなし", len(sc.calls) == 0)

# (EC) deal_id欠落 → 拒否
sc = StubClient(1000001)
r = sc.edit_deal_details_bulk([{"details": [{"account_item_id": 1, "amount": 1}]}])
chk("EC: deal_id欠落は拒否", r[0].get("success") is False and "deal_id" in r[0].get("error", ""))
chk("EC: HTTP呼び出しなし", len(sc.calls) == 0)

# (ED) dry_run: PUT呼び出しゼロ・verify GETもなし
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: existing if m == "GET" else {}
r = sc.edit_deal_details_bulk([{"deal_id": 999, "details": new_details}], dry_run=True)
chk("ED: dry_run は success=None", r[0].get("success") is None and r[0].get("dry_run") is True)
chk("ED: dry_run はPUT呼ばない", not any(c["method"] == "PUT" for c in sc.calls))
chk("ED: dry_run はGETを1回のみ(verify無し)",
    sum(1 for c in sc.calls if c["method"] == "GET") == 1)
chk("ED: dry_run diff: 件数記録",
    r[0]["old"]["details_count"] == 1 and r[0]["new"]["details_count"] == 2)

# (EE) item内 partner_id 上書き
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([existing, after])
r = sc.edit_deal_details_bulk(
    [{"deal_id": 999, "partner_id": 99999, "details": new_details}])
put = next(c for c in sc.calls if c["method"] == "PUT")
chk("EE: item内 partner_id 上書き反映", put["body"].get("partner_id") == 99999)

# (EG) null フィールド strip: 既存dealのdue_date/partner_id/ref_numberがnull → PUT bodyから除去
existing_with_nulls = {
    "deal": {
        "id": 999, "company_id": 1000001,
        "type": "expense", "issue_date": "2026-03-31",
        "due_date": None, "partner_id": None, "ref_number": None,
        "due_amount": 0, "status": "settled", "amount": 5000,
        "details": [
            {"id": 11, "account_item_id": 100, "amount": 5000, "entry_side": "debit", "tax_code": 21}
        ],
    }
}
after_with_nulls = {"deal": {"id": 999, "issue_date": "2026-03-31", "amount": 5000,
                              "details": [{"account_item_id": 200, "amount": 5000}]}}
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([existing_with_nulls, after_with_nulls])
r = sc.edit_deal_details_bulk(
    [{"deal_id": 999, "details": [{"account_item_id": 200, "amount": 5000, "entry_side": "debit", "tax_code": 21}]}])
put_n = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("EG: null due_date は PUT body に含まれない", "due_date" not in put_n)
chk("EG: null partner_id は PUT body に含まれない", "partner_id" not in put_n)
chk("EG: null ref_number は PUT body に含まれない", "ref_number" not in put_n)
chk("EG: 必須の type は維持", put_n.get("type") == "expense")
chk("EG: 必須の issue_date は維持", put_n.get("issue_date") == "2026-03-31")

# (EK) _strip_none 直接テスト (再帰: dict/list/scalar)
chk("EK: top-level null除去", fc.FreeeClient._strip_none({"a": 1, "b": None}) == {"a": 1})
chk("EK: ネスト dict null除去",
    fc.FreeeClient._strip_none({"d": {"x": None, "y": 2}}) == {"d": {"y": 2}})
chk("EK: list内のdictのnull除去",
    fc.FreeeClient._strip_none({"details": [{"item_id": None, "amount": 100}]})
    == {"details": [{"amount": 100}]})
chk("EK: list内のNone要素も除去",
    fc.FreeeClient._strip_none({"xs": [1, None, 2]}) == {"xs": [1, 2]})
chk("EK: tag_ids等の int list は保持",
    fc.FreeeClient._strip_none({"tag_ids": [5000101, 1, 2]}) == {"tag_ids": [5000101, 1, 2]})
chk("EK: 元dict非破壊", (lambda x: (fc.FreeeClient._strip_none(x), x == {"a": None})[1])({"a": None}))

# (EL) edit_deal_details で details内 item_id=null も strip される (本日の本物バグ)
existing_with_detail_nulls = {
    "deal": {
        "id": 999, "company_id": 1000001,
        "type": "expense", "issue_date": "2026-03-31", "partner_id": 12345,
        "details": [
            {"id": 11, "account_item_id": 100, "amount": 5000,
             "entry_side": "debit", "tax_code": 21,
             "item_id": None, "section_id": None, "tag_ids": None, "description": None}
        ],
    }
}
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([existing_with_detail_nulls, after_with_nulls])
new_d = [{"account_item_id": 200, "amount": 3000, "entry_side": "debit", "tax_code": 21,
          "item_id": None, "section_id": None}]  # 新明細にもnull混入を模す
sc.edit_deal_details_bulk([{"deal_id": 999, "details": new_d}])
put_d = next(c for c in sc.calls if c["method"] == "PUT")["body"]
det0 = put_d["details"][0]
chk("EL: detail内 item_id=null strip", "item_id" not in det0)
chk("EL: detail内 section_id=null strip", "section_id" not in det0)
chk("EL: detail必須(account_item_id/amount) 維持",
    det0.get("account_item_id") == 200 and det0.get("amount") == 3000)
chk("EL: detail tag_ids は (API登録タグで)空でない list",
    isinstance(det0.get("tag_ids"), list) and 5000101 in det0["tag_ids"])

# (EM) advisor指摘: _inject_api_tag が tag_ids=None で TypeError しないこと
sc_safe = StubClient(1000001)
out = sc_safe._inject_api_tag([
    {"account_item_id": 1, "amount": 100, "tag_ids": None},      # None
    {"account_item_id": 2, "amount": 200},                        # 欠落
    {"account_item_id": 3, "amount": 300, "tag_ids": [42]},       # 既存list
    {"account_item_id": 4, "amount": 400, "tag_ids": "garbage"},  # 非list
])
chk("EM: tag_ids=None でも TypeError出さず", isinstance(out[0]["tag_ids"], list))
chk("EM: tag_ids=None からAPI登録タグ付与", 5000101 in out[0]["tag_ids"])
chk("EM: tag_ids欠落 にもAPI登録タグ付与", 5000101 in out[1]["tag_ids"])
chk("EM: 既存tag_ids list は保持されAPI登録タグ追加", out[2]["tag_ids"] == [42, 5000101])
chk("EM: 非listの tag_ids は安全にlist化", isinstance(out[3]["tag_ids"], list) and 5000101 in out[3]["tag_ids"])

# (EN) _inject_api_tag は呼び出し元の dict / tag_ids list を書き換えない
# (dry_run しただけで job 側の items に tag_ids が混入するのを防ぐ)
sc_pure = StubClient(1000001)
_src_tags = [42]
_src = [{"account_item_id": 1, "amount": 100},
        {"account_item_id": 2, "amount": 200, "tag_ids": _src_tags}]
_out_pure = sc_pure._inject_api_tag(_src)
chk("EN: 呼び出し元 dict に tag_ids を生やさない", "tag_ids" not in _src[0])
chk("EN: 呼び出し元の既存 tag_ids list を書き換えない", _src_tags == [42])
chk("EN: 返り値は別オブジェクト(元listを共有しない)", _out_pure[1]["tag_ids"] is not _src_tags)
chk("EN: 返り値にはAPI登録タグが付いている",
    5000101 in _out_pure[0]["tag_ids"] and _out_pure[1]["tag_ids"] == [42, 5000101])

# タグID未登録(API_TAG_IDS に無い)の早期returnパスでも呼び出し元を汚さない
sc_notag = StubClient(999999999)
# api_tag_id は read-only property。GETを飛ばさず None にするため解決キャッシュを仕込む
_RealFreeeClient._TAG_CACHE[999999999] = None
_src2 = [{"account_item_id": 1, "amount": 100}]
with contextlib.redirect_stdout(io.StringIO()):
    _out2 = sc_notag._inject_api_tag(_src2)
chk("EN: タグ未登録時も返り値は元listのコピー", _out2 is not _src2 and _out2[0] is not _src2[0])

# ── 追加リクエスト対応 (2026-05-26) ──
scv = StubClient(1000001)

# (R1) validate: income deal の credit+正値は誤検出しない / expense は検出する
err_income = scv.validate_before_post(
    {"type": "income", "issue_date": "2026-03-31",
     "details": [{"account_item_id": 1, "entry_side": "credit", "amount": 5000, "tax_code": 21}]},
    kind="deal")
chk("R1: income の credit+正値 はエラーにしない",
    not any("credit" in e for e in err_income))
err_expense = scv.validate_before_post(
    {"type": "expense", "issue_date": "2026-03-31",
     "details": [{"account_item_id": 1, "entry_side": "credit", "amount": 5000, "tax_code": 21}]},
    kind="deal")
chk("R1: expense の credit+正値 は従来通りエラー",
    any("credit" in e for e in err_expense))

# (R2) edit_deal_details: 既存に partner_id+partner_code 両方 → PUT body は partner_code を strip
ex_pc = {"deal": {"id": 7, "company_id": 1000001, "type": "income",
                   "issue_date": "2026-03-31", "partner_id": 555, "partner_code": "P555",
                   "details": [{"id": 1, "account_item_id": 1, "amount": 100,
                                "entry_side": "credit", "tax_code": 21}]}}
af_pc = {"deal": {"id": 7, "issue_date": "2026-03-31", "amount": 200,
                   "details": [{"account_item_id": 2, "amount": 200}]}}
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([ex_pc, af_pc])
sc.edit_deal_details_bulk([{"deal_id": 7,
    "details": [{"account_item_id": 2, "amount": 200, "entry_side": "credit", "tax_code": 21}]}])
put_pc = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("R2: PUT body に partner_code を含まない", "partner_code" not in put_pc)
chk("R2: PUT body に partner_id は残る", put_pc.get("partner_id") == 555)

# (R3) API_TAG_IDS に登録された事業所(1000007=5000107)では _inject_api_tag が効く
sc_arch = StubClient(1000007)
out_arch = sc_arch._inject_api_tag([{"account_item_id": 1, "amount": 100}])
chk("R3: 表に登録された事業所のAPI登録タグ(5000107)が付与される",
    5000107 in out_arch[0].get("tag_ids", []))

# (R5) api_tag_id 自動解決: 辞書に無い会社でも GET で "API登録" を見つけてキャッシュ
fc.FreeeClient._TAG_CACHE.pop(99999999, None)
sc = StubClient(99999999)
_tag_get_n = {"n": 0}
def _tag_h(method, path, query, body):
    if method == "GET" and path == "/api/1/tags":
        _tag_get_n["n"] += 1
        return {"tags": [{"id": 1, "name": "部門A"}, {"id": 777, "name": "API登録"}]}
    return {}
sc._request_handler = _tag_h
chk("R5: 辞書に無い会社でもタグ名で自動解決", sc.api_tag_id == 777)
_ = sc.api_tag_id  # 2回目
chk("R5: 2回目以降はキャッシュ(GETは1回のみ)", _tag_get_n["n"] == 1)
chk("R5: _inject_api_tag も自動解決タグを使う",
    777 in sc._inject_api_tag([{"account_item_id": 1, "amount": 10}])[0]["tag_ids"])

# (R5b) "API登録"タグが無い会社 → None (キャッシュ・警告1回)
fc.FreeeClient._TAG_CACHE.pop(88888888, None)
sc = StubClient(88888888)
sc._request_handler = lambda m, p, q, b: ({"tags": [{"id": 1, "name": "その他"}]}
                                          if (m == "GET" and p == "/api/1/tags") else {})
chk("R5b: API登録タグ無しの会社は None", sc.api_tag_id is None)
chk("R5b: 辞書登録済(1000001)はGETせず即返す", StubClient(1000001).api_tag_id == 5000101)
# (R5c) 表の2件目の確認
chk("R5c: 1000005も辞書登録済(5000105)",
    StubClient(1000005).api_tag_id == 5000105)

# (R6) create_deal: details内 description=null は POST body から strip される
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"deal": {"id": 1, "issue_date": "2026-03-31", "amount": 100}}
sc.create_deal({
    "type": "income", "issue_date": "2026-03-31",
    "details": [{"account_item_id": 1, "amount": 100, "tax_code": 21,
                  "description": None, "item_id": None, "section_id": None}],
})
post_b = next(c for c in sc.calls if c["method"] == "POST")["body"]
chk("R6: create_deal の details[].description=null strip",
    "description" not in post_b["details"][0])
chk("R6: create_deal の details[].item_id=null strip",
    "item_id" not in post_b["details"][0])
chk("R6: create_deal の details[].section_id=null strip",
    "section_id" not in post_b["details"][0])
chk("R6: 必須(account_item_id/amount/tax_code) 維持",
    post_b["details"][0].get("account_item_id") == 1
    and post_b["details"][0].get("amount") == 100
    and post_b["details"][0].get("tax_code") == 21)

# (R6b) bulk_create_deals: 同じく details内 null strip
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"deal": {"id": 2, "issue_date": "2026-03-31", "amount": 200}}
sc.bulk_create_deals([{
    "type": "expense", "issue_date": "2026-03-31",
    "details": [{"account_item_id": 1, "amount": 200, "tax_code": 21,
                  "description": None, "item_id": None}],
}], dry_run=False, validate=False)
post_b2 = next(c for c in sc.calls if c["method"] == "POST")["body"]
chk("R6b: bulk_create_deals でも details内 null strip",
    "description" not in post_b2["details"][0] and "item_id" not in post_b2["details"][0])

# (R6c) update_deal: 単独呼び出しでも null strip
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"deal": {"id": 1, "issue_date": "2026-03-31", "amount": 100}}
sc.update_deal(1, {
    "type": "income", "issue_date": "2026-03-31",
    "details": [{"account_item_id": 1, "amount": 100, "tax_code": 21,
                  "description": None}],
})
put_b = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("R6c: update_deal でも details内 null strip",
    "description" not in put_b["details"][0])

# (R4) edit_manual_journal_details_bulk
mj_existing = {"manual_journal": {
    "id": 50, "company_id": 1000001, "txn_number": 999, "issue_date": "2026-03-31",
    "adjustment": False,
    "details": [
        {"id": 1, "entry_side": "debit", "account_item_id": 100, "amount": 1000, "tax_code": 21,
         "partner_id": 7, "partner_code": "X7", "item_id": None},
        {"id": 2, "entry_side": "credit", "account_item_id": 200, "amount": 1000, "tax_code": 21},
    ],
}}
mj_new = [
    {"entry_side": "debit", "account_item_id": 110, "amount": 1500, "tax_code": 21},
    {"entry_side": "credit", "account_item_id": 210, "amount": 1500, "tax_code": 21},
]
mj_after = {"manual_journal": {"id": 50, "issue_date": "2026-03-31",
    "details": [{"entry_side": "debit", "amount": 1500}, {"entry_side": "credit", "amount": 1500}]}}
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([mj_existing, mj_after])
r = sc.edit_manual_journal_details_bulk([{"manual_journal_id": 50, "details": mj_new}])
put_mj = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("R4: success=True / verified=True", r[0].get("success") is True and r[0].get("verified") is True)
chk("R4: read-only(id/txn_number) strip", all(k not in put_mj for k in ("id", "txn_number")))
chk("R4: issue_date 継承", put_mj.get("issue_date") == "2026-03-31")
chk("R4: detailにAPI登録タグ付与", all(5000101 in d.get("tag_ids", []) for d in put_mj["details"]))

# (R4b) 借貸不一致 → validation で弾く
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([mj_existing, mj_after])
r = sc.edit_manual_journal_details_bulk([{"manual_journal_id": 50, "details": [
    {"entry_side": "debit", "account_item_id": 1, "amount": 1000, "tax_code": 21},
    {"entry_side": "credit", "account_item_id": 2, "amount": 999, "tax_code": 21},
]}])
chk("R4b: 借貸不一致は validation で失敗", r[0].get("success") is False)
chk("R4b: PUTは実行されない", not any(c["method"] == "PUT" for c in sc.calls))

# (R4c) manual_journal detail の partner_id+partner_code 両方 → partner_code strip
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([mj_existing, mj_after])
sc.edit_manual_journal_details_bulk([{"manual_journal_id": 50, "details": [
    {"entry_side": "debit", "account_item_id": 1, "amount": 500, "tax_code": 21,
     "partner_id": 9, "partner_code": "Y9"},
    {"entry_side": "credit", "account_item_id": 2, "amount": 500, "tax_code": 21},
]}])
put_mj2 = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("R4c: detail内 partner_id+partner_code両方→partner_code strip",
    "partner_code" not in put_mj2["details"][0] and put_mj2["details"][0].get("partner_id") == 9)

# (R4d) mj_id欠落 / 空details → 拒否・HTTP呼び出しなし
sc = StubClient(1000001)
r = sc.edit_manual_journal_details_bulk([{"details": mj_new}])
chk("R4d: manual_journal_id欠落は拒否", r[0].get("success") is False)
chk("R4d: HTTP呼び出しなし", len(sc.calls) == 0)

# ── トークン並行リフレッシュ競合の吸収 (2026-05-26) ──
import io as _io
import time as _time

# ロックファイルは一時フォルダに向ける（実環境の ~/.config/freee-mcp/ にファイルを作らない）
fc.TOKEN_REFRESH_LOCK = fc.Path(tempfile.mkdtemp()) / "tokens.refresh.lock"

# (T1) ロック取得→再読込で他プロセスが更新済 → 自分は _refresh しない
class TokTab(fc.FreeeClient):
    def __init__(self, peer_refreshed):
        self.company_id = 1
        self._tokens = {"access_token": "old", "refresh_token": "r", "expires_at": 0}
        self.refresh_calls = 0
        self._peer = peer_refreshed
    def _load_tokens(self):
        if self._peer:
            self._tokens = {"access_token": "peer", "refresh_token": "r2",
                            "expires_at": _time.time() * 1000 + 9e12}
    def _refresh(self):
        self.refresh_calls += 1
        self._tokens = {"access_token": "self", "refresh_token": "r3",
                        "expires_at": _time.time() * 1000 + 9e12}

t1 = TokTab(peer_refreshed=True)
t1._refresh_locked()
chk("T1: 他プロセス更新済なら自分で_refreshしない", t1.refresh_calls == 0)
chk("T1: 再読込した peer トークンを採用", t1._tokens["access_token"] == "peer")

t2 = TokTab(peer_refreshed=False)
t2._refresh_locked()
chk("T2: 誰も更新してなければ自分で_refresh", t2.refresh_calls == 1)
chk("T2: 自分の更新トークンを採用", t2._tokens["access_token"] == "self")

# (T3) _refresh が invalid_grant を食らったら tokens再読込で吸収(例外を投げない)
class TokGrant(fc.FreeeClient):
    def __init__(self):
        self.company_id = 1
        self._client_id = "x"; self._client_secret = "y"
        self._tokens = {"access_token": "old", "refresh_token": "r", "expires_at": 0}
    def _load_tokens(self):
        self._tokens = {"access_token": "peer", "refresh_token": "r2",
                        "expires_at": _time.time() * 1000 + 9e12}

_orig_urlopen = fc.urllib.request.urlopen
def _fake_invalid_grant(req, *a, **k):
    raise fc.urllib.error.HTTPError(
        getattr(req, "full_url", "url"), 400, "Bad", {},
        _io.BytesIO(b'{"error":"invalid_grant"}'))
fc.urllib.request.urlopen = _fake_invalid_grant
try:
    tg = TokGrant()
    raised = False
    try:
        tg._refresh()
    except Exception:
        raised = True
    chk("T3: invalid_grant でも例外を投げない", not raised)
    chk("T3: 再読込で有効な peer トークンを採用", tg._tokens["access_token"] == "peer")
finally:
    fc.urllib.request.urlopen = _orig_urlopen


# ── (TA) tokens.json はアトミックに書く（一時ファイル→fsync→os.replace） ──
# 直接 open(TOKENS_PATH,"w") だと truncate 済みの空/途中JSONが他プロセスから
# 読まれ、書込み中の異常終了で 0バイト tokens.json が永続化する。
import pathlib as _pathlib


class TokAtomic(fc.FreeeClient):
    def __init__(self):
        self.company_id = 1
        self._client_id = "x"
        self._client_secret = "y"
        self._tokens = {"access_token": "old", "refresh_token": "r", "expires_at": 0}


class _FakeTokenResp:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_NEW_TOKENS = {"access_token": "fresh", "refresh_token": "r-new", "expires_in": 86400}

_orig_urlopen = fc.urllib.request.urlopen
_orig_tokens_path = fc.TOKENS_PATH
_orig_replace = fc.os.replace
_replace_calls = []


def _nfc_names(d):
    """ディレクトリ内のファイル名をNFC正規化して返す(macOS/DropboxのNFD対策)"""
    return [unicodedata.normalize("NFC", p.name) for p in d.iterdir()]


with tempfile.TemporaryDirectory() as _td:
    _tokdir = _pathlib.Path(_td)
    _tokfile = _tokdir / "tokens.json"
    _tokfile.write_text(json.dumps({"access_token": "PREEXISTING",
                                    "refresh_token": "r", "expires_at": 0}))
    fc.TOKENS_PATH = _tokfile
    fc.urllib.request.urlopen = lambda req, *a, **k: _FakeTokenResp(_NEW_TOKENS)

    def _spy_replace(src, dst):
        _replace_calls.append((str(src), str(dst)))
        return _orig_replace(src, dst)

    fc.os.replace = _spy_replace
    try:
        _ta = TokAtomic()
        with contextlib.redirect_stdout(io.StringIO()):
            _ta._refresh()

        chk("TA1: tokens.json は妥当なJSONとして書かれる",
            json.loads(_tokfile.read_text())["access_token"] == "fresh")
        chk("TA2: os.replace 経由で差し替える(直接truncateしない)",
            len(_replace_calls) == 1 and _replace_calls[0][1] == str(_tokfile))
        chk("TA3: 一時ファイルは同一ディレクトリ(os.replaceがアトミックになる条件)",
            _pathlib.Path(_replace_calls[0][0]).parent == _tokfile.parent)
        chk("TA4: 中間ファイルは残らない",
            not any(n.endswith(".tmp") for n in _nfc_names(_tokdir)))

        # 差し替え直前に落ちても既存 tokens.json は無傷(0バイト化しない)
        _tokfile.write_text(json.dumps({"access_token": "KEEPME",
                                        "refresh_token": "r", "expires_at": 0}))

        def _boom_replace(src, dst):
            raise OSError("simulated crash before replace")

        fc.os.replace = _boom_replace
        _crashed = False
        try:
            _tb = TokAtomic()
            with contextlib.redirect_stdout(io.StringIO()):
                _tb._refresh()
        except OSError:
            _crashed = True
        chk("TA5: replace 失敗は握りつぶさず伝播する", _crashed)
        chk("TA6: 差し替え前に落ちても既存 tokens.json は無傷",
            json.loads(_tokfile.read_text())["access_token"] == "KEEPME")
    finally:
        fc.urllib.request.urlopen = _orig_urlopen
        fc.TOKENS_PATH = _orig_tokens_path
        fc.os.replace = _orig_replace


# ── (PG) ページャに offset を渡しても前進する(無限ループ回帰ガード) ──
# 以前は kwargs に offset が残り params={"offset": offset, **kwargs} で毎回
# 呼び出し側の値に上書きされ、同じページを取り続けて無限ループしていた。
class PagerStub(fc.FreeeClient):
    def __init__(self, key, total):
        self.company_id = 1
        self.key = key
        self.total = total
        self.seen_offsets = []

    def get(self, path, query=None):
        q = query or {}
        off, lim = q.get("offset"), q.get("limit")
        self.seen_offsets.append(off)
        if len(self.seen_offsets) > 20:      # 無限ループの保険(テストを止めない)
            raise AssertionError(f"ページングが前進していない: {self.seen_offsets}")
        return {self.key: [{"id": off + i}
                           for i in range(max(0, min(lim, self.total - off)))]}


_pg = PagerStub("deals", 250)
_got = _pg.get_deals(limit=100, offset=100)
chk("PG1: get_deals は offset kwarg を初期オフセットにする",
    _pg.seen_offsets[0] == 100)
chk("PG2: get_deals は offset kwarg 指定でも前進する(無限ループしない)",
    _pg.seen_offsets == [100, 200])
chk("PG3: get_deals は初期オフセット以降を全件返す",
    [d["id"] for d in _got] == list(range(100, 250)))

_pg0 = PagerStub("deals", 150)
_got0 = _pg0.get_deals(limit=100)
chk("PG4: offset 省略時は0始まり(従来の挙動を維持)", _pg0.seen_offsets == [0, 100])
chk("PG5: offset 省略時も全件取得", len(_got0) == 150)

_pgm = PagerStub("manual_journals", 1200)   # offset=500 の後にもう1ページ残る件数
_gotm = _pgm.get_manual_journals(limit=500, offset=500)
chk("PG6: get_manual_journals も offset kwarg で前進する",
    _pgm.seen_offsets == [500, 1000])
chk("PG7: get_manual_journals は初期オフセット以降を全件返す",
    [m["id"] for m in _gotm] == list(range(500, 1200)))


# (EJ) patch_deals (shift_issue_date等) でも null フィールドが strip される
sc = StubClient(1000001)
deals_list = [{
    "id": 888, "company_id": 1000001, "type": "expense",
    "issue_date": "2026-04-15", "due_date": None,
    "partner_id": 12345, "ref_number": None,
    "details": [{"id": 1, "account_item_id": 100, "amount": 3000,
                  "item_id": None, "section_id": None}],
}]
def _pj(method, path, query, body):
    if method == "GET" and path == "/api/1/deals":
        return {"deals": deals_list}
    if method == "PUT":
        return {"deal": deals_list[0]}
    return {}
sc._request_handler = _pj
sc.patch_deals(mutator_fn=lambda d: {"issue_date": "2026-03-31"})
put_p = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("EJ: patch_deals でも null due_date strip", "due_date" not in put_p)
chk("EJ: patch_deals でも null ref_number strip", "ref_number" not in put_p)
chk("EJ: patch_deals は partner_id 維持 (非None)", put_p.get("partner_id") == 12345)
chk("EJ: patch_deals issue_date 上書き反映", put_p.get("issue_date") == "2026-03-31")
chk("EJ: patch_deals details内 item_id=null も strip",
    "item_id" not in put_p["details"][0])
chk("EJ: patch_deals details内 section_id=null も strip",
    "section_id" not in put_p["details"][0])
chk("EJ: patch_deals は type 継承(OpenAPI dealUpdateParams required)",
    put_p.get("type") == "expense")
chk("EJ: patch_deals は payments を送信しない(銀行同期破壊防止)",
    "payments" not in put_p)
# 意図的な挙動の固定: patch_deals は既存detail-idを保持(update-by-id意味論)
chk("EJ: patch_deals は detail.id を保持する(意図的・edit_deal_details_bulkとの差)",
    put_p["details"][0].get("id") == 1)

# (EH) item内でNoneを明示しても strip される (freee がnullを拒否するため)
sc = StubClient(1000001)
existing_with_due = {
    "deal": {
        "id": 999, "company_id": 1000001,
        "type": "expense", "issue_date": "2026-03-31",
        "due_date": "2026-04-30", "partner_id": 12345,
        "details": [{"account_item_id": 100, "amount": 5000, "entry_side": "debit", "tax_code": 21}],
    }
}
sc._request_handler = make_seq_handler([existing_with_due, after_with_nulls])
r = sc.edit_deal_details_bulk(
    [{"deal_id": 999, "due_date": None,
      "details": [{"account_item_id": 200, "amount": 5000, "entry_side": "debit", "tax_code": 21}]}])
put_n = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("EH: item内 due_date=None は PUT body から strip", "due_date" not in put_n)

# (EF) verify不一致: success=True だが verified=False
sc = StubClient(1000001)
bad_after = {"deal": {"id": 999, "issue_date": "2026-03-31", "amount": 0,
                       "details": [{"account_item_id": 200, "amount": 999}]}}
sc._request_handler = make_seq_handler([existing, bad_after])
r = sc.edit_deal_details_bulk([{"deal_id": 999, "details": new_details}])
chk("EF: verify不一致でも PUT成功は記録", r[0].get("success") is True)
chk("EF: verified=False が記録される", r[0].get("verified") is False)


# ══════════════════════════════════════════════════════════════
#  2026-07-31 改修分の実ロジック検証 (StubClient = 実FreeeClient + Stub HTTP)
#  ※ fc.FreeeClient を FakeClient に差し替える**前**に置くこと。
#     freee_client.py の staticmethod は module global の FreeeClient を参照する
#     (_um_merge_set → FreeeClient._strip_none 等) ので、差し替え後は動かない。
# ══════════════════════════════════════════════════════════════

# ── (BU) bulk_update_deals: dealヘッダ項目のみの部分更新 ──
bu_existing = {"deal": {
    "id": 4001, "company_id": 1000001, "type": "expense",
    "issue_date": "2026-06-30", "partner_id": 12345, "ref_number": "R-1",
    "amount": 5000, "due_amount": 5000, "status": "unsettled",
    "txn_number": 77, "partner_code": "P12345",
    "details": [
        {"id": 1, "account_item_id": 100, "amount": 6000, "entry_side": "debit",
         "tax_code": 21, "tag_ids": [5], "item_id": None},
        {"id": 2, "account_item_id": 200, "amount": 1000, "entry_side": "credit",
         "tax_code": 21},
    ],
    "receipts": [{"id": 901}],
    "payments": [{"id": 61, "from_walletable_type": "bank_account", "amount": 5000}],
}}
# 符号復元: debit 6000 + credit -1000 = 5000 == deal.amount
bu_after = {"deal": {
    "id": 4001, "type": "expense", "issue_date": "2026-06-30",
    "due_date": "2026-07-31", "partner_id": 12345, "amount": 5000,
    "details": [
        {"id": 1, "account_item_id": 100, "amount": 6000, "entry_side": "debit"},
        {"id": 2, "account_item_id": 200, "amount": 1000, "entry_side": "credit"},
    ],
    "receipts": [{"id": 901}],
}}


def make_deal_seq_handler(get_sequence, put_resp):
    """GET /deals/{id} を順に返し、PUT には put_resp を返すハンドラ"""
    state = {"i": 0}

    def h(method, path, query, body):
        if method == "GET":
            r = get_sequence[min(state["i"], len(get_sequence) - 1)]
            state["i"] += 1
            return r
        if method == "PUT":
            return put_resp
        return {}
    return h


# (BU1) due_date だけ付与 → 明細/partner/tag/証憑が保存される
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": "2026-07-31"}])
put_bu = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("BU1: success=True / verified=True",
    r[0].get("success") is True and r[0].get("verified") is True)
chk("BU1: PUT body に due_date が載る", put_bu.get("due_date") == "2026-07-31")
chk("BU1: details は2行そのまま再送", len(put_bu["details"]) == 2)
chk("BU1: detail.id 保持(in-place更新)",
    [d.get("id") for d in put_bu["details"]] == [1, 2])
chk("BU1: 符号変換(expense×credit行が負値)",
    [d.get("amount") for d in put_bu["details"]] == [6000, -1000])
chk("BU1: entry_side は PUT body から除去(dealUpdateParams に無い)",
    all("entry_side" not in d for d in put_bu["details"]))
chk("BU1: partner_id 継承", put_bu.get("partner_id") == 12345)
chk("BU1: ref_number 継承", put_bu.get("ref_number") == "R-1")
chk("BU1: type/issue_date 継承(required)",
    put_bu.get("type") == "expense" and put_bu.get("issue_date") == "2026-06-30")
chk("BU1: receipt_ids 自動継承(証憑が外れない)", put_bu.get("receipt_ids") == [901])
chk("BU1: read-only strip(amount/due_amount/status/id/txn_number/payments/receipts/partner_code)",
    all(k not in put_bu for k in ("amount", "due_amount", "status", "id",
                                  "txn_number", "payments", "receipts", "partner_code")))
chk("BU1: 既存tag_ids保持＋API登録タグ付与",
    put_bu["details"][0]["tag_ids"] == [5, 5000101]
    and 5000101 in put_bu["details"][1]["tag_ids"])
chk("BU1: detail内 item_id=null は strip", "item_id" not in put_bu["details"][0])
chk("BU1: changed に変更ヘッダが記録", r[0].get("changed") == {"due_date": "2026-07-31"})

# (BU2) details を渡さなくても動く / 渡したら明確に拒否される
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": "2026-07-31",
                           "details": [{"account_item_id": 1, "amount": 1}]}])
chk("BU2: details を渡すと拒否", r[0].get("success") is False)
chk("BU2: 拒否理由に代替op(edit_deal_details)を案内",
    "edit_deal_details" in r[0].get("error", ""))
chk("BU2: 拒否時はHTTP呼び出しなし", len(sc.calls) == 0)

sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "changes": {"1": {"amount": 1}}}])
chk("BU2: changes も拒否(明細を触るop違い)", r[0].get("success") is False)
chk("BU2: changes 拒否時もHTTP呼び出しなし", len(sc.calls) == 0)

sc = StubClient(1000001)
r = sc.bulk_update_deals([{"deal_id": 4001, "memo": "x"}])
chk("BU2: 未対応フィールドは拒否",
    r[0].get("success") is False and "未対応のフィールド" in r[0].get("error", ""))
sc = StubClient(1000001)
r = sc.bulk_update_deals([{"deal_id": 4001}])
chk("BU2: ヘッダ項目0個は拒否",
    r[0].get("success") is False and "ヘッダ項目" in r[0].get("error", ""))
chk("BU2: ヘッダ0個でもHTTP呼び出しなし", len(sc.calls) == 0)

# (BU3) 存在しないdeal_id → エラー(PUTしない)
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {}          # GET応答に deal が無い
r = sc.bulk_update_deals([{"deal_id": 999999, "due_date": "2026-07-31"}])
chk("BU3: 存在しないdeal_idは success=False",
    r[0].get("success") is False and r[0].get("error") == "deal not found")
chk("BU3: 存在しないdeal_idでPUTしない", not any(c["method"] == "PUT" for c in sc.calls))


def _raise_get(m, p, q, b):
    if m == "GET":
        raise RuntimeError("404 Not Found")
    return {}


sc = StubClient(1000001)
sc._request_handler = _raise_get
r = sc.bulk_update_deals([{"deal_id": 999999, "due_date": "2026-07-31"}])
chk("BU3: GET例外も success=False で握る(落ちない)",
    r[0].get("success") is False and r[0].get("error", "").startswith("GET:"))
sc = StubClient(1000001)
r = sc.bulk_update_deals([{"deal_id": "4001", "due_date": "2026-07-31"}])
chk("BU3: deal_id が非intなら拒否",
    r[0].get("success") is False and "deal_id" in r[0].get("error", ""))

# (BU4) dry_run は書き込まない (GETは1回・PUTゼロ)
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": "2026-07-31"}], dry_run=True)
chk("BU4: dry_run は success=None / dry_run=True",
    r[0].get("success") is None and r[0].get("dry_run") is True)
chk("BU4: dry_run はPUTを呼ばない", not any(c["method"] == "PUT" for c in sc.calls))
chk("BU4: dry_run のGETは1回のみ(verify無し)",
    sum(1 for c in sc.calls if c["method"] == "GET") == 1)
chk("BU4: dry_run diff に old/new ヘッダが載る",
    r[0]["old"]["header"] == {"due_date": None}
    and r[0]["new"]["header"] == {"due_date": "2026-07-31"})
chk("BU4: dry_run はΣ(符号付き)と明細件数を提示",
    r[0]["new"]["signed_total"] == 5000 and r[0]["new"]["details_count"] == 2)

# (BU5) 不変条件: 符号変換後Σ ≠ deal.amount なら中断(明細を変えないopなので必ず異常)
bad_deal = json.loads(json.dumps(bu_existing))
bad_deal["deal"]["amount"] = 9999
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bad_deal, bu_after], bu_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": "2026-07-31"}])
chk("BU5: Σ≠deal.amount は success=False", r[0].get("success") is False)
chk("BU5: Σ不一致でPUTしない", not any(c["method"] == "PUT" for c in sc.calls))

# (BU6) verify不一致(反映されていない) → success=True / verified=False
no_due_after = json.loads(json.dumps(bu_after))
no_due_after["deal"].pop("due_date")
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, no_due_after], no_due_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": "2026-07-31"}])
chk("BU6: PUT成功は記録 / verified=False",
    r[0].get("success") is True and r[0].get("verified") is False)
chk("BU6: 未反映のヘッダが problems に出る",
    any("due_date" in p for p in r[0].get("problems", [])))

# 証憑が脱落したら検知する
lost_receipt_after = json.loads(json.dumps(bu_after))
lost_receipt_after["deal"]["receipts"] = []
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, lost_receipt_after], lost_receipt_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": "2026-07-31"}])
chk("BU6: 証憑の脱落を verify が検知",
    r[0].get("verified") is False and any("証憑" in p for p in r[0].get("problems", [])))

# (BU7) 明示 null（クリア指定）は item ごとエラー拒否する。
#   【2026-07-31 修正】旧テストは「dry_run が old→None とクリアできるかのように表示するが
#   実際は _strip_none で落ちて何も変わらない」という既知課題を現状固定していた
#   （＝確認表と実際の書込み内容が食い違う＝「確認表＝実際に書き込む内容」の原則の破れ）。
#   freee は null によるクリアを受け付けない仕様なので、偽装表示を直すのではなく
#   **item 検証段階で拒否**する方針に変更した。本テストはその新挙動を固定する。
bu_with_due = json.loads(json.dumps(bu_existing))
bu_with_due["deal"]["due_date"] = "2026-08-31"
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_with_due, bu_with_due], bu_with_due)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": None}], dry_run=True)
chk("BU7: due_date=null は dry_run 段階で success=False", r[0].get("success") is False)
chk("BU7: エラー文が『nullによるクリアはfreee API非対応』と Web UI 案内を含む",
    "null によるクリアはfreee API非対応" in r[0].get("error", "")
    and "Web UI" in r[0].get("error", ""))
chk("BU7: 拒否された項目名を null_keys で返す", r[0].get("null_keys") == ["due_date"])
chk("BU7: 拒否時は old/new の確認表を出さない(クリアできる風の表示をしない)",
    "new" not in r[0] and "old" not in r[0])
chk("BU7: 拒否は item検証段階＝GETすら投げない",
    not any(c["method"] == "GET" for c in sc.calls))

sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_with_due, bu_with_due], bu_with_due)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": None}])
chk("BU7: 本実行でも拒否され PUT しない",
    r[0].get("success") is False and not any(c["method"] == "PUT" for c in sc.calls))

# 複数フィールドの null は全部列挙する（due_date 以外のヘッダ項目も対象）
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_with_due, bu_with_due], bu_with_due)
r = sc.bulk_update_deals([{"deal_id": 4001, "partner_id": None, "ref_number": None}],
                         dry_run=True)
chk("BU7: partner_id/ref_number の null も拒否し全キーを列挙",
    r[0].get("success") is False and r[0].get("null_keys") == ["partner_id", "ref_number"])

# null の item を拒否しても他の item は続行する（stop_on_error=False 既定）
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_with_due, bu_with_due], bu_with_due)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": None},
                          {"deal_id": 4002, "due_date": "2026-07-31"}], dry_run=True)
chk("BU7: null item を拒否しても後続itemは処理される(2件返る)", len(r) == 2)
chk("BU7: 後続itemは正常に確認表が出る",
    r[0].get("success") is False
    and r[1].get("success") is None and r[1]["new"]["header"] == {"due_date": "2026-07-31"})

sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_with_due, bu_with_due], bu_with_due)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": None},
                          {"deal_id": 4002, "due_date": "2026-07-31"}],
                         dry_run=True, stop_on_error=True)
chk("BU7: stop_on_error=True なら null 拒否で中断する", len(r) == 1)

# 値ありは従来どおり通る（拒否がヘッダ更新そのものを壊していないこと）
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_with_due, bu_after], bu_after)
r = sc.bulk_update_deals([{"deal_id": 4001, "due_date": "2026-07-31"}])
chk("BU7: 値ありの due_date 更新は従来どおり成功", r[0].get("success") is True)


# ── (BP) allow_bank_payments: bank_account×payments の opt-in 解除 ──
deal_with_bank_payments = {
    "type": "expense", "issue_date": "2026-06-30",
    "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 21}],
    "payments": [{"from_walletable_type": "bank_account", "from_walletable_id": 5,
                  "date": "2026-06-30", "amount": 1000}],
}
scv2 = StubClient(1000001)
chk("BP1: 既定では bank_account×payments はエラー",
    any("bank_account" in e for e in
        scv2.validate_before_post(deal_with_bank_payments, kind="deal")))
chk("BP2: allow_bank_payments=True でエラーにしない",
    not any("bank_account" in e for e in
            scv2.validate_before_post(deal_with_bank_payments, kind="deal",
                                      allow_bank_payments=True)))
chk("BP1b: 既定エラー文が job直下フラグ名を案内している",
    any("allow_bank_payments" in e for e in
        scv2.validate_before_post(deal_with_bank_payments, kind="deal")))

_deal_post_resp = {"deal": {"id": 5001, "issue_date": "2026-06-30", "amount": 1000}}
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: _deal_post_resp
r = sc.bulk_create_deals([dict(deal_with_bank_payments)], dry_run=False, validate=True)
chk("BP3: 既定(未指定)は bulk_create_deals がブロック", r[0].get("success") is False)
chk("BP3: ブロック時はPOSTしない", not any(c["method"] == "POST" for c in sc.calls))

sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: _deal_post_resp
r = sc.bulk_create_deals([dict(deal_with_bank_payments)], dry_run=False, validate=True,
                         allow_bank_payments=True)
chk("BP4: allow_bank_payments=True なら通る", r[0].get("success") is True)
chk("BP4: POSTが実行され payments が送られる",
    any(c["method"] == "POST" and c["body"].get("payments") for c in sc.calls))
chk("BP5: wallet 口座の payments は既定でも通る",
    not any("bank_account" in e for e in scv2.validate_before_post(
        {"type": "expense", "issue_date": "2026-06-30",
         "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 21}],
         "payments": [{"from_walletable_type": "wallet", "amount": 1000}]}, kind="deal")))


# ── (LOT) ロットID ──
chk("LOT1: _make_lot_id は L{YYYYMMDD}-{nonce}",
    fc._make_lot_id("abcd1234", today=fc.datetime(2026, 7, 31)) == "L20260731-abcd1234")
chk("LOT2: deal は ref_number に付与",
    _RealFreeeClient._apply_lot_id(
        {"type": "expense"}, "deal", "L20260731-aa")["ref_number"] == "L20260731-aa")
chk("LOT2: 既存 ref_number は上書きしない",
    _RealFreeeClient._apply_lot_id(
        {"ref_number": "MY-1"}, "deal", "L20260731-aa")["ref_number"] == "MY-1")
chk("LOT2: 空白のみの ref_number は未指定扱いで付与",
    _RealFreeeClient._apply_lot_id(
        {"ref_number": "  "}, "deal", "L20260731-aa")["ref_number"] == "L20260731-aa")
# 【2026-10-27 仕様変更】MJ にも管理番号 ref_number（2026-07-03 追加・maxLength 20）があると判明。
#   旧テスト（details[].description 末尾に ` [lot_id]` を追記）は廃止し、deal と同じ規則に置き換え
_mj_lot = _RealFreeeClient._apply_lot_id(
    {"details": [{"description": "決算整理"}, {}]}, "journal", "L20260731-aa")
chk("LOT3: journal も ref_number にロットIDを付与（2026-10-27〜）",
    _mj_lot.get("ref_number") == "L20260731-aa")
chk("LOT3: journal の備考には追記しない（既存説明はそのまま・空の行も空のまま）",
    _mj_lot["details"][0]["description"] == "決算整理" and "description" not in _mj_lot["details"][1])
chk("LOT3: journal の既存 ref_number は上書きしない",
    _RealFreeeClient._apply_lot_id(
        {"ref_number": "決算-01", "details": [{}]}, "journal",
        "L20260731-aa")["ref_number"] == "決算-01")
chk("LOT3: journal の空白のみの ref_number は未指定扱いで付与",
    _RealFreeeClient._apply_lot_id(
        {"ref_number": " ", "details": [{}]}, "journal", "L20260731-aa")["ref_number"]
    == "L20260731-aa")
chk("LOT4: wallet_txn/transfer は付与対象外(_LOT_KINDS)",
    tuple(_RealFreeeClient._LOT_KINDS) == ("deal", "journal"))

# 監査ログは実ファイルに書かせない(テストで本番logsを汚さない)
_audit_captured = []
_orig_audit = fc._write_audit_log
fc._write_audit_log = lambda rec: _audit_captured.append(rec)
try:
    sc = StubClient(1000001)
    sc._request_handler = lambda m, p, q, b: {"deal": {"id": 5002, "issue_date": "2026-06-30",
                                                       "amount": 1000}}
    src_items = [{"type": "expense", "issue_date": "2026-06-30",
                  "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 21}]}]
    sc.bulk_create_deals(src_items, dry_run=False, validate=False,
                         lot_id="L20260731-abcd1234", job_path="/tmp/j.json")
    post_lot = next(c for c in sc.calls if c["method"] == "POST")["body"]
    chk("LOT5: bulk_create_deals が ref_number にロットIDを載せる",
        post_lot.get("ref_number") == "L20260731-abcd1234")
    chk("LOT5: 呼び出し元 items を汚染しない(dry_run→本実行の二重付与防止)",
        "ref_number" not in src_items[0])
    chk("LOT6: 監査ログに ロット行(event=bulk_lot)を1行記録",
        len(_audit_captured) == 1 and _audit_captured[0]["event"] == "bulk_lot")
    chk("LOT6: 監査ログに lot_id/ids/job が載る",
        _audit_captured[0]["lot_id"] == "L20260731-abcd1234"
        and _audit_captured[0]["ids"] == [5002]
        and _audit_captured[0]["job"] == "/tmp/j.json")
    _audit_captured.clear()
    sc = StubClient(1000001)
    sc._request_handler = lambda m, p, q, b: {"deal": {"id": 5003, "issue_date": "2026-06-30",
                                                       "amount": 1000}}
    sc.bulk_create_deals([{"type": "expense", "issue_date": "2026-06-30",
                           "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 21}]}],
                         dry_run=True, validate=False, lot_id="L20260731-abcd1234")
    chk("LOT6: dry_run では監査ログのロット行を書かない", len(_audit_captured) == 0)
finally:
    fc._write_audit_log = _orig_audit


# ── (UM) user_matchers CRUD ──
UM_ROWS = [
    {"id": 101, "act": 1, "active": True, "condition": 0, "description": "ﾃｽﾄ振込",
     "entry_side_str": "expense", "priority": 10, "tax_name": "対象外",
     "account_item_name": "消耗品費", "corrected_wallet_txn_count": 3},
    {"id": 202, "act": 7, "active": True, "condition": 0, "description": "消込ﾙｰﾙ",
     "entry_side_str": "expense", "priority": 20, "tax_name": "対象外",
     "corrected_wallet_txn_count": 0},
]
UM_VALID_BODY = {"act": 1, "active": True, "condition": 0, "description": "新規ﾙｰﾙ",
                 "entry_side_str": "expense", "priority": 30,
                 "tax_name": "対象外", "account_item_name": "消耗品費"}


def make_um_handler(rows):
    """user_matchers の index/show/POST/PUT/DELETE を模すハンドラ"""
    state = {"rows": [dict(r) for r in rows], "next_id": 555}

    def h(method, path, query, body):
        if path == "/api/1/account_items":
            return {"account_items": [{"id": 1, "name": "消耗品費"}]}
        if path == "/api/1/user_matchers":
            if method == "GET":
                return {"data": [dict(r) for r in state["rows"]]}
            if method == "POST":
                new = dict(body)
                new["id"] = state["next_id"]
                state["next_id"] += 1
                state["rows"].append(new)
                return dict(new)
        if path.startswith("/api/1/user_matchers/"):
            rid = int(path.rsplit("/", 1)[1])
            hit = next((r for r in state["rows"] if r.get("id") == rid), None)
            if method == "GET":
                if hit is None:
                    raise RuntimeError("HTTP 404 user_matcher not found")
                return dict(hit)
            if method == "PUT":
                merged = {**body, "id": rid}
                state["rows"] = [merged if r.get("id") == rid else r for r in state["rows"]]
                return dict(merged)
            if method == "DELETE":
                state["rows"] = [r for r in state["rows"] if r.get("id") != rid]
                return {}
        return {}
    return h, state


# (UM1) company_id 明示の担保
scu = StubClient(1000001)
chk("UM1: validate は body.company_id をエラーにする(query専用)",
    any("company_id" in e and "query" in e for e in
        scu.validate_before_post({**UM_VALID_BODY, "company_id": 1000001},
                                 kind="user_matcher")))
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers([{**UM_VALID_BODY, "company_id": 99999999}], dry_run=True)
chk("UM1: body.company_id が別法人なら停止",
    r[0].get("success") is False and "別法人" in r[0].get("error", ""))
chk("UM1: 別法人検知時はPOSTしない", not any(c["method"] == "POST" for c in sc.calls))

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers([{**UM_VALID_BODY, "company_id": 1000001}], dry_run=False)
post_um = next(c for c in sc.calls if c["method"] == "POST")
chk("UM1: 一致する body.company_id は落として POST", "company_id" not in post_um["body"])
chk("UM1: POST は query に company_id を明示",
    (post_um["query"] or {}).get("company_id") == 1000001)
chk("UM1: index GET も query に company_id を明示",
    any(c["method"] == "GET" and c["path"] == "/api/1/user_matchers"
        and (c["query"] or {}).get("company_id") == 1000001 for c in sc.calls))
chk("UM1: index は active=all で引く(無効ルールの見落とし防止)",
    any(c["path"] == "/api/1/user_matchers" and (c["query"] or {}).get("active") == "all"
        for c in sc.calls))
chk("UM1: POST成功で id と verified が返る",
    r[0].get("success") is True and r[0].get("id") == 555 and r[0].get("verified") is True)

# (UM2) dry_run は書き込まない
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers([dict(UM_VALID_BODY)], dry_run=True)
chk("UM2: create dry_run は success=None / dry_run=True",
    r[0].get("success") is None and r[0].get("dry_run") is True)
chk("UM2: create dry_run はPOSTしない", not any(c["method"] == "POST" for c in sc.calls))

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.update_user_matchers([{"id": 101, "set": {"priority": 99}}], dry_run=True)
chk("UM2: update dry_run は success=None / dry_run=True",
    r[0].get("success") is None and r[0].get("dry_run") is True)
chk("UM2: update dry_run はPUTしない", not any(c["method"] == "PUT" for c in sc.calls))
chk("UM2: update dry_run は差分(旧→新)を返す",
    r[0]["diff"]["priority"] == {"old": 10, "new": 99})

sc = StubClient(1000001)
sc._request_handler, st = make_um_handler(UM_ROWS)
r = sc.bulk_delete_user_matchers([101], dry_run=True)
chk("UM2: delete dry_run は success=None / dry_run=True",
    r[0].get("success") is None and r[0].get("dry_run") is True)
chk("UM2: delete dry_run はDELETEしない", not any(c["method"] == "DELETE" for c in sc.calls))
chk("UM2: delete dry_run は既存行の情報を提示",
    r[0].get("description") == "ﾃｽﾄ振込" and r[0].get("act") == 1)

# (UM3) act=5〜9 は API 非対応 → 事前検知して分かりやすくエラーにする
chk("UM3: _um_act_block_reason は act=5〜9 で理由を返す",
    all(_RealFreeeClient._um_act_block_reason(a) for a in (5, 6, 7, 8, 9)))
chk("UM3: 対応act(0,1,2,3,4,10,11,12)は None",
    all(_RealFreeeClient._um_act_block_reason(a) is None
        for a in (0, 1, 2, 3, 4, 10, 11, 12)))
chk("UM3: 未定義actは『不正』として弾く",
    "不正" in (_RealFreeeClient._um_act_block_reason(99) or ""))
chk("UM3: act=None は素通し(必須チェックが別途拾う)",
    _RealFreeeClient._um_act_block_reason(None) is None)
chk("UM3: validate(user_matcher) が act=5 をエラーにする",
    any("API 非対応" in e for e in
        scu.validate_before_post({**UM_VALID_BODY, "act": 5}, kind="user_matcher")))

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers([{**UM_VALID_BODY, "act": 6}], dry_run=True)
chk("UM3: create は act=6 を dry_run 段階でブロック", r[0].get("success") is False)
chk("UM3: create ブロック理由に『API 非対応』を含む",
    any("API 非対応" in e for e in r[0].get("errors", [])))

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.update_user_matchers([{"id": 202, "set": {"priority": 99}}], dry_run=True)
chk("UM3: update は index の act=7 を見てブロック",
    r[0].get("success") is False and "API 非対応" in r[0].get("error", ""))
chk("UM3: update ブロック時は show(GET /{id}) を叩かない(400回避)",
    not any(c["path"].startswith("/api/1/user_matchers/") for c in sc.calls))
chk("UM3: update ブロック時はPUTしない", not any(c["method"] == "PUT" for c in sc.calls))

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_delete_user_matchers([202], dry_run=True)
chk("UM3: delete dry_run は act=7 に api_unsupported_act フラグを立てる",
    r[0].get("api_unsupported_act") is True)
chk("UM3: delete は index membership で存在判定(per-id GETしない)",
    not any(c["method"] == "GET" and c["path"].startswith("/api/1/user_matchers/")
            for c in sc.calls))

# (UM4) 正常系 update / delete
sc = StubClient(1000001)
sc._request_handler, st = make_um_handler(UM_ROWS)
r = sc.update_user_matchers([{"id": 101, "set": {"priority": 99}}])
put_um = next(c for c in sc.calls if c["method"] == "PUT")
chk("UM4: update 本実行 success=True / verified=True",
    r[0].get("success") is True and r[0].get("verified") is True)
chk("UM4: PUT は query に company_id を明示",
    (put_um["query"] or {}).get("company_id") == 1000001)
chk("UM4: PUT は全量再送(非変更フィールドも載る＝NULL化防止)",
    put_um["body"].get("description") == "ﾃｽﾄ振込"
    and put_um["body"].get("tax_name") == "対象外"
    and put_um["body"].get("priority") == 99)
chk("UM4: PUT body に id を入れない(URLパラメータ)", "id" not in put_um["body"])
chk("UM4: 一覧専用フィールド(corrected_wallet_txn_count)は再送しない",
    "corrected_wallet_txn_count" not in put_um["body"])

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.update_user_matchers([{"id": 101, "set": {"priority": 10}}])
chk("UM4: 変更なしはスキップ(PUTしない)",
    r[0].get("skipped") is True and r[0].get("success") is None)
sc_calls_put = [c for c in sc.calls if c["method"] == "PUT"]
chk("UM4: 変更なし時のPUT回数0", len(sc_calls_put) == 0)

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.update_user_matchers([{"id": 777, "set": {"priority": 1}}])
chk("UM4: index に無いidは拒否", r[0].get("success") is False and "存在しない" in r[0].get("error", ""))
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.update_user_matchers([{"id": 101, "set": {}}])
chk("UM4: set が空なら拒否", r[0].get("success") is False and "set" in r[0].get("error", ""))

sc = StubClient(1000001)
sc._request_handler, st = make_um_handler(UM_ROWS)
r = sc.bulk_delete_user_matchers([101])
del_um = next(c for c in sc.calls if c["method"] == "DELETE")
chk("UM4: delete 本実行 success=True", r[0].get("success") is True)
chk("UM4: DELETE は query に company_id を明示",
    (del_um["query"] or {}).get("company_id") == 1000001)
chk("UM4: 削除後verify(index再取得)で消失を確認", r[0].get("verified") is True)
chk("UM4: 実際に行が消えている", all(x.get("id") != 101 for x in st["rows"]))

sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_delete_user_matchers([777])
chk("UM4: 不在idはスキップ(DELETEしない)",
    r[0].get("skipped") is True and not any(c["method"] == "DELETE" for c in sc.calls))

# (UM5) 純関数
chk("UM5: _um_merge_set は set.null を無視(PUTでのnullクリアは非対応)",
    _RealFreeeClient._um_merge_set({"priority": 10, "description": "a"},
                                   {"description": None})[1] == {})
_b, _d, _n = _RealFreeeClient._um_merge_set(
    {"id": 1, "priority": 10, "corrected_wallet_txn_count": 5}, {"priority": 20})
chk("UM5: _um_merge_set は有効プロパティのみ残す",
    "id" not in _b and "corrected_wallet_txn_count" not in _b and _b["priority"] == 20)
chk("UM5: _um_merge_set の diff は変更キーのみ", _d == {"priority": (10, 20)})
chk("UM5: _um_dup_descriptions は NFC 差(濁点分離)を同一視",
    len(_RealFreeeClient._um_dup_descriptions(
        "ガス代", [{"id": 1, "description": unicodedata.normalize("NFD", "ガス代")}])) == 1)
chk("UM5: _um_dup_descriptions は exclude_id を除く",
    _RealFreeeClient._um_dup_descriptions("ﾃｽﾄ振込", UM_ROWS, exclude_id=101) == [])
chk("UM5: _um_index_by_id は int キー化",
    sorted(_RealFreeeClient._um_index_by_id([{"id": "3"}, {"id": 4}, {"id": None}])) == [3, 4])
chk("UM5: _um_tax_usage は使用実績を数える",
    _RealFreeeClient._um_tax_usage("対象外", UM_ROWS) == 2)
chk("UM5: 未知フィールド(account_item_id 等のIDベース)は validate が弾く",
    any("未知のフィールド" in e for e in
        scu.validate_before_post({**UM_VALID_BODY, "account_item_id": 1},
                                 kind="user_matcher")))
chk("UM5: 必須6項目の欠落を validate が弾く",
    len([e for e in scu.validate_before_post({"act": 1}, kind="user_matcher")
         if "が必要" in e]) >= 5)

# (UM6) description重複の検知範囲
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers([{**UM_VALID_BODY, "description": "ﾃｽﾄ振込"}], dry_run=True)
chk("UM6: 既存indexとの description重複は dry_run で検知する", r[0].get("dup_ids") == [101])
# 【2026-07-31 修正】旧テストは「index は loop 前に1回だけ取得するため同一ジョブ内の重複は
#   dry_run を素通りし、2件目が freee の400で初めて失敗する（＝半端に走って停止）」を
#   現状固定していた。items 同士の相互突合を追加し、dry_run で**警告**する挙動に変更
#   （エラーにはしない: description が同じでも条件違いで許容される可能性を否定できず、
#    freee が400を返せば既存の「エラー時停止・自動リトライなし」で止まるため）。
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers([{**UM_VALID_BODY, "description": "重複ﾃｽﾄ"},
                                  {**UM_VALID_BODY, "description": "重複ﾃｽﾄ"}], dry_run=True)
chk("UM6: 同一ジョブ内の description重複を dry_run で検知(相手のitem番号を返す)",
    [x.get("dup_job_indexes") for x in r] == [[2], [1]])
chk("UM6: ジョブ内重複はエラーにしない(警告のみ・確認表は出る)",
    all(x.get("success") is None and x.get("dry_run") is True for x in r))
chk("UM6: ジョブ内重複でもPOSTはしない(dry_run)",
    not any(c["method"] == "POST" for c in sc.calls))

_um_out = io.StringIO()
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
with contextlib.redirect_stdout(_um_out):
    sc.bulk_create_user_matchers([{**UM_VALID_BODY, "description": "重複ﾃｽﾄ"},
                                  {**UM_VALID_BODY, "description": "重複ﾃｽﾄ"}], dry_run=True)
_um_txt = _um_out.getvalue()
chk("UM6: ジョブ内重複の警告が確認表に印字される",
    "description重複(同一ジョブ内)" in _um_txt and "item [2]" in _um_txt)

# 重複しない items は警告を出さない（誤検知しない）
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers([{**UM_VALID_BODY, "description": "重複ﾃｽﾄA"},
                                  {**UM_VALID_BODY, "description": "重複ﾃｽﾄB"}], dry_run=True)
chk("UM6: description が異なれば dup_job_indexes は空",
    [x.get("dup_job_indexes") for x in r] == [[], []])

# NFC差（濁点分離）も同一視する（_um_dup_descriptions と同じ流儀）
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r = sc.bulk_create_user_matchers(
    [{**UM_VALID_BODY, "description": "ガス代"},
     {**UM_VALID_BODY, "description": unicodedata.normalize("NFD", "ガス代")}], dry_run=True)
chk("UM6: ジョブ内重複も NFC差を同一視",
    [x.get("dup_job_indexes") for x in r] == [[2], [1]])

# 既存ルールとの重複警告とジョブ内重複警告は併存する
_um_out2 = io.StringIO()
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
with contextlib.redirect_stdout(_um_out2):
    r = sc.bulk_create_user_matchers([{**UM_VALID_BODY, "description": "ﾃｽﾄ振込"},
                                      {**UM_VALID_BODY, "description": "ﾃｽﾄ振込"}],
                                     dry_run=True)
_um_txt2 = _um_out2.getvalue()
chk("UM6: 既存重複(dup_ids)とジョブ内重複(dup_job_indexes)は併存して返る",
    r[0].get("dup_ids") == [101] and r[0].get("dup_job_indexes") == [2])
chk("UM6: 両方の警告が印字される",
    "既存 id=[101]" in _um_txt2 and "description重複(同一ジョブ内)" in _um_txt2)

# 純関数 _um_dup_item_indexes
chk("UM6: _um_dup_item_indexes は2件以上のみ返す(1-based)",
    _RealFreeeClient._um_dup_item_indexes(
        [{"description": "a"}, {"description": "b"}, {"description": "a"}])
    == {("a", None, ""): [1, 3]})   # 2026-11-12〜 キーは (description, entry_side_str, walletable)
chk("UM6: _um_dup_item_indexes は description 無し/非dictを無視",
    _RealFreeeClient._um_dup_item_indexes(
        [{"description": None}, "x", {}, {"description": ""}]) == {})



# ══════════════════════════════════════════════════════════════
#  2026-10-27 改修分の実ロジック検証（改修5件）
#   (EX)  インボイス経過措置の税区分（控80/控70/控50/控30）× issue_date
#   (RF)  管理番号 ref_number / ref の20文字超
#   (DD)  決済期日 due_date < 発生日 issue_date
#   (MJH) edit_manual_journal_details のヘッダ変更 旧→新 表示と verify
#   (INC) 収入deal の dry_run 貸借表示
#  ※ セクション3（FakeClient 差し替え）より前に置くこと（staticmethod が module global を参照）
# ══════════════════════════════════════════════════════════════

def _cap(fn, *a, **k):
    """標準出力を捕まえて (戻り値, 出力文字列) を返す"""
    _b = io.StringIO()
    with contextlib.redirect_stdout(_b):
        _r = fn(*a, **k)
    return _r, _b.getvalue()


def _has(errs, *subs):
    return any(all(s in e for s in subs) for e in errs)


# ── (EX) 期間定数と静的コード表 ──
chk("EX0: _EXEMPT_RATE_PERIODS は4区間・閉区間（80/70/50/30・終期 2031-09-30）",
    fc._EXEMPT_RATE_PERIODS == (("2023-10-01", "2026-09-30", 80),
                                ("2026-10-01", "2028-09-30", 70),
                                ("2028-10-01", "2030-09-30", 50),
                                ("2030-10-01", "2031-09-30", 30)))
chk("EX0: 境界日の割合（開始前/各切替日/終了後）",
    [fc._exempt_rate_for_date(d) for d in
     ("2023-09-30", "2023-10-01", "2026-09-30", "2026-10-01", "2028-09-30",
      "2028-10-01", "2030-09-30", "2030-10-01", "2031-09-30", "2031-10-01")]
    == [None, 80, 80, 70, 70, 50, 50, 30, 30, None])
_exs = StubClient(1000001)
chk("EX0: 静的表 控80→控70 の実測対応 189→234/205→242/187→233/203→241",
    [_exs._exempt_info(c)[1][70] for c in (189, 205, 187, 203)] == [234, 242, 233, 241])
chk("EX0: 静的表 割合（189=80/190=50/234=70/258=30）",
    [_exs._exempt_info(c)[0] for c in (189, 190, 234, 258)] == [80, 50, 70, 30])
chk("EX0: 範囲外・通常コードは経過措置でない（182/279/129/True/None/'x'）",
    all(_exs._exempt_info(c) is None for c in (182, 279, 129, True, None, "x")))
chk("EX0: 文字列コード '189' も判定できる", _exs._exempt_info("189")[0] == 80)


def _ex_deal(d, code, typ="expense"):
    return {"type": typ, "issue_date": d,
            "details": [{"account_item_id": 1, "amount": 1100, "tax_code": code}]}


def _ex_errs(d, code, **kw):
    return [e for e in _exs.validate_before_post(_ex_deal(d, code), kind="deal", **kw)
            if "経過措置" in e or "控" in e]


chk("EX1: 2026-09-30 × 控80(189) は通る", _ex_errs("2026-09-30", 189) == [])
_e = _ex_errs("2026-10-01", 189)
chk("EX1: 2026-10-01 × 控80(189) は error（控70・対応コード234を提示）",
    _has(_e, "issue_date 2026-10-01 の経過措置は控70", "tax_code 189（控80）",
         "対応コード 234（同じ区分の控70）"))
chk("EX1: error 文に opt-in（allow_exempt_mismatch）の案内",
    _has(_e, "allow_exempt_mismatch: true"))
chk("EX1: 2026-10-01 × 控70(234) は通る", _ex_errs("2026-10-01", 234) == [])
chk("EX1: 2026-09-30 × 控70(234) は error（9月以前に控70＝逆方向も誤り・189を提示）",
    _has(_ex_errs("2026-09-30", 234), "経過措置は控80", "対応コード 189"))
chk("EX1: 軽8%/共対も対応コードを提示（187→233・203→241・205→242）",
    _has(_ex_errs("2026-10-05", 187), "対応コード 233")
    and _has(_ex_errs("2026-10-05", 203), "対応コード 241")
    and _has(_ex_errs("2026-10-05", 205), "対応コード 242"))
chk("EX1: 2028-09-30 × 控70 は通る / 2028-10-01 × 控70 は error（控50=190）",
    _ex_errs("2028-09-30", 234) == []
    and _has(_ex_errs("2028-10-01", 234), "経過措置は控50", "対応コード 190"))
chk("EX1: 2028-10-01 × 控50(190) は通る", _ex_errs("2028-10-01", 190) == [])
chk("EX1: 2030-10-01 × 控50 は error（控30=258）／控30 は通る",
    _has(_ex_errs("2030-10-01", 190), "経過措置は控30", "対応コード 258")
    and _ex_errs("2030-10-01", 258) == [])
chk("EX1: 2031-09-30 × 控30 は通る", _ex_errs("2031-09-30", 258) == [])
chk("EX1: 2031-10-01 × 控30 は error（経過措置は終了）",
    _has(_ex_errs("2031-10-01", 258), "経過措置は終了"))
chk("EX1: 2023-09-30 × 控80 は error（経過措置の開始前）",
    _has(_ex_errs("2023-09-30", 189), "経過措置の開始（2023-10-01）前"))
chk("EX1: 非経過措置コード(129)はどの日付でも素通り",
    all(_exs.validate_before_post(_ex_deal(d, 129), kind="deal") == []
        for d in ("2023-09-30", "2026-10-01", "2031-10-01")))
chk("EX1: 複数明細は行番号つきで該当行だけ error",
    _has(_exs.validate_before_post(
        {"type": "expense", "issue_date": "2026-10-15",
         "details": [{"account_item_id": 1, "amount": 100, "tax_code": 129},
                     {"account_item_id": 1, "amount": 200, "tax_code": 189}]},
        kind="deal"), "details[1]:")
    and not _has(_exs.validate_before_post(
        {"type": "expense", "issue_date": "2026-10-15",
         "details": [{"account_item_id": 1, "amount": 100, "tax_code": 129},
                     {"account_item_id": 1, "amount": 200, "tax_code": 189}]},
        kind="deal"), "details[0]:"))

# opt-in: error にせず表示だけ
_r, _o = _cap(_exs.validate_before_post, _ex_deal("2026-10-01", 189), kind="deal",
              allow_exempt_mismatch=True)
chk("EX2: allow_exempt_mismatch=True なら error にしない", _r == [])
chk("EX2: opt-in 時は許容した旨と正しいコードを表示する",
    "allow_exempt_mismatch で許容" in _o and "対応コード 234" in _o)
chk("EX2: opt-in は経過措置以外のエラーを消さない（due_date<issue_date は残る）",
    _has(_exs.validate_before_post({**_ex_deal("2026-10-01", 189), "due_date": "2026-09-01"},
                                   kind="deal", allow_exempt_mismatch=True), "決済期日"))

# journal
_mj_ex = {"issue_date": "2026-10-10", "details": [
    {"entry_side": "debit", "account_item_id": 1, "amount": 1100, "tax_code": 189},
    {"entry_side": "credit", "account_item_id": 2, "amount": 1100, "tax_code": 2}]}
chk("EX3: journal も明細の控80を 2026-10-10 で error（234を提示）",
    _has(_exs.validate_before_post(_mj_ex, kind="journal"), "details[0]", "対応コード 234"))
chk("EX3: journal も opt-in で通る",
    _cap(_exs.validate_before_post, _mj_ex, kind="journal",
         allow_exempt_mismatch=True)[0] == [])
chk("EX3: journal 控70 は 2026-10-10 で通る",
    _exs.validate_before_post({**_mj_ex, "details": [
        {**_mj_ex["details"][0], "tax_code": 234}, _mj_ex["details"][1]]},
        kind="journal") == [])

# user_matcher（日付を持たない → 今日の割合で判定。_today_iso を差し替えて検証）
_orig_today = fc._today_iso
try:
    _um_ex = {"act": 1, "active": True, "condition": 0, "description": "ﾃｽﾄ免税仕入",
              "entry_side_str": "expense", "priority": 1,
              "tax_name": "課対仕入（控80）10%", "account_item_name": "消耗品費"}
    fc._today_iso = lambda: "2026-10-27"
    _e = _exs.validate_before_post(_um_ex, kind="user_matcher")
    chk("EX4: user_matcher 控80 は本日(2026-10-27)基準で error・差替名を提示",
        _has(_e, "控80", "本日 2026-10-27", "'課対仕入（控70）10%'"))
    chk("EX4: user_matcher 控70 は本日基準で通る",
        _exs.validate_before_post({**_um_ex, "tax_name": "課対仕入（控70）10%"},
                                  kind="user_matcher") == [])
    chk("EX4: user_matcher 非経過措置名(課対仕入10%)は素通り",
        _exs.validate_before_post({**_um_ex, "tax_name": "課対仕入10%"},
                                  kind="user_matcher") == [])
    chk("EX4: active=false のルールは対象外（控80ルールの無効化を止めない）",
        _exs.validate_before_post({**_um_ex, "active": False}, kind="user_matcher") == [])
    chk("EX4: user_matcher も opt-in で通る",
        _cap(_exs.validate_before_post, _um_ex, kind="user_matcher",
             allow_exempt_mismatch=True)[0] == [])
    chk("EX4: name 形式（*_exempt_80）の tax_name も判定する",
        _has(_exs.validate_before_post({**_um_ex, "tax_name": "purchase_with_tax_10_exempt_80"},
                                       kind="user_matcher"), "'purchase_with_tax_10_exempt_70'"))
    fc._today_iso = lambda: "2026-09-30"
    chk("EX4: 本日が 2026-09-30 なら控70ルールが error（控80へ）",
        _has(_exs.validate_before_post({**_um_ex, "tax_name": "課対仕入（控70）10%"},
                                       kind="user_matcher"), "'課対仕入（控80）10%'"))
    fc._today_iso = lambda: "2031-10-01"
    chk("EX4: 本日が 2031-10-01 なら経過措置は終了で error",
        _has(_exs.validate_before_post({**_um_ex, "tax_name": "課対仕入（控30）10%"},
                                       kind="user_matcher"), "経過措置は終了"))

    # op 経由（bulk_create_user_matchers / update_user_matchers）
    fc._today_iso = lambda: "2026-10-27"
    sc = StubClient(1000001)
    sc._request_handler, _ = make_um_handler(UM_ROWS)
    r, _ = _cap(sc.bulk_create_user_matchers, [dict(_um_ex)], dry_run=True)
    chk("EX5: bulk_create_user_matchers 控80 は dry_run で success=False",
        r[0].get("success") is False and _has(r[0].get("errors", []), "控70"))
    sc = StubClient(1000001)
    sc._request_handler, _ = make_um_handler(UM_ROWS)
    r, _ = _cap(sc.bulk_create_user_matchers, [dict(_um_ex)], dry_run=True,
                allow_exempt_mismatch=True)
    chk("EX5: bulk_create_user_matchers も opt-in で dry_run が通る",
        r[0].get("success") is None and r[0].get("dry_run") is True)
    _um_row_ex = {"id": 303, "act": 1, "active": True, "condition": 0,
                  "description": "ﾃｽﾄ控80ﾙｰﾙ", "entry_side_str": "expense", "priority": 5,
                  "tax_name": "課対仕入（控80）10%", "account_item_name": "消耗品費"}
    sc = StubClient(1000001)
    sc._request_handler, _ = make_um_handler(UM_ROWS + [_um_row_ex])
    r, _ = _cap(sc.update_user_matchers, [{"id": 303, "set": {"priority": 9}}], dry_run=True)
    chk("EX5: update_user_matchers は set で触らない既存の控80も error（有効ルール）",
        r[0].get("success") is False and _has(r[0].get("errors", []), "控70"))
    sc = StubClient(1000001)
    sc._request_handler, _ = make_um_handler(UM_ROWS + [_um_row_ex])
    r, _ = _cap(sc.update_user_matchers,
                [{"id": 303, "set": {"tax_name": "課対仕入（控70）10%"}}], dry_run=True)
    chk("EX5: update_user_matchers 控80→控70 の差替えは通る",
        r[0].get("success") is None and r[0].get("dry_run") is True)
    sc = StubClient(1000001)
    sc._request_handler, _ = make_um_handler(UM_ROWS + [_um_row_ex])
    r, _ = _cap(sc.update_user_matchers, [{"id": 303, "set": {"active": False}}], dry_run=True)
    chk("EX5: update_user_matchers で控80ルールを無効化(active=false)するのは通る",
        r[0].get("success") is None and r[0].get("dry_run") is True)
finally:
    fc._today_iso = _orig_today

# load_context(["taxes"]) / _set_exempt_taxes による上書き
_tax_rows = [
    {"code": 189, "name": "purchase_with_tax_10_exempt_80", "name_ja": "課対仕入（控80）10%"},
    {"code": 234, "name": "purchase_with_tax_10_exempt_70", "name_ja": "課対仕入（控70）10%"},
    {"code": 300, "name": "purchase_with_tax_10_exempt_50", "name_ja": "課対仕入（控50）10%"},
    {"code": 190, "name": "sales_with_tax_10", "name_ja": "課税売上10%"},
    {"code": 129, "name": "purchase_with_tax_10", "name_ja": "課対仕入10%"},
]
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: ({"taxes": [dict(x) for x in _tax_rows]}
                                          if p == "/api/1/taxes/codes" else {})
_ctx, _o = _cap(sc.load_context, ["taxes"])
chk("EX6: load_context(['taxes']) で経過措置コード表が上書きされる(3件)",
    getattr(sc, "_exempt_override", None) is not None and "経過措置の税区分: 3件" in _o)
chk("EX6: 上書き後は API の name で対応コードを引く（控50=300）・name_ja を表示",
    _has(sc.validate_before_post(_ex_deal("2028-10-01", 234), kind="deal"),
         "対応コード 300「課対仕入（控50）10%」"))
chk("EX6: API で経過措置でないと分かったコード(190)は判定しない",
    sc.validate_before_post(_ex_deal("2026-10-01", 190), kind="deal") == [])
chk("EX6: 静的表に無い新コード(300)も name から判定する",
    _has(sc.validate_before_post(_ex_deal("2026-10-05", 300), kind="deal"), "対応コード 234"))
chk("EX6: API に載っていないコードは静的表で判定（205→242）",
    _has(sc.validate_before_post(_ex_deal("2026-10-05", 205), kind="deal"), "対応コード 242"))
chk("EX6: _set_exempt_taxes は通信しない（validate 中に API を叩かない）",
    [c["path"] for c in sc.calls] == ["/api/1/taxes/codes"])

# op 経由（bulk_create_deals / bulk_update_deals / edit_deal_details）
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"deal": {"id": 1, "issue_date": "2026-10-01"}}
r, _ = _cap(sc.bulk_create_deals, [_ex_deal("2026-10-01", 189)], dry_run=True)
chk("EX7: bulk_create_deals 2026-10-01×控80 は dry_run で success=False",
    r[0].get("success") is False and _has(r[0].get("errors", []), "対応コード 234"))
r, _o = _cap(sc.bulk_create_deals, [_ex_deal("2026-10-01", 189)], dry_run=True,
             allow_exempt_mismatch=True)
chk("EX7: bulk_create_deals opt-in で dry_run が通り、冒頭に赤字の明示許可が出る",
    r[0].get("dry_run") is True and "経過措置の割合不一致を明示許可" in _o)
chk("EX7: dry_run は POST しない", not any(c["method"] == "POST" for c in sc.calls))
r, _ = _cap(sc.bulk_create_journals, [dict(_mj_ex)], dry_run=True)
chk("EX7: bulk_create_journals も控80×10月は success=False", r[0].get("success") is False)
r, _ = _cap(sc.bulk_create_journals, [dict(_mj_ex)], dry_run=True, allow_exempt_mismatch=True)
chk("EX7: bulk_create_journals も opt-in で通る", r[0].get("dry_run") is True)

_ex_existing = {"deal": {
    "id": 4101, "type": "expense", "issue_date": "2026-09-30", "partner_id": 1,
    "amount": 1100, "status": "unsettled",
    "details": [{"id": 1, "account_item_id": 1, "amount": 1100, "entry_side": "debit",
                 "tax_code": 189}]}}
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([_ex_existing], _ex_existing)
r, _ = _cap(sc.bulk_update_deals, [{"deal_id": 4101, "issue_date": "2026-10-01"}], dry_run=True)
chk("EX8: bulk_update_deals 発生日を10月へ動かすと既存明細の控80が error（マージ後で判定）",
    r[0].get("success") is False and _has(r[0].get("errors", []), "対応コード 234"))
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([_ex_existing], _ex_existing)
r, _ = _cap(sc.bulk_update_deals, [{"deal_id": 4101, "issue_date": "2026-10-01"}], dry_run=True,
            allow_exempt_mismatch=True)
chk("EX8: bulk_update_deals も opt-in で通る", r[0].get("dry_run") is True)
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([_ex_existing], _ex_existing)
r, _ = _cap(sc.bulk_update_deals, [{"deal_id": 4101, "due_date": "2026-10-31"}], dry_run=True)
chk("EX8: 9月計上のまま due_date だけ付けるなら控80で通る", r[0].get("dry_run") is True)
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([_ex_existing], _ex_existing)
r, _ = _cap(sc.edit_deal_details_bulk, [{"deal_id": 4101, "details": [
    {"account_item_id": 1, "amount": 1100, "tax_code": 189}],
    "issue_date": "2026-10-02"}], dry_run=True)
chk("EX8: edit_deal_details で item の issue_date を10月にすると控80は error",
    r[0].get("success") is False and _has(r[0].get("errors", []), "issue_date 2026-10-02"))
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([_ex_existing], _ex_existing)
r, _ = _cap(sc.edit_deal_details_inplace_bulk,
            [{"deal_id": 4101, "changes": {"1": {"section_id": 7}}}], dry_run=True)
chk("EX8: edit_deal_details_inplace（9月計上・控80のまま）は通る", r[0].get("dry_run") is True)


# ── (RF) 管理番号 ref_number / ref の20文字超 ──
_rf = StubClient(1000001)
_base_deal = {"type": "expense", "issue_date": "2026-09-25",
              "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 21}]}
chk("RF1: 全角20文字ちょうどは通る",
    _rf.validate_before_post({**_base_deal, "ref_number": "あ" * 20}, kind="deal") == [])
_e = _rf.validate_before_post({**_base_deal, "ref_number": "あ" * 21}, kind="deal")
chk("RF1: 全角21文字は error（文字数と20文字以内を明示）",
    _has(_e, "ref_number（管理番号）が 21文字", "20文字以内"))
_long_ref = "仮8月分給料_9-25支給（前月同額・確定後差替）"
chk("RF1: 実例（長い管理番号）も error",
    _has(_rf.validate_before_post({**_base_deal, "ref_number": _long_ref}, kind="deal"),
         f"{len(_long_ref)}文字") and len(_long_ref) > 20)
chk("RF1: job で ref と書いた場合も検査する",
    _has(_rf.validate_before_post({**_base_deal, "ref": "x" * 21}, kind="deal"), "ref（管理番号）"))
chk("RF1: NFD（濁点分離）は NFC で数える（見た目20文字は通る）",
    _rf.validate_before_post(
        {**_base_deal, "ref_number": unicodedata.normalize("NFD", "ガ" * 20)},
        kind="deal") == [])
# ロットID付与後の値で判定（付与は ref 空のときだけ・18文字で20以内）
sc = StubClient(1000001)
r, _ = _cap(sc.bulk_create_deals, [dict(_base_deal)], dry_run=True, lot_id="L20261027-abcd1234")
chk("RF2: ロットID自動付与（18文字）は通る", r[0].get("dry_run") is True)
r, _ = _cap(sc.bulk_create_deals, [{**_base_deal, "ref_number": "z" * 22}], dry_run=True,
            lot_id="L20261027-abcd1234")
chk("RF2: 既存の長い ref はロットIDで上書きされず dry_run で error",
    r[0].get("success") is False and _has(r[0].get("errors", []), "22文字"))
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r, _ = _cap(sc.bulk_update_deals, [{"deal_id": 4001, "ref_number": "z" * 21}])
chk("RF3: bulk_update_deals の ref_number 21文字は error・PUT しない",
    r[0].get("success") is False and not any(c["method"] == "PUT" for c in sc.calls))
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([existing, after])
r, _ = _cap(sc.edit_deal_details_bulk, [{"deal_id": 999, "details": new_details,
                                         "ref_number": "z" * 21}])
chk("RF3: edit_deal_details で item の ref_number 21文字は error・PUT しない",
    r[0].get("success") is False and not any(c["method"] == "PUT" for c in sc.calls))


# ── (DD) 決済期日 due_date < 発生日 issue_date ──
_e = _rf.validate_before_post({**_base_deal, "due_date": "2026-09-18"}, kind="deal")
chk("DD1: due_date < issue_date は error（文言・先払いなら外す案内）",
    _has(_e, "決済期日 2026-09-18 が発生日 2026-09-25 より前", "freee は400",
         "due_date を外す"))
chk("DD1: due_date == issue_date は通る",
    _rf.validate_before_post({**_base_deal, "due_date": "2026-09-25"}, kind="deal") == [])
chk("DD1: due_date > issue_date は通る",
    _rf.validate_before_post({**_base_deal, "due_date": "2026-10-10"}, kind="deal") == [])
chk("DD1: due_date なしは通る", _rf.validate_before_post(dict(_base_deal), kind="deal") == [])
sc = StubClient(1000001)
r, _ = _cap(sc.bulk_create_deals, [{**_base_deal, "due_date": "2026-09-18"}], dry_run=True)
chk("DD2: bulk_create_deals も dry_run で success=False（承認前に止まる）",
    r[0].get("success") is False)
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r, _ = _cap(sc.bulk_update_deals, [{"deal_id": 4001, "due_date": "2026-06-15"}])
chk("DD3: bulk_update_deals は既存 issue_date(06-30)×新 due_date(06-15) で error・PUT しない",
    r[0].get("success") is False and _has(r[0].get("errors", []), "発生日 2026-06-30")
    and not any(c["method"] == "PUT" for c in sc.calls))
_dd_existing = json.loads(json.dumps(bu_existing))
_dd_existing["deal"]["due_date"] = "2026-07-31"
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([_dd_existing], _dd_existing)
r, _ = _cap(sc.bulk_update_deals, [{"deal_id": 4001, "issue_date": "2026-08-01"}], dry_run=True)
chk("DD3: bulk_update_deals は新 issue_date(08-01)×既存 due_date(07-31) でも error",
    r[0].get("success") is False and _has(r[0].get("errors", []), "決済期日 2026-07-31"))
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([_dd_existing], _dd_existing)
r, _ = _cap(sc.bulk_update_deals, [{"deal_id": 4001, "issue_date": "2026-08-01",
                                    "due_date": "2026-08-31"}], dry_run=True)
chk("DD3: issue_date と due_date を同時に直せば通る", r[0].get("dry_run") is True)
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([existing_with_due, after])
r, _ = _cap(sc.edit_deal_details_bulk, [{"deal_id": 999, "issue_date": "2026-05-01",
    "details": [{"account_item_id": 200, "amount": 5000, "tax_code": 21}]}], dry_run=True)
chk("DD4: edit_deal_details で item の issue_date が既存 due_date(04-30)より後なら error",
    r[0].get("success") is False and _has(r[0].get("errors", []), "決済期日 2026-04-30"))


# ── (MJH) edit_manual_journal_details のヘッダ変更 ──
_mjh_existing = json.loads(json.dumps(mj_existing))
_mjh_existing["manual_journal"]["receipt_ids"] = [5]
_mjh_after = {"manual_journal": {"id": 50, "issue_date": "2026-04-30", "adjustment": True,
                                 "receipt_ids": [6, 5],
                                 "details": [{"entry_side": "debit", "amount": 1500},
                                             {"entry_side": "credit", "amount": 1500}]}}
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjh_existing, _mjh_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "issue_date": "2026-04-30"}],
             dry_run=True)
chk("MJH1: dry_run にヘッダ変更 旧→新 が出る（bulk_update_deals と同形式）",
    "変更: {issue_date: '2026-03-31'→'2026-04-30'}" in _o)
chk("MJH1: dry_run 結果に old/new header が載る",
    r[0]["old"]["header"] == {"issue_date": "2026-03-31"}
    and r[0]["new"]["header"] == {"issue_date": "2026-04-30"})
chk("MJH1: dry_run は PUT しない", not any(c["method"] == "PUT" for c in sc.calls))
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjh_existing, _mjh_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new}], dry_run=True)
chk("MJH1: ヘッダ指定なしなら『変更:』は出ない（従来表示のまま）",
    "変更:" not in _o and "DRY-RUN mj_id=50 details 2→2件" in _o)
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjh_existing, _mjh_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "adjustment": True,
               "receipt_ids": [5, 6]}], dry_run=True)
chk("MJH1: adjustment / receipt_ids の旧→新も出る（証憑は GET の receipt_ids が旧値）",
    "adjustment: False→True" in _o and "receipt_ids: [5]→[5, 6]" in _o)
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjh_existing, _mjh_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "issue_date": None}], dry_run=True)
chk("MJH2: null 指定は旧→None と見せず『無視＝変更しない』と表示",
    "→None" not in _o and "issue_date の null 指定は無視" in _o
    and r[0]["new"]["header"] == {})
# 本実行 verify（ヘッダ変更値の一致）
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjh_existing, _mjh_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "issue_date": "2026-04-30",
               "adjustment": True, "receipt_ids": [5, 6]}])
put_mjh = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("MJH3: PUT body にヘッダ上書きが載る",
    put_mjh.get("issue_date") == "2026-04-30" and put_mjh.get("adjustment") is True
    and put_mjh.get("receipt_ids") == [5, 6])
chk("MJH3: verify でヘッダ一致（receipt_ids は順序非依存）→ verified=True",
    r[0].get("verified") is True and r[0].get("problems") == []
    and r[0].get("changed") == {"issue_date": "2026-04-30", "adjustment": True,
                                "receipt_ids": [5, 6]})
_mjh_after_stale = json.loads(json.dumps(_mjh_after))
_mjh_after_stale["manual_journal"]["issue_date"] = "2026-03-31"
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjh_existing, _mjh_after_stale])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "issue_date": "2026-04-30"}])
chk("MJH3: ヘッダが反映されていなければ verified=False・problems に出る",
    r[0].get("success") is True and r[0].get("verified") is False
    and _has(r[0].get("problems", []), "issue_date", "2026-04-30"))
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjh_existing, _mjh_after])
r, _ = _cap(sc.edit_manual_journal_details_bulk,
            [{"manual_journal_id": 50, "details": mj_new, "issue_date": None}])
put_mjh2 = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("MJH3: null 指定時は既存 issue_date を送る（必須項目が欠けて400にならない）",
    put_mjh2.get("issue_date") == "2026-03-31")
# 2026-10-27 バッチB: MJ の管理番号 ref_number を追加（ヘッダ上書き・旧→新表示・verify が追随）
chk("MJH4: _MJ_HEADER_UPDATABLE は issue_date/adjustment/receipt_ids/ref_number",
    _RealFreeeClient._MJ_HEADER_UPDATABLE
    == ("issue_date", "adjustment", "receipt_ids", "ref_number"))


# ── (INC) 収入deal の dry_run 貸借表示 ──
sc = StubClient(1000001)
r, _o = _cap(sc.bulk_create_deals, [{"type": "income", "issue_date": "2026-02-27",
    "details": [{"account_item_id": 1, "amount": 83122, "tax_code": 21}]}], dry_run=True)
chk("INC1: 1行目の末尾に type を明示（DRY-RUN deal <date> amount=<n> type=income）",
    "DRY-RUN deal 2026-02-27 amount=83,122 type=income\n" in _o)
import re as _re_inc
chk("INC1: 呼び出し側パーサの正規表現（DRY-RUN deal <date> amount=<n>）が従来どおり当たる",
    _re_inc.findall(r"\[(\d+)/(\d+)\] DRY-RUN deal (\d{4}-\d{2}-\d{2}) amount=([\d,]+)", _o)
    == [("1", "1", "2026-02-27", "83,122")])
chk("INC1: income は正値合計を『貸方（収益側）』と表示（実例）",
    "貸方（収益側） 83,122 / 借方 0 / 差引 83,122 （1明細）" in _o)
r, _o = _cap(sc.bulk_create_deals, [{"type": "income", "issue_date": "2026-02-27",
    "details": [{"account_item_id": 1, "amount": 10000, "tax_code": 21},
                {"account_item_id": 2, "amount": -1021, "tax_code": 2}]}], dry_run=True)
chk("INC1: income の負値行（源泉差引等）は借方",
    "貸方（収益側） 10,000 / 借方 1,021 / 差引 8,979 （2明細）" in _o)
r, _o = _cap(sc.bulk_create_deals, [{"type": "expense", "issue_date": "2026-02-27",
    "details": [{"account_item_id": 1, "amount": 5000, "tax_code": 21},
                {"account_item_id": 2, "amount": -300, "tax_code": 2}]}], dry_run=True)
chk("INC2: expense は従来どおり『借方 / 貸方』（type は1行目の末尾）",
    "DRY-RUN deal 2026-02-27 amount=4,700 type=expense\n" in _o
    and "借方 5,000 / 貸方 300 / 差引 4,700 （2明細）" in _o)
r, _o = _cap(sc.bulk_create_journals, [dict(mj_existing["manual_journal"],
    details=[{"entry_side": "debit", "account_item_id": 1, "amount": 100, "tax_code": 2},
             {"entry_side": "credit", "account_item_id": 2, "amount": 100, "tax_code": 2}])],
    dry_run=True)
chk("INC2: journal の dry_run 1行目は従来どおり（type 表示は deal のみ）",
    "DRY-RUN journal 2026-03-31" in _o)


# ══════════════════════════════════════════════════════════════
#  2026-10-27 バッチB（2026-10-21 の要望 ②③④⑤）
#   (MJR) 振替伝票（MJ）の管理番号 ref_number: ロットID・20文字・ヘッダ上書き・find_lot
#   (IDC) MJ の GET→PUT: 表示専用キーの除外漏れ・*_id と *_code の二重送信
#   (TW)  振替（transfers）の複数振替先 to_walletables[]
#  ※ セクション3（FakeClient 差し替え）より前に置くこと（staticmethod が module global を参照）
# ══════════════════════════════════════════════════════════════
_SCHEMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "reference", "openapi",
                       "v2020_06_15", "open-api-3", "api-schema.json")
_LOT = "L20261027-abcd1234"
_mj_item = {"issue_date": "2026-09-30",
            "details": [{"entry_side": "debit", "account_item_id": 1, "amount": 1000,
                         "tax_code": 2, "description": "R8決算 未払計上"},
                        {"entry_side": "credit", "account_item_id": 2, "amount": 1000,
                         "tax_code": 2}]}

# ── (MJR1) bulk_create_journals: ロットIDは ref_number に載り、備考には追記しない ──
_audit_captured = []
_orig_audit = fc._write_audit_log
fc._write_audit_log = lambda rec: _audit_captured.append(rec)
try:
    sc = StubClient(1000001)
    sc._request_handler = lambda m, p, q, b: {"manual_journal": {"id": 7001,
                                                                 "issue_date": "2026-09-30"}}
    _src = [json.loads(json.dumps(_mj_item)),
            dict(json.loads(json.dumps(_mj_item)), ref_number="決算-01")]
    r, _o = _cap(sc.bulk_create_journals, _src, dry_run=False, lot_id=_LOT,
                 job_path="/tmp/j.json")
    _posts = [c["body"] for c in sc.calls if c["method"] == "POST"]
    chk("MJR1: bulk_create_journals はロットIDを ref_number に載せる",
        len(_posts) == 2 and _posts[0].get("ref_number") == _LOT)
    chk("MJR1: 備考（details[].description）には追記しない＝既存の説明はそのまま",
        _posts[0]["details"][0]["description"] == "R8決算 未払計上"
        and "description" not in _posts[0]["details"][1]
        and not any(_LOT in str(d.get("description")) for p in _posts for d in p["details"]))
    chk("MJR1: item 側の管理番号（決算-01）はロットIDで上書きしない",
        _posts[1].get("ref_number") == "決算-01")
    chk("MJR1: 呼び出し元 items を汚さない（dry_run→本実行の二重付与防止）",
        "ref_number" not in _src[0] and _src[1]["ref_number"] == "決算-01")
    chk("MJR1: 監査ログのロット行（kind=journal）は従来どおり1行",
        len(_audit_captured) == 1 and _audit_captured[0]["kind"] == "journal"
        and _audit_captured[0]["ids"] == [7001, 7001])
finally:
    fc._write_audit_log = _orig_audit

# ── (MJR2) journal の ref_number も20文字検証（NFC・全角も1文字） ──
_mv = StubClient(1000001)
chk("MJR2: journal の ref_number 全角20文字ちょうどは通る",
    _mv.validate_before_post(dict(_mj_item, ref_number="あ" * 20), kind="journal") == [])
chk("MJR2: journal の ref_number 21文字は error（deal と同じ文言）",
    _has(_mv.validate_before_post(dict(_mj_item, ref_number="あ" * 21), kind="journal"),
         "ref_number（管理番号）が 21文字", "20文字以内"))
chk("MJR2: journal も NFD（濁点分離）は NFC で数える",
    _mv.validate_before_post(
        dict(_mj_item, ref_number=unicodedata.normalize("NFD", "ガ" * 20)), kind="journal") == [])
sc = StubClient(1000001)
r, _ = _cap(sc.bulk_create_journals, [dict(_mj_item, ref_number="z" * 21)], dry_run=True,
            lot_id=_LOT)
chk("MJR2: bulk_create_journals の長い管理番号は dry_run で止まる（ロットIDで上書きされない）",
    r[0].get("success") is False and _has(r[0].get("errors", []), "21文字")
    and not any(c["method"] == "POST" for c in sc.calls))
r, _ = _cap(sc.bulk_create_journals, [json.loads(json.dumps(_mj_item))], dry_run=True,
            lot_id=_LOT)
chk("MJR2: ロットID自動付与（18文字）は通る", r[0].get("dry_run") is True)

# ── (MJR3) 一覧GETの ref_number（前方一致）がパラメータ名ガードを通る ──
chk("MJR3: _MJ_QUERY_PARAMS に ref_number", "ref_number" in _RealFreeeClient._MJ_QUERY_PARAMS)
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"manual_journals": []}
sc.get_manual_journals(ref_number=_LOT)
chk("MJR3: get_manual_journals(ref_number=…) がクエリに載る（ValueError にならない）",
    sc.calls and sc.calls[0]["query"].get("ref_number") == _LOT)
try:
    sc.get_manual_journals(ref_numbr=_LOT)
    chk("MJR3: 綴り違いは従来どおり ValueError", False)
except ValueError:
    chk("MJR3: 綴り違いは従来どおり ValueError", True)

# ── (MJR4) edit_manual_journal_details: 管理番号の設定・継承・旧→新表示・verify ──
_mjr_existing = json.loads(json.dumps(mj_existing))
_mjr_existing["manual_journal"]["ref_number"] = None   # GET: 未設定は null
_mjr_after = {"manual_journal": {"id": 50, "issue_date": "2026-03-31", "ref_number": "R8-決算01",
                                 "details": [{"entry_side": "debit", "amount": 1500},
                                             {"entry_side": "credit", "amount": 1500}]}}
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjr_existing, _mjr_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "ref_number": "R8-決算01"}],
             dry_run=True)
chk("MJR4: dry_run に管理番号の旧→新（未設定 None→新）が出る",
    "変更: {ref_number: None→'R8-決算01'}" in _o)
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjr_existing, _mjr_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "ref_number": "R8-決算01"}])
_put = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("MJR4: PUT body に管理番号が載り verify 一致 → verified=True",
    _put.get("ref_number") == "R8-決算01" and r[0].get("verified") is True
    and r[0].get("changed") == {"ref_number": "R8-決算01"})
_mjr_stale = json.loads(json.dumps(_mjr_after))
_mjr_stale["manual_journal"]["ref_number"] = None
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjr_existing, _mjr_stale])
r, _o = _cap(sc.edit_manual_journal_details_bulk,
             [{"manual_journal_id": 50, "details": mj_new, "ref_number": "R8-決算01"}])
chk("MJR4: 管理番号が反映されていなければ verified=False・problems に出る",
    r[0].get("verified") is False and _has(r[0].get("problems", []), "ref_number"))
_mjr_has = json.loads(json.dumps(mj_existing))
_mjr_has["manual_journal"]["ref_number"] = "OLD-1"
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjr_has, _mjr_after])
_cap(sc.edit_manual_journal_details_bulk, [{"manual_journal_id": 50, "details": mj_new}])
chk("MJR4: 管理番号を指定しなければ既存値（OLD-1）を継承して PUT",
    next(c for c in sc.calls if c["method"] == "PUT")["body"].get("ref_number") == "OLD-1")
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([_mjr_existing, _mjr_after])
r, _ = _cap(sc.edit_manual_journal_details_bulk,
            [{"manual_journal_id": 50, "details": mj_new, "ref_number": "z" * 21}])
chk("MJR4: edit_manual_journal_details の管理番号21文字は error・PUT しない",
    r[0].get("success") is False and _has(r[0].get("errors", []), "21文字")
    and not any(c["method"] == "PUT" for c in sc.calls))


# ── (MJR5) find_lot: ref_number 前方一致 → 0件なら旧方式（備考）にフォールバック ──
def _mk_mj(i, ref=None, desc=None):
    return {"id": i, "issue_date": "2026-09-30", "ref_number": ref,
            "details": [{"entry_side": "debit", "amount": 100, "description": desc},
                        {"entry_side": "credit", "amount": 100}]}


def _mj_list_handler(by_ref, all_rows):
    """GET /manual_journals: query に ref_number があれば by_ref、無ければ all_rows を返す"""
    def h(m, p, q, b):
        if m == "GET" and p == "/api/1/manual_journals":
            return {"manual_journals": by_ref if (q or {}).get("ref_number") else all_rows}
        return {}
    return h


sc = StubClient(1000001)
sc._request_handler = _mj_list_handler(
    [_mk_mj(1, _LOT), _mk_mj(2, _LOT), _mk_mj(3, _LOT + "X")], [])
r, _o = _cap(sc.find_lot, _LOT, "journal")
chk("MJR5: journal は ref_number で引ける（前方一致の結果を完全一致で絞る）",
    r[0]["method"] == "ref_number" and r[0]["ids"] == [1, 2] and r[0]["count"] == 2)
chk("MJR5: 1回目の GET は ref_number 絞込・limit=100（manual_journals も100厳守）",
    sc.calls[0]["query"].get("ref_number") == _LOT and sc.calls[0]["query"].get("limit") == 100
    and len(sc.calls) == 1)
chk("MJR5: 取消 job 例（bulk_delete_manual_journals・ids）と監査ログ照合の注意を出す",
    '"op": "bulk_delete_manual_journals"' in _o and '"ids": [1, 2]' in _o
    and "監査ログ" in _o)
sc = StubClient(1000001)
sc._request_handler = _mj_list_handler(
    [], [_mk_mj(11, None, f"決算整理 [{_LOT}]"), _mk_mj(12, None, "無関係"),
         _mk_mj(13, None, f"[{_LOT}]")])
r, _o = _cap(sc.find_lot, _LOT, "journal", start_issue_date="2026-04-01",
             end_issue_date="2027-03-31")
chk("MJR5: ref_number で0件なら旧方式（備考の [ロットID]）にフォールバック",
    r[0]["method"] == "description" and r[0]["ids"] == [11, 13]
    and "旧方式" in _o)
chk("MJR5: フォールバックの2回目 GET は ref_number なし・期間はそのまま渡る",
    len(sc.calls) == 2 and "ref_number" not in sc.calls[1]["query"]
    and sc.calls[1]["query"].get("start_issue_date") == "2026-04-01"
    and sc.calls[1]["query"].get("end_issue_date") == "2027-03-31")
sc = StubClient(1000001)
sc._request_handler = _mj_list_handler([], [_mk_mj(21, None, "無関係")])
r, _o = _cap(sc.find_lot, _LOT, "journal")
chk("MJR5: どちらでも0件なら method=none・ids=[]（取消 job 例は出さない）",
    r[0]["method"] == "none" and r[0]["ids"] == [] and "取消 job 例" not in _o)
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"deals": [
    {"id": 31, "issue_date": "2026-10-01", "type": "expense", "amount": 500, "ref_number": _LOT},
    {"id": 32, "issue_date": "2026-10-01", "type": "expense", "amount": 500, "ref_number": ""},
    {"id": 33, "issue_date": "2026-10-01", "type": "expense", "amount": 500,
     "ref_number": "MY-1"}]} if p == "/api/1/deals" else {}
r, _o = _cap(sc.find_lot, _LOT, "deal")
chk("MJR5: deal は一覧を ref_number の完全一致で絞る（GET /deals に管理番号絞込は無い）",
    r[0]["method"] == "ref_number" and r[0]["ids"] == [31]
    and '"op": "bulk_delete_deals"' in _o)
chk("MJR5: find_lot は GET しか呼ばない（読取り専用op の条件）",
    all(c["method"] == "GET" for c in sc.calls))
for _bad_kw, _label in (({"kind": "wallet_txn"}, "kind 不正"),
                        ({"kind": "journal", "start_issue_date": "2026/04/01"}, "日付書式不正"),
                        ({"kind": "journal", "lot_id": " "}, "lot_id 空")):
    sc = StubClient(1000001)
    _kw = {"lot_id": _LOT, **_bad_kw}
    try:
        sc.find_lot(**_kw)
        chk(f"MJR5: {_label} は ValueError（GET しない）", False)
    except ValueError:
        chk(f"MJR5: {_label} は ValueError（GET しない）", not sc.calls)


# ── (IDC) MJ の GET→PUT: 表示専用キーの除外と *_id / *_code の二重送信防止 ──
_sch = json.load(open(_SCHEMA, encoding="utf-8"))["components"]["schemas"]
_get_keys = set(_sch["manual_journal"]["properties"]["details"]["items"]["properties"])
_put_keys = set(_sch["manualJournalUpdateParams"]["properties"]["details"]["items"]["properties"])
chk("IDC1: _MJ_DETAIL_STRIP_FIELDS = スキーマの『GET応答にあって PUT body に無いキー』全部"
    f"（{sorted(_get_keys - _put_keys)}）",
    set(_RealFreeeClient._MJ_DETAIL_STRIP_FIELDS) == _get_keys - _put_keys)
_pairs = {(k, k[:-3] + "_code") for k in _put_keys if k.endswith("_id") and k != "id"}
chk("IDC1: _MJ_ID_CODE_PAIRS = スキーマの *_id / *_code ペア全部",
    set(_RealFreeeClient._MJ_ID_CODE_PAIRS) == {p for p in _pairs if p[1] in _put_keys})
_full = {"id": 9, "entry_side": "debit", "tax_code": 2, "amount": 100, "description": "x",
         "account_item_id": 1, "account_item_code": "A1",
         "partner_id": 2, "partner_code": "P2", "partner_name": "n", "partner_long_name": "n",
         "item_id": 3, "item_code": "I3", "item_name": "n",
         "section_id": 4, "section_code": "S4", "section_name": "n",
         "tag_ids": [1], "tag_names": ["t"],
         "segment_1_tag_id": 5, "segment_1_tag_code": "G5", "segment_1_tag_name": "n",
         "segment_2_tag_id": 6, "segment_2_tag_code": "G6", "segment_2_tag_name": "n",
         "segment_3_tag_id": 7, "segment_3_tag_code": "G7", "segment_3_tag_name": "n"}
_c = _RealFreeeClient._clean_mj_details([_full])[0]
chk("IDC2: _clean_mj_details はセグメント名ほか表示専用キーを全部落とす",
    not any(k.endswith("_name") or k.endswith("_names") for k in _c))
chk("IDC2: *_id がある行は *_code を全部落とす（ID を採用）",
    not any(k.endswith("_code") and k != "tax_code" for k in _c)
    and _c.get("tax_code") == 2   # 税区分コードは排他ペアではない＝残る
    and all(_c[k] == _full[k] for k in ("account_item_id", "partner_id", "item_id", "section_id",
                                        "segment_1_tag_id", "segment_2_tag_id",
                                        "segment_3_tag_id")))
chk("IDC2: 残るキーはすべて PUT body の有効キー（id は既定で落とす）",
    set(_c) <= _put_keys and "id" not in _c)
_c2 = _RealFreeeClient._clean_mj_details([{"entry_side": "debit", "tax_code": 2, "amount": 1,
                                           "account_item_code": "A1", "item_id": None,
                                           "item_code": "I3"}])[0]
chk("IDC2: *_id が null/欠落の行はコードを残す（コードだけの指定は正規の使い方）",
    _c2.get("account_item_code") == "A1" and _c2.get("item_code") == "I3")
chk("IDC2: 旧名 _resolve_partner_exclusivity も同じ処理（互換）",
    _RealFreeeClient._resolve_partner_exclusivity({"partner_id": 1, "partner_code": "P"})
    == {"partner_id": 1})
_src_full = dict(_full)
_RealFreeeClient._clean_mj_details([_src_full])
chk("IDC2: 元の dict は書き換えない", _src_full == _full)
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([mj_existing, mj_after])
_cap(sc.edit_manual_journal_details_bulk, [{"manual_journal_id": 50, "details": [
    dict(_full, amount=1500), dict(_full, entry_side="credit", amount=1500)]}])
_pd = next(c for c in sc.calls if c["method"] == "PUT")["body"]["details"]
chk("IDC3: edit_manual_journal_details の PUT 明細に *_code / *_name が残らない",
    all(not any(k.endswith(("_code", "_name", "_names")) and k != "tax_code" for k in d)
        for d in _pd)
    and all(d.get("account_item_id") == 1 and d.get("segment_3_tag_id") == 7 for d in _pd))
chk("IDC4: deal 側はホワイトリストに *_code が無い（GET→PUT で落ちる＝影響なし）",
    not any(k.endswith("_code") and k != "tax_code"
            for k in _RealFreeeClient._DEAL_DETAIL_PUT_ALLOWED)
    and "partner_code" in _RealFreeeClient._DEAL_PUT_STRIP_FIELDS)


# ── (TW) 振替（transfers）の複数振替先 to_walletables[] ──
_tw = StubClient(1000001)
_tw_ok = {"date": "2026-10-27", "from_walletable_type": "wallet", "from_walletable_id": 1,
          "to_walletables": [{"type": "wallet", "id": 2, "amount": 1000, "description": "小口A"},
                             {"type": "wallet", "id": 3, "amount": 2000}]}


def _twv(**over):
    b = json.loads(json.dumps(_tw_ok))
    b.update(over)
    return _tw.validate_before_post(b, kind="transfer")


chk("TW1: 新形式（wallet→[wallet, wallet]）は通る", _twv() == [])
chk("TW1: 新形式は旧必須（amount / to_walletable_*）を要求しない",
    not _has(_twv(), "amount は正の整数") and not _has(_twv(), "to_walletable_id が必要"))
chk("TW2: 旧項目（amount）との同時指定は error",
    _has(_twv(amount=3000), "同時に指定できない", "amount"))
chk("TW2: 旧項目（to_walletable_id / description）との同時指定も error",
    _has(_twv(to_walletable_id=2), "同時に指定できない", "to_walletable_id")
    and _has(_twv(description="x"), "同時に指定できない", "description"))
chk("TW3: 空リストは error", _has(_twv(to_walletables=[]), "1行以上"))
chk("TW3: 51行は error（上限50行）",
    _has(_twv(to_walletables=[{"type": "wallet", "id": 100 + i, "amount": 1}
                              for i in range(51)]), "51行", "50行"))
chk("TW3: 50行ちょうどは通る",
    _twv(to_walletables=[{"type": "wallet", "id": 100 + i, "amount": 1} for i in range(50)]) == [])
_e = _twv(to_walletables=[{"amount": 1000}])
chk("TW4: 行の type / id 欠落は error", _has(_e, "[0].type が必要") and _has(_e, "[0].id"))
_bad_amts = [0, -1, "1000", True, None]
chk("TW4: 行の amount は正の整数（0 / 負 / 文字列 / bool / 欠落は error）",
    all(_has(_twv(to_walletables=[{"type": "wallet", "id": 2, "amount": a}]),
             "[0].amount は正の整数") for a in _bad_amts))
chk("TW4: 行の type が enum 外は error",
    _has(_twv(to_walletables=[{"type": "bank", "id": 2, "amount": 1}]), "[0].type=bank 不正"))
chk("TW5: walletable_id / walletable_type と書いた行は error（type / id を案内）",
    _has(_twv(to_walletables=[{"walletable_type": "wallet", "walletable_id": 2, "amount": 1}]),
         "未知のキー", "type / id で指定"))
chk("TW6: 同じ振替先口座の重複行は error",
    _has(_twv(to_walletables=[{"type": "wallet", "id": 2, "amount": 1},
                              {"type": "wallet", "id": 2, "amount": 2}]), "[1]", "重複"))
chk("TW6: 振替元と同じ口座の行は error",
    _has(_twv(to_walletables=[{"type": "wallet", "id": 1, "amount": 1}]), "振替元と同一口座"))
chk("TW7: 行の type=bank_account は同期口座ガードで error",
    _has(_twv(to_walletables=[{"type": "bank_account", "id": 9, "amount": 1}]),
         "to_walletables[0].type=bank_account", "同期口座"))
chk("TW7: 行の type=credit_card も同期口座ガード",
    _has(_twv(to_walletables=[{"type": "credit_card", "id": 9, "amount": 1}]), "同期口座"))
chk("TW7: 新形式でも振替元 bank_account は同期口座ガード",
    _has(_twv(from_walletable_type="bank_account"), "from_walletable_type=bank_account",
         "同期口座"))
chk("TW7: allow_sync_walletable: true で行・振替元とも解除",
    _twv(from_walletable_type="bank_account", allow_sync_walletable=True,
         to_walletables=[{"type": "credit_card", "id": 9, "amount": 1}]) == [])
_legacy = {"date": "2026-10-27", "amount": 500, "from_walletable_type": "wallet",
           "from_walletable_id": 1, "to_walletable_type": "wallet", "to_walletable_id": 2,
           "description": "旧形式"}
chk("TW8: 旧形式は当面そのまま通る", _tw.validate_before_post(dict(_legacy), kind="transfer") == [])
chk("TW8: 旧形式の欠落エラー文言は従来どおり",
    _has(_tw.validate_before_post({k: v for k, v in _legacy.items() if k != "to_walletable_id"},
                                  kind="transfer"), "to_walletable_id が必要"))
sc = StubClient(1000001)
r, _o = _cap(sc.bulk_create_transfers, [json.loads(json.dumps(_tw_ok))], dry_run=True)
chk("TW9: dry_run は from → [振替先=金額, …] を列挙し amount は行の合計",
    "DRY-RUN transfer 2026-10-27 amount=3,000 wallet:1 → [wallet:2=1,000, wallet:3=2,000]" in _o
    and r[0].get("dry_run") is True)
r, _o = _cap(sc.bulk_create_transfers, [dict(_legacy)], dry_run=True)
chk("TW9: 旧形式の dry_run 表示は従来どおり",
    "DRY-RUN transfer 2026-10-27 amount=500 wallet:1 → wallet:2" in _o)
sc = StubClient(1000001)
r, _ = _cap(sc.bulk_create_transfers,
            [dict(json.loads(json.dumps(_tw_ok)), amount=3000)], dry_run=True)
chk("TW10: 同時指定は dry_run で success=False（POST しない）",
    r[0].get("success") is False and not sc.calls)
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"transfer": {"id": 8001, "date": "2026-10-27"}}
_twb = dict(json.loads(json.dumps(_tw_ok)), from_walletable_type="bank_account",
            allow_sync_walletable=True)
r, _ = _cap(sc.bulk_create_transfers, [_twb], dry_run=False)
_tp = next(c for c in sc.calls if c["method"] == "POST")["body"]
chk("TW10: 本実行 POST は to_walletables をそのまま送り allow_sync_walletable は除去",
    _tp.get("to_walletables") == _tw_ok["to_walletables"]
    and "allow_sync_walletable" not in _tp and r[0].get("id") == 8001)
_sm = fc._summarize_body(_tp)
chk("TW10: 監査ログの要約に振替先の行数と合計が残る（トップレベル amount が無いため）",
    _sm.get("to_walletables_count") == 2 and _sm.get("to_walletables_total") == 3000)


# ══════════════════════════════════════════════════════════════
#  2026-10-27 消込API（2026-10-26 公開）
#   (WTQ) _request / post の company_query（消込系はクエリに company_id を付けない）
#   (WT)  reconcile_wallet_txns（dry_run 検証・本実行・送信後検証・409/403/400/5xx・result.json）
#   (WR)  reset_wallet_txns（取消）
#  ※ セクション3（FakeClient 差し替え）より前に置くこと（staticmethod が module global を参照）
# ══════════════════════════════════════════════════════════════
import re as _re_wt


def _capn(fn, *a, **k):
    """_cap の出力を NFC 正規化して返す（摘要・名前に NFD が混じっても比較が外れない）"""
    _r, _s = _cap(fn, *a, **k)
    return _r, unicodedata.normalize("NFC", _s)


_orig_audit_wt = fc._write_audit_log
_aud_wt = []
fc._write_audit_log = lambda rec: _aud_wt.append(rec)   # この節では本番 logs を汚さない


# ── (WTQ) 実 _request の URL 組み立て（urlopen を差し替えて実際に組まれる URL を見る） ──
class _UrlResp:
    def __init__(self, payload=b"{}"):
        self._p = payload

    def read(self):
        return self._p

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class UrlClient(_RealFreeeClient):
    def __init__(self, company_id):
        self.company_id = company_id
        self._tokens = {"access_token": "t", "refresh_token": "r",
                        "expires_at": _time.time() * 1000 + 9e12}


_urls = []


def _fake_urlopen_ok(req, *a, **k):
    _urls.append((req.get_method(), req.full_url, json.loads(req.data) if req.data else None))
    return _UrlResp()


def _fake_urlopen_409(req, *a, **k):
    raise fc.urllib.error.HTTPError(req.full_url, 409, "Conflict", {},
                                    _io.BytesIO('{"status_code":409,"errors":[]}'.encode()))


_orig_urlopen_wt = fc.urllib.request.urlopen
fc.urllib.request.urlopen = _fake_urlopen_ok
try:
    _uc = UrlClient(1000002)
    _B = fc.BASE_URL
    _uc.post("/api/1/wallet_txns/2900000001/reconcile",
             {"company_id": 1000002, "deals": [{"deal_id": 1, "amount": 1}]}, company_query=False)
    _uc.post("/api/1/wallet_txns/2900000001/reset", {"company_id": 1000002}, company_query=False)
    _uc.post("/api/1/deals", {"company_id": 1000002, "type": "expense"})
    _uc.post("/api/1/user_matchers", {"x": 1}, query={"company_id": 1000002})
    _uc.get("/api/1/wallet_txns/2900000001")
    _uc.post("/api/1/x", {"a": 1}, query={"k": "v"}, company_query=False)
    chk("WTQ1: 消込（reconcile）の URL にクエリが付かない（company_query=False）",
        _urls[0][:2] == ("POST", _B + "/api/1/wallet_txns/2900000001/reconcile"))
    chk("WTQ1: reset も同じ（クエリなし）",
        _urls[1][1] == _B + "/api/1/wallet_txns/2900000001/reset")
    chk("WTQ1: 消込の company_id は body に載る", _urls[0][2].get("company_id") == 1000002)
    chk("WTQ2: 既存の post（deals）は従来どおり ?company_id= が付く",
        _urls[2][1] == _B + "/api/1/deals?company_id=1000002")
    chk("WTQ2: query 明示の post（user_matchers）も従来どおり",
        _urls[3][1] == _B + "/api/1/user_matchers?company_id=1000002")
    chk("WTQ2: GET は従来どおり ?company_id= が付く（明細の単体GETはクエリ必須）",
        _urls[4][1] == _B + "/api/1/wallet_txns/2900000001?company_id=1000002")
    chk("WTQ3: company_query=False なら query があっても company_id を足さない",
        _urls[5][1] == _B + "/api/1/x?k=v")
    fc.urllib.request.urlopen = _fake_urlopen_409
    _e409 = None
    try:
        _cap(_uc.post, "/api/1/wallet_txns/1/reconcile", {"company_id": 1}, company_query=False)
    except fc.urllib.error.HTTPError as e:
        _e409 = e
    chk("WTQ4: HTTPError は従来どおり raise され、本文が freee_body に載る",
        _e409 is not None and _e409.code == 409
        and '"status_code":409' in getattr(_e409, "freee_body", ""))
    chk("WTQ4: _http_error_info は freee_body を使う（本文の二度読みに頼らない）",
        fc.FreeeClient._http_error_info(_e409) == (409, '{"status_code":409,"errors":[]}'))
    chk("WTQ4: 直接作った HTTPError（freee_body なし）は本文を読む",
        fc.FreeeClient._http_error_info(fc.urllib.error.HTTPError(
            "u", 400, "x", {}, _io.BytesIO(b"abc"))) == (400, "abc"))
finally:
    fc.urllib.request.urlopen = _orig_urlopen_wt

_sq = StubClient(1)
_sq.post("/api/1/wallet_txns/1/reconcile", {"company_id": 1}, company_query=False)
_sq.post("/api/1/deals", {"company_id": 1})
chk("WTQ5: post(company_query=False) は _request に False を渡し、既定は渡さない（旧スタブ互換）",
    _sq.calls[0]["company_query"] is False and _sq.calls[1]["company_query"] is True)

# ── (WT) reconcile_wallet_txns ──
_WT_CID = 1000001            # API_TAG_IDS にある事業所＝タグ解決の GET を起こさない
_WT_TAG = fc.API_TAG_IDS[_WT_CID]


def _wtc(o):
    return json.loads(json.dumps(o))


def make_wt_world(errors=None, apply=True):
    """消込のスタブ世界。POST reconcile / reset を state に反映して応答する。
    errors: {(method, path): (code, body) or [(code, body), ...]} を1回ずつ返す。
    apply=False: POST は200を返すが状態を変えない（送信後検証NGの再現）。"""
    def _t(tid, date, amount, side, desc, status=1):
        return {"id": tid, "company_id": _WT_CID, "date": date, "amount": amount,
                "due_amount": amount if status == 1 else 0, "entry_side": side,
                "walletable_type": "bank_account", "walletable_id": 7000001,
                "description": desc, "status": status, "balance": None, "rule_matched": False}

    def _d(did, typ, amount, pid, acc, due_date):
        return {"id": did, "company_id": _WT_CID, "type": typ, "status": "unsettled",
                "amount": amount, "due_amount": amount, "partner_id": pid,
                "issue_date": due_date, "due_date": due_date,
                "details": [{"id": did + 1, "account_item_id": acc, "amount": amount,
                             "entry_side": "credit" if typ == "income" else "debit",
                             "tax_code": 129}]}
    st = {
        "txns": {
            2900000001: _t(2900000001, "2026-08-20", 33000, "income", "振込 ﾃｽﾄｼﾖｳｼﾞ(ｶ"),
            2900000002: _t(2900000002, "2026-03-30", 73230, "income", "振込 ﾔﾏﾀﾞ ﾀﾛｳ"),
            2000000001: _t(2000000001, "2026-10-05", 1000, "expense", "ﾃﾞﾝﾘﾖｸ"),
            2000000002: _t(2000000002, "2026-09-25", 3300, "expense", "ｽｲﾄﾞｳ"),
        },
        "deals": {
            3900000001: _d(3900000001, "income", 33000, 9, 101, "2026-08-20"),
            3910000001: _d(3910000001, "income", 50000, 800000001, 101, "2026-03-30"),
            3910000002: _d(3910000002, "income", 12000, 800000001, 101, "2026-03-30"),
            3910000003: _d(3910000003, "income", 12000, 800000001, 101, "2026-03-30"),
            3800000001: _d(3800000001, "expense", 1100, 7, 201, "2026-10-05"),
            3800000002: _d(3800000002, "expense", 3300, 7, 201, "2026-09-25"),
        },
        "next_deal": 5000001,
    }
    masters = {
        "/api/1/walletables": {"walletables": [
            {"id": 7000001, "type": "bank_account", "name": "テスト銀行 本店"}]},
        "/api/1/partners": {"partners": [{"id": 9, "name": "テスト商事（株）"},
                                         {"id": 800000001, "name": "山田"}, {"id": 7, "name": "電力"}]},
        "/api/1/account_items": {"account_items": [
            {"id": 101, "name": "売上高"}, {"id": 201, "name": "水道光熱費"},
            {"id": 600000001, "name": "支払手数料"}]},
        "/api/1/taxes/codes": {"taxes": [
            {"code": 136, "name": "purchase_with_tax_10", "name_ja": "課対仕入10%"},
            {"code": 129, "name": "sales_with_tax_10", "name_ja": "課税売上10%"},
            {"code": 189, "name": "purchase_with_tax_10_exempt_80", "name_ja": "課対仕入（控80）10%"},
            {"code": 234, "name": "purchase_with_tax_10_exempt_70", "name_ja": "課対仕入（控70）10%"}]},
    }
    # 事業所別の税区分（2026-11-12〜 実在確認の母集合）。共通マスタ taxes/codes が返さない
    # 20 不課税（available=True）・1 課税（非推奨・available=False）を含む（実測 1000003 と同じ形）
    masters[f"/api/1/taxes/companies/{_WT_CID}"] = {"taxes": [
        dict(t, display_category=None, available=True)
        for t in masters["/api/1/taxes/codes"]["taxes"]] + [
        {"code": 20, "name": "without_tax", "name_ja": "不課税", "display_category": None,
         "available": True},
        {"code": 1, "name": "taxable", "name_ja": "課税", "display_category": None,
         "available": False}]}
    errs = {k: (list(v) if isinstance(v, list) else [v]) for k, v in (errors or {}).items()}

    def _raise(code, body):
        raise fc.urllib.error.HTTPError("u", code, "x", {}, _io.BytesIO(body.encode()))

    def h(method, path, query, body):
        if errs.get((method, path)):
            code, ebody = errs[(method, path)].pop(0)
            _raise(code, ebody)
        if method == "GET":
            if path in masters:
                return _wtc(masters[path])
            m = _re_wt.match(r"^/api/1/wallet_txns/(\d+)$", path)
            if m:
                t = st["txns"].get(int(m.group(1)))
                if t is None:
                    _raise(404, '{"status_code":404}')
                return {"wallet_txn": _wtc(t)}
            m = _re_wt.match(r"^/api/1/deals/(\d+)$", path)
            if m:
                d = st["deals"].get(int(m.group(1)))
                if d is None:
                    _raise(404, '{"status_code":404}')
                return {"deal": _wtc(d)}
            return {}
        if method == "POST":
            m = _re_wt.match(r"^/api/1/wallet_txns/(\d+)/reconcile$", path)
            if m:
                tid = int(m.group(1))
                t = st["txns"][tid]
                new_id = None
                adj = body.get("adjustment_deal")
                if apply:
                    t["status"], t["due_amount"] = 2, 0
                    for dd in body["deals"]:
                        d = st["deals"][dd["deal_id"]]
                        d["due_amount"] -= dd["amount"]
                        if d["due_amount"] == 0:
                            d["status"] = "settled"
                        d.setdefault("payments", []).append({
                            "id": 77, "date": t["date"], "amount": dd["amount"],
                            "from_walletable_type": t["walletable_type"],
                            "from_walletable_id": t["walletable_id"]})
                    if adj:
                        new_id = st["next_deal"]
                        st["next_deal"] += 1
                        st["deals"][new_id] = {
                            "id": new_id, "type": "expense", "status": "settled",
                            "amount": sum(abs(x["amount"]) for x in adj["deal_lines"]),
                            "due_amount": 0, "issue_date": adj["issue_date"],
                            "ref_number": adj.get("ref"), "partner_id": adj["partner_id"],
                            "details": [{"account_item_id": x["account_item_id"],
                                         "amount": abs(x["amount"]), "entry_side": "debit",
                                         "tax_code": x["tax_code"]} for x in adj["deal_lines"]]}
                elif adj:
                    new_id = 5999999   # 応答には返るが GET できない（検証NGの再現）
                return {"wallet_txn_id": tid, "deal_ids": [x["deal_id"] for x in body["deals"]],
                        "new_deal_id": new_id}
            m = _re_wt.match(r"^/api/1/wallet_txns/(\d+)/reset$", path)
            if m:
                if apply:
                    st["txns"][int(m.group(1))]["status"] = 1
                return {}
        return {}
    return h, st


def _wt_client(errors=None, apply=True):
    h, st = make_wt_world(errors, apply)
    c = StubClient(_WT_CID)
    c._request_handler = h
    return c, st


def _posts(c):
    return [x for x in c.calls if x["method"] != "GET"]


_WT_I1 = {"wallet_txn_id": 2900000001, "deals": [{"deal_id": 3900000001, "amount": 33000}]}
_WT_I2 = {"wallet_txn_id": 2900000002,
          "deals": [{"deal_id": 3910000001, "amount": 50000},
                    {"deal_id": 3910000002, "amount": 12000},
                    {"deal_id": 3910000003, "amount": 12000}],
          "adjustment_deal": {"partner_id": 800000001, "deal_lines": [
              {"account_item_id": 600000001, "tax_code": 136, "amount": -770,
               "description": "振込手数料（先方差引）"}]}}
_WT_I3 = {"wallet_txn_id": 2000000002, "deals": [{"deal_id": 3800000002, "amount": 3300}]}
_wt_tmp = tempfile.mkdtemp()

# (WT1) dry_run 1対1・差額なし
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
chk("WT1: dry_run は POST しない", not _posts(c))
chk("WT1: dry_run の結果は dry_run=True", r[0].get("dry_run") is True and r[0].get("success") is None)
chk("WT1: 確認表の明細行（日付・入出金・金額・口座名・摘要）",
    "[1/1] DRY-RUN reconcile wallet_txn=2900000001 2026-08-20 入金 33,000 "
    "bank_account:7000001（テスト銀行 本店） 「振込 ﾃｽﾄｼﾖｳｼﾞ(ｶ」" in _o)
chk("WT1: deal 行（type・科目・消込額・取引額・残・取引先・期日）",
    "← deal 3900000001 income 売上高 消込 33,000（取引 33,000・残 33,000）"
    "テスト商事（株） 期日 2026-08-20" in _o)
chk("WT1: 合計式 ✓", "合計 deals 33,000 = 33,000 ＝ 明細 33,000 ✓" in _o)
chk("WT1: 送信予定 body は company_id＋deals だけ（adjustment なし）",
    r[0]["body"] == {"company_id": _WT_CID, "deals": [{"deal_id": 3900000001, "amount": 33000}]})
chk("WT1: 差額なしは税区分一覧を読まない（不要な GET をしない）",
    not [x for x in c.calls if x["path"] == "/api/1/taxes/codes"])
chk("WT1: 勘定科目・口座は1回だけ GET（load_context の offset ループを踏まない）",
    len([x for x in c.calls if x["path"] == "/api/1/account_items"]) == 1
    and len([x for x in c.calls if x["path"] == "/api/1/walletables"]) == 1)

# (WT2) 明細の status
for _s, _lbl in ((2, "消込済み"), (3, "無視"), (4, "消込中"), (6, "対象外")):
    c, st = _wt_client()
    st["txns"][2900000001]["status"] = _s
    r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
    chk(f"WT2: 明細 status={_s}（{_lbl}）は ✗",
        r[0].get("success") is False and _has(r[0]["errors"], f"status={_s}", _lbl))

# (WT3) deal の検証
c, st = _wt_client()
st["deals"][3900000001]["status"] = "settled"
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
chk("WT3: deal が決済済み（settled）は ✗", _has(r[0]["errors"], "status=settled", "未決済でない"))
c, st = _wt_client()
st["deals"][3900000001]["due_amount"] = 32900
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
chk("WT3: 残額 < 消込額 は ✗", _has(r[0]["errors"], "残額 32,900 < 消込額 33,000"))
c, st = _wt_client()
st["deals"][3900000001]["type"] = "expense"
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
chk("WT3: 向き不一致（入金明細 × expense deal）は ✗",
    _has(r[0]["errors"], "向きが不一致", "明細は入金", "type=expense"))
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns,
             [{"wallet_txn_id": 2900000001, "deals": [{"deal_id": 1, "amount": 33000}]}],
             dry_run=True)
chk("WT3: deal が無い（404）は item の ✗（全体停止にしない）",
    _has(r[0]["errors"], "deal 1 を取得できない", "404") and not r[0].get("fatal"))
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns,
             [{"wallet_txn_id": 9, "deals": [{"deal_id": 3900000001, "amount": 33000}]}],
             dry_run=True)
chk("WT3: 明細が無い（404）も item の ✗", _has(r[0]["errors"], "明細 9 を取得できない"))

# (WT4) 合計式
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns,
              [{"wallet_txn_id": 2900000001, "deals": [{"deal_id": 3900000001, "amount": 32900}]}],
              dry_run=True)
chk("WT4: 合計 ≠ 明細金額 は ✗（差を表示）",
    _has(r[0]["errors"], "合計が明細金額と不一致", "33,000", "あと +100")
    and "32,900 = 32,900" in _o)

# (WT5) 差額取引 adjustment_deal の組み立て
c, st = _wt_client()
_items = [_wtc(_WT_I2)]
_items_before = _wtc(_items)
r, _o = _capn(c.reconcile_wallet_txns, _items, dry_run=True, lot_id="L20261027-abcd1234")
_adj = r[0]["body"]["adjustment_deal"]
chk("WT5: 差額ありの合計式（deals + 差額 = 明細）が通る",
    r[0].get("dry_run") is True and "合計 deals 74,000 + 差額 −770 = 73,230 ＝ 明細 73,230 ✓" in _o)
chk("WT5: issue_date 省略 → 明細日を入れる", _adj["issue_date"] == "2026-03-30")
chk("WT5: ref 未指定ならロットIDを入れる", _adj["ref"] == "L20261027-abcd1234")
chk("WT5: 各行に API登録タグを自動付与", _adj["deal_lines"][0]["tag_ids"] == [_WT_TAG])
chk("WT5: 確認表の差額行（明細日・取引先名・科目名・符号・税区分名・摘要・印）",
    "← adjustment 2026-03-30（明細日） partner 800000001（山田）: 支払手数料 −770 "
    "tax136「課対仕入10%」（振込手数料（先方差引）） [API登録・ref=L20261027-abcd1234]" in _o)
chk("WT5: 呼び出し元の items は不変（dry_run で job を汚さない）", _items == _items_before)
chk("WT5: 差額ありは税区分一覧を読む（実在確認・経過措置判定用）",
    any(x["path"] == "/api/1/taxes/codes" for x in c.calls))
_i = _wtc(_WT_I2)
_i["adjustment_deal"]["ref"] = "MY-REF"
_i["adjustment_deal"]["deal_lines"][0]["tag_ids"] = [_WT_TAG, 99]
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_i], dry_run=True, lot_id="L20261027-abcd1234")
_adj = r[0]["body"]["adjustment_deal"]
chk("WT5: 指定済みの ref は上書きしない", _adj["ref"] == "MY-REF")
chk("WT5: 既存タグを残しつつ API登録タグは1つだけ", _adj["deal_lines"][0]["tag_ids"] == [_WT_TAG, 99])
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I2)], dry_run=True)
chk("WT5: lot_id が無ければ ref を付けない", "ref" not in r[0]["body"]["adjustment_deal"])


def _adj_errs(mut, **kw):
    _ii = _wtc(_WT_I2)
    mut(_ii["adjustment_deal"])
    _c, _st = _wt_client()
    _r, _ = _capn(_c.reconcile_wallet_txns, [_ii], dry_run=True, **kw)
    return _r[0].get("errors") or [], _r[0]


# (WT6) 差額取引の検証エラー
chk("WT6: partner_id 欠落は ✗（取引先は必ず設定＝この道具の決まり）",
    _has(_adj_errs(lambda a: a.pop("partner_id"))[0], "partner_id が必須"))
chk("WT6: issue_date が明細日より後は ✗",
    _has(_adj_errs(lambda a: a.update(issue_date="2026-03-31"))[0], "明細日 2026-03-30 より後"))
chk("WT6: issue_date が明細日以前なら通る",
    _adj_errs(lambda a: a.update(issue_date="2026-03-29"))[1].get("dry_run") is True)
chk("WT6: issue_date の形式不正は ✗",
    _has(_adj_errs(lambda a: a.update(issue_date="2026/03/29"))[0], "YYYY-MM-DD"))
chk("WT6: 行の amount=0 は ✗",
    _has(_adj_errs(lambda a: a["deal_lines"][0].update(amount=0))[0], "amount は0以外"))
chk("WT6: 行の tax_code 欠落は ✗（推測させない）",
    _has(_adj_errs(lambda a: a["deal_lines"][0].pop("tax_code"))[0], "tax_code が必須"))
chk("WT6: 行の account_item_id 欠落は ✗",
    _has(_adj_errs(lambda a: a["deal_lines"][0].pop("account_item_id"))[0], "account_item_id が必須"))
chk("WT6: deal_lines が空は ✗", _has(_adj_errs(lambda a: a.update(deal_lines=[]))[0], "deal_lines"))
chk("WT6: 未知のキー（行・本体）は ✗",
    _has(_adj_errs(lambda a: a["deal_lines"][0].update(walletable_id=1))[0], "deal_lines[0] の未知のキー")
    and _has(_adj_errs(lambda a: a.update(partner_name="x"))[0], "adjustment_deal の未知のキー"))
chk("WT6: 事業所に無い科目・取引先・税区分は ✗",
    _has(_adj_errs(lambda a: a["deal_lines"][0].update(account_item_id=999))[0],
         "account_item_id=999", "勘定科目に無い")
    and _has(_adj_errs(lambda a: a.update(partner_id=888))[0], "partner_id=888", "取引先に無い")
    and _has(_adj_errs(lambda a: a["deal_lines"][0].update(tax_code=777))[0],
             "tax_code=777", "税区分一覧に無い"))
chk("WT6: ref が20文字超は ✗",
    _has(_adj_errs(lambda a: a.update(ref="X" * 21))[0], "adjustment_deal.ref", "21文字"))

# (WT7) インボイス経過措置（控80 → 10月以降は控70）
_ex_item = {"wallet_txn_id": 2000000001, "deals": [{"deal_id": 3800000001, "amount": 1100}],
            "adjustment_deal": {"partner_id": 7, "deal_lines": [
                {"account_item_id": 600000001, "tax_code": 189, "amount": -100}]}}
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_ex_item)], dry_run=True)
chk("WT7: 控80（189）を 2026-10 の差額取引に使うと ✗（同じ区分の控70 234 を案内）",
    _has(r[0]["errors"], "adjustment_deal.deal_lines[0]", "控70", "234", "allow_exempt_mismatch"))
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_ex_item)], dry_run=True, allow_exempt_mismatch=True)
chk("WT7: allow_exempt_mismatch=True なら ✗ にせず赤字警告だけ",
    r[0].get("dry_run") is True and "経過措置の割合不一致を allow_exempt_mismatch で許容" in _o)

# (WT8) ジョブの形・重複
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I1)], dry_run=True)
chk("WT8: 同じ明細が2件 → 両方 ✗（どちらが正しいか分からない）",
    all(x.get("success") is False for x in r)
    and _has(r[0]["errors"], "明細 2900000001 がジョブ内で重複"))
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns,
             [_wtc(_WT_I1), {"wallet_txn_id": 2900000002,
                             "deals": [{"deal_id": 3900000001, "amount": 73230}]}], dry_run=True)
chk("WT8: 同じ deal が別の明細にも出る → 両方 ✗",
    all(x.get("success") is False for x in r)
    and _has(r[1]["errors"], "deal 3900000001 がジョブ内の複数の明細に重複"))
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns,
             [{"wallet_txn_id": 2900000001, "deals": [{"deal_id": 3900000001, "amount": 1},
                                                       {"deal_id": 3900000001, "amount": 32999}]}],
             dry_run=True)
chk("WT8: 同じ明細の中の deal 重複も ✗", _has(r[0]["errors"], "同じ明細の中で重複"))
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns,
             [{"wallet_txn_id": "2900000001", "deals": [{"deal_id": 3900000001, "amount": 0}],
               "memo": "x"}], dry_run=True)
chk("WT8: 形の不正（wallet_txn_id 文字列・amount 0・未知キー）は GET 前に ✗",
    _has(r[0]["errors"], "wallet_txn_id は正の整数") and _has(r[0]["errors"], "amount は正の整数")
    and _has(r[0]["errors"], "未知のキー ['memo']")
    and not [x for x in c.calls if "/wallet_txns/" in x["path"]])
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns, [{"wallet_txn_id": 2900000001, "deals": []}], dry_run=True)
chk("WT8: deals 空は ✗", _has(r[0]["errors"], "deals（1件以上"))

# (WT9) 本実行 1対1
_jp = os.path.join(_wt_tmp, "job_rc.json")
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=False, job_path=_jp)
_p = _posts(c)
chk("WT9: 本実行は POST 1回・パス /wallet_txns/{id}/reconcile",
    len(_p) == 1 and _p[0]["path"] == "/api/1/wallet_txns/2900000001/reconcile")
chk("WT9: クエリなし（company_query=False・query=None）",
    _p[0]["company_query"] is False and _p[0]["query"] is None)
chk("WT9: body は company_id＋deals",
    _p[0]["body"] == {"company_id": _WT_CID, "deals": [{"deal_id": 3900000001, "amount": 33000}]})
_ip = c.calls.index(_p[0])
chk("WT9: 送る直前に明細を再GET（status=1 の再確認）",
    any(x["method"] == "GET" and x["path"] == "/api/1/wallet_txns/2900000001"
        for x in c.calls[:_ip]))
chk("WT9: 送信後GETで検証（明細 status 2・残 0・settled・決済行 日付＝明細日・口座一致）",
    r[0].get("success") is True and r[0].get("verified") is True
    and "✓ 明細 status 1→2（消込済み）" in _o
    and "✓ deal 3900000001 残 33,000→0（期待 0）status unsettled→settled 決済行 2026-08-20 "
        "bank_account:7000001（テスト銀行 本店） 33,000" in _o)
chk("WT9: 結果表を出す", "── 結果表 ──" in _o and "✓ wallet_txn=2900000001 deals=[3900000001]" in _o)
_res = json.load(open(_jp + ".result.json", encoding="utf-8"))
_ri = _res["runs"][0]["items"][0]
chk("WT9: <job>.result.json に明細ID・deal_ids・new_deal_id・成否・時刻を保存（取消用）",
    _res["op"] == "reconcile_wallet_txns" and len(_res["runs"]) == 1
    and _ri["wallet_txn_id"] == 2900000001 and _ri["deal_ids"] == [3900000001]
    and _ri["new_deal_id"] is None and _ri["success"] is True and bool(_ri.get("ts")))
chk("WT9: 取消 job 例（reset_wallet_txns・result_json 付き）を表示",
    '"op": "reset_wallet_txns"' in _o and '"ids": [2900000001]' in _o and ".result.json" in _o)
_jpd = os.path.join(_wt_tmp, "job_dry.json")
c, st = _wt_client()
_capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True, job_path=_jpd)
chk("WT9: dry_run は result.json を書かない", not os.path.exists(_jpd + ".result.json"))

# (WT10) 本実行 差額あり（adjustment_deal）・ロット記録
_aud_wt.clear()
_jp3 = os.path.join(_wt_tmp, "job_adj.json")
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I2)], dry_run=False,
              lot_id="L20261027-abcd1234", job_path=_jp3)
_pb = _posts(c)[0]["body"]
chk("WT10: 本実行 body の adjustment_deal（明細日・ref=ロットID・API登録タグ・符号付き amount）",
    _pb["adjustment_deal"] == {"issue_date": "2026-03-30", "ref": "L20261027-abcd1234",
                               "partner_id": 800000001,
                               "deal_lines": [{"account_item_id": 600000001, "tax_code": 136,
                                               "amount": -770,
                                               "description": "振込手数料（先方差引）",
                                               "tag_ids": [_WT_TAG]}]})
chk("WT10: new_deal_id を GET して表示・3件の deal とも検証 OK",
    r[0].get("new_deal_id") == 5000001 and r[0].get("verified") is True
    and "差額取引 new_deal_id=5000001" in _o and _o.count("✓ deal 391000000") == 3)
_lots = [a for a in _aud_wt if a.get("event") == "bulk_lot"]
chk("WT10: 差額取引を監査ログ bulk_lot（kind=deal）に残す＝find_lot で引ける",
    len(_lots) == 1 and _lots[0]["kind"] == "deal" and _lots[0]["ids"] == [5000001]
    and _lots[0]["lot_id"] == "L20261027-abcd1234" and _lots[0]["job"] == _jp3)
chk("WT10: result.json に new_deal_id",
    json.load(open(_jp3 + ".result.json", encoding="utf-8"))["runs"][0]["items"][0]["new_deal_id"]
    == 5000001)

# (WT11) 本実行直前の再GETで状態が変わっていたら送らない
c, st = _wt_client()
st["txns"][2900000001]["status"] = 2
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=False,
             job_path=os.path.join(_wt_tmp, "job_stale.json"))
chk("WT11: 送る直前に消込済みなら POST しない（pairs.json は日次で古い）",
    not _posts(c) and r[0].get("success") is False and _has(r[0]["errors"], "status=2"))

# (WT12) 409 はリトライせず次へ
_E409 = (409, '{"status_code":409,"errors":[{"type":"validation","messages":["競合しました"]}]}')
_PR1 = ("POST", "/api/1/wallet_txns/2900000001/reconcile")
c, st = _wt_client(errors={_PR1: _E409})
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I3)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_409.json"))
chk("WT12: 409 はリトライしない（同じ明細への POST は1回）",
    len([x for x in _posts(c) if "2900000001" in x["path"]]) == 1)
chk("WT12: 409 は ✗「既に消込済み」で次の item へ（stop_on_error=False）",
    r[0].get("success") is False and "既に消込済み" in r[0].get("error", "")
    and r[1].get("success") is True and "競合しました" in _o)
c, st = _wt_client(errors={_PR1: _E409})
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I3)], dry_run=False,
             stop_on_error=True, job_path=os.path.join(_wt_tmp, "job_409s.json"))
chk("WT12: stop_on_error=True なら 409 で止まる", len(r) == 1 and len(_posts(c)) == 1)
_r409 = json.load(open(os.path.join(_wt_tmp, "job_409.json") + ".result.json", encoding="utf-8"))
chk("WT12: 失敗も result.json に残す（posted・http_status）",
    _r409["runs"][0]["items"][0]["success"] is False
    and _r409["runs"][0]["items"][0]["http_status"] == 409
    and _r409["runs"][0]["items"][1]["success"] is True)

# (WT13) プラン限定は全体停止（スキーマは401・実測は403。どちらでも code で判定）
for _code in (403, 401):
    c, st = _wt_client(errors={_PR1: (_code, '{"message":"このアプリは利用できません",'
                                             '"code":"not_available_plan_limited_app"}')})
    r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I3)], dry_run=False,
                  job_path=os.path.join(_wt_tmp, f"job_plan{_code}.json"))
    chk(f"WT13: {_code} not_available_plan_limited_app は全体停止（2件目を送らない）・Web UI 案内",
        len(_posts(c)) == 1 and len(r) == 1 and r[0].get("fatal") is True
        and "Web UI" in _o and "全体停止" in _o)
c, st = _wt_client(errors={("GET", "/api/1/wallet_txns/2900000001"):
                           (403, '{"code":"not_available_plan_limited_app"}')})
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I3)], dry_run=True)
chk("WT13: dry_run の GET でプラン限定 → 全体停止（以降の item を調べない）",
    len(r) == 1 and r[0].get("fatal") is True and "Web UI" in _o)

# (WT14) 400 は本文を出して次へ
c, st = _wt_client(errors={_PR1: (400, '{"status_code":400,"errors":[{"type":"validation",'
                                       '"messages":["締め済みの期間です"]}]}')})
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I3)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_400.json"))
chk("WT14: 400 は本文をそのまま表示して次へ",
    r[0].get("success") is False and "締め済みの期間です" in _o and r[1].get("success") is True)

# (WT15) 5xx は状態不明として全体停止
c, st = _wt_client(errors={_PR1: (500, '{"status_code":500}')})
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I3)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_500.json"))
chk("WT15: 5xx は全体停止（リトライなし・2件目を送らない）・現在の明細 status を表示",
    len(_posts(c)) == 1 and len(r) == 1 and r[0].get("fatal") is True
    and "現在の明細 status=1" in _o)

# (WT16) 送信後の検証NG
c, st = _wt_client(apply=False)
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_noapply.json"))
chk("WT16: 送信後に状態が変わっていなければ success=True・verified=False（警告・検証NG件数）",
    r[0].get("success") is True and r[0].get("verified") is False
    and "✗ 明細 status=1（期待 2=消込済み）" in _o and "検証NG=1" in _o)
c, st = _wt_client(apply=False)
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I2)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_noapply2.json"))
chk("WT16: 差額取引の new_deal_id が GET できなければ検証NG",
    r[0].get("verified") is False and "差額取引 5999999 の GET 失敗" in _o)

# (WT17) 監査ログ要約
_sm = fc._summarize_body({"company_id": 1,
                          "deals": [{"deal_id": 3, "amount": 100}, {"deal_id": 4, "amount": 50}],
                          "adjustment_deal": {"partner_id": 9, "issue_date": "2026-03-30",
                                              "ref": "L1", "deal_lines": [
                                                  {"account_item_id": 5, "amount": -770}]}})
chk("WT17: 監査ログ要約に消込の deal と差額行が残る",
    _sm["reconcile_deal_ids"] == [3, 4] and _sm["reconcile_deals_total"] == 150
    and _sm["adjustment"]["lines_total"] == -770 and _sm["adjustment"]["partner_id"] == 9
    and _sm["adjustment"]["ref"] == "L1" and _sm["adjustment"]["account_ids"] == [5])

# (WT18) result.json の保存規則
_jp5 = os.path.join(_wt_tmp, "job_res.json")
fc._save_result_run(_jp5, "reconcile_wallet_txns", 1, {"run_id": "a", "items": [1]})
fc._save_result_run(_jp5, "reconcile_wallet_txns", 1, {"run_id": "a", "items": [1, 2]})
fc._save_result_run(_jp5, "reconcile_wallet_txns", 1, {"run_id": "b", "items": [3]})
_d = json.load(open(_jp5 + ".result.json", encoding="utf-8"))
chk("WT18: result.json は run を追記（同じ run_id は上書き）・過去の run を消さない",
    [x["run_id"] for x in _d["runs"]] == ["a", "b"] and _d["runs"][0]["items"] == [1, 2]
    and _d["company_id"] == 1 and _d["job"] == _jp5)
with open(_jp5 + ".result.json", "w", encoding="utf-8") as _f:
    _f.write("{broken")
_capn(fc._save_result_run, _jp5, "reconcile_wallet_txns", 1, {"run_id": "c", "items": []})
chk("WT18: 壊れた result.json は消さず退避してから作り直す",
    any(n.startswith("job_res.json.result.json.corrupt-") for n in os.listdir(_wt_tmp))
    and json.load(open(_jp5 + ".result.json", encoding="utf-8"))["runs"][0]["run_id"] == "c")
chk("WT18: job_path なしなら書かない（ライブラリ利用）",
    fc._save_result_run(None, "reconcile_wallet_txns", 1, {"run_id": "x"}) is None)

# ── (WR) reset_wallet_txns（取消） ──
_jpr = os.path.join(_wt_tmp, "job_for_reset.json")
c, st = _wt_client()
_capn(c.reconcile_wallet_txns, [_wtc(_WT_I1), _wtc(_WT_I2)], dry_run=False, job_path=_jpr)
st["txns"][2000000001]["status"] = 4
c.calls.clear()
r, _o = _capn(c.reset_wallet_txns, [2900000001, 2900000002, 2000000002, 2000000001], dry_run=True,
              result_json=_jpr + ".result.json")
chk("WR1: dry_run は POST しない", not _posts(c))
chk("WR1: status 2（消込済み）は対象（→ 1 に戻す）",
    r[0].get("dry_run") is True and "status 2（消込済み） → 1（消込待ち）に戻す" in _o)
chk("WR1: status 1 は「既に未消込」で skip", r[2].get("skipped") is True and "既に未消込（skip）" in _o)
chk("WR1: status 4（消込中）は ✗（reset の対象外）", r[3].get("success") is False)
chk("WR1: result_json の関連取引（紐づけ deal・差額取引）を reset 前の状態で表示",
    "関連 deal 3900000001（消込で紐づけ）: status settled・残 0" in _o
    and "関連 deal 5000001（差額取引 new_deal_id）" in _o)
st["txns"][2000000002]["status"] = 3
r, _o = _capn(c.reset_wallet_txns, [2000000002], dry_run=True)
chk("WR1: status 3（無視）も対象", r[0].get("dry_run") is True and "status 3（無視）" in _o)
c.calls.clear()
_jprr = os.path.join(_wt_tmp, "job_reset.json")
r, _o = _capn(c.reset_wallet_txns, [2900000001], dry_run=False, job_path=_jprr,
              result_json=_jpr + ".result.json")
_p = _posts(c)
chk("WR2: 本実行は POST /wallet_txns/{id}/reset・クエリなし・body は company_id だけ",
    len(_p) == 1 and _p[0]["path"] == "/api/1/wallet_txns/2900000001/reset"
    and _p[0]["company_query"] is False and _p[0]["query"] is None
    and _p[0]["body"] == {"company_id": _WT_CID})
chk("WR2: 送信後GETで status 1 を確認（verified）",
    r[0].get("success") is True and r[0].get("verified") is True and "status 2→1 ✓" in _o)
chk("WR2: 関連 deal の reset 前後を並べる（未実測の挙動の記録）",
    "reset前: status settled・残 0" in _o and "reset後:" in _o)
_rr = json.load(open(_jprr + ".result.json", encoding="utf-8"))
chk("WR2: reset の結果も <job>.result.json に保存（前後の関連取引つき）",
    _rr["runs"][0]["op"] == "reset_wallet_txns"
    and _rr["runs"][0]["items"][0]["related_before"][0]["deal_id"] == 3900000001
    and _rr["runs"][0]["items"][0]["status_after"] == 1)
c, st = _wt_client()
r, _o = _capn(c.reset_wallet_txns, [2900000001, 2900000001, "x"], dry_run=True)
chk("WR3: ids の重複・非整数は ✗",
    r[0].get("success") is False and r[1].get("success") is False and r[2].get("success") is False)
c, st = _wt_client(errors={("POST", "/api/1/wallet_txns/2900000001/reset"):
                           (400, '{"errors":[{"messages":["仕訳が承認済みです"]}]}')})
st["txns"][2900000001]["status"] = 2
st["txns"][2000000002]["status"] = 2
r, _o = _capn(c.reset_wallet_txns, [2900000001, 2000000002], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_reset400.json"))
chk("WR3: 400（承認済み・非同期処理中）は本文を出して次へ",
    r[0].get("success") is False and "仕訳が承認済みです" in _o and r[1].get("success") is True)
c, st = _wt_client(errors={("POST", "/api/1/wallet_txns/2900000001/reset"):
                           (403, '{"code":"not_available_plan_limited_app"}')})
st["txns"][2900000001]["status"] = 2
st["txns"][2000000002]["status"] = 2
r, _o = _capn(c.reset_wallet_txns, [2900000001, 2000000002], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_reset403.json"))
chk("WR3: プラン限定は全体停止（2件目を送らない）",
    len(r) == 1 and r[0].get("fatal") is True and len(_posts(c)) == 1)
c, st = _wt_client()
r, _o = _capn(c.reset_wallet_txns, [2900000001], dry_run=True,
              result_json=os.path.join(_wt_tmp, "nope.result.json"))
chk("WR3: result_json が無ければ警告だけ（reset 自体は判定する）",
    "result_json が見つからない" in _o and r[0].get("skipped") is True)


# ══════════════════════════════════════════════════════════════
#  2026-10-27 消込API フェーズ2
#   (CD) create_deal_from_wallet_txns（明細から取引を作って消込）
#   (AP) apply_user_matchers（自動登録ルールの一括適用・非同期）
#   (IG) ignore_wallet_txns（無視）
#   (DV) validate_before_post(kind="deal") の *_id / *_code 同時指定
#  ※ (WT) の make_wt_world を包む。セクション3（FakeClient 差し替え）より前に置くこと
# ══════════════════════════════════════════════════════════════
from collections import defaultdict  # noqa: E402
_UM_RULES = [{"id": 1, "act": 1, "active": True, "description": "ﾃﾞﾝﾘﾖｸ", "entry_side_str": "expense",
              "condition": 0, "priority": 0},
             {"id": 2, "act": 1, "active": True, "description": "ｽｲﾄﾞｳ", "entry_side_str": "expense",
              "condition": 0, "priority": 0},
             {"id": 3, "act": 7, "active": True, "description": "", "entry_side_str": "income",
              "condition": 4, "priority": 0}]


def make_wt2_world(errors=None, apply=True, rules=None, apply_plan=None):
    """フェーズ2のスタブ世界（make_wt_world を包む）。create_deal / ignore / user_matchers/apply・
    GET user_matchers・GET deals 一覧（status/type）・sections/items を足す。
    errors: {(method, path): (code, body) or [...]}（新旧どちらの経路にも効く）
    apply_plan: {明細ID: (apply 送信後の何回目の GET で変わるか, 変化後の status)}＝非同期の再現"""
    h0, st = make_wt_world(None, apply)
    st["um_rules"] = list(_UM_RULES if rules is None else rules)
    st["apply_plan"] = dict(apply_plan or {})
    st["apply_calls"] = 0
    st["um_queries"] = []
    st["polls"] = defaultdict(int)
    errs = {k: (list(v) if isinstance(v, list) else [v]) for k, v in (errors or {}).items()}
    extra = {"/api/1/sections": {"sections": [{"id": 31, "name": "本院"}]},
             "/api/1/items": {"items": [{"id": 41, "name": "品目A"}]}}

    def _raise(code, body):
        raise fc.urllib.error.HTTPError("u", code, "x", {}, _io.BytesIO(body.encode()))

    def h(method, path, query, body):
        if errs.get((method, path)):
            code, ebody = errs[(method, path)].pop(0)
            _raise(code, ebody)
        if method == "GET":
            if path in extra:
                return _wtc(extra[path])
            if path == "/api/1/user_matchers":
                st["um_queries"].append(dict(query or {}))
                return {"data": _wtc(st["um_rules"]) if not (query or {}).get("offset") else []}
            if path == "/api/1/deals":
                q = query or {}
                if q.get("offset"):
                    return {"deals": []}
                return {"deals": [_wtc(d) for d in st["deals"].values()
                                  if d.get("status") == q.get("status", d.get("status"))
                                  and d.get("type") == q.get("type", d.get("type"))]}
            m = _re_wt.match(r"^/api/1/wallet_txns/(\d+)$", path)
            if m and st["apply_calls"]:
                tid = int(m.group(1))
                if tid in st["apply_plan"]:
                    st["polls"][tid] += 1
                    n, new_st = st["apply_plan"][tid]
                    if st["polls"][tid] >= n:
                        st["txns"][tid]["status"] = new_st
            return h0(method, path, query, body)
        if method == "POST":
            m = _re_wt.match(r"^/api/1/wallet_txns/(\d+)/create_deal$", path)
            if m:
                tid = int(m.group(1))
                t = st["txns"][tid]
                if not apply:
                    return {"deal_ids": [5999999]}   # 応答には返るが GET できない（検証NGの再現）
                side = t["entry_side"]
                new_id = st["next_deal"]
                st["next_deal"] += 1
                dets = []
                for ln in body["deal_lines"]:
                    a = ln["amount"]
                    es = (("credit" if a > 0 else "debit") if side == "income"
                          else ("debit" if a > 0 else "credit"))
                    dets.append({"id": new_id * 10 + len(dets), "account_item_id": ln["account_item_id"],
                                 "tax_code": ln.get("tax_code"), "amount": abs(a), "entry_side": es,
                                 "tag_ids": list(ln.get("tag_ids") or []),
                                 "section_id": ln.get("section_id")})
                amt = sum(ln["amount"] for ln in body["deal_lines"])
                st["deals"][new_id] = {
                    "id": new_id, "company_id": _WT_CID, "type": side, "status": "settled",
                    "amount": amt, "due_amount": 0, "issue_date": body.get("issue_date") or t["date"],
                    "partner_id": body.get("partner_id"), "ref_number": body.get("ref"),
                    "details": dets,
                    "payments": [{"id": 88, "date": t["date"], "amount": amt,
                                  "from_walletable_type": t["walletable_type"],
                                  "from_walletable_id": t["walletable_id"]}]}
                t["status"], t["due_amount"] = 2, 0
                return {"deal_ids": [new_id]}
            m = _re_wt.match(r"^/api/1/wallet_txns/(\d+)/ignore$", path)
            if m:
                t = st["txns"][int(m.group(1))]
                if t["status"] == 2:
                    _raise(400, '{"status_code":400,"errors":[{"type":"validation",'
                                '"messages":["消込済みの明細は無視できません"]}]}')
                if apply:
                    t["status"] = 3
                return {}
            if path == "/api/1/user_matchers/apply":
                st["apply_calls"] += 1
                return {}
        return h0(method, path, query, body)
    return h, st


def _wt2_client(errors=None, apply=True, rules=None, apply_plan=None):
    h, st = make_wt2_world(errors, apply, rules, apply_plan)
    c = StubClient(_WT_CID)
    c._request_handler = h
    return c, st


# 出金明細 2000000001（2026-10-05・1,000・ﾃﾞﾝﾘﾖｸ）から電力の水道光熱費を作る（同額の未決済 deal なし）
_CD_I1 = {"wallet_txn_id": 2000000001, "partner_id": 7,
          "deal_lines": [{"account_item_id": 201, "tax_code": 136, "amount": 1000,
                          "description": "電気代"}]}
# 入金明細 2900000001（33,000）: 売上 +33,660・振込手数料（先方差引）−660（同額 33,000 の未決済 deal あり）
_CD_I2 = {"wallet_txn_id": 2900000001, "partner_id": 9,
          "deal_lines": [{"account_item_id": 101, "tax_code": 129, "amount": 33660},
                         {"account_item_id": 600000001, "tax_code": 136, "amount": -660,
                          "description": "振込手数料（先方差引）"}]}


def _cd_errs(mut, item=None, **kw):
    _ii = _wtc(item or _CD_I1)
    mut(_ii)
    _c, _st = _wt2_client()
    _r, _o = _capn(_c.create_deal_from_wallet_txns, [_ii], dry_run=True, **kw)
    return _r[0].get("errors") or [], _r[0], _o


# (CD1) dry_run の確認表・送信 body
c, st = _wt2_client()
_items = [_wtc(_CD_I1)]
_items_before = _wtc(_items)
r, _o = _capn(c.create_deal_from_wallet_txns, _items, dry_run=True, lot_id="L20261027-abcd1234")
chk("CD1: dry_run は POST しない", not _posts(c))
chk("CD1: dry_run の結果は dry_run=True・警告なし（同額の未決済 deal が無い）",
    r[0].get("dry_run") is True and r[0].get("success") is None and r[0].get("warns") == [])
chk("CD1: 確認表の明細行（日付・入出金・金額・口座名・摘要）",
    "[1/1] DRY-RUN create_deal wallet_txn=2000000001 2026-10-05 出金 1,000 "
    "bank_account:7000001（テスト銀行 本店） 「ﾃﾞﾝﾘﾖｸ」" in _o)
chk("CD1: 作る取引のヘッダ（向き・発生日＝明細日・取引先名・ref＝ロットID）",
    "→ 新しい取引 expense 発生日 2026-10-05（明細日） partner 7（電力） ref=L20261027-abcd1234"
    in _o)
chk("CD1: 内訳行（科目名・符号・貸借・税区分名・摘要・API登録）",
    "行1 水道光熱費 +1,000（借方） tax136「課対仕入10%」（電気代） [API登録]" in _o)
chk("CD1: 合計式 ✓", "合計 deal_lines 1,000 ＝ 明細 1,000 ✓" in _o)
chk("CD1: 送信予定 body（company_id・明細日・ref=ロットID・partner・API登録タグ付きの行）",
    r[0]["body"] == {"company_id": _WT_CID, "issue_date": "2026-10-05", "ref": "L20261027-abcd1234",
                     "partner_id": 7,
                     "deal_lines": [{"account_item_id": 201, "tax_code": 136, "amount": 1000,
                                     "description": "電気代", "tag_ids": [_WT_TAG]}]})
chk("CD1: 呼び出し元の items は不変（dry_run で job を汚さない）", _items == _items_before)
chk("CD1: マスタは load_context（科目・税区分は1回 GET・部門/品目は使わなければ読まない）",
    len([x for x in c.calls if x["path"] == "/api/1/account_items"]) == 1
    and len([x for x in c.calls if x["path"] == "/api/1/taxes/codes"]) == 1
    and not [x for x in c.calls if x["path"] in ("/api/1/sections", "/api/1/items")]
    and "[load_context] account_items: 3件（GET 1回）" in _o)
chk("CD1: 同額チェック用に未決済 deal を status=unsettled・type=明細の向きで引く",
    any(x["path"] == "/api/1/deals" and (x["query"] or {}).get("status") == "unsettled"
        and (x["query"] or {}).get("type") == "expense" for x in c.calls))
c, st = _wt2_client()
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=True)
chk("CD1: lot_id が無ければ ref を付けない", "ref" not in r[0]["body"])

# (CD2) 明細の status
for _s, _lbl in ((2, "消込済み"), (3, "無視"), (4, "消込中"), (6, "対象外")):
    c, st = _wt2_client()
    st["txns"][2000000001]["status"] = _s
    r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=True)
    chk(f"CD2: 明細 status={_s}（{_lbl}）は ✗",
        r[0].get("success") is False and _has(r[0]["errors"], f"status={_s}", "取引を作れない"))
c, st = _wt2_client()
r, _ = _capn(c.create_deal_from_wallet_txns, [dict(_wtc(_CD_I1), wallet_txn_id=9)], dry_run=True)
chk("CD2: 明細が無い（404）は item の ✗（全体停止にしない）",
    _has(r[0]["errors"], "明細 9 を取得できない", "404") and not r[0].get("fatal"))

# (CD3) 合計式・(CD4) issue_date
_e, _r0, _o = _cd_errs(lambda i: i["deal_lines"][0].update(amount=900))
chk("CD3: deal_lines の合計 ≠ 明細金額は ✗（差を表示）",
    _has(_e, "deal_lines の合計 900 ≠ 明細金額 1,000", "あと +100") and "≠ 明細 1,000 ✗" in _o)
chk("CD4: issue_date が明細日より後は ✗",
    _has(_cd_errs(lambda i: i.update(issue_date="2026-10-06"))[0], "明細日 2026-10-05 より後"))
_e, _r0, _o = _cd_errs(lambda i: i.update(issue_date="2026-09-30"))
chk("CD4: issue_date が明細日以前なら通る（指定日をそのまま送る・明細日の印なし）",
    _r0.get("dry_run") is True and _r0["body"]["issue_date"] == "2026-09-30"
    and "発生日 2026-09-30 partner" in _o)
chk("CD4: issue_date の形式不正は ✗",
    _has(_cd_errs(lambda i: i.update(issue_date="2026/09/30"))[0], "YYYY-MM-DD"))

# (CD5) 取引先（この道具の決まり）
chk("CD5: partner_id 欠落は ✗（allow_no_partner の案内つき）",
    _has(_cd_errs(lambda i: i.pop("partner_id"))[0], "partner_id が必須", "allow_no_partner"))
chk("CD5: allow_no_partner: true でも description の無い行は ✗",
    _has(_cd_errs(lambda i: (i.pop("partner_id"), i.update(allow_no_partner=True),
                             i["deal_lines"][0].pop("description")))[0],
         "deal_lines[0].description に取引先を設定しない理由"))
_e, _r0, _o = _cd_errs(lambda i: (i.pop("partner_id"), i.update(allow_no_partner=True)))
chk("CD5: allow_no_partner: true ＋ description（理由）なら通る・取引先なしを赤字表示",
    _r0.get("dry_run") is True and "partner_id" not in _r0["body"] and "取引先なし" in _o
    and "取引先なし（allow_no_partner）" in _o)
chk("CD5: allow_no_partner: true と partner_id の両方は ✗",
    _has(_cd_errs(lambda i: i.update(allow_no_partner=True))[0], "partner_id を省略するときだけ"))
chk("CD5: 事業所に無い取引先は ✗", _has(_cd_errs(lambda i: i.update(partner_id=888))[0],
                                     "partner_id=888", "取引先に無い"))
chk("CD5: allow_no_partner が bool でないのは ✗",
    _has(_cd_errs(lambda i: i.update(allow_no_partner="yes"))[0], "allow_no_partner は true/false"))

# (CD6) *_code・未知のキー
chk("CD6: 行の account_item_code は ✗（walletTxnDealLine に *_code は無い・ID 指定を案内）",
    _has(_cd_errs(lambda i: i["deal_lines"][0].update(account_item_code="A1"))[0],
         "deal_lines[0] の ['account_item_code'] は使えない", "account_item_id"))
chk("CD6: 行の section_code / segment_1_tag_code も ✗",
    _has(_cd_errs(lambda i: i["deal_lines"][0].update(section_code="S", segment_1_tag_code="G"))[0],
         "section_code", "segment_1_tag_code", "使えない"))
chk("CD6: 本体の partner_code は ✗",
    _has(_cd_errs(lambda i: i.update(partner_code="P7"))[0], "partner_code は使えない"))
chk("CD6: 未知のキー（本体・行）は ✗",
    _has(_cd_errs(lambda i: i.update(memo="x"))[0], "未知のキー ['memo']")
    and _has(_cd_errs(lambda i: i["deal_lines"][0].update(entry_side="debit"))[0],
             "deal_lines[0] の未知のキー ['entry_side']"))

# (CD7) 行の必須・実在
chk("CD7: tax_code 欠落は ✗（推測させない）",
    _has(_cd_errs(lambda i: i["deal_lines"][0].pop("tax_code"))[0], "deal_lines[0].tax_code が必須"))
chk("CD7: account_item_id 欠落は ✗",
    _has(_cd_errs(lambda i: i["deal_lines"][0].pop("account_item_id"))[0], "account_item_id が必須"))
chk("CD7: amount=0 は ✗", _has(_cd_errs(lambda i: i["deal_lines"][0].update(amount=0))[0],
                                "amount は0以外"))
chk("CD7: deal_lines 空は ✗", _has(_cd_errs(lambda i: i.update(deal_lines=[]))[0], "deal_lines（1行以上"))
chk("CD7: 事業所に無い科目・税区分は ✗",
    _has(_cd_errs(lambda i: i["deal_lines"][0].update(account_item_id=999))[0],
         "account_item_id=999", "勘定科目に無い")
    and _has(_cd_errs(lambda i: i["deal_lines"][0].update(tax_code=777))[0],
             "tax_code=777", "税区分一覧に無い"))
_e, _r0, _o = _cd_errs(lambda i: i["deal_lines"][0].update(section_id=31, item_id=41))
chk("CD7: 部門・品目を使う行があれば読んで名前を表示（実在すれば通る）",
    _r0.get("dry_run") is True and "部門 本院" in _o and "品目 品目A" in _o)
chk("CD7: 事業所に無い部門・品目は ✗",
    _has(_cd_errs(lambda i: i["deal_lines"][0].update(section_id=32))[0], "section_id=32", "部門に無い")
    and _has(_cd_errs(lambda i: i["deal_lines"][0].update(item_id=42))[0], "item_id=42", "品目に無い"))
chk("CD7: 型の不正（section_id 文字列・vat 文字列・tax_entry_method 不正）は ✗",
    _has(_cd_errs(lambda i: i["deal_lines"][0].update(section_id="31"))[0], "section_id='31'")
    and _has(_cd_errs(lambda i: i["deal_lines"][0].update(vat="100"))[0], "vat は整数")
    and _has(_cd_errs(lambda i: i["deal_lines"][0].update(tax_entry_method="x"))[0], "in/out"))
_e, _r0, _o = _cd_errs(lambda i: i["deal_lines"][0].update(partner_id=7))
chk("CD7: 行の partner_id は通すが「内訳行ごとの取引先個別指定」の事業所だけと赤字警告",
    _r0.get("dry_run") is True and "内訳行ごとの取引先個別指定" in _o)

# (CD8) インボイス経過措置（控80 → 2026-10 は控70）
_e, _r0, _o = _cd_errs(lambda i: i["deal_lines"][0].update(tax_code=189))
chk("CD8: 控80（189）を 2026-10-05 の取引に使うと ✗（同じ区分の控70 234 を案内）",
    _has(_e, "deal_lines[0]", "控70", "234", "allow_exempt_mismatch"))
_e, _r0, _o = _cd_errs(lambda i: i["deal_lines"][0].update(tax_code=189), allow_exempt_mismatch=True)
chk("CD8: allow_exempt_mismatch=True なら ✗ にせず赤字警告だけ",
    _r0.get("dry_run") is True and "経過措置の割合不一致を allow_exempt_mismatch で許容" in _o)

# (CD9) 管理番号
chk("CD9: ref が20文字超は ✗", _has(_cd_errs(lambda i: i.update(ref="X" * 21))[0], "ref", "21文字"))
c, st = _wt2_client()
r, _ = _capn(c.create_deal_from_wallet_txns, [dict(_wtc(_CD_I1), ref="MY-REF")], dry_run=True,
             lot_id="L20261027-abcd1234")
chk("CD9: 指定済みの ref はロットIDで上書きしない", r[0]["body"]["ref"] == "MY-REF")

# (CD10) ジョブ内の重複
c, st = _wt2_client()
r, _ = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1), _wtc(_CD_I1)], dry_run=True)
chk("CD10: 同じ明細が2件 → 両方 ✗（GET 前に止める）",
    all(x.get("success") is False for x in r)
    and _has(r[0]["errors"], "明細 2000000001 がジョブ内で重複")
    and not [x for x in c.calls if x["path"].startswith("/api/1/wallet_txns/")])

# (CD11) 同額の未決済 deal（二重計上の警告）・(CD12) 符号の混在
c, st = _wt2_client()
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I2)], dry_run=True)
chk("CD11: 同じ向き・同額の未決済 deal があれば赤字警告（✗ にはしない）・reconcile を案内",
    r[0].get("dry_run") is True
    and "同じ向き・同額（33,000）の未決済 deal が 1件: deal 3900000001（テスト商事（株）・"
        "発生 2026-08-20・期日 2026-08-20）" in _o
    and "reconcile_wallet_txns で消込" in _o and len(r[0]["warns"]) == 1)
chk("CD12: 符号の混在（入金明細の売上 + と手数料 −）は貸借を表示し合計式が通る",
    "行1 売上高 +33,660（貸方） tax129「課税売上10%」" in _o
    and "行2 支払手数料 −660（借方） tax136" in _o
    and "合計 deal_lines 33,000 ＝ 明細 33,000 ✓" in _o)
c, st = _wt2_client(errors={("GET", "/api/1/deals"): (500, '{"status_code":500}')})
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=True)
chk("CD11: 未決済 deal の一覧 GET が 5xx なら全体停止（状態不明のまま進めない）",
    r[0].get("fatal") is True and "全体停止" in _o)
c, st = _wt2_client(errors={("GET", "/api/1/deals"): (400, '{"status_code":400}')})
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1), _wtc(_CD_I2)], dry_run=True)
chk("CD11: 一覧 GET が 400 なら「未確認」の警告で続ける（向きごとに1回だけ GET）",
    r[0].get("dry_run") is True and "同額の取引が既にないかは未確認" in _o
    and len([x for x in c.calls if x["path"] == "/api/1/deals"]) == 2)

# (CD13) 本実行
_aud_wt.clear()
_jpc = os.path.join(_wt_tmp, "job_cd.json")
c, st = _wt2_client()
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=False,
              lot_id="L20261027-abcd1234", job_path=_jpc)
_p = _posts(c)
chk("CD13: 本実行は POST 1回・パス /wallet_txns/{id}/create_deal",
    len(_p) == 1 and _p[0]["path"] == "/api/1/wallet_txns/2000000001/create_deal")
chk("CD13: クエリなし（company_query=False・query=None）・body は確認表と同じ",
    _p[0]["company_query"] is False and _p[0]["query"] is None
    and _p[0]["body"] == {"company_id": _WT_CID, "issue_date": "2026-10-05",
                          "ref": "L20261027-abcd1234", "partner_id": 7,
                          "deal_lines": [{"account_item_id": 201, "tax_code": 136, "amount": 1000,
                                          "description": "電気代", "tag_ids": [_WT_TAG]}]})
_ip = c.calls.index(_p[0])
chk("CD13: 送る直前に明細を再GET（status=1 の再確認）",
    any(x["method"] == "GET" and x["path"] == "/api/1/wallet_txns/2000000001"
        for x in c.calls[:_ip]))
chk("CD13: 送信後GETで検証（明細 status 2・取引 expense・発生日・settled・残0・決済行・内訳行・タグ）",
    r[0].get("success") is True and r[0].get("verified") is True
    and r[0].get("deal_ids") == [5000001]
    and "✓ 明細 status 1→2（消込済み）" in _o
    and "✓ deal 5000001 expense 2026-10-05 1,000 status settled・残 0 partner 7"
        " ref=L20261027-abcd1234 決済行 2026-10-05 bank_account:7000001（テスト銀行 本店） 1,000"
        in _o
    and "✓ 内訳行 1行（科目・税区分・符号付き金額）が送信どおり" in _o)
chk("CD13: 結果表", "── 結果表 ──" in _o and "✓ wallet_txn=2000000001 deal_ids=[5000001] 検証OK" in _o)
_res = json.load(open(_jpc + ".result.json", encoding="utf-8"))
_ri = _res["runs"][0]["items"][0]
chk("CD13: <job>.result.json に明細ID・deal_ids・ロット・成否を保存",
    _res["op"] == "create_deal_from_wallet_txns" and _res["runs"][0]["lot_id"] == "L20261027-abcd1234"
    and _ri["wallet_txn_id"] == 2000000001 and _ri["deal_ids"] == [5000001]
    and _ri["success"] is True and _ri["verified"] is True and _ri["ref"] == "L20261027-abcd1234")
_lots = [a for a in _aud_wt if a.get("event") == "bulk_lot"]
chk("CD13: 作った取引を監査ログ bulk_lot（kind=deal）に残す＝find_lot で引ける",
    len(_lots) == 1 and _lots[0]["kind"] == "deal" and _lots[0]["ids"] == [5000001]
    and _lots[0]["total_amount"] == 1000 and _lots[0]["job"] == _jpc)
chk("CD13: 取消 job 例（① reset ② 残れば bulk_delete_deals）を表示",
    '"op": "reset_wallet_txns"' in _o and '"ids": [2000000001]' in _o
    and '"op": "bulk_delete_deals"' in _o and '"ids": [5000001]' in _o)
_jpd2 = os.path.join(_wt_tmp, "job_cd_dry.json")
c, st = _wt2_client()
_capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=True, job_path=_jpd2)
chk("CD13: dry_run は result.json を書かない", not os.path.exists(_jpd2 + ".result.json"))

# (CD14) 符号混在の本実行（入金明細の手数料差引）＝送信後の内訳行の符号復元
c, st = _wt2_client()
st["deals"].pop(3900000001)      # 同額の未決済 deal は無い前提
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I2)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_cd2.json"))
chk("CD14: 入金明細 +33,660／−660 → income 取引（credit 33,660・debit 660）を符号付きで照合して検証OK",
    r[0].get("verified") is True and "✓ 内訳行 2行" in _o
    and st["deals"][r[0]["deal_ids"][0]]["details"][1]["entry_side"] == "debit")

# (CD15) 直前の再GETで状態が変わっていたら送らない
c, st = _wt2_client()
st["txns"][2000000001]["status"] = 2
r, _ = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=False,
             job_path=os.path.join(_wt_tmp, "job_cd_stale.json"))
chk("CD15: 送る直前に消込済みなら POST しない", not _posts(c) and r[0].get("success") is False)

# (CD16) エラー分岐
_PC1 = ("POST", "/api/1/wallet_txns/2000000001/create_deal")
_cd_two = [_wtc(_CD_I1), dict(_wtc(_CD_I1), wallet_txn_id=2000000002,
                              deal_lines=[{"account_item_id": 201, "tax_code": 136, "amount": 3300}])]
c, st = _wt2_client(errors={_PC1: (400, '{"status_code":400,"errors":[{"type":"validation",'
                                        '"messages":["締め済みの期間です"]}]}')})
r, _o = _capn(c.create_deal_from_wallet_txns, _wtc(_cd_two), dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_cd400.json"))
chk("CD16: 400 は本文を表示して次へ（リトライしない）",
    r[0].get("success") is False and "締め済みの期間です" in _o and r[1].get("success") is True
    and len([x for x in _posts(c) if "2000000001" in x["path"]]) == 1)
for _code in (403, 401):
    c, st = _wt2_client(errors={_PC1: (_code, '{"code":"not_available_plan_limited_app"}')})
    r, _o = _capn(c.create_deal_from_wallet_txns, _wtc(_cd_two), dry_run=False,
                  job_path=os.path.join(_wt_tmp, f"job_cd{_code}.json"))
    chk(f"CD16: {_code} プラン限定は全体停止（2件目を送らない）・Web UI 案内",
        len(_posts(c)) == 1 and len(r) == 1 and r[0].get("fatal") is True and "Web UI" in _o)
c, st = _wt2_client(errors={_PC1: (502, '{"status_code":502}')})
r, _o = _capn(c.create_deal_from_wallet_txns, _wtc(_cd_two), dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_cd502.json"))
chk("CD16: 5xx は全体停止・現在の明細 status を表示",
    len(_posts(c)) == 1 and r[0].get("fatal") is True and "現在の明細 status=1" in _o)
_rc4 = json.load(open(os.path.join(_wt_tmp, "job_cd400.json") + ".result.json", encoding="utf-8"))
chk("CD16: 失敗も result.json に残す（posted・http_status）",
    _rc4["runs"][0]["items"][0]["http_status"] == 400
    and _rc4["runs"][0]["items"][0]["posted"] is True
    and _rc4["runs"][0]["items"][1]["success"] is True)

# (CD17) 送信後の検証NG
c, st = _wt2_client(apply=False)
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_cd_noapply.json"))
chk("CD17: 送信後に明細が変わらず取引も GET できなければ success=True・verified=False",
    r[0].get("success") is True and r[0].get("verified") is False
    and "✗ 明細 status=1（期待 2=消込済み）" in _o and "deal 5999999 の GET 失敗" in _o
    and "検証NG=1" in _o)


def _cd_verify_with(mut):
    """送信後に登録内容を書き換えて検証NGを再現する"""
    _c, _st = _wt2_client()
    _orig = _c._request_handler

    def _h(method, path, query, body):
        _res = _orig(method, path, query, body)
        if method == "POST" and path.endswith("/create_deal"):
            mut(_st["deals"][_res["deal_ids"][0]])
        return _res
    _c._request_handler = _h
    _r, _o = _capn(_c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=False,
                   lot_id="L20261027-abcd1234", job_path=os.path.join(_wt_tmp, "job_cd_v.json"))
    return _r, _o


r, _o = _cd_verify_with(lambda d: d["details"][0].update(tax_code=21))
chk("CD17: 内訳行の税区分が送信と違えば検証NG", r[0].get("verified") is False and "✗ 内訳行が送信と違う" in _o)
r, _o = _cd_verify_with(lambda d: d["details"][0].update(tag_ids=[]))
chk("CD17: API登録タグが無ければ検証NG", r[0].get("verified") is False and "API登録タグが付いていない行が 1行" in _o)
r, _o = _cd_verify_with(lambda d: d.update(status="unsettled", due_amount=1000, payments=[]))
chk("CD17: 決済済みになっていなければ検証NG",
    r[0].get("verified") is False and "決済済み（settled・残0）になっていない" in _o
    and "決済行 0 ≠ 取引額 1,000" in _o)
r, _o = _cd_verify_with(lambda d: d.update(ref_number=None, issue_date="2026-10-04"))
chk("CD17: 管理番号・発生日が送信と違えば検証NG",
    r[0].get("verified") is False and "管理番号が送信" in _o and "発生日が送信 2026-10-05 と違う" in _o)

# (CD19) 「API登録」タグが無い事業所（2026-10 実データで判明）
c, st = _wt2_client()
c.company_id = 77777777                      # API_TAG_IDS に無い・タグ一覧も空（スタブ）
fc.FreeeClient._TAG_CACHE[77777777] = None   # GET /tags を起こさない
r, _o = _capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=True)
chk("CD19: API登録タグの無い事業所は確認表に赤字警告（✗ にはしない・行に [API登録] の印なし）",
    r[0].get("dry_run") is True and "「API登録」タグが無い" in _o and "[API登録]" not in _o)
fc.FreeeClient._TAG_CACHE.pop(77777777, None)

# (CD18) 監査ログ要約
_sm = fc._summarize_body({"company_id": 1, "issue_date": "2026-10-05", "ref": "L1", "partner_id": 7,
                          "deal_lines": [{"account_item_id": 201, "amount": 1000},
                                         {"account_item_id": 5, "amount": -100}]})
chk("CD18: 監査ログ要約に create_deal の行（件数・符号付き合計・科目）と ref が残る",
    _sm["deal_lines_count"] == 2 and _sm["deal_lines_total"] == 900
    and _sm["deal_lines_account_ids"] == [201, 5] and _sm["ref"] == "L1"
    and _sm["partner_id"] == 7)
chk("CD18: apply の要約に wallet_txn_ids が残る",
    fc._summarize_body({"company_id": 1, "wallet_txn_ids": [3, 4]})["wallet_txn_ids"] == [3, 4])

# ── (AP) apply_user_matchers ──
c, st = _wt2_client()
r, _o = _capn(c.apply_user_matchers, [2000000001, 2000000002], dry_run=True)
chk("AP1: dry_run は POST しない・各明細を対象として表示",
    not _posts(c) and all(x.get("dry_run") is True for x in r)
    and "[1/2] DRY-RUN apply wallet_txn=2000000001 2026-10-05 出金 1,000" in _o
    and "→ ルール適用の対象" in _o)
chk("AP1: 有効ルールを active=active で引く（スキーマの enum。\"true\" は無い）",
    st["um_queries"] and all(q.get("active") == "active" for q in st["um_queries"]))
chk("AP1: 有効ルール数を act 別に表示・消込型 act=7 を赤字で警告",
    "[自動登録ルール] 有効 3件（act=1「取引を登録」2 / act=7「未決済取引の消込を登録」1）" in _o
    and "消込型ルール（act=7「未決済取引の消込を登録」）が 1件" in _o and "detect_tsukizure" in _o)
c, st = _wt2_client(rules=[_UM_RULES[0]])
r, _o = _capn(c.apply_user_matchers, [2000000001], dry_run=True)
chk("AP1: act=7 が無ければ dry_run で act=7 の警告を出さない",
    "有効 1件" in _o and "消込型ルール（act=7「未決済取引の消込を登録」）が" not in _o)

c, st = _wt2_client()
st["txns"][2000000002]["status"] = 2
r, _o = _capn(c.apply_user_matchers, [2000000001, 2000000002, 9, 2000000001, "x"], dry_run=True)
chk("AP2: status≠1 は ✗（API はスキップするが意図しない指定を止める）",
    r[1].get("success") is False and "apply の対象は 1=消込待ち だけ" in r[1].get("error", ""))
chk("AP2: 事業所に無い明細（404）は ✗（apply は1件でも混ざると全体が400）",
    r[2].get("success") is False and "全体が400" in r[2].get("error", ""))
chk("AP2: ids の重複・非整数は ✗",
    r[0].get("success") is False and r[3].get("success") is False and r[4].get("success") is False)
c, st = _wt2_client(errors={("GET", "/api/1/user_matchers"): (403, '{"code":"not_available_plan_limited_app"}')})
r, _o = _capn(c.apply_user_matchers, [2000000001], dry_run=True)
chk("AP2: ルール一覧の GET がプラン限定なら全体停止", r[0].get("fatal") is True and "Web UI" in _o)
c, st = _wt2_client(errors={("GET", "/api/1/user_matchers"): (400, '{"status_code":400}')})
r, _o = _capn(c.apply_user_matchers, [2000000001], dry_run=True)
chk("AP2: ルール一覧が 400 なら件数なしで続ける", r[0].get("dry_run") is True and "件数は表示しない" in _o)

# (AP3) 本実行: 非同期の待ち（1件は2回目の再GETで2・1件は変わらない）
_sleeps = []
_jpa = os.path.join(_wt_tmp, "job_ap.json")
c, st = _wt2_client(apply_plan={2000000001: (2, 2)})
c._wt_sleep = lambda s: _sleeps.append(s)
r, _o = _capn(c.apply_user_matchers, [2000000001, 2000000002], dry_run=False, wait_seconds=9,
              job_path=_jpa)
_p = _posts(c)
chk("AP3: POST は1回だけ・パス /user_matchers/apply・クエリなし・body は company_id＋wallet_txn_ids",
    len(_p) == 1 and _p[0]["path"] == "/api/1/user_matchers/apply"
    and _p[0]["company_query"] is False and _p[0]["query"] is None
    and _p[0]["body"] == {"company_id": _WT_CID, "wallet_txn_ids": [2000000001, 2000000002]})
chk("AP3: 3秒間隔で wait_seconds（9秒＝3回）まで再GET（変化しない明細があるので最後まで待つ）",
    _sleeps == [3, 3, 3] and "待機 9秒（再GET 3回）: 変化 1/2件" in _o)
chk("AP3: 変化した明細は以後 GET しない（2回目で 2 になった明細は 2回だけ）",
    st["polls"][2000000001] == 2)
chk("AP3: 結果表に明細ごとの status（1→2 ルールで消込/登録済み・1のまま）",
    "wallet_txn=2000000001" in _o and "status 1→2 2=ルールで消込/登録済み" in _o
    and "status 1→1 1のまま（該当ルールなし／推測型ルール／処理中）" in _o)
chk("AP3: 1のままの件数を赤字警告・最後に detect_tsukizure を案内（job 例つき）",
    "1のまま 1件" in _o and '"op": "detect_tsukizure"' in _o and "act=7 は 1件" in _o)
chk("AP3: 結果は success=True（変化の有無は changed）",
    [x.get("success") for x in r] == [True, True] and [x.get("changed") for x in r] == [True, False])
_ra = json.load(open(_jpa + ".result.json", encoding="utf-8"))
chk("AP3: result.json に送信前後の status と待ち時間",
    _ra["op"] == "apply_user_matchers" and _ra["runs"][0]["waited_seconds"] == 9
    and [(x["wallet_txn_id"], x["status_before"], x["status_after"]) for x in _ra["runs"][0]["items"]]
    == [(2000000001, 1, 2), (2000000002, 1, 1)])

# (AP4) 全件変化したら打ち切る・wait_seconds=0 は待たずに1回だけ見る
_sleeps = []
c, st = _wt2_client(apply_plan={2000000001: (1, 2), 2000000002: (2, 3)})
c._wt_sleep = lambda s: _sleeps.append(s)
r, _o = _capn(c.apply_user_matchers, [2000000001, 2000000002], dry_run=False, wait_seconds=60,
              job_path=os.path.join(_wt_tmp, "job_ap4.json"))
chk("AP4: 全件変化したら wait_seconds を待たずに打ち切る",
    _sleeps == [3, 3] and "（全件変化したので打切り）" in _o and "3=無視（無視ルール）" in _o
    and [x.get("status_after") for x in r] == [2, 3] and "⚠ 1のまま" not in _o)
_sleeps = []
c, st = _wt2_client(apply_plan={2000000001: (1, 2)})
c._wt_sleep = lambda s: _sleeps.append(s)
r, _o = _capn(c.apply_user_matchers, [2000000001], dry_run=False, wait_seconds=0,
              job_path=os.path.join(_wt_tmp, "job_ap0.json"))
chk("AP4: wait_seconds=0 は待たずに1回だけ GET",
    _sleeps == [] and st["polls"][2000000001] == 1 and r[0].get("status_after") == 2)

# (AP5) 送る直前の再検証NG → 送らない
c, st = _wt2_client()
st["txns"][2000000002]["status"] = 2
r, _o = _capn(c.apply_user_matchers, [2000000001, 2000000002], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ap5.json"))
chk("AP5: 直前の再検証で ✗ があれば1件も送らない（全件 ✗）",
    not _posts(c) and all(x.get("success") is False for x in r) and "送信しない" in _o)

# (AP6) POST のエラー
c, st = _wt2_client(errors={("POST", "/api/1/user_matchers/apply"):
                            (400, '{"status_code":400,"errors":[{"messages":["明細が存在しません"]}]}')})
r, _o = _capn(c.apply_user_matchers, [2000000001, 2000000002], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ap6.json"))
chk("AP6: 400 は全件 ✗・本文と現在の status を表示（リトライしない）",
    len(_posts(c)) == 1 and all(x.get("success") is False for x in r)
    and "明細が存在しません" in _o and "現在の明細 status（1回だけ GET）" in _o
    and not any(x.get("fatal") for x in r))
chk("AP6: エラーも result.json に残す",
    json.load(open(os.path.join(_wt_tmp, "job_ap6.json") + ".result.json",
                   encoding="utf-8"))["runs"][0]["items"][0]["http_status"] == 400)
c, st = _wt2_client(errors={("POST", "/api/1/user_matchers/apply"):
                            (401, '{"code":"not_available_plan_limited_app"}')})
r, _o = _capn(c.apply_user_matchers, [2000000001], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ap6b.json"))
chk("AP6: プラン限定は全体停止（fatal）", r[0].get("fatal") is True and "Web UI" in _o)

# (AP7) 引数の検査
for _name, _kw in (("ids 1001件", {"ids": list(range(1, 1002))}),
                   ("wait_seconds 負", {"ids": [1], "wait_seconds": -1}),
                   ("wait_seconds 601", {"ids": [1], "wait_seconds": 601}),
                   ("wait_seconds 文字列", {"ids": [1], "wait_seconds": "60"}),
                   ("ids 空", {"ids": []})):
    try:
        _cap(StubClient(_WT_CID).apply_user_matchers, **_kw)
        chk(f"AP7: {_name} は ValueError", False)
    except ValueError:
        chk(f"AP7: {_name} は ValueError", True)

# ── (IG) ignore_wallet_txns ──
c, st = _wt2_client()
st["txns"][2000000002]["status"] = 3
st["txns"][2900000001]["status"] = 2
st["txns"][2900000002]["status"] = 4
r, _o = _capn(c.ignore_wallet_txns, [2000000001, 2000000002, 2900000001, 2900000002, 9], dry_run=True)
chk("IG1: dry_run は POST しない", not _posts(c))
chk("IG1: status 1 は対象（→ 3 にする）",
    r[0].get("dry_run") is True and "status 1（消込待ち） → 3（無視）にする" in _o)
chk("IG1: status 3 は「既に無視」で skip", r[1].get("skipped") is True and "既に無視（skip）" in _o)
chk("IG1: status 2 は ✗（先に reset_wallet_txns を案内）",
    r[2].get("success") is False and "先に reset_wallet_txns" in r[2]["error"])
chk("IG1: status 4 は ✗・404 は ✗", r[3].get("success") is False and r[4].get("success") is False)
c, st = _wt2_client()
r, _ = _capn(c.ignore_wallet_txns, [2000000001, 2000000001, "x"], dry_run=True)
chk("IG1: ids の重複・非整数は ✗", all(x.get("success") is False for x in r))
_jpi = os.path.join(_wt_tmp, "job_ig.json")
c, st = _wt2_client()
r, _o = _capn(c.ignore_wallet_txns, [2000000001], dry_run=False, job_path=_jpi)
_p = _posts(c)
chk("IG2: 本実行は POST /wallet_txns/{id}/ignore・クエリなし・body は company_id だけ",
    len(_p) == 1 and _p[0]["path"] == "/api/1/wallet_txns/2000000001/ignore"
    and _p[0]["company_query"] is False and _p[0]["query"] is None
    and _p[0]["body"] == {"company_id": _WT_CID})
chk("IG2: 送信後GETで status 3 を確認（verified）・取消 job 例（reset）",
    r[0].get("verified") is True and "status 1→3 ✓" in _o and '"op": "reset_wallet_txns"' in _o)
chk("IG2: result.json に前後の status",
    json.load(open(_jpi + ".result.json", encoding="utf-8"))["runs"][0]["items"][0]["status_after"] == 3)
c, st = _wt2_client(apply=False)
r, _o = _capn(c.ignore_wallet_txns, [2000000001], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ig_noapply.json"))
chk("IG2: 送信後に 3 になっていなければ verified=False", r[0].get("verified") is False and "検証NG=1" in _o)
c, st = _wt2_client(errors={("POST", "/api/1/wallet_txns/2000000001/ignore"):
                            (400, '{"errors":[{"messages":["処理中です"]}]}')})
r, _o = _capn(c.ignore_wallet_txns, [2000000001, 2000000002], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ig400.json"))
chk("IG3: 400 は本文を出して次へ", r[0].get("success") is False and "処理中です" in _o
    and r[1].get("success") is True)
c, st = _wt2_client(errors={("POST", "/api/1/wallet_txns/2000000001/ignore"):
                            (403, '{"code":"not_available_plan_limited_app"}')})
r, _o = _capn(c.ignore_wallet_txns, [2000000001, 2000000002], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ig403.json"))
chk("IG3: プラン限定は全体停止（2件目を送らない）", len(r) == 1 and r[0].get("fatal") is True
    and len(_posts(c)) == 1)
c, st = _wt2_client()
st["txns"][2000000001]["status"] = 2
r, _ = _capn(c.ignore_wallet_txns, [2000000001], dry_run=False,
             job_path=os.path.join(_wt_tmp, "job_ig_stale.json"))
chk("IG3: 送る直前に消込済みなら POST しない", not _posts(c) and r[0].get("success") is False)

# ── (DV) validate_before_post(kind="deal"): *_id と *_code の同時指定 ──
_dv = StubClient(1000001)
_dv_deal = {"issue_date": "2026-10-05", "type": "expense", "partner_id": 7,
            "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 136}]}
chk("DV0: 7組は MJ と同じキー名（dealCreateParams.details の *_id / *_code）",
    _RealFreeeClient._DEAL_ID_CODE_PAIRS == _RealFreeeClient._MJ_ID_CODE_PAIRS
    and len(_RealFreeeClient._DEAL_ID_CODE_PAIRS) == 7)
for _idk, _ck in _RealFreeeClient._DEAL_ID_CODE_PAIRS:
    _body = _wtc(_dv_deal)
    _body["details"][0][_idk] = 1
    _body["details"][0][_ck] = "C1"
    chk(f"DV1: deal 明細の {_idk} と {_ck} の同時指定は error",
        _has(_dv.validate_before_post(_body, kind="deal"), "details[0]", _idk, _ck, "同時指定"))
chk("DV2: deal 本体の partner_id と partner_code の同時指定は error",
    _has(_dv.validate_before_post(dict(_wtc(_dv_deal), partner_code="P7"), kind="deal"),
         "partner_id と partner_code の同時指定"))
_body = _wtc(_dv_deal)
_body.pop("partner_id")
_body["partner_code"] = "P7"
_body["details"][0].pop("account_item_id")
_body["details"][0]["account_item_code"] = "A1"
chk("DV3: コードだけ・IDだけの指定は error にしない（正規の使い方）",
    _dv.validate_before_post(_body, kind="deal") == []
    and _dv.validate_before_post(_wtc(_dv_deal), kind="deal") == [])
sc = StubClient(1000001)
_b = _wtc(_dv_deal)
_b["details"][0]["item_id"] = 5
_b["details"][0]["item_code"] = "I5"
r, _o = _cap(sc.bulk_create_deals, [_b], dry_run=True)
chk("DV4: bulk_create_deals（新規）は dry_run で止まる・POST しない",
    r[0].get("success") is False and not [x for x in sc.calls if x["method"] == "POST"]
    and _has(r[0].get("errors") or [], "item_id と item_code"))

# ══════════════════════════════════════════════════════════════
#  2026-11-24
#   (RD) reconcile_wallet_txns: deal の発生日 > 明細日 を ✗（消込APIは400）
#   (CT) create_transfer_from_wallet_txns（明細から振替）
#  ※ 監査ログの差し替え（_aud_wt）の内側に置く＝本番 logs を汚さない
# ══════════════════════════════════════════════════════════════
# ── (RD) ──
c, st = _wt_client()
st["deals"][3900000001]["issue_date"] = "2026-08-21"
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
chk("RD1: deal の発生日が明細日より後は ✗（文言を固定）",
    r[0].get("success") is False
    and _has(r[0]["errors"], "deal 3900000001 発生日 2026-08-21 が明細日 2026-08-20 より後（消込APIは400）"
                             "→ bulk_update_deals で発生日を明細日以前へ直してから")
    and "✗ deal 3900000001 発生日 2026-08-21 が明細日 2026-08-20 より後" in _o)
c, st = _wt_client()
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
chk("RD2: 発生日＝明細日は通る", r[0].get("dry_run") is True)
c, st = _wt_client()
st["deals"][3900000001]["issue_date"] = "2026-08-19"
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=True)
chk("RD3: 発生日が明細日より前は通る", r[0].get("dry_run") is True)
c, st = _wt_client()
st["deals"][3910000002]["issue_date"] = "2026-04-01"
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I2)], dry_run=True)
_rd_e = [e for e in r[0].get("errors") or [] if "より後（消込APIは400）" in e]
chk("RD4: 1明細×複数deal は deal ごとに判定（後の1件だけ ✗）",
    r[0].get("success") is False and len(_rd_e) == 1 and "deal 3910000002 発生日 2026-04-01" in _rd_e[0])
c, st = _wt_client()
st["deals"][3900000001]["issue_date"] = "2026-08-21"
r, _ = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I1)], dry_run=False,
             job_path=os.path.join(_wt_tmp, "job_rd.json"))
chk("RD5: 本実行でも送る直前の再検証で止まる（POST しない）",
    not _posts(c) and r[0].get("success") is False)

# ── (CT) ──
_CT_WALLETS = [{"id": 7000001, "type": "bank_account", "name": "テスト銀行 本店"},
               {"id": 7000003, "type": "wallet", "name": "窓口小口"},
               {"id": 7000002, "type": "wallet", "name": "担当A小口"},
               {"id": 4000001, "type": "bank_account", "name": "別銀行"}]


def make_ct_world(errors=None, apply=True, transfers=None, mut_transfer=None):
    """明細から振替のスタブ世界（make_wt2_world を包む）。POST create_transfer を state に反映し、
    GET /transfers/{id}・GET /transfers（一覧）・口座4件を返す。
    apply=False: POST は200を返すが状態を変えない（送信後検証NGの再現）。
    mut_transfer: 作った振替を書き換える関数（検証NGの再現）"""
    h0, st = make_wt2_world(None, apply)
    st["transfers"] = {t["id"]: t for t in (transfers or [])}
    st["next_transfer"] = 6000001
    errs = {k: (list(v) if isinstance(v, list) else [v]) for k, v in (errors or {}).items()}

    def _raise(code, body):
        raise fc.urllib.error.HTTPError("u", code, "x", {}, _io.BytesIO(body.encode()))

    def h(method, path, query, body):
        if errs.get((method, path)):
            code, ebody = errs[(method, path)].pop(0)
            _raise(code, ebody)
        if method == "GET":
            if path == "/api/1/walletables":
                return {"walletables": _wtc(_CT_WALLETS)}
            if path == "/api/1/transfers":
                q = query or {}
                if q.get("offset"):
                    return {"transfers": []}
                return {"transfers": [_wtc(t) for t in st["transfers"].values()
                                      if q.get("start_date", t["date"]) <= t["date"]
                                      <= q.get("end_date", t["date"])]}
            m = _re_wt.match(r"^/api/1/transfers/(\d+)$", path)
            if m:
                t = st["transfers"].get(int(m.group(1)))
                if t is None:
                    _raise(404, '{"status_code":404}')
                return {"transfer": _wtc(t)}
        if method == "POST":
            m = _re_wt.match(r"^/api/1/wallet_txns/(\d+)/create_transfer$", path)
            if m:
                tid = int(m.group(1))
                if not apply:
                    return {"wallet_txn_id": tid, "transfer_ids": [6999999]}
                t = st["txns"][tid]
                xid = st["next_transfer"]
                st["next_transfer"] += 1
                frm = body["transfer_from_line"]
                tos = body["transfer_to_lines"]
                paid = sum(x["amount"] for x in body.get("charge_lines") or []
                           if x["line_type"] == "paid")
                st["transfers"][xid] = {
                    "id": xid, "company_id": _WT_CID, "date": t["date"],
                    "amount": sum(x["amount"] for x in tos) + paid,
                    "from_walletable_type": frm["walletable_type"],
                    "from_walletable_id": frm["walletable_id"],
                    "from_tag_ids": list((frm.get("walletable_tags") or {}).get("tag_ids") or []),
                    "to_walletables": [{"type": x["walletable_type"], "id": x["walletable_id"],
                                        "amount": x["amount"], "description": x.get("description"),
                                        "tag_ids": list((x.get("walletable_tags") or {})
                                                        .get("tag_ids") or [])} for x in tos]}
                if mut_transfer:
                    mut_transfer(st["transfers"][xid])
                t["status"], t["due_amount"] = 2, 0
                return {"wallet_txn_id": tid, "transfer_ids": [xid]}
        return h0(method, path, query, body)
    return h, st


def _ct_client(**kw):
    h, st = make_ct_world(**kw)
    c = StubClient(_WT_CID)
    c._request_handler = h
    return c, st


# 出金明細 2000000001（2026-10-05・1,000）: 明細の口座 → 担当A小口（立替精算）
_CT_OUT = {"wallet_txn_id": 2000000001,
           "transfer_from_line": {"walletable_type": "bank_account", "walletable_id": 7000001},
           "transfer_to_lines": [{"walletable_type": "wallet", "walletable_id": 7000002,
                                  "amount": 1000, "description": "担当A 立替精算"}]}
# 入金明細 2900000001（2026-08-20・33,000）: 窓口小口 → 明細の口座（現金預け入れ）
_CT_IN = {"wallet_txn_id": 2900000001,
          "transfer_from_line": {"walletable_type": "wallet", "walletable_id": 7000003},
          "transfer_to_lines": [{"walletable_type": "bank_account", "walletable_id": 7000001,
                                 "amount": 33000, "description": "窓口現金 預け入れ"}]}


def _ct_errs(mut, item=None, **kw):
    _ii = _wtc(item or _CT_OUT)
    mut(_ii)
    _c, _st = _ct_client(**kw)
    _r, _o = _capn(_c.create_transfer_from_wallet_txns, [_ii], dry_run=True)
    return _r[0].get("errors") or [], _r[0], _o


# (CT1) 出金明細の dry_run
c, st = _ct_client()
_items = [_wtc(_CT_OUT)]
_items_before = _wtc(_items)
r, _o = _capn(c.create_transfer_from_wallet_txns, _items, dry_run=True)
chk("CT1: dry_run は POST しない・結果は dry_run=True・警告なし",
    not _posts(c) and r[0].get("dry_run") is True and r[0].get("success") is None
    and r[0].get("warns") == [])
chk("CT1: 確認表の明細行（日付・入出金・金額・口座名・摘要）",
    "[1/1] DRY-RUN create_transfer wallet_txn=2000000001 2026-10-05 出金 1,000 "
    "bank_account:7000001（テスト銀行 本店） 「ﾃﾞﾝﾘﾖｸ」" in _o)
chk("CT1: 振替が1行で読める（日付・明細の口座★・相手口座・金額・手数料・摘要＝末尾に（API登録））",
    "→ 振替 2026-10-05（明細日） bank_account:7000001（テスト銀行 本店）★ → "
    "wallet:7000002（担当A小口） 1,000 金額 1,000 手数料 なし 摘要「担当A 立替精算（API登録）」" in _o
    and "[API登録]" not in _o)
chk("CT1: 金額の式（振替元の出金＝明細）✓", "振替元の出金 1,000（振替先 1,000）＝ 明細 1,000 ✓" in _o)
chk("CT1: 送信予定 body（API の形のまま・walletable_tags にタグを足さない・摘要末尾に（API登録））",
    r[0]["body"] == {"company_id": _WT_CID,
                     "transfer_from_line": {"walletable_type": "bank_account", "walletable_id": 7000001},
                     "transfer_to_lines": [{"walletable_type": "wallet", "walletable_id": 7000002,
                                            "amount": 1000, "description": "担当A 立替精算（API登録）"}]})
# (CT1b) 摘要の目印（振替にメモタグは保存されない＝2026-11-24 実測）
_e, _r0, _o = _ct_errs(lambda i: i["transfer_to_lines"][0].update(description="担当A 立替精算（API登録）"))
chk("CT1b: 既に末尾に（API登録）があれば二重に付けない",
    _r0["body"]["transfer_to_lines"][0]["description"] == "担当A 立替精算（API登録）")
_e, _r0, _o = _ct_errs(lambda i: i["transfer_to_lines"][0].pop("description"))
chk("CT1b: description 省略時は「（API登録）」だけ",
    _r0.get("dry_run") is True and _r0["body"]["transfer_to_lines"][0]["description"] == "（API登録）"
    and "摘要「（API登録）」" in _o)
_e, _r0, _o = _ct_errs(lambda i: i["transfer_to_lines"][0].update(description="あ" * 1020))
chk("CT1b: 付けた結果が1024字を超えたら ✗（1020字＋7字＝1027字）",
    _r0.get("success") is False and _has(_e, "（API登録）込みで 1027文字", "上限 1024"))
_e, _r0, _o = _ct_errs(lambda i: i["transfer_to_lines"][0].update(description="あ" * 1017))
chk("CT1b: ちょうど1024字は通る", _r0.get("dry_run") is True)
_e, _r0, _o = _ct_errs(lambda i: (i["transfer_from_line"].update(walletable_tags={"tag_ids": [5]}),
                                  i["transfer_to_lines"][0].update(walletable_tags={"section_id": 31})))
chk("CT1b: ジョブに書いた walletable_tags はそのまま送る（API登録タグを足さない）",
    _r0["body"]["transfer_from_line"]["walletable_tags"] == {"tag_ids": [5]}
    and _r0["body"]["transfer_to_lines"][0]["walletable_tags"] == {"section_id": 31})
_ct_2to = _wtc(_CT_OUT)
_ct_2to["transfer_to_lines"] = [{"walletable_type": "wallet", "walletable_id": 7000002, "amount": 600,
                                 "description": "A"},
                                {"walletable_type": "wallet", "walletable_id": 7000003, "amount": 400}]
c, st = _ct_client()
r, _o = _capn(c.create_transfer_from_wallet_txns, [_ct_2to], dry_run=True)
chk("CT1b: 振替先が複数行なら各行の摘要に付ける",
    [t["description"] for t in r[0]["body"]["transfer_to_lines"]] == ["A（API登録）", "（API登録）"])
chk("CT1: 呼び出し元の items は不変", _items == _items_before)
chk("CT1: 手数料行が無ければ科目・税区分を読まない",
    not [x for x in c.calls if x["path"] in ("/api/1/account_items", "/api/1/taxes/codes")])
chk("CT1: 同日同額チェックに振替一覧を start_date=end_date=明細日 で引く",
    any(x["path"] == "/api/1/transfers" and (x["query"] or {}).get("start_date") == "2026-10-05"
        and (x["query"] or {}).get("end_date") == "2026-10-05" for x in c.calls))

# (CT2) 入金明細の dry_run
c, st = _ct_client()
r, _o = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_IN)], dry_run=True)
chk("CT2: 入金明細（振替先に明細の口座）が通る",
    r[0].get("dry_run") is True
    and "→ 振替 2026-08-20（明細日） wallet:7000003（窓口小口） → "
        "bank_account:7000001（テスト銀行 本店）★ 33,000 金額 33,000 手数料 なし" in _o
    and "明細の口座の行 33,000 ＝ 明細 33,000 ✓" in _o)

# (CT3) 明細の status
for _s, _lbl in ((2, "消込済み"), (3, "無視"), (4, "消込中"), (6, "対象外")):
    c, st = _ct_client()
    st["txns"][2000000001]["status"] = _s
    r, _ = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_OUT)], dry_run=True)
    chk(f"CT3: 明細 status={_s}（{_lbl}）は ✗",
        r[0].get("success") is False and _has(r[0]["errors"], f"status={_s}", "振替を作れない"))

# (CT4) 向きの不一致
chk("CT4: 出金明細で振替元が明細の口座でない → ✗",
    _has(_ct_errs(lambda i: i.update(
        transfer_from_line={"walletable_type": "wallet", "walletable_id": 7000003}))[0],
        "向きが不一致", "出金明細なら振替元＝明細の口座", "wallet:7000003"))
chk("CT4: 入金明細で振替先に明細の口座が無い → ✗",
    _has(_ct_errs(lambda i: i["transfer_to_lines"][0].update(walletable_type="wallet",
                                                               walletable_id=7000002),
                  item=_CT_IN)[0],
         "向きが不一致", "入金明細なら振替先に明細の口座", "を含める"))
chk("CT4: 入金明細で振替元が明細の口座（振替先は相手口座）→ ✗（明細の口座は振替先に置く）",
    _has(_ct_errs(lambda i: (i.update(transfer_from_line={"walletable_type": "bank_account",
                                                           "walletable_id": 7000001}),
                             i["transfer_to_lines"][0].update(walletable_type="wallet",
                                                              walletable_id=7000003)),
                  item=_CT_IN)[0],
         "振替元が明細の口座と同一"))

# (CT5) 金額の合計
_e, _r0, _o = _ct_errs(lambda i: i["transfer_to_lines"][0].update(amount=900))
chk("CT5: 出金明細で振替先の合計 ≠ 明細金額 → ✗（差を表示）",
    _has(_e, "金額が不一致", "振替元の出金 900", "≠ 明細 1,000", "あと +100")
    and "≠ 明細 1,000 ✗" in _o)
_e, _r0, _o = _ct_errs(lambda i: (i["transfer_to_lines"][0].update(amount=890),
                                  i.update(charge_lines=[{"account_item_id": 600000001,
                                                          "amount": 110, "line_type": "paid",
                                                          "tax_code": 136,
                                                          "description": "振込手数料"}])))
chk("CT5: 振替先 890 ＋ 支払手数料 110 ＝ 明細 1,000 は通る（手数料行を表示・API登録タグ付き）",
    _r0.get("dry_run") is True and "手数料 支払 110" in _o
    and "手数料1 支払 支払手数料 110 tax136「課対仕入10%」（振込手数料）" in _o
    and "振替元の出金 1,000（振替先 890 + 支払 110）＝ 明細 1,000 ✓" in _o
    and _r0["body"]["charge_lines"][0]["tag_ids"] == [_WT_TAG])
_e, _r0, _o = _ct_errs(lambda i: (i["transfer_to_lines"][0].update(amount=1010),
                                  i.update(charge_lines=[{"account_item_id": 600000001,
                                                          "amount": 10, "line_type": "received",
                                                          "tax_code": 136}])))
chk("CT5: 受取（received）は減算（振替先 1,010 − 受取 10 ＝ 1,000）", _r0.get("dry_run") is True)
chk("CT5: 入金明細で明細の口座の行 ≠ 明細金額 → ✗",
    _has(_ct_errs(lambda i: i["transfer_to_lines"][0].update(amount=32900), item=_CT_IN)[0],
         "明細の口座の行 32,900 ≠ 明細 33,000", "あと +100"))
_e = _ct_errs(lambda i: (i["transfer_to_lines"][0].update(amount=890),
                         i.update(charge_lines=[{"account_item_id": 999, "amount": 110,
                                                 "line_type": "paid", "tax_code": 777}])))[0]
chk("CT5: 手数料行の科目が事業所に無い・税区分が無い → ✗",
    _has(_e, "account_item_id=999", "勘定科目に無い") and _has(_e, "tax_code=777", "税区分一覧に無い"))

# (CT6) 相手口座の実在
chk("CT6: 相手口座が事業所に無い → ✗",
    _has(_ct_errs(lambda i: i["transfer_to_lines"][0].update(walletable_id=999))[0],
         "振替先 transfer_to_lines[0] の口座 wallet:999 がこの事業所の口座に無い"))
chk("CT6: id は有るが type が違う → ✗（type と id の組で確認）",
    _has(_ct_errs(lambda i: i["transfer_to_lines"][0].update(walletable_type="bank_account"))[0],
         "bank_account:7000002 がこの事業所の口座に無い"))

# (CT7) 同一口座
c, st = _ct_client()
_ii = _wtc(_CT_OUT)
_ii["transfer_to_lines"][0].update(walletable_type="bank_account", walletable_id=7000001)
r, _ = _capn(c.create_transfer_from_wallet_txns, [_ii], dry_run=True)
chk("CT7: 振替先が振替元（＝明細の口座）と同一 → ✗（GET 前に止める）",
    _has(r[0]["errors"], "振替元と同一口座 bank_account:7000001")
    and not [x for x in c.calls if x["path"].startswith("/api/1/wallet_txns/")])

# (CT8) 形の検査
chk("CT8: bulk_create_transfers の書き方（to_walletables・type/id）は ✗＋正しいキーを案内",
    _has(_ct_errs(lambda i: i.update(to_walletables=[]))[0], "未知のキー ['to_walletables']",
         "to_walletables→transfer_to_lines")
    and _has(_ct_errs(lambda i: i["transfer_to_lines"][0].update(type="wallet"))[0],
             "type→walletable_type"))
chk("CT8: 振替元の amount は ✗（振替元に金額は無い）",
    _has(_ct_errs(lambda i: i["transfer_from_line"].update(amount=1000))[0], "振替元に amount は無い"))
chk("CT8: 日付の指定は ✗（振替日は明細日）",
    _has(_ct_errs(lambda i: i.update(date="2026-10-05"))[0], "振替日は明細日"))
chk("CT8: 振替先の amount が0・文字列は ✗",
    _has(_ct_errs(lambda i: i["transfer_to_lines"][0].update(amount=0))[0], "amount は正の整数")
    and _has(_ct_errs(lambda i: i["transfer_to_lines"][0].update(amount="1000"))[0], "amount は正の整数"))
chk("CT8: 振替先の重複は ✗",
    _has(_ct_errs(lambda i: i["transfer_to_lines"].append(dict(i["transfer_to_lines"][0])))[0],
         "transfer_to_lines[0] と重複"))
chk("CT8: transfer_to_lines 空・transfer_from_line 欠落は ✗",
    _has(_ct_errs(lambda i: i.update(transfer_to_lines=[]))[0], "transfer_to_lines（1行以上")
    and _has(_ct_errs(lambda i: i.pop("transfer_from_line"))[0], "transfer_from_line（"))
_e = _ct_errs(lambda i: i.update(charge_lines=[{"account_item_id": 600000001, "amount": 10,
                                                 "line_type": "fee"}]))[0]
chk("CT8: 手数料行の tax_code 欠落・line_type 不正は ✗（推測させない）",
    _has(_e, "charge_lines[0].tax_code が必須") and _has(_e, "line_type は paid"))
chk("CT8: walletable_tags の *_code・未知キーは ✗",
    _has(_ct_errs(lambda i: i["transfer_from_line"].update(walletable_tags={"item_code": "X"}))[0],
         "walletable_tags の未知のキー ['item_code']"))
c, st = _ct_client()
r, _ = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_OUT), _wtc(_CT_OUT)], dry_run=True)
chk("CT8: ジョブ内で同じ明細が2件 → 両方 ✗",
    all(x.get("success") is False for x in r) and _has(r[0]["errors"], "ジョブ内で重複"))

# (CT9) 相手口座が同期口座 → 赤字警告（✗ にはしない）
_e, _r0, _o = _ct_errs(lambda i: i["transfer_to_lines"][0].update(walletable_type="bank_account",
                                                                   walletable_id=4000001))
chk("CT9: 相手口座が bank_account なら赤字警告（dry_run は通る）",
    _r0.get("dry_run") is True and "相手口座 bank_account:4000001（別銀行） は bank_account" in _o
    and len(_r0["warns"]) == 1)

# (CT10) 同日・同額の振替が既にある → 赤字警告
_ex_tr = {"id": 5550001, "date": "2026-10-05", "amount": 1000,
          "from_walletable_type": "bank_account", "from_walletable_id": 7000001,
          "to_walletables": [{"type": "wallet", "id": 7000002, "amount": 1000}]}
_e, _r0, _o = _ct_errs(lambda i: None, transfers=[_ex_tr])
chk("CT10: 同じ日・明細の口座が絡む・同額の振替があれば赤字警告（二重登録の防止）",
    _r0.get("dry_run") is True and "同額（1,000）の振替が既に 1件: [5550001]" in _o)
_e, _r0, _o = _ct_errs(lambda i: None,
                       errors={("GET", "/api/1/transfers"): (500, '{"status_code":500}')})
chk("CT10: 振替一覧の GET が 5xx なら全体停止", _r0.get("fatal") is True)

# (CT11) 本実行（出金）
_aud_wt.clear()
_jpt = os.path.join(_wt_tmp, "job_ct.json")
c, st = _ct_client()
_dry, _ = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_OUT)], dry_run=True)
c, st = _ct_client()
r, _o = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_OUT)], dry_run=False, job_path=_jpt)
_p = _posts(c)
chk("CT11: 本実行は POST 1回・パス /wallet_txns/{id}/create_transfer",
    len(_p) == 1 and _p[0]["path"] == "/api/1/wallet_txns/2000000001/create_transfer")
chk("CT11: クエリに company_id を付けない（company_query=False・query=None）・body は確認表と同じ",
    _p[0]["company_query"] is False and _p[0]["query"] is None
    and _p[0]["body"] == _dry[0]["body"] and _p[0]["body"]["company_id"] == _WT_CID)
_ip = c.calls.index(_p[0])
chk("CT11: 送る直前に明細を再GET",
    any(x["method"] == "GET" and x["path"] == "/api/1/wallet_txns/2000000001" for x in c.calls[:_ip]))
chk("CT11: 送信後GETで検証（明細 status 2・振替の日付/口座/金額）",
    r[0].get("success") is True and r[0].get("verified") is True
    and r[0].get("transfer_ids") == [6000001]
    and "✓ 明細 status 1→2（消込済み）" in _o
    and "✓ transfer 6000001 2026-10-05 bank_account:7000001（テスト銀行 本店） → "
        "wallet:7000002（担当A小口） 1,000（amount 1,000）" in _o
    and "✓ 振替先 1行（口座・金額）が送信どおり" in _o)
chk("CT11: 結果表", "── 結果表 ──" in _o and "✓ wallet_txn=2000000001 transfer_ids=[6000001] 検証OK" in _o)
_res = json.load(open(_jpt + ".result.json", encoding="utf-8"))
_ri = _res["runs"][0]["items"][0]
chk("CT11: <job>.result.json に明細ID・transfer_ids・成否を保存（ロットは無し）",
    _res["op"] == "create_transfer_from_wallet_txns" and _res["runs"][0]["lot_id"] is None
    and _ri["wallet_txn_id"] == 2000000001 and _ri["transfer_ids"] == [6000001]
    and _ri["success"] is True and _ri["verified"] is True and _ri["amount"] == 1000)
_cr = [a for a in _aud_wt if a.get("event") == "created_ids"]
chk("CT11: 作った振替の ID を監査ログ（event=created_ids・kind=transfer）に残す（差し替えの内側）",
    len(_cr) == 1 and _cr[0]["kind"] == "transfer" and _cr[0]["ids"] == [6000001]
    and _cr[0]["wallet_txn_ids"] == [2000000001] and _cr[0]["job"] == _jpt)
chk("CT11: 取消 job 例（① reset_wallet_txns ② 残れば bulk_delete_transfers）",
    '"op": "reset_wallet_txns"' in _o and '"ids": [2000000001]' in _o
    and '"op": "bulk_delete_transfers"' in _o and '"ids": [6000001]' in _o)
_jpt2 = os.path.join(_wt_tmp, "job_ct_dry.json")
c, st = _ct_client()
_capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_OUT)], dry_run=True, job_path=_jpt2)
chk("CT11: dry_run は result.json を書かない", not os.path.exists(_jpt2 + ".result.json"))

# (CT12) 本実行（入金）
c, st = _ct_client()
r, _o = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_IN)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ct_in.json"))
chk("CT12: 入金明細の本実行も検証OK",
    r[0].get("verified") is True and st["transfers"][6000001]["from_walletable_id"] == 7000003)

# (CT13) 送信後に明細が status 2 にならない
c, st = _ct_client(apply=False)
r, _o = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_OUT)], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ct_noapply.json"))
chk("CT13: 送信後に明細が1のまま・振替を GET できない → success=True・verified=False・赤字",
    r[0].get("success") is True and r[0].get("verified") is False
    and "✗ 明細 status=1（期待 2=消込済み）" in _o and "transfer 6999999 の GET 失敗" in _o
    and "検証NG=1" in _o and "送信後の検証が合わない" in _o)
r, _o = _capn(*(lambda cc: (cc[0].create_transfer_from_wallet_txns,))(
    _ct_client(mut_transfer=lambda t: t.update(date="2026-10-06"))), [_wtc(_CT_OUT)],
    dry_run=False, job_path=os.path.join(_wt_tmp, "job_ct_v.json"))
chk("CT13: 振替日が明細日と違えば検証NG",
    r[0].get("verified") is False and "振替日 2026-10-06 が明細日 2026-10-05 と違う" in _o)
r, _o = _capn(*(lambda cc: (cc[0].create_transfer_from_wallet_txns,))(
    _ct_client(mut_transfer=lambda t: t["to_walletables"][0].update(description="担当A 立替精算"))),
    [_wtc(_CT_OUT)], dry_run=False, job_path=os.path.join(_wt_tmp, "job_ct_v2.json"))
chk("CT13: 振替先の摘要が送信と違えば（（API登録）が落ちた等）検証NG",
    r[0].get("verified") is False and "✗ 振替先の摘要が送信と違う" in _o)
r, _o = _capn(*(lambda cc: (cc[0].create_transfer_from_wallet_txns,))(
    _ct_client(mut_transfer=lambda t: (t.update(from_tag_ids=[]),
                                       [x.update(tag_ids=[]) for x in t["to_walletables"]]))),
    [_wtc(_CT_OUT)], dry_run=False, job_path=os.path.join(_wt_tmp, "job_ct_v3.json"))
chk("CT13: 振替にメモタグが無くても検証NGにしない（2026-11-24 実測＝タグは保存されない）",
    r[0].get("verified") is True and "API登録タグ" not in _o
    and "✓ 振替先の摘要 1行が送信どおり（末尾の（API登録）込み）" in _o)
_cv_c, _cv_st = _ct_client()
_ii = _wtc(_CT_OUT)
_ii["transfer_to_lines"][0]["amount"] = 890
_ii["charge_lines"] = [{"account_item_id": 600000001, "amount": 110, "line_type": "paid", "tax_code": 136}]
r, _o = _capn(_cv_c.create_transfer_from_wallet_txns, [_ii], dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ct_fee.json"))
chk("CT13: 手数料つきでも手数料行のタグは検証の条件にしない（未実測の案内だけ）",
    r[0].get("verified") is True and "手数料行（charge_lines）の計上先・tag_ids が保存されるかは未実測" in _o
    and _posts(_cv_c)[0]["body"]["charge_lines"][0]["tag_ids"] == [_WT_TAG])

# (CT14) 直前の再GETで状態が変わっていたら送らない
c, st = _ct_client()
st["txns"][2000000001]["status"] = 2
r, _ = _capn(c.create_transfer_from_wallet_txns, [_wtc(_CT_OUT)], dry_run=False,
             job_path=os.path.join(_wt_tmp, "job_ct_stale.json"))
chk("CT14: 送る直前に消込済みなら POST しない", not _posts(c) and r[0].get("success") is False)

# (CT15) エラー分岐（リトライしない）
_PT1 = ("POST", "/api/1/wallet_txns/2000000001/create_transfer")
_ct_two = [_wtc(_CT_OUT), _wtc(_CT_IN)]
c, st = _ct_client(errors={_PT1: (400, '{"status_code":400,"errors":[{"type":"validation",'
                                      '"messages":["締め済みの期間です"]}]}')})
r, _o = _capn(c.create_transfer_from_wallet_txns, _wtc(_ct_two), dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ct400.json"))
chk("CT15: 400 は本文を表示し、その明細は1回だけ送る（リトライしない）・次の item へ",
    r[0].get("success") is False and "締め済みの期間です" in _o and r[1].get("success") is True
    and len([x for x in _posts(c) if "2000000001" in x["path"]]) == 1)
c, st = _ct_client(errors={_PT1: (400, '{"status_code":400}')})
r, _o = _capn(c.create_transfer_from_wallet_txns, _wtc(_ct_two), dry_run=False, stop_on_error=True,
              job_path=os.path.join(_wt_tmp, "job_ct400s.json"))
chk("CT15: stop_on_error なら 400 で停止（2件目を送らない）", len(_posts(c)) == 1 and len(r) == 1)
c, st = _ct_client(errors={_PT1: (502, '{"status_code":502}')})
r, _o = _capn(c.create_transfer_from_wallet_txns, _wtc(_ct_two), dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ct502.json"))
chk("CT15: 5xx は全体停止（2件目を送らない・現在の明細 status を表示）",
    len(_posts(c)) == 1 and r[0].get("fatal") is True and "現在の明細 status=1" in _o)
c, st = _ct_client(errors={_PT1: (403, '{"code":"not_available_plan_limited_app"}')})
r, _o = _capn(c.create_transfer_from_wallet_txns, _wtc(_ct_two), dry_run=False,
              job_path=os.path.join(_wt_tmp, "job_ct403.json"))
chk("CT15: プラン限定は全体停止・Web UI 案内", len(_posts(c)) == 1 and r[0].get("fatal") is True
    and "Web UI" in _o)
_rc4 = json.load(open(os.path.join(_wt_tmp, "job_ct400.json") + ".result.json", encoding="utf-8"))
chk("CT15: 失敗も result.json に残す（posted・http_status）",
    _rc4["runs"][0]["items"][0]["http_status"] == 400 and _rc4["runs"][0]["items"][0]["posted"] is True)

# (CT16) CLI 登録・監査ログ要約
chk("CT16: op が _VALID_OPS にあり、job 直下キーに lot_id を受けない",
    "create_transfer_from_wallet_txns" in fc._VALID_OPS
    and "lot_id" not in fc._WT_JOB_KEYS["create_transfer_from_wallet_txns"]
    and not fc._lot_wanted("create_transfer_from_wallet_txns", {"items": [_CT_OUT]}))
c, st = _ct_client()
_rc = _cap(fc._exec_op, c, "create_transfer_from_wallet_txns",
           {"op": "create_transfer_from_wallet_txns", "company_id": _WT_CID, "items": [_wtc(_CT_OUT)],
            "lot_id": "L1"}, dry_run=True)[0]
chk("CT16: 綴り違い・未対応の job 直下キー（lot_id）は rc=2", _rc == 2 and not c.calls)
c, st = _ct_client()
_rc = _cap(fc._exec_op, c, "create_transfer_from_wallet_txns",
           {"op": "create_transfer_from_wallet_txns", "company_id": _WT_CID,
            "items": [_wtc(_CT_OUT)]}, dry_run=True)[0]
chk("CT16: _exec_op 経由の dry_run は rc=0・POST しない", _rc == 0 and not _posts(c))
_sm = fc._summarize_body(_dry[0]["body"])
chk("CT16: 監査ログ要約に振替元・振替先（口座・金額）が残る",
    _sm["transfer_from"] == ["bank_account", 7000001]
    and _sm["transfer_to"] == [["wallet", 7000002, 1000]])

fc._write_audit_log = _orig_audit_wt


# ══════════════════════════════════════════════════════════════
#  2026-10-27 バッチE（2026-10-27 の2件）
#   (LC)  load_context: ページング無しのマスタは1回GET・ありは安全弁つきページング
#   (DP)  deal の PUT 経路（patch_deals / shift_issue_date / edit_deal_details_bulk）の
#         *_code・GET 応答専用キーの除去と符号変換
#   (MJL) get_manual_journals の既定 limit=100・get_all 流のページング
#   (JV)  validate_before_post(kind="journal") の *_id / *_code 同時指定
#  ※ セクション3（FakeClient 差し替え）より前に置くこと（staticmethod が module global を参照）
# ══════════════════════════════════════════════════════════════
_e_sch_root = json.load(open(_SCHEMA, encoding="utf-8"))


def _e_get_params(path):
    """スキーマの GET parameters の name 集合（$ref は解決）"""
    out = set()
    for prm in (_e_sch_root["paths"][path]["get"].get("parameters") or []):
        if "$ref" in prm:
            node = _e_sch_root
            for part in prm["$ref"].lstrip("#/").split("/"):
                node = node[part]
            prm = node
        out.add(prm["name"])
    return out


# ── (LC) load_context ──
_LCM = _RealFreeeClient._LOAD_CONTEXT_MAP
chk("LC0: リソース表のページング有無がスキーマ（GET parameters の limit/offset）と一致",
    all((_LCM[n][3] is not None) == ({"limit", "offset"} <= _e_get_params(_LCM[n][0]))
        for n in _LCM))
chk("LC0: ページング無し＝account_items / walletables / sections / taxes / company_taxes・あり＝partners / items / tags",
    {n for n in _LCM if _LCM[n][3] is None}
    == {"account_items", "walletables", "sections", "taxes", "company_taxes"}
    and {n for n in _LCM if _LCM[n][3] is not None} == {"partners", "items", "tags"})


def _lc_same_handler(sizes):
    """offset を無視して毎回同じ全件を返す（ページング無しのエンドポイントの実挙動）"""
    keys = {"/api/1/account_items": "account_items", "/api/1/walletables": "walletables",
            "/api/1/sections": "sections", "/api/1/taxes/codes": "taxes",
            "/api/1/partners": "partners", "/api/1/items": "items", "/api/1/tags": "tags"}

    def h(m, p, q, b):
        k = keys.get(p)
        if m != "GET" or k is None:
            return {}
        n = sizes.get(k, 0)
        if k == "taxes":
            return {k: [{"code": 1000 + i, "name": f"t{i}", "name_ja": f"税{i}"} for i in range(n)]}
        return {k: [{"id": 5000 + i, "name": f"{k}{i}"} for i in range(n)]}
    return h


sc = StubClient(1000001)
sc._request_handler = _lc_same_handler({"account_items": 196, "walletables": 150,
                                        "sections": 130, "taxes": 120})
_lc, _o = _cap(sc.load_context, ["account_items", "walletables", "sections", "taxes"])
_lc_gets = {}
for _c in sc.calls:
    _lc_gets[_c["path"]] = _lc_gets.get(_c["path"], 0) + 1
chk("LC1: ページング無しは各1回だけ GET（同じ全件を返し続けても取り直さない）",
    _lc_gets == {"/api/1/account_items": 1, "/api/1/walletables": 1,
                 "/api/1/sections": 1, "/api/1/taxes/codes": 1})
chk("LC1: 件数は応答どおり（196/150/130/120）で重複なし",
    [len(_lc[k]) for k in ("account_items", "walletables", "sections", "taxes")]
    == [196, 150, 130, 120]
    and len({r["id"] for r in _lc["account_items"]}) == 196
    and len({r["code"] for r in _lc["taxes"]}) == 120)
chk("LC1: ページング無しの GET に limit/offset を付けない",
    all(not (_c["query"] or {}).keys() & {"limit", "offset"} for _c in sc.calls))
chk("LC1: ログに件数と GET 回数を出す", "account_items: 196件（GET 1回）" in _o)
chk("LC1: 戻り値の形は従来どおり（_by_name / _by_id）",
    _lc["account_items_by_name"]["account_items0"] == 5000
    and _lc["account_items_by_id"][5195]["name"] == "account_items195")

sc = StubClient(1000001)
sc._request_handler = _lc_same_handler({"partners": 100, "items": 250})
_lc, _o = _cap(sc.load_context, ["partners", "items"])
_lc_p = [_c for _c in sc.calls if _c["path"] == "/api/1/partners"]
_lc_i = [_c for _c in sc.calls if _c["path"] == "/api/1/items"]
chk("LC2: ページングありでも offset が効かず同じページが返れば2回目で打切り（安全弁）",
    len(_lc_p) == 2 and len(_lc["partners"]) == 100
    and len({r["id"] for r in _lc["partners"]}) == 100
    and "前ページと同じ先頭 id" in _o)
chk("LC2: limit を無視して250件を返し続ける応答でも2回目で打切り・重複を積まない（items）",
    len(_lc_i) == 2 and len(_lc["items"]) == 250
    and len({r["id"] for r in _lc["items"]}) == 250)


class _LcPager(StubClient):
    """offset/limit を正しく解釈するページャ（order=reverse で同じ集合を逆順に返す等も可）"""
    def __init__(self, total, mode="ok"):
        super().__init__(1000001)
        self.total, self.mode = total, mode

        def h(m, p, q, b):
            if m != "GET":
                return {}
            off, lim = (q or {}).get("offset", 0), (q or {}).get("limit", 100)
            if self.mode == "shuffle":   # 毎回同じ100件を順番だけ変えて返す（先頭idは毎回違う）
                rows = [{"id": 7000 + i} for i in range(100)]
                k = (off // lim) % 100
                return {"partners": rows[k:] + rows[:k]}
            return {"partners": [{"id": 7000 + i, "name": f"p{i}"}
                                 for i in range(off, min(off + lim, self.total))]}
        self._request_handler = h


for _tot, _exp_get in ((250, 3), (200, 3), (99, 1), (0, 1)):
    sc = _LcPager(_tot)
    _lc, _o = _cap(sc.load_context, ["partners"])
    _offs = [(_c["query"] or {}).get("offset") for _c in sc.calls]
    chk(f"LC3: 正常ページング {_tot}件 → GET {_exp_get}回・全件・重複なし（offset={_offs}）",
        len(sc.calls) == _exp_get and len(_lc["partners"]) == _tot
        and len({r["id"] for r in _lc["partners"]}) == _tot
        and all((_c["query"] or {}).get("limit") == 100 for _c in sc.calls))
sc = _LcPager(0, mode="shuffle")
_lc, _o = _cap(sc.load_context, ["partners"])
chk("LC4: 先頭idが変わっても新しい行が1件も無いページで打切り・重複を積まない",
    len(sc.calls) == 2 and len(_lc["partners"]) == 100 and "全件取得済み" in _o)

# ── (DP) deal の PUT 経路: *_code / GET 応答専用キーの除去・符号変換 ──
_dp_put_keys = set(_sch["dealUpdateParams"]["properties"]["details"]["items"]["properties"])
_dp_put_top = set(_sch["dealUpdateParams"]["properties"])
_dp_get_keys = set(_sch["deal"]["properties"]["details"]["items"]["properties"])
chk("DP0: スキーマ確認: dealUpdateParams.details に *_code は無い（tax_code 以外）",
    not any(k.endswith("_code") and k != "tax_code" for k in _dp_put_keys))
chk("DP0: _DEAL_DETAIL_PUT_ALLOWED = dealUpdateParams.details のキー全部",
    set(_RealFreeeClient._DEAL_DETAIL_PUT_ALLOWED) == _dp_put_keys)
chk("DP0: _DEAL_ID_CODE_PAIRS = deal（GET）.details の *_id / *_code ペア全部",
    set(_RealFreeeClient._DEAL_ID_CODE_PAIRS)
    == {(k, k[:-3] + "_code") for k in _dp_get_keys
        if k.endswith("_id") and k != "id" and k[:-3] + "_code" in _dp_get_keys})


def _dp_get_deal(dtype="expense", amount=10000):
    """GET /deals 応答の1件（entry_side＋正値・*_code・コード利用設定ありの事業所）"""
    return {
        "id": 4242, "company_id": 1000001, "type": dtype, "issue_date": "2026-04-15",
        "due_date": None, "amount": amount, "due_amount": amount, "status": "unsettled",
        "partner_id": 77, "partner_code": "P77", "ref_number": "R-1",
        "deal_origin_name": "API", "receipts": [{"id": 9001, "mime_type": "image/png"}],
        "payments": [], "renews": [], "accruals": [],
        "details": [
            {"id": 1, "entry_side": "debit" if dtype == "expense" else "credit",
             "account_item_id": 100, "account_item_code": "A100", "tax_code": 136,
             "amount": 11000, "vat": 1000, "item_id": 5, "item_code": "I5",
             "section_id": None, "section_code": None, "partner_id": 77, "partner_code": "P77",
             "tag_ids": [], "segment_1_tag_id": 8, "segment_1_tag_code": "G8",
             "segment_2_tag_id": None, "segment_2_tag_code": None,
             "segment_3_tag_id": None, "segment_3_tag_code": None, "description": "本体"},
            {"id": 2, "entry_side": "credit" if dtype == "expense" else "debit",
             "account_item_id": 200, "account_item_code": "A200", "tax_code": 2,
             "amount": 1000, "vat": 0, "item_id": None, "item_code": None,
             "section_id": 3, "section_code": "S3", "partner_id": None, "partner_code": None,
             "tag_ids": [], "segment_1_tag_id": None, "segment_1_tag_code": None,
             "segment_2_tag_id": None, "segment_2_tag_code": None,
             "segment_3_tag_id": None, "segment_3_tag_code": None, "description": None},
        ],
    }


def _dp_client(deal):
    c = StubClient(1000001)

    def h(m, p, q, b):
        if m == "GET" and p == "/api/1/deals":
            return {"deals": [deal]}
        if m == "GET" and p.startswith("/api/1/deals/"):
            return {"deal": deal}
        if m == "PUT":
            return {"deal": {"id": deal["id"], "issue_date": b.get("issue_date"),
                             "amount": deal["amount"]}}
        return {}
    c._request_handler = h
    return c


def _dp_put_body(c):
    _p = [x for x in c.calls if x["method"] == "PUT"]
    return _p[0]["body"] if len(_p) == 1 else None


def _dp_no_code(details):
    return all(not any(k.endswith("_code") and k != "tax_code" for k in d) for d in details)


for _lbl, _run in (
        ("patch_deals", lambda c: c.patch_deals(mutator_fn=lambda d: {"issue_date": "2026-03-31"})),
        ("shift_issue_date", lambda c: c.shift_issue_date(date_fn=lambda d: "2026-03-31"))):
    _dd = _dp_get_deal()
    _src_copy = json.loads(json.dumps(_dd))
    c = _dp_client(_dd)
    r, _o = _cap(_run, c)
    _b = _dp_put_body(c)
    _d = (_b or {}).get("details") or []
    chk(f"DP1: {_lbl} の PUT 明細に *_code・entry_side が残らない",
        _b is not None and len(_d) == 2 and _dp_no_code(_d)
        and all("entry_side" not in x for x in _d))
    chk(f"DP1: {_lbl} の PUT 明細のキーは dealUpdateParams.details の範囲内",
        all(set(x) <= _dp_put_keys for x in _d))
    chk(f"DP1: {_lbl} の PUT トップレベルも dealUpdateParams の範囲内（partner_code 等なし）",
        _b is not None and set(_b) <= _dp_put_top and "partner_code" not in _b)
    chk(f"DP2: {_lbl} は *_id を残す（科目・品目・取引先・部門・セグメント）",
        _d[0].get("account_item_id") == 100 and _d[0].get("item_id") == 5
        and _d[0].get("partner_id") == 77 and _d[0].get("segment_1_tag_id") == 8
        and _d[1].get("account_item_id") == 200 and _d[1].get("section_id") == 3)
    chk(f"DP3: {_lbl} は貸方行を負値に変換（+11,000 / −1,000・Σ=deal.amount 10,000）",
        [x.get("amount") for x in _d] == [11000, -1000]
        and sum(x["amount"] for x in _d) == _dd["amount"])
    chk(f"DP3: {_lbl} の vat: 通常行は維持・負値行と vat=0 行は送らない（自動計算）",
        _d[0].get("vat") == 1000 and "vat" not in _d[1])
    chk(f"DP3: {_lbl} は detail-id を保持（in-place 更新の意味論は不変）",
        [x.get("id") for x in _d] == [1, 2])
    # ※ スリムな mutator（patch_deals の {"issue_date": …}）は ref_number を送らない＝従来どおり
    #    （自動継承は type/issue_date/partner_id/details のみ。shift_issue_date は deal 全体を渡す）
    chk(f"DP3: {_lbl} は issue_date を反映・証憑を継承・partner_id を継承",
        _b.get("issue_date") == "2026-03-31" and _b.get("receipt_ids") == [9001]
        and _b.get("partner_id") == 77
        and _b.get("ref_number") == ("R-1" if _lbl == "shift_issue_date" else None))
    chk(f"DP3: {_lbl} は呼び出し元（GET 応答）を書き換えない", _dd == _src_copy)

_dd = _dp_get_deal(dtype="income")
c = _dp_client(_dd)
_cap(c.shift_issue_date, date_fn=lambda d: "2026-03-31")
_d = (_dp_put_body(c) or {}).get("details") or []
chk("DP4: income deal は借方（debit）行を負値に変換",
    [x.get("amount") for x in _d] == [11000, -1000] and _dp_no_code(_d))

_dd = _dp_get_deal()
_signed = [dict(_dd["details"][0], amount=11000), dict(_dd["details"][1], amount=-1000)]
for _x in _signed:
    _x.pop("entry_side")
c = _dp_client(_dd)
_cap(c.patch_deals, mutator_fn=lambda d: {"details": _signed})
_d = (_dp_put_body(c) or {}).get("details") or []
chk("DP5: mutator が符号付き（entry_side なし）で渡した明細は金額をそのまま（二重変換しない）",
    [x.get("amount") for x in _d] == [11000, -1000] and _dp_no_code(_d))
_dd = _dp_get_deal()
_neg_get = [dict(_dd["details"][0]), dict(_dd["details"][1], amount=-1000)]
c = _dp_client(_dd)
_cap(c.patch_deals, mutator_fn=lambda d: {"details": _neg_get})
_d = (_dp_put_body(c) or {}).get("details") or []
chk("DP5: entry_side＝credit で既に負値の行も負値のまま（−abs＝二重に反転しない）",
    [x.get("amount") for x in _d] == [11000, -1000])

_dd = _dp_get_deal(amount=99999)
c = _dp_client(_dd)
r, _o = _cap(c.shift_issue_date, date_fn=lambda d: "2026-03-31")
chk("DP6: 明細が GET のままで符号変換後Σ≠deal.amount なら PUT しない（success=False）",
    _dp_put_body(c) is None and r[0].get("success") is False
    and _has(r[0].get("errors") or [], "符号変換後Σ(10,000)", "deal.amount(99,999)"))

_dd = _dp_get_deal()
_code_only = [dict(_dd["details"][0]), dict(_dd["details"][1])]
_code_only[1] = {k: v for k, v in _code_only[1].items() if k != "account_item_id"}
_code_only[1]["account_item_code"] = "A999"
c = _dp_client(_dd)
r, _o = _cap(c.patch_deals, mutator_fn=lambda d: {"details": _code_only}, dry_run=True)
chk("DP7: コードだけの指定（account_item_id なし）は error・dry_run でも success=False・PUT しない",
    _dp_put_body(c) is None and r[0].get("success") is False
    and _has(r[0].get("errors") or [], "details[1]", "account_item_code", "account_item_id で指定"))

_dd = _dp_get_deal()
c = _dp_client(_dd)
r, _o = _cap(c.shift_issue_date, date_fn=lambda d: "2026-03-31", dry_run=True)
chk("DP8: dry_run の「変更」は issue_date だけ（明細の整形・証憑継承を変更と表示しない）",
    r[0].get("dry_run") is True and r[0].get("changes") == {"issue_date": "2026-03-31"}
    and _dp_put_body(c) is None)

_dd = _dp_get_deal()
_tx = [dict(_dd["details"][0], tax_code=21), dict(_dd["details"][1])]
c = _dp_client(_dd)
_cap(c.patch_deals, mutator_fn=lambda d: {"details": _tx})
_d = (_dp_put_body(c) or {}).get("details") or []
chk("DP9: GET 形式のまま tax_code を変えた行は vat を送らない（旧 vat は誤額）",
    _d and _d[0].get("tax_code") == 21 and "vat" not in _d[0])

_dd = _dp_get_deal()
_san, _errs = _RealFreeeClient._deal_details_for_put(
    _dd["details"], "expense", orig_details=_dd["details"], get_form=True)
_tr = _RealFreeeClient._transform_details_inplace(_dd, {})
chk("DP10: GET 形式の整形結果は bulk_update_deals の変換（_transform_details_inplace）と一致",
    not _errs and not _tr["errors"]
    and _RealFreeeClient._strip_none(_san) == _RealFreeeClient._strip_none(_tr["details"]))

# edit_deal_details_bulk: 利用者の符号付き明細に *_code・名前などが混ざっていても落とす
_dd = _dp_get_deal()
_ed_details = [
    {"account_item_id": 100, "account_item_code": "A100", "tax_code": 136, "amount": 11000,
     "item_id": 5, "item_code": "I5", "section_id": 3, "section_code": "S3",
     "entry_side": "debit", "partner_name": "x", "segment_1_tag_id": 8,
     "segment_1_tag_code": "G8"},
    {"account_item_id": 200, "account_item_code": "A200", "tax_code": 2, "amount": -1000,
     "entry_side": "credit", "vat": 0},
]
c = _dp_client(_dd)
r, _o = _cap(c.edit_deal_details_bulk, [{"deal_id": 4242, "details": _ed_details}])
_b = _dp_put_body(c)
_d = (_b or {}).get("details") or []
chk("DP11: edit_deal_details_bulk の PUT 明細に *_code・entry_side・名前が残らない",
    _b is not None and len(_d) == 2 and _dp_no_code(_d)
    and all(set(x) <= _dp_put_keys for x in _d))
chk("DP11: edit_deal_details_bulk は金額・vat に触らない（利用者の符号付き＝二重変換しない）",
    [x.get("amount") for x in _d] == [11000, -1000] and _d[1].get("vat") == 0
    and _d[0].get("account_item_id") == 100 and _d[0].get("section_id") == 3)
chk("DP11: edit_deal_details_bulk は既定どおり stale な detail-id を落とし API登録タグを付ける",
    all("id" not in x for x in _d) and all(5000101 in x.get("tag_ids", []) for x in _d))
c = _dp_client(_dd)
r, _o = _cap(c.edit_deal_details_bulk, [{"deal_id": 4242, "details": [
    {"account_item_id": 100, "tax_code": 136, "amount": 11000},
    {"account_item_code": "A200", "tax_code": 2, "amount": -1000}]}])
chk("DP12: edit_deal_details_bulk のコードだけの指定は error・PUT しない",
    _dp_put_body(c) is None and r[0].get("success") is False
    and _has(r[0].get("errors") or [], "account_item_code", "dealUpdateParams"))
c = _dp_client(_dd)
r, _o = _cap(c.edit_deal_details_bulk, [{"deal_id": 4242, "details": [
    {"account_item_id": 100, "tax_code": 136, "amount": 11000, "entry_side": "debit"},
    {"account_item_id": 200, "tax_code": 2, "amount": 1000, "entry_side": "credit"}]}])
chk("DP13: edit_deal_details_bulk の entry_side='credit'＋正値は従来どおり validate が止める"
    "（整形を validate の後に置いたので検出が消えない）",
    _dp_put_body(c) is None and r[0].get("success") is False
    and _has(r[0].get("errors") or [], "entry_side='credit' は無視されます"))

# ── (MJL) get_manual_journals: 既定 limit=100・get_all 流ページング ──
_pgm = PagerStub("manual_journals", 250)
_gotm = _pgm.get_manual_journals(start_issue_date="2026-04-01")
chk("MJL1: 既定の1ページは100件（offset 0→100→200 で全250件）",
    _pgm.seen_offsets == [0, 100, 200] and len(_gotm) == 250
    and [m["id"] for m in _gotm] == list(range(250)))
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"manual_journals": []}
sc.get_manual_journals(start_issue_date="2026-04-01", end_issue_date="2026-04-30")
chk("MJL2: クエリは limit=100・offset=0＋絞込（従来のパラメータは不変）",
    sc.calls[0]["query"] == {"limit": 100, "offset": 0, "start_issue_date": "2026-04-01",
                             "end_issue_date": "2026-04-30"})
_pgm = PagerStub("manual_journals", 30)
_gotm = _pgm.get_manual_journals(limit=10, offset=5)
chk("MJL3: limit / offset の明示は従来どおり（1ページ件数・開始位置）",
    _pgm.seen_offsets == [5, 15, 25] and [m["id"] for m in _gotm] == list(range(5, 30)))
try:
    PagerStub("manual_journals", 1).get_manual_journals(limit=501)
    chk("MJL4: limit>500（OpenAPI 最大）は ValueError（丸められて1ページで打切りになるため）", False)
except ValueError:
    chk("MJL4: limit>500（OpenAPI 最大）は ValueError（丸められて1ページで打切りになるため）", True)

# ── (JV) validate_before_post(kind="journal"): *_id と *_code の同時指定 ──
_jv = StubClient(1000001)
for _idk, _ck in _RealFreeeClient._MJ_ID_CODE_PAIRS:
    _body = json.loads(json.dumps(_mj_item))
    _body["details"][1][_idk] = 1
    _body["details"][1][_ck] = "C1"
    chk(f"JV1: journal の {_idk} と {_ck} の同時指定は error",
        _has(_jv.validate_before_post(_body, kind="journal"), "details[1]", _idk, _ck, "同時指定"))
_body = json.loads(json.dumps(_mj_item))
_body["details"][0].pop("account_item_id")
_body["details"][0]["account_item_code"] = "A1"
_body["details"][1]["item_code"] = "I1"
chk("JV2: コードだけ・IDだけの指定は error にしない（正規の使い方）",
    _jv.validate_before_post(_body, kind="journal") == [])
_body = json.loads(json.dumps(_mj_item))
_body["details"][0]["account_item_code"] = "A1"
sc = StubClient(1000001)
r, _o = _cap(sc.bulk_create_journals, [_body], dry_run=True)
chk("JV3: bulk_create_journals（新規）は dry_run で止まる・POST しない",
    r[0].get("success") is False and not [x for x in sc.calls if x["method"] == "POST"]
    and _has(r[0].get("errors") or [], "account_item_id と account_item_code"))
sc = StubClient(1000001)
sc._request_handler = make_seq_handler([mj_existing, mj_after])
r, _o = _cap(sc.edit_manual_journal_details_bulk, [{"manual_journal_id": 50, "details": [
    dict(_mj_item["details"][0], amount=1500, account_item_code="A1"),
    dict(_mj_item["details"][1], amount=1500, partner_id=3, partner_code="P3")]}],
    dry_run=True)
chk("JV4: 更新経路（edit_manual_journal_details）は従来どおり ID を採用してコードを落とす＝error にしない",
    r[0].get("dry_run") is True and r[0].get("success") is None)


# ══════════════════════════════════════════════════════════════
#  2026-11-12 バッチF（改修4件）
#   (F1) bulk_create_journals: 同日2本目以降のロットIDに36進連番・同一ジョブ内の日付×管理番号の重複・
#        手書き ref の既存衝突（dry_run の GET）・find_lot が連番つきも拾う
#   (F2) 税区分の実在確認の母集合＝事業所別 taxes/companies/{company_id}（20 不課税）
#   (F3) no_api_tag（既存の編集系だけ API登録タグを付けない）
#   (F4) bulk_create_user_matchers の同一ジョブ内重複＝description×entry_side×walletable
#  ※ セクション3（FakeClient 差し替え）より前に置くこと（staticmethod が module global を参照）
# ══════════════════════════════════════════════════════════════
# (F1) 連番ヘルパ
chk("F1: _lot_seq_suffix は 0→''・1→'01'・35→'0z'・36→'10'・1295→'zz'",
    [fc._lot_seq_suffix(n) for n in (0, 1, 35, 36, 1295)] == ["", "01", "0z", "10", "zz"])
try:
    fc._lot_seq_suffix(1296)
    chk("F1: _lot_seq_suffix(1296) は ValueError", False)
except ValueError:
    chk("F1: _lot_seq_suffix(1296) は ValueError", True)
chk("F1: 連番つきロットIDは20文字ちょうど（ref_number の上限内）",
    len(_LOT + fc._lot_seq_suffix(1295)) == 20)
chk("F1: _lot_ref_matches はロットID・ロットID＋連番だけ真（別ロット・手書き・'00'・3文字は偽）",
    fc._lot_ref_matches(_LOT, _LOT) and fc._lot_ref_matches(_LOT + "01", _LOT)
    and fc._lot_ref_matches(_LOT + "zz", _LOT)
    and not fc._lot_ref_matches(_LOT + "00", _LOT)
    and not fc._lot_ref_matches(_LOT + "X", _LOT)
    and not fc._lot_ref_matches(_LOT + "ZZ", _LOT)
    and not fc._lot_ref_matches(_LOT + "011", _LOT)
    and not fc._lot_ref_matches("L20261027-abcd1235", _LOT)
    and not fc._lot_ref_matches(None, _LOT))


def _f1_mj(date, ref=None):
    it = json.loads(json.dumps(_mj_item))
    it["issue_date"] = date
    if ref is not None:
        it["ref_number"] = ref
    return it


# (F1) 本実行: 同日2本・別日1本・同日3本目 → 1本目はロットID・2本目以降は連番。別日は 00 から数え直し
_audit_captured = []
fc._write_audit_log = lambda rec: _audit_captured.append(rec)
try:
    sc = StubClient(1000001)
    _f1_ids = iter(range(8001, 8100))
    sc._request_handler = lambda m, p, q, b: ({"manual_journal": {"id": next(_f1_ids),
                                                                  "issue_date": b["issue_date"]}}
                                              if m == "POST" else {"manual_journals": []})
    _src = [_f1_mj("2026-07-31"), _f1_mj("2026-07-31"), _f1_mj("2026-08-31"),
            _f1_mj("2026-07-31"), _f1_mj("2026-08-31", ref="決算-01")]
    _src_before = json.loads(json.dumps(_src))
    r, _o = _cap(sc.bulk_create_journals, _src, dry_run=False, lot_id=_LOT, job_path="/tmp/j.json")
    _posts = [c["body"] for c in sc.calls if c["method"] == "POST"]
    chk("F1: 同日1本目はロットIDそのまま・2本目 01・3本目 02・別日は数え直し・手書きは上書きしない",
        [p.get("ref_number") for p in _posts]
        == [_LOT, _LOT + "01", _LOT, _LOT + "02", "決算-01"])
    chk("F1: 日付×管理番号が全件で一意（本実行で400にならない）",
        len({(p["issue_date"], p["ref_number"]) for p in _posts}) == len(_posts))
    chk("F1: 本実行は既存衝突の GET をしない（dry_run だけ）",
        not [c for c in sc.calls if c["method"] == "GET"])
    chk("F1: 呼び出し元 items を汚さない", _src == _src_before)
    chk("F1: 監査ログのロット行は1行・5件（連番つきも同じロット）",
        len(_audit_captured) == 1 and _audit_captured[0]["count"] == 5
        and _audit_captured[0]["lot_id"] == _LOT)
finally:
    fc._write_audit_log = _orig_audit

# (F1) dry_run: 付与後の ref_number を表示・deal は連番を付けない
sc = StubClient(1000001)
r, _o = _cap(sc.bulk_create_journals, [_f1_mj("2026-07-31"), _f1_mj("2026-07-31")],
             dry_run=True, lot_id=_LOT)
chk("F1: dry_run に付与後の ref_number（同日2本目は連番つき）が出る",
    f"DRY-RUN journal 2026-07-31 amount=2,000 ref_number={_LOT}\n" in _o
    and f"ref_number={_LOT}01" in _o and all(x.get("dry_run") for x in r))
sc = StubClient(1000001)
_f1d = {"type": "expense", "issue_date": "2026-07-31",
        "details": [{"account_item_id": 1, "amount": 100, "tax_code": 2}]}
# 本実行（dry_run=False）は bulk_lot 行を監査ログへ書く → ここも差し替えの内側で動かす
# （2026-11-12〜11-16 は差し替えの外にあり、テスト1回ごとに本番 logs/audit_*.jsonl へ
#   lot=L20261027-abcd1234・ids=[null,null] の偽ロット行が1行ずつ書かれていた）
_audit_captured = []
fc._write_audit_log = lambda rec: _audit_captured.append(rec)
try:
    r, _o = _cap(sc.bulk_create_deals, [dict(_f1d), dict(_f1d)], dry_run=False, lot_id=_LOT)
finally:
    fc._write_audit_log = _orig_audit
chk("F1: deal は同日でも連番を付けない（管理番号に日付×番号の一意制約なし）",
    [c["body"].get("ref_number") for c in sc.calls if c["method"] == "POST"] == [_LOT, _LOT])
chk("F1: deal の本実行のロット行は差し替え先に1行だけ（本番の監査ログへ書かない）",
    len(_audit_captured) == 1 and _audit_captured[0]["lot_id"] == _LOT
    and _audit_captured[0]["kind"] == "deal")

# (F1) 同一ジョブ内の手書き ref 重複・手書きとロットID（連番）の衝突は ✗（両方とも POST しない分）
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"manual_journals": []}
r, _o = _cap(sc.bulk_create_journals,
             [_f1mj for _f1mj in (_f1_mj("2026-07-31", "X-1"), _f1_mj("2026-07-31", "X-1"),
                                  _f1_mj("2026-08-31", "X-1"))], dry_run=True, lot_id=_LOT)
chk("F1: 同日×同じ手書き ref の2本目は ✗（初出の番号を示す）・別日の同 ref は通る",
    r[0].get("dry_run") is True and r[1].get("success") is False
    and _has(r[1].get("errors") or [], "2026-07-31", "X-1", "[1] と重複")
    and r[2].get("dry_run") is True)
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: {"manual_journals": []}
r, _o = _cap(sc.bulk_create_journals, [_f1_mj("2026-07-31"), _f1_mj("2026-07-31", _LOT)],
             dry_run=True, lot_id=_LOT)
chk("F1: 手書き ref がロットIDと同じ日×番号でも ✗",
    r[0].get("dry_run") is True and r[1].get("success") is False
    and _has(r[1].get("errors") or [], "重複"))

# (F1) 手書き ref の既存衝突（dry_run の GET・日付と ref_number で絞り完全一致だけ採る）
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: ({"manual_journals": [
    {"id": 555, "issue_date": "2026-07-31", "ref_number": "X-1"},
    {"id": 556, "issue_date": "2026-07-31", "ref_number": "X-10"}]}
    if m == "GET" and p == "/api/1/manual_journals" else {})
r, _o = _cap(sc.bulk_create_journals, [_f1_mj("2026-07-31", "X-1"), _f1_mj("2026-07-31", "X-10"),
                                       _f1_mj("2026-07-31")], dry_run=True, lot_id=_LOT)
_f1q = [c["query"] for c in sc.calls if c["method"] == "GET"]
chk("F1: 手書き ref が freee の同日伝票と同じなら ✗（id を示す）",
    r[0].get("success") is False and _has(r[0].get("errors") or [], "既にある", "id=[555]")
    and r[1].get("success") is False and _has(r[1].get("errors") or [], "id=[556]"))
chk("F1: 既存確認の GET は手書き ref の item だけ・その日と ref_number で絞る",
    len(_f1q) == 2 and _f1q[0].get("start_issue_date") == "2026-07-31"
    and _f1q[0].get("end_issue_date") == "2026-07-31" and _f1q[0].get("ref_number") == "X-1"
    and r[2].get("dry_run") is True)
sc = StubClient(1000001)
sc._request_handler = lambda m, p, q, b: ({"manual_journals": [
    {"id": 556, "issue_date": "2026-07-31", "ref_number": "X-10"}]}
    if m == "GET" and p == "/api/1/manual_journals" else {})
r, _o = _cap(sc.bulk_create_journals, [_f1_mj("2026-07-31", "X-1")], dry_run=True)
chk("F1: 前方一致で別番号（X-10）が返っても ✗ にしない（完全一致だけ）・lot_id 無しでも見る",
    r[0].get("dry_run") is True)
sc = StubClient(1000001)
sc._request_handler = _raise_get
r, _o = _cap(sc.bulk_create_journals, [_f1_mj("2026-07-31", "X-1")], dry_run=True)
chk("F1: 既存確認の GET 失敗は警告だけ（✗ にしない）",
    r[0].get("dry_run") is True and "既存振替伝票の管理番号確認に失敗" in _o)

# (F1) find_lot は連番つきも同じロットとして拾う（別ロット・手書きは拾わない）
sc = StubClient(1000001)
sc._request_handler = _mj_list_handler(
    [_mk_mj(1, _LOT), _mk_mj(2, _LOT + "01"), _mk_mj(3, _LOT + "0z"), _mk_mj(4, _LOT + "X"),
     _mk_mj(5, _LOT + "011")], [])
r, _o = _cap(sc.find_lot, _LOT, "journal")
chk("F1: find_lot(journal) はロットID＋連番2文字も拾う（1回の GET）",
    r[0]["method"] == "ref_number" and r[0]["ids"] == [1, 2, 3] and len(sc.calls) == 1)

# (F2) 税区分の実在確認＝事業所別 taxes/companies
_e, _r0, _o = _cd_errs(lambda i: i["deal_lines"][0].update(tax_code=20))
chk("F2: create_deal の tax_code=20（不課税・taxes/codes に無い）は ✗ にならない",
    _r0.get("dry_run") is True and not _has(_e, "税区分一覧に無い") and "tax20「不課税」" in _o)
_e, _r0, _o = _cd_errs(lambda i: i["deal_lines"][0].update(tax_code=1))
chk("F2: available=false（使用しない設定）は警告だけ（✗ にしない）",
    _r0.get("dry_run") is True
    and any("使用しない設定" in w for w in (_r0.get("warns") or [])))
chk("F2: 事業所別に無いコードは従来どおり ✗（文言に taxes/companies）",
    _has(_cd_errs(lambda i: i["deal_lines"][0].update(tax_code=777))[0],
         "tax_code=777", "税区分一覧に無い", "taxes/companies"))
c, st = _wt2_client()
_capn(c.create_deal_from_wallet_txns, [_wtc(_CD_I1)], dry_run=True)
chk("F2: create_deal は taxes/codes と taxes/companies/{company_id} を1回ずつ GET",
    len([x for x in c.calls if x["path"] == "/api/1/taxes/codes"]) == 1
    and len([x for x in c.calls if x["path"] == f"/api/1/taxes/companies/{_WT_CID}"]) == 1)
_ii = _wtc(_CD_I1)
_ii["deal_lines"][0]["tax_code"] = 777
c, st = _wt2_client(errors={("GET", f"/api/1/taxes/companies/{_WT_CID}"): (500, "{}")})
r, _o = _capn(c.create_deal_from_wallet_txns, [_ii], dry_run=True)
chk("F2: 事業所別が取れなければ実在確認をしない（共通マスタで代用して 20 を誤 ✗ にしない）",
    r[0].get("dry_run") is True and not _has(r[0].get("errors") or [], "税区分一覧に無い"))
_e, _r0 = _adj_errs(lambda a: a["deal_lines"][0].update(tax_code=20))
chk("F2: reconcile の adjustment_deal も tax_code=20 は ✗ にならない",
    _r0.get("dry_run") is True and not _has(_e, "税区分一覧に無い"))
chk("F2: reconcile の adjustment_deal も事業所別に無いコードは ✗",
    _has(_adj_errs(lambda a: a["deal_lines"][0].update(tax_code=777))[0], "税区分一覧に無い"))
c, st = _wt_client()
r, _o = _capn(c.reconcile_wallet_txns, [_wtc(_WT_I3)], dry_run=True)
chk("F2: 差額なしの消込は税区分（共通・事業所別とも）を読まない",
    not [x for x in c.calls if x["path"].startswith("/api/1/taxes/")])
sc = StubClient(1000003)
sc._request_handler = lambda m, p, q, b: ({"taxes": [
    {"code": 20, "name": "without_tax", "name_ja": "不課税", "display_category": None,
     "available": True}]} if p == "/api/1/taxes/companies/1000003" else {})
_lc, _o = _cap(sc.load_context, ["company_taxes"])
chk("F2: load_context(['company_taxes']) は path の {company_id} を展開して1回 GET",
    [x["path"] for x in sc.calls] == ["/api/1/taxes/companies/1000003"]
    and [t["code"] for t in _lc["company_taxes"]] == [20])
chk("F2: company_taxes を読んでも経過措置の表は上書きしない（taxes のときだけ）",
    "経過措置の税区分" not in _o)

# (F3) no_api_tag: _inject_api_tag が素通し・既存 tag_ids はそのまま再送
sc = StubClient(1000001)
sc.no_api_tag = True
_src = [{"amount": 1, "tag_ids": [5]}, {"amount": 2}]
_out = sc._inject_api_tag(_src)
chk("F3: no_api_tag=True の _inject_api_tag はタグを足さずコピーを返す",
    _out == [{"amount": 1, "tag_ids": [5]}, {"amount": 2}] and _out[0] is not _src[0]
    and not sc.calls)
chk("F3: 既定（no_api_tag 未設定）は従来どおり付く",
    StubClient(1000001)._inject_api_tag([{"amount": 1}])[0]["tag_ids"] == [5000101])
sc = StubClient(1000001)
sc.no_api_tag = True
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r, _o = _cap(sc.bulk_update_deals, [{"deal_id": 4001, "due_date": "2026-07-31"}])
put_bu = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("F3: bulk_update_deals × no_api_tag は既存 tag_ids をそのまま再送（タグが増えない）",
    put_bu["details"][0]["tag_ids"] == [5] and "tag_ids" not in put_bu["details"][1]
    and r[0].get("success") is True)
sc = StubClient(1000001)
sc._request_handler = make_deal_seq_handler([bu_existing, bu_after], bu_after)
r, _o = _cap(sc.bulk_update_deals, [{"deal_id": 4001, "due_date": "2026-07-31"}])
put_bu = next(c for c in sc.calls if c["method"] == "PUT")["body"]
chk("F3: 既定の bulk_update_deals は従来どおり API登録タグを付ける",
    put_bu["details"][0]["tag_ids"] == [5, 5000101]
    and put_bu["details"][1]["tag_ids"] == [5000101])

# (F4) 同一ジョブ内重複＝description×entry_side_str×walletable が全部同じとき
chk("F4: _um_dup_item_indexes は3つ全部同じときだけ（entry_side 違い・口座違いは別ルール）",
    _RealFreeeClient._um_dup_item_indexes([
        {"description": "カード", "entry_side_str": "income", "walletable": "現金"},
        {"description": "カード", "entry_side_str": "expense", "walletable": "現金"},
        {"description": "カード", "entry_side_str": "income", "walletable": "信組"},
        {"description": "カード", "entry_side_str": "income", "walletable": "現金"}])
    == {("カード", "income", "現金"): [1, 4]})
chk("F4: walletable 未指定同士は同じ口座として比べる・NFC 差も同一視",
    list(_RealFreeeClient._um_dup_item_indexes([
        {"description": "ガス代", "entry_side_str": "expense"},
        {"description": unicodedata.normalize("NFD", "ガス代"), "entry_side_str": "expense",
         "walletable": ""}]).values()) == [[1, 2]])
sc = StubClient(1000001)
sc._request_handler, _ = make_um_handler(UM_ROWS)
r, _o = _cap(sc.bulk_create_user_matchers,
             [{**UM_VALID_BODY, "description": "ｶｰﾄﾞ", "entry_side_str": "income"},
              {**UM_VALID_BODY, "description": "ｶｰﾄﾞ", "entry_side_str": "expense"}], dry_run=True)
chk("F4: 同じ description で入金・出金の2本は同一ジョブ内重複の警告を出さない",
    [x.get("dup_job_indexes") for x in r] == [[], []] and "description重複(同一ジョブ内)" not in _o)


# ── 3. FreeeClient を Fake に差し替えてゲート検証 ──
class FakeClient:
    last = {}

    def __init__(self, company_id):
        self.company_id = company_id

    def get(self, path, query=None):
        return {"company": {"display_name": "テスト法人"}}

    # ── bulk_create 系 ──
    # lot_id / job_path は 2026-07-29 のロットID対応で追加された引数
    # allow_bank_payments は 2026-07-31 の opt-in 対応で追加（deals のみ）
    # allow_exempt_mismatch は 2026-10-27 の経過措置（控NN）opt-in で追加（deals/journals/編集系/UM）
    def bulk_create_deals(self, items, dry_run=False, validate=True, stop_on_error=False,
                          lot_id=None, job_path=None, allow_bank_payments=False,
                          allow_exempt_mismatch=False):
        FakeClient.last = {"op": "bulk_create_deals", "dry_run": dry_run, "n": len(items),
                           "lot_id": lot_id, "job_path": job_path,
                           "allow_bank_payments": allow_bank_payments,
                           "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] bulk_create_deals dry_run={dry_run} n={len(items)} lot_id={lot_id} "
              f"allow_bank_payments={allow_bank_payments}")
        return [{"index": i, "success": None if dry_run else True} for i in range(len(items))]

    def bulk_create_journals(self, items, dry_run=False, validate=True, stop_on_error=False,
                             lot_id=None, job_path=None, allow_exempt_mismatch=False):
        FakeClient.last = {"op": "bulk_create_journals", "dry_run": dry_run, "n": len(items),
                           "lot_id": lot_id, "job_path": job_path,
                           "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] bulk_create_journals dry_run={dry_run} n={len(items)} lot_id={lot_id}")
        return [{"index": i, "success": None if dry_run else True} for i in range(len(items))]

    def bulk_create_wallet_txns(self, items, dry_run=False, validate=True, stop_on_error=False,
                                lot_id=None, job_path=None):
        FakeClient.last = {"op": "bulk_create_wallet_txns", "dry_run": dry_run, "n": len(items),
                           "lot_id": lot_id, "job_path": job_path,
                           "company_id": self.company_id}
        print(f"  [FAKE] bulk_create_wallet_txns dry_run={dry_run} n={len(items)} lot_id={lot_id}")
        return [{"index": i, "success": None if dry_run else True} for i in range(len(items))]

    def bulk_create_transfers(self, items, dry_run=False, validate=True, stop_on_error=False,
                              lot_id=None, job_path=None):
        FakeClient.last = {"op": "bulk_create_transfers", "dry_run": dry_run, "n": len(items),
                           "lot_id": lot_id, "job_path": job_path,
                           "company_id": self.company_id}
        print(f"  [FAKE] bulk_create_transfers dry_run={dry_run} n={len(items)} lot_id={lot_id}")
        return [{"index": i, "success": None if dry_run else True} for i in range(len(items))]

    # force_create は 2026-09-23 の類似名(包含関係)ガード対応で追加
    def bulk_create_masters(self, kind, items, dry_run=False, stop_on_error=False,
                            skip_existing=True, force_create=False):
        FakeClient.last = {"op": "bulk_create_masters", "dry_run": dry_run, "n": len(items),
                           "kind": kind, "skip_existing": skip_existing,
                           "force_create": force_create,
                           "company_id": self.company_id}
        print(f"  [FAKE] bulk_create_masters kind={kind} dry_run={dry_run} n={len(items)}")
        return [{"index": i, "success": None if dry_run else True} for i in range(len(items))]

    # ── 編集系 ──
    # keep_detail_ids は本体側に既にある引数（stub が追随できていなかったので同期）
    def edit_deal_details_bulk(self, items, dry_run=False, validate=True, stop_on_error=False,
                               keep_detail_ids=False, allow_exempt_mismatch=False):
        FakeClient.last = {"op": "edit_deal_details", "dry_run": dry_run, "n": len(items),
                           "keep_detail_ids": keep_detail_ids,
                           "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] edit_deal_details_bulk dry_run={dry_run} n={len(items)}")
        return [{"deal_id": it.get("deal_id"), "success": None if dry_run else True}
                for it in items]

    def edit_deal_details_inplace_bulk(self, items, dry_run=False, validate=True,
                                       stop_on_error=False, allow_exempt_mismatch=False):
        FakeClient.last = {"op": "edit_deal_details_inplace", "dry_run": dry_run,
                           "n": len(items), "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] edit_deal_details_inplace_bulk dry_run={dry_run} n={len(items)}")
        return [{"deal_id": it.get("deal_id"), "success": None if dry_run else True}
                for it in items]

    # 2026-07-31 追加: dealヘッダ項目のみの部分更新
    def bulk_update_deals(self, items, dry_run=False, validate=True, stop_on_error=False,
                          allow_exempt_mismatch=False):
        FakeClient.last = {"op": "bulk_update_deals", "dry_run": dry_run, "n": len(items),
                           "items": items, "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] bulk_update_deals dry_run={dry_run} n={len(items)}")
        return [{"deal_id": it.get("deal_id"), "success": None if dry_run else True}
                for it in items]

    def edit_manual_journal_details_bulk(self, items, dry_run=False, validate=True,
                                         stop_on_error=False, keep_detail_ids=False,
                                         allow_exempt_mismatch=False):
        FakeClient.last = {"op": "edit_manual_journal_details", "dry_run": dry_run,
                           "n": len(items), "keep_detail_ids": keep_detail_ids,
                           "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] edit_manual_journal_details_bulk dry_run={dry_run} n={len(items)}")
        return [{"manual_journal_id": it.get("manual_journal_id"),
                 "success": None if dry_run else True} for it in items]

    def shift_issue_date(self, filter_fn=None, date_fn=None, dry_run=False, **get_kwargs):
        FakeClient.last = {"op": "shift_issue_date", "dry_run": dry_run,
                           "company_id": self.company_id}
        print(f"  [FAKE] shift_issue_date dry_run={dry_run}")
        return [{"success": None if dry_run else True}]

    # ── user_matchers（自動登録ルール）CRUD — 2026-07-31 追加 ──
    def bulk_create_user_matchers(self, items, dry_run=False, validate=True,
                                  stop_on_error=False, allow_exempt_mismatch=False):
        FakeClient.last = {"op": "bulk_create_user_matchers", "dry_run": dry_run,
                           "n": len(items), "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] bulk_create_user_matchers dry_run={dry_run} n={len(items)}")
        return [{"index": i, "success": None if dry_run else True} for i in range(len(items))]

    def update_user_matchers(self, items, dry_run=False, validate=True, stop_on_error=False,
                             allow_exempt_mismatch=False):
        FakeClient.last = {"op": "update_user_matchers", "dry_run": dry_run,
                           "n": len(items), "allow_exempt_mismatch": allow_exempt_mismatch,
                           "company_id": self.company_id}
        print(f"  [FAKE] update_user_matchers dry_run={dry_run} n={len(items)}")
        return [{"id": it.get("id"), "success": None if dry_run else True} for it in items]

    def bulk_delete_user_matchers(self, ids, dry_run=False, stop_on_error=False,
                                  verify_get=True):
        FakeClient.last = {"op": "bulk_delete_user_matchers", "dry_run": dry_run,
                           "n": len(ids), "ids": list(ids), "company_id": self.company_id}
        print(f"  [FAKE] bulk_delete_user_matchers dry_run={dry_run} n={len(ids)}")
        return [{"id": int(i), "success": None if dry_run else True} for i in ids]

    # ── 削除系 ──
    def bulk_delete_deals(self, ids, dry_run=False, stop_on_error=False, verify_get=True):
        FakeClient.last = {"op": "bulk_delete_deals", "dry_run": dry_run, "n": len(ids), "ids": list(ids)}
        print(f"  [FAKE] bulk_delete_deals dry_run={dry_run} n={len(ids)}")
        return [{"id": int(i), "success": None if dry_run else True} for i in ids]

    def bulk_delete_manual_journals(self, ids, dry_run=False, stop_on_error=False, verify_get=True):
        FakeClient.last = {"op": "bulk_delete_manual_journals", "dry_run": dry_run, "n": len(ids), "ids": list(ids)}
        print(f"  [FAKE] bulk_delete_manual_journals dry_run={dry_run} n={len(ids)}")
        return [{"id": int(i), "success": None if dry_run else True} for i in ids]

    def bulk_delete_wallet_txns(self, ids, dry_run=False, stop_on_error=False, verify_get=True):
        FakeClient.last = {"op": "bulk_delete_wallet_txns", "dry_run": dry_run, "n": len(ids), "ids": list(ids)}
        print(f"  [FAKE] bulk_delete_wallet_txns dry_run={dry_run} n={len(ids)}")
        return [{"id": int(i), "success": None if dry_run else True} for i in ids]

    def bulk_delete_transfers(self, ids, dry_run=False, stop_on_error=False, verify_get=True):
        FakeClient.last = {"op": "bulk_delete_transfers", "dry_run": dry_run, "n": len(ids), "ids": list(ids)}
        print(f"  [FAKE] bulk_delete_transfers dry_run={dry_run} n={len(ids)}")
        return [{"id": int(i), "success": None if dry_run else True} for i in ids]

    # ── 検出系（読取り専用op・2026-09-23 追加） ──
    # dry_run 引数を持たない（書込みが無く「登録予定」の概念が無い）＝ここが
    # 書込みopとの構造的な違い。_exec_op が dry_run を渡してきたら TypeError で落ちる
    # ＝「読取り専用opに確認ゲートを通そうとした」ことがテストで即バレる。
    def detect_tsukizure(self, months_back=6, as_of=None, s1_min_days=30,
                         s1_small_amount=1000, s2_days=20, s2_recurring_min=3,
                         s3_min_deals=2, deal_type="expense", show_small=True,
                         limit_rows=60):
        FakeClient.last = {"op": "detect_tsukizure", "company_id": self.company_id,
                           "months_back": months_back, "as_of": as_of,
                           "s1_min_days": s1_min_days, "s2_days": s2_days,
                           "s3_min_deals": s3_min_deals, "deal_type": deal_type}
        print(f"  [FAKE] detect_tsukizure months_back={months_back} as_of={as_of}")
        return [{"index": 0, "op": "detect_tsukizure", "success": True,
                 "summary": {"s1": 0, "s2": 0, "s3": 0, "total": 0}}]

    # ロット取消用の検索（読取り専用op・2026-10-27 追加）。detect_tsukizure と同じく dry_run 引数なし
    def find_lot(self, lot_id, kind, start_issue_date=None, end_issue_date=None):
        FakeClient.last = {"op": "find_lot", "company_id": self.company_id, "lot_id": lot_id,
                           "kind": kind, "start_issue_date": start_issue_date,
                           "end_issue_date": end_issue_date}
        print(f"  [FAKE] find_lot lot_id={lot_id} kind={kind}")
        return [{"index": 0, "op": "find_lot", "success": True, "kind": kind,
                 "lot_id": lot_id, "method": "ref_number", "count": 1, "ids": [1]}]

    # 消込（2026-10-27 追加）
    def reconcile_wallet_txns(self, items, dry_run=False, stop_on_error=False, lot_id=None,
                              job_path=None, allow_exempt_mismatch=False):
        FakeClient.last = {"op": "reconcile_wallet_txns", "dry_run": dry_run, "n": len(items),
                           "items": items, "stop_on_error": stop_on_error, "lot_id": lot_id,
                           "job_path": job_path, "allow_exempt_mismatch": allow_exempt_mismatch}
        print(f"  [FAKE] reconcile_wallet_txns dry_run={dry_run} n={len(items)} lot_id={lot_id}")
        return [{"index": i, "success": None if dry_run else True, "dry_run": dry_run}
                for i, _ in enumerate(items, 1)]

    def reset_wallet_txns(self, ids, dry_run=False, stop_on_error=False, job_path=None,
                          result_json=None):
        FakeClient.last = {"op": "reset_wallet_txns", "dry_run": dry_run, "ids": list(ids),
                           "stop_on_error": stop_on_error, "job_path": job_path,
                           "result_json": result_json}
        print(f"  [FAKE] reset_wallet_txns dry_run={dry_run} n={len(ids)}")
        return [{"index": i, "success": None if dry_run else True}
                for i, _ in enumerate(ids, 1)]

    # 消込API フェーズ2（2026-10-27 追加）
    def create_deal_from_wallet_txns(self, items, dry_run=False, stop_on_error=False, lot_id=None,
                                     job_path=None, allow_exempt_mismatch=False):
        FakeClient.last = {"op": "create_deal_from_wallet_txns", "dry_run": dry_run, "n": len(items),
                           "items": items, "stop_on_error": stop_on_error, "lot_id": lot_id,
                           "job_path": job_path, "allow_exempt_mismatch": allow_exempt_mismatch}
        print(f"  [FAKE] create_deal_from_wallet_txns dry_run={dry_run} n={len(items)} lot_id={lot_id}")
        return [{"index": i, "success": None if dry_run else True, "dry_run": dry_run}
                for i, _ in enumerate(items, 1)]

    # 明細から振替（2026-11-24 追加）
    def create_transfer_from_wallet_txns(self, items, dry_run=False, stop_on_error=False,
                                         job_path=None):
        FakeClient.last = {"op": "create_transfer_from_wallet_txns", "dry_run": dry_run,
                           "n": len(items), "items": items, "stop_on_error": stop_on_error,
                           "job_path": job_path}
        print(f"  [FAKE] create_transfer_from_wallet_txns dry_run={dry_run} n={len(items)}")
        return [{"index": i, "success": None if dry_run else True, "dry_run": dry_run}
                for i, _ in enumerate(items, 1)]

    def apply_user_matchers(self, ids, dry_run=False, wait_seconds=60, job_path=None):
        FakeClient.last = {"op": "apply_user_matchers", "dry_run": dry_run, "ids": list(ids),
                           "wait_seconds": wait_seconds, "job_path": job_path}
        print(f"  [FAKE] apply_user_matchers dry_run={dry_run} n={len(ids)} wait={wait_seconds}")
        return [{"index": i, "success": None if dry_run else True} for i, _ in enumerate(ids, 1)]

    def ignore_wallet_txns(self, ids, dry_run=False, stop_on_error=False, job_path=None):
        FakeClient.last = {"op": "ignore_wallet_txns", "dry_run": dry_run, "ids": list(ids),
                           "stop_on_error": stop_on_error, "job_path": job_path}
        print(f"  [FAKE] ignore_wallet_txns dry_run={dry_run} n={len(ids)}")
        return [{"index": i, "success": None if dry_run else True} for i, _ in enumerate(ids, 1)]

    # 既存マスタの名称等の一括更新（2026-11-16 追加）
    def bulk_update_masters(self, kind, items, dry_run=False, stop_on_error=False, lot_id=None,
                            job_path=None):
        FakeClient.last = {"op": "bulk_update_masters", "dry_run": dry_run, "kind": kind,
                           "items": items, "n": len(items), "stop_on_error": stop_on_error,
                           "lot_id": lot_id, "job_path": job_path, "company_id": self.company_id}
        print(f"  [FAKE] bulk_update_masters kind={kind} dry_run={dry_run} n={len(items)} lot_id={lot_id}")
        return [{"index": i, "success": None if dry_run else True} for i, _ in enumerate(items, 1)]


# (SIG) シグネチャ追随ガード — 本体に引数が増えたのに Fake が追随していないと
#       「途中で TypeError で落ちて以降のテストが1件も走らない」事故になる
#       （2026-07-31 allow_bank_payments で実際に発生）。ここで先に落として気づかせる。
_sig_drift = []
for _m in sorted(m for m, v in vars(FakeClient).items()
                 if not m.startswith("_") and m != "get" and inspect.isfunction(v)):
    _real = getattr(_RealFreeeClient, _m, None)
    if _real is None:
        _sig_drift.append(f"{_m}: 本体に存在しない")
        continue
    _rp = list(inspect.signature(_real).parameters)
    _fp = list(inspect.signature(getattr(FakeClient, _m)).parameters)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD
           for p in inspect.signature(_real).parameters.values()):
        continue  # **kwargs を取る本体は網羅比較しない
    missing = [p for p in _rp if p not in _fp]
    if missing:
        _sig_drift.append(f"{_m}: Fakeに無い引数 {missing}")
chk("SIG: FakeClient が本体シグネチャに追随している" + (f" / {_sig_drift}" if _sig_drift else ""),
    not _sig_drift)
chk("SIG: _VALID_OPS の全opに Fake の実装がある",
    not [o for o in fc._VALID_OPS
         if not hasattr(FakeClient, {"edit_deal_details": "edit_deal_details_bulk",
                                     "edit_deal_details_inplace": "edit_deal_details_inplace_bulk",
                                     "edit_manual_journal_details":
                                         "edit_manual_journal_details_bulk"}.get(o, o))])

fc.FreeeClient = FakeClient

tmpd = tempfile.mkdtemp()
job_path = os.path.join(tmpd, "job.json")
job = {"op": "bulk_create_deals", "company_id": 1000001, "note": "テスト",
       "items": [{"type": "expense", "issue_date": "2026-03-31",
                  "details": [{"account_item_id": 1, "amount": 1000}]}]}
json.dump(job, open(job_path, "w", encoding="utf-8"), ensure_ascii=False)


class NS:
    def __init__(self, **k):
        self.__dict__.update(k)


# (a) dry_run: sidecar生成・rc0・本実行ではない
rc = fc._cli_run(NS(job=job_path, confirm=None))
side = job_path + ".approved"
chk("dry_run rc=0", rc == 0)
chk("dry_run sidecar生成", os.path.exists(side))
chk("dry_run は本実行しない", FakeClient.last.get("dry_run") is True)
meta = json.load(open(side, encoding="utf-8"))
nonce = meta["nonce"]

# (b) 誤nonceで本実行 → 拒否
rc = fc._cli_run(NS(job=job_path, confirm="deadbeef"))
chk("誤nonceは拒否(rc=2)", rc == 2)

# (c) 正nonce・ペイロード不変 → 本実行されsidecar消える
FakeClient.last = {}
rc = fc._cli_run(NS(job=job_path, confirm=nonce))
chk("正nonceで本実行 rc=0", rc == 0)
chk("本実行された(dry_run=False)", FakeClient.last.get("dry_run") is False)
chk("sidecar使い捨て削除", not os.path.exists(side))

# (d) dry_run後にjob改変 → 指紋不一致で拒否
fc._cli_run(NS(job=job_path, confirm=None))  # 再dry_runでsidecar作成
job["items"][0]["details"][0]["amount"] = 99999  # 改ざん
json.dump(job, open(job_path, "w", encoding="utf-8"), ensure_ascii=False)
m2 = json.load(open(side, encoding="utf-8"))
rc = fc._cli_run(NS(job=job_path, confirm=m2["nonce"]))
chk("ペイロード改変は指紋不一致で拒否(rc=2)", rc == 2)

# (e) sidecar無しで本実行 → 拒否
if os.path.exists(side):
    os.unlink(side)
rc = fc._cli_run(NS(job=job_path, confirm="whatever"))
chk("sidecar無し本実行は拒否(rc=2)", rc == 2)

# (f) 未対応op → 拒否
job2 = os.path.join(tmpd, "bad.json")
json.dump({"op": "rm_rf", "company_id": 1}, open(job2, "w"))
rc = fc._cli_run(NS(job=job2, confirm=None))
chk("未対応opは拒否(rc=2)", rc == 2)

# (g) edit_deal_details も dry_run→confirm ゲートに乗る
job3_path = os.path.join(tmpd, "edit.json")
job3 = {"op": "edit_deal_details", "company_id": 1000001, "note": "編集テスト",
        "items": [{"deal_id": 999, "details": [{"account_item_id": 1, "amount": 100}]}]}
json.dump(job3, open(job3_path, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
rc = fc._cli_run(NS(job=job3_path, confirm=None))
chk("edit_deal_details dry_run rc=0", rc == 0)
chk("edit dry_run はFake呼び出しdry_run=True",
    FakeClient.last.get("op") == "edit_deal_details" and FakeClient.last.get("dry_run") is True)
meta3 = json.load(open(job3_path + ".approved", encoding="utf-8"))
FakeClient.last = {}
rc = fc._cli_run(NS(job=job3_path, confirm=meta3["nonce"]))
chk("edit_deal_details 本実行 rc=0", rc == 0)
chk("edit 本実行は Fake で dry_run=False",
    FakeClient.last.get("dry_run") is False)

# (h) edit_deal_details: items必須
job4_path = os.path.join(tmpd, "edit_empty.json")
json.dump({"op": "edit_deal_details", "company_id": 1000001, "items": []},
          open(job4_path, "w"))
rc = fc._cli_run(NS(job=job4_path, confirm=None))
chk("edit_deal_details items空は拒否(rc=2)", rc == 2)

# (i) dry_run失敗時はsidecar作らない(失敗ジョブの本実行を物理的に塞ぐ)
chk("dry_run失敗ジョブはsidecar無し", not os.path.exists(job4_path + ".approved"))
rc = fc._cli_run(NS(job=job4_path, confirm="anyvalue"))
chk("dry_run失敗ジョブは confirm 試行も拒否(sidecar無し)", rc == 2)

# (j) edit_manual_journal_details も dry_run→confirm ゲートに乗る
job5_path = os.path.join(tmpd, "edit_mj.json")
json.dump({"op": "edit_manual_journal_details", "company_id": 1000001, "note": "MJ編集",
           "items": [{"manual_journal_id": 50,
                      "details": [{"entry_side": "debit", "account_item_id": 1, "amount": 100, "tax_code": 21},
                                  {"entry_side": "credit", "account_item_id": 2, "amount": 100, "tax_code": 21}]}]},
          open(job5_path, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
rc = fc._cli_run(NS(job=job5_path, confirm=None))
chk("edit_manual_journal_details dry_run rc=0", rc == 0)
chk("edit_mj dry_run はFake呼び出し",
    FakeClient.last.get("op") == "edit_manual_journal_details" and FakeClient.last.get("dry_run") is True)
meta5 = json.load(open(job5_path + ".approved", encoding="utf-8"))
FakeClient.last = {}
rc = fc._cli_run(NS(job=job5_path, confirm=meta5["nonce"]))
chk("edit_manual_journal_details 本実行 rc=0", rc == 0)
chk("edit_mj 本実行は dry_run=False", FakeClient.last.get("dry_run") is False)

# (k) bulk_delete_deals: ids 必須・dry_run→confirm ゲート
job6_path = os.path.join(tmpd, "del_deals.json")
json.dump({"op": "bulk_delete_deals", "company_id": 1000001, "note": "テスト削除",
           "ids": [111, 222, 333]},
          open(job6_path, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
rc = fc._cli_run(NS(job=job6_path, confirm=None))
chk("bulk_delete_deals dry_run rc=0", rc == 0)
chk("dry_run でFake呼ばれた",
    FakeClient.last.get("op") == "bulk_delete_deals" and FakeClient.last.get("dry_run") is True)
chk("ids が渡る (3件)", FakeClient.last.get("n") == 3)
meta6 = json.load(open(job6_path + ".approved", encoding="utf-8"))
FakeClient.last = {}
rc = fc._cli_run(NS(job=job6_path, confirm=meta6["nonce"]))
chk("bulk_delete_deals 本実行 rc=0", rc == 0)
chk("本実行は dry_run=False", FakeClient.last.get("dry_run") is False)

# (l) bulk_delete_manual_journals
job7_path = os.path.join(tmpd, "del_mj.json")
json.dump({"op": "bulk_delete_manual_journals", "company_id": 1000001, "ids": [10, 20]},
          open(job7_path, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
rc = fc._cli_run(NS(job=job7_path, confirm=None))
chk("bulk_delete_manual_journals dry_run rc=0", rc == 0)
chk("MJ削除dry_runでFake呼ばれた",
    FakeClient.last.get("op") == "bulk_delete_manual_journals" and FakeClient.last.get("n") == 2)

# (m) bulk_delete_wallet_txns
job8_path = os.path.join(tmpd, "del_wt.json")
json.dump({"op": "bulk_delete_wallet_txns", "company_id": 1000001, "ids": [7]},
          open(job8_path, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
rc = fc._cli_run(NS(job=job8_path, confirm=None))
chk("bulk_delete_wallet_txns dry_run rc=0", rc == 0)
chk("WT削除dry_runでFake呼ばれた",
    FakeClient.last.get("op") == "bulk_delete_wallet_txns" and FakeClient.last.get("n") == 1)

# (n) ids が空 or 非listはエラー
job9_path = os.path.join(tmpd, "del_empty.json")
json.dump({"op": "bulk_delete_deals", "company_id": 1000001, "ids": []},
          open(job9_path, "w", encoding="utf-8"), ensure_ascii=False)
rc = fc._cli_run(NS(job=job9_path, confirm=None))
chk("ids=[] はrc=2で拒否", rc == 2)

job10_path = os.path.join(tmpd, "del_noids.json")
json.dump({"op": "bulk_delete_deals", "company_id": 1000001},
          open(job10_path, "w", encoding="utf-8"), ensure_ascii=False)
rc = fc._cli_run(NS(job=job10_path, confirm=None))
chk("ids未指定 はrc=2で拒否", rc == 2)


# ══════════════════════════════════════════════════════════════
#  2026-07-31 追加opのCLIゲート検証
# ══════════════════════════════════════════════════════════════

def write_job(name, obj):
    p = os.path.join(tmpd, name)
    json.dump(obj, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    return p


def run_gate(path, label, expect_op):
    """dry_run → sidecar の nonce で本実行、までを一気に流して結果を返す"""
    FakeClient.last = {}
    rc1 = fc._cli_run(NS(job=path, confirm=None))
    dry = dict(FakeClient.last)
    side_ok = os.path.exists(path + ".approved")
    meta_ = json.load(open(path + ".approved", encoding="utf-8")) if side_ok else {}
    FakeClient.last = {}
    rc2 = fc._cli_run(NS(job=path, confirm=meta_.get("nonce"))) if side_ok else None
    real = dict(FakeClient.last)
    chk(f"{label} dry_run rc=0", rc1 == 0)
    chk(f"{label} dry_run で Fake が dry_run=True で呼ばれる",
        dry.get("op") == expect_op and dry.get("dry_run") is True)
    chk(f"{label} 本実行 rc=0", rc2 == 0)
    chk(f"{label} 本実行は dry_run=False", real.get("dry_run") is False)
    chk(f"{label} sidecar 使い捨て削除", not os.path.exists(path + ".approved"))
    return meta_, dry, real


# ── (o) bulk_update_deals ──
bu_job = write_job("bu.json", {
    "op": "bulk_update_deals", "company_id": 1000001, "note": "due_date後付け",
    "items": [{"deal_id": 4001, "due_date": "2026-07-31"}]})
meta_bu, dry_bu, real_bu = run_gate(bu_job, "bulk_update_deals", "bulk_update_deals")
chk("bulk_update_deals: items がそのまま渡る",
    real_bu.get("items") == [{"deal_id": 4001, "due_date": "2026-07-31"}])
chk("bulk_update_deals: company_id が client に渡る", real_bu.get("company_id") == 1000001)
chk("bulk_update_deals はロット採番の対象外(sidecar lot_id=None)",
    meta_bu.get("lot_id") is None)
rc = fc._cli_run(NS(job=write_job("bu_empty.json",
                                  {"op": "bulk_update_deals", "company_id": 1000001,
                                   "items": []}), confirm=None))
chk("bulk_update_deals items空は拒否(rc=2)", rc == 2)

# ── (p) user_matchers CRUD の CLI ゲート ──
UM_CLI_ITEM = {"act": 1, "active": True, "condition": 0, "description": "ﾃｽﾄ",
               "entry_side_str": "expense", "priority": 10,
               "tax_name": "対象外", "account_item_name": "消耗品費"}
_, _, real_umc = run_gate(
    write_job("um_create.json", {"op": "bulk_create_user_matchers",
                                 "company_id": 1000006, "note": "自動登録ルール追加",
                                 "items": [UM_CLI_ITEM]}),
    "bulk_create_user_matchers", "bulk_create_user_matchers")
chk("bulk_create_user_matchers: company_id が client に渡る（明示必須）",
    real_umc.get("company_id") == 1000006)
_, _, real_umu = run_gate(
    write_job("um_update.json", {"op": "update_user_matchers", "company_id": 1000006,
                                 "items": [{"id": 101, "set": {"priority": 99}}]}),
    "update_user_matchers", "update_user_matchers")
chk("update_user_matchers: company_id が client に渡る", real_umu.get("company_id") == 1000006)
_, _, real_umd = run_gate(
    write_job("um_delete.json", {"op": "bulk_delete_user_matchers", "company_id": 1000006,
                                 "ids": [101, 202]}),
    "bulk_delete_user_matchers", "bulk_delete_user_matchers")
chk("bulk_delete_user_matchers: ids がそのまま渡る", real_umd.get("ids") == [101, 202])

# company_id 未指定・型不正はどのopでもブロック（別法人サイレント登録の防止）
for _op, _extra in (("bulk_create_user_matchers", {"items": [UM_CLI_ITEM]}),
                    ("update_user_matchers", {"items": [{"id": 1, "set": {"priority": 1}}]}),
                    ("bulk_delete_user_matchers", {"ids": [1]})):
    rc = fc._cli_run(NS(job=write_job(f"{_op}_nocid.json", {"op": _op, **_extra}), confirm=None))
    chk(f"{_op}: company_id 未指定は拒否(rc=2)", rc == 2)
    rc = fc._cli_run(NS(job=write_job(f"{_op}_strcid.json",
                                      {"op": _op, "company_id": "1000006", **_extra}),
                        confirm=None))
    chk(f"{_op}: company_id が文字列なら拒否(rc=2)", rc == 2)
rc = fc._cli_run(NS(job=write_job("um_create_empty.json",
                                  {"op": "bulk_create_user_matchers",
                                   "company_id": 1000006, "items": []}), confirm=None))
chk("bulk_create_user_matchers items空は拒否(rc=2)", rc == 2)
rc = fc._cli_run(NS(job=write_job("um_delete_empty.json",
                                  {"op": "bulk_delete_user_matchers",
                                   "company_id": 1000006, "ids": []}), confirm=None))
chk("bulk_delete_user_matchers ids空は拒否(rc=2)", rc == 2)

# ── (q) allow_bank_payments の CLI 受け渡し ──
bp_item = {"type": "expense", "issue_date": "2026-06-30",
           "details": [{"account_item_id": 1, "amount": 1000}],
           "payments": [{"from_walletable_type": "bank_account", "amount": 1000}]}
bp_off = write_job("bp_off.json", {"op": "bulk_create_deals", "company_id": 1000001,
                                   "items": [bp_item]})
FakeClient.last = {}
fc._cli_run(NS(job=bp_off, confirm=None))
chk("allow_bank_payments: 既定(未指定)は False で本体に渡る",
    FakeClient.last.get("allow_bank_payments") is False)
bp_on = write_job("bp_on.json", {"op": "bulk_create_deals", "company_id": 1000001,
                                 "allow_bank_payments": True, "items": [bp_item]})
FakeClient.last = {}
fc._cli_run(NS(job=bp_on, confirm=None))
chk("allow_bank_payments: true で opt-in が本体に渡る",
    FakeClient.last.get("allow_bank_payments") is True)
# 承認後にフラグだけ後付けして本実行、を指紋が塞ぐ（2026-07-31 の穴埋めの回帰ガード）
meta_bp = json.load(open(bp_off + ".approved", encoding="utf-8"))
json.dump({"op": "bulk_create_deals", "company_id": 1000001,
           "allow_bank_payments": True, "items": [bp_item]},
          open(bp_off, "w", encoding="utf-8"), ensure_ascii=False)
rc = fc._cli_run(NS(job=bp_off, confirm=meta_bp["nonce"]))
chk("allow_bank_payments を承認後に後付けすると指紋不一致で拒否(rc=2)", rc == 2)

# ── (r) ロットID: dry_run と本実行で同じIDが使われる ──
lot_job = write_job("lot.json", {"op": "bulk_create_deals", "company_id": 1000001,
                                 "note": "ロット確認",
                                 "items": [{"type": "expense", "issue_date": "2026-06-30",
                                            "details": [{"account_item_id": 1,
                                                         "amount": 1000}]}]})
FakeClient.last = {}
rc = fc._cli_run(NS(job=lot_job, confirm=None))
lot_dry = FakeClient.last.get("lot_id")
meta_lot = json.load(open(lot_job + ".approved", encoding="utf-8"))
chk("ロットID: dry_run 時点で採番される", bool(lot_dry))
chk("ロットID: 形式 L{YYYYMMDD}-{nonce}",
    lot_dry == f"L{fc.datetime.now().strftime('%Y%m%d')}-{meta_lot['nonce']}")
chk("ロットID: sidecar に保存される", meta_lot.get("lot_id") == lot_dry)
FakeClient.last = {}
rc = fc._cli_run(NS(job=lot_job, confirm=meta_lot["nonce"]))
chk("ロットID: 本実行 rc=0", rc == 0)
chk("ロットID: dry_run と本実行で同一のIDが使われる",
    FakeClient.last.get("lot_id") == lot_dry)
chk("ロットID: job_path も本体に渡る（監査ログのロット行用）",
    FakeClient.last.get("job_path") == lot_job)

# --lot-id 明示（既存ロットへの追加投入）
lot_job2 = write_job("lot2.json", {"op": "bulk_create_deals", "company_id": 1000001,
                                   "items": [{"type": "expense", "issue_date": "2026-06-30",
                                              "details": [{"account_item_id": 1,
                                                           "amount": 1000}]}]})
FakeClient.last = {}
fc._cli_run(NS(job=lot_job2, confirm=None, lot_id="L20260101-fixedaaa"))
chk("ロットID: --lot-id 明示が dry_run で採用される",
    FakeClient.last.get("lot_id") == "L20260101-fixedaaa")
meta_lot2 = json.load(open(lot_job2 + ".approved", encoding="utf-8"))
chk("ロットID: --lot-id 明示値が sidecar に保存される",
    meta_lot2.get("lot_id") == "L20260101-fixedaaa")
rc = fc._cli_run(NS(job=lot_job2, confirm=meta_lot2["nonce"], lot_id="L20260101-OTHER"))
chk("ロットID: 承認時と違う --lot-id を本実行で渡すと拒否(rc=2)", rc == 2)
FakeClient.last = {}
rc = fc._cli_run(NS(job=lot_job2, confirm=meta_lot2["nonce"]))
chk("ロットID: --lot-id 省略でも sidecar の値で本実行される",
    rc == 0 and FakeClient.last.get("lot_id") == "L20260101-fixedaaa")

# ロット対象外 op は採番しない（付与先が無いのに表示だけ出るのを防ぐ）
wt_job = write_job("lot_wt.json", {"op": "bulk_create_wallet_txns", "company_id": 1000001,
                                   "items": [{"date": "2026-06-30", "walletable_id": 1,
                                              "walletable_type": "wallet", "amount": 100,
                                              "entry_side": "expense"}]})
FakeClient.last = {}
fc._cli_run(NS(job=wt_job, confirm=None))
chk("ロットID: wallet_txns は採番対象外(lot_id=None)", FakeClient.last.get("lot_id") is None)
chk("ロットID: 対象外opの sidecar も lot_id=None",
    json.load(open(wt_job + ".approved", encoding="utf-8")).get("lot_id") is None)

# ── (s) 指紋に ids / 実行フラグが含まれる（2026-07-31 の穴埋め回帰ガード） ──
fp_del = write_job("fp_del.json", {"op": "bulk_delete_deals", "company_id": 1000001,
                                   "ids": [111, 222]})
fc._cli_run(NS(job=fp_del, confirm=None))
meta_fp = json.load(open(fp_del + ".approved", encoding="utf-8"))
json.dump({"op": "bulk_delete_deals", "company_id": 1000001, "ids": [333, 444]},
          open(fp_del, "w", encoding="utf-8"), ensure_ascii=False)
rc = fc._cli_run(NS(job=fp_del, confirm=meta_fp["nonce"]))
chk("指紋: dry_run後に ids を差し替えると拒否(rc=2)", rc == 2)

base_edit = {"op": "edit_deal_details", "company_id": 1000001,
             "items": [{"deal_id": 999, "details": [{"account_item_id": 1, "amount": 100}]}]}
for _flag, _val in (("keep_detail_ids", True), ("stop_on_error", True), ("verify_get", False),
                    # force_create: マスタ類似名ガードの解除（2026-09-23 追加）。
                    # dry_run で類似名エラーを見てから後付け解除、を塞ぐ
                    ("force_create", True)):
    _p = write_job(f"fp_{_flag}.json", dict(base_edit))
    fc._cli_run(NS(job=_p, confirm=None))
    _m = json.load(open(_p + ".approved", encoding="utf-8"))
    json.dump({**base_edit, _flag: _val}, open(_p, "w", encoding="utf-8"), ensure_ascii=False)
    rc = fc._cli_run(NS(job=_p, confirm=_m["nonce"]))
    chk(f"指紋: dry_run後に {_flag} を後付けすると拒否(rc=2)", rc == 2)
chk("指紋: 実行挙動を変える job直下フラグが core に入っている",
    fc._payload_fingerprint({**base_edit})
    != fc._payload_fingerprint({**base_edit, "skip_existing": False}))
chk("指紋: note は従来どおり無視される（ロットIDも指紋に含めない設計）",
    fc._payload_fingerprint({**base_edit, "note": "A"})
    == fc._payload_fingerprint({**base_edit, "note": "B", "lot_id": "L20260101-zzzz"}))

# ── (t) 読取り専用op（detect_tsukizure）は確認ゲートを通さない（2026-09-23 追加） ──
#     GETのみ・書込みゼロなので dry_run→nonce→--confirm は不要。sidecar も作らない
#     （作ると「検出結果を見るだけで .approved が生まれる」害だけが残る）。
ro_job = write_job("ro_detect.json", {"op": "detect_tsukizure", "company_id": 1000005,
                                      "note": "月ズレ検出", "months_back": 6})
FakeClient.last = {}
rc = fc._cli_run(NS(job=ro_job, confirm=None))
chk("読取り専用op: 1回のrunで実行される(rc=0)", rc == 0)
chk("読取り専用op: sidecar(.approved)を作らない", not os.path.exists(ro_job + ".approved"))
chk("読取り専用op: 実際に検出メソッドが呼ばれる",
    FakeClient.last.get("op") == "detect_tsukizure"
    and FakeClient.last.get("company_id") == 1000005)
chk("読取り専用op: dry_run引数を渡さない（Fakeは dry_run を持たない＝TypeErrorなら失敗）",
    "dry_run" not in FakeClient.last)
# --confirm を付けても（sidecar が無くても）拒否されず素通りで実行される
FakeClient.last = {}
rc = fc._cli_run(NS(job=ro_job, confirm="deadbeef"))
chk("読取り専用op: --confirm 付きでも拒否されず実行(rc=0)",
    rc == 0 and FakeClient.last.get("op") == "detect_tsukizure")
# 閾値・期間の上書きがそのまま渡る
ro_job2 = write_job("ro_detect2.json", {
    "op": "detect_tsukizure", "company_id": 1000005, "months_back": 3,
    "as_of": "2026-09-18", "s1_min_days": 20, "s2_days": 25, "s3_min_deals": 3,
    "deal_type": "both"})
FakeClient.last = {}
fc._cli_run(NS(job=ro_job2, confirm=None))
chk("読取り専用op: ジョブJSONの閾値/期間が本体に渡る",
    FakeClient.last.get("months_back") == 3 and FakeClient.last.get("as_of") == "2026-09-18"
    and FakeClient.last.get("s1_min_days") == 20 and FakeClient.last.get("s2_days") == 25
    and FakeClient.last.get("s3_min_deals") == 3
    and FakeClient.last.get("deal_type") == "both")
# 綴り違いのキーをサイレント無視して「既定閾値で0件」を出さない
ro_bad = write_job("ro_detect_bad.json", {"op": "detect_tsukizure", "company_id": 1000005,
                                          "month_back": 6})
FakeClient.last = {}
rc = fc._cli_run(NS(job=ro_bad, confirm=None))
chk("読取り専用op: 未知キーは拒否(rc=2)＝サイレント既定値実行を防ぐ",
    rc == 2 and FakeClient.last == {})
chk("読取り専用op: _READONLY_OPS ⊆ _VALID_OPS", fc._READONLY_OPS <= fc._VALID_OPS)
# 書込みopは従来どおり関門が必要（読取り専用バイパスが漏れていないこと）
wjob = write_job("ro_guard_check.json", {"op": "bulk_create_deals", "company_id": 1000001,
                                         "items": [{"type": "expense",
                                                    "issue_date": "2026-03-31",
                                                    "details": [{"account_item_id": 1,
                                                                 "amount": 1}]}]})
rc = fc._cli_run(NS(job=wjob, confirm="deadbeef"))
chk("書込みopは従来どおり sidecar 無し本実行を拒否(rc=2)", rc == 2)


# ── (u) allow_exempt_mismatch（インボイス経過措置 控NN の opt-in）の CLI 受け渡し（2026-10-27 追加） ──
_ex_item = {"type": "expense", "issue_date": "2026-10-01",
            "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 189}]}
_ex_ops = {
    "bulk_create_deals": {"items": [_ex_item]},
    "bulk_create_journals": {"items": [{"issue_date": "2026-10-01", "details": []}]},
    "edit_deal_details": {"items": [{"deal_id": 1, "details": [{"amount": 1}]}]},
    "edit_deal_details_inplace": {"items": [{"deal_id": 1, "changes": {"1": {"amount": 1}}}]},
    "bulk_update_deals": {"items": [{"deal_id": 1, "issue_date": "2026-10-01"}]},
    "edit_manual_journal_details": {"items": [{"manual_journal_id": 1, "details": [{}]}]},
    "bulk_create_user_matchers": {"items": [{"description": "x"}]},
    "update_user_matchers": {"items": [{"id": 1, "set": {"priority": 1}}]},
}
_ex_bad = []
for _op, _rest in _ex_ops.items():
    for _flag in (None, True):
        _job = {"op": _op, "company_id": 1000001, **_rest}
        if _flag is not None:
            _job["allow_exempt_mismatch"] = _flag
        _p = write_job(f"ex_{_op}_{_flag}.json", _job)
        FakeClient.last = {}
        fc._cli_run(NS(job=_p, confirm=None))
        _want = bool(_flag)
        if FakeClient.last.get("allow_exempt_mismatch") is not _want:
            _ex_bad.append((_op, _flag, FakeClient.last.get("allow_exempt_mismatch")))
chk(f"allow_exempt_mismatch: 8 op すべてで 既定False/true指定True が本体に渡る / {_ex_bad}",
    not _ex_bad)

# 指紋: キーが無い既存ジョブの指紋は変わらない（承認待ち sidecar を無効化しない）
_fp_job = {"op": "bulk_create_deals", "company_id": 1000001,
           "items": [{"type": "expense", "issue_date": "2026-10-01",
                      "details": [{"account_item_id": 1, "amount": 1000, "tax_code": 189}]}]}
# 期待値は改修前（HEAD d7857d4）の freee_client.py で計算した値（2026-12 に事業所IDを作り物へ
# 置き換えたため、アルゴリズムは変えずに新しいデータで計算し直した値に更新）。キーを無条件に core へ
# 入れると全ジョブの指紋が変わり、この値と一致しなくなる（＝承認済みジョブが全部再dry_run）
chk("指紋: allow_exempt_mismatch キーの無いジョブは改修前と同じ指紋",
    fc._payload_fingerprint(_fp_job) == "cf377c57a9c35c2f")
chk("指紋: allow_exempt_mismatch を付けると指紋が変わる",
    fc._payload_fingerprint({**_fp_job, "allow_exempt_mismatch": True})
    != fc._payload_fingerprint(_fp_job))
_p = write_job("fp_exempt.json", dict(_fp_job))
fc._cli_run(NS(job=_p, confirm=None))
_m = json.load(open(_p + ".approved", encoding="utf-8"))
json.dump({**_fp_job, "allow_exempt_mismatch": True}, open(_p, "w", encoding="utf-8"),
          ensure_ascii=False)
rc = fc._cli_run(NS(job=_p, confirm=_m["nonce"]))
chk("指紋: dry_run後に allow_exempt_mismatch を後付けすると拒否(rc=2)", rc == 2)


# ── (v) find_lot（ロット取消用の検索・読取り専用op）の CLI（2026-10-27 バッチB） ──
chk("find_lot: _READONLY_OPS / _VALID_OPS に登録",
    "find_lot" in fc._READONLY_OPS and "find_lot" in fc._VALID_OPS)
_fl = write_job("find_lot.json", {"op": "find_lot", "company_id": 1000001, "note": "取消準備",
                                  "lot_id": "L20261027-abcd1234", "kind": "journal",
                                  "start_issue_date": "2026-04-01"})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_fl, confirm=None))
chk("find_lot: 1回の run で実行（rc=0）・sidecar を作らない",
    rc == 0 and not os.path.exists(_fl + ".approved"))
chk("find_lot: lot_id / kind / 期間が本体に渡る（dry_run 引数は渡さない）",
    FakeClient.last.get("op") == "find_lot" and FakeClient.last.get("lot_id") == "L20261027-abcd1234"
    and FakeClient.last.get("kind") == "journal"
    and FakeClient.last.get("start_issue_date") == "2026-04-01"
    and FakeClient.last.get("end_issue_date") is None and "dry_run" not in FakeClient.last)
for _name, _job in (("未知キー", {"lot_id": "L1", "kind": "deal", "lotid": "x"}),
                    ("kind 欠落", {"lot_id": "L1"}),
                    ("kind 不正", {"lot_id": "L1", "kind": "wallet_txn"}),
                    ("lot_id 欠落", {"kind": "deal"})):
    _p = write_job(f"find_lot_bad_{_name}.json",
                   {"op": "find_lot", "company_id": 1000001, **_job})
    FakeClient.last = {}
    rc = fc._cli_run(NS(job=_p, confirm=None))
    chk(f"find_lot: {_name} は rc=2・本体を呼ばない", rc == 2 and FakeClient.last == {})


# ── (w) 消込 reconcile_wallet_txns / reset_wallet_txns の CLI（2026-10-27） ──
_WT_OPS = {"reconcile_wallet_txns", "reset_wallet_txns"}
chk("消込 CLI: _VALID_OPS に登録・読取り専用ではない（確認ゲートを通る）",
    _WT_OPS <= fc._VALID_OPS and not (_WT_OPS & fc._READONLY_OPS))
_rc1 = write_job("rc_1to1.json", {"op": "reconcile_wallet_txns", "company_id": 1000002,
                                  "stop_on_error": False, "note": "1対1",
                                  "items": [{"wallet_txn_id": 1,
                                             "deals": [{"deal_id": 2, "amount": 3}]}]})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_rc1, confirm=None))
_m = json.load(open(_rc1 + ".approved", encoding="utf-8"))
chk("消込 CLI: dry_run → sidecar・dry_run=True・差額なしはロットIDを採番しない",
    rc == 0 and FakeClient.last.get("dry_run") is True and FakeClient.last.get("lot_id") is None
    and _m.get("lot_id") is None and _m.get("op") == "reconcile_wallet_txns")
FakeClient.last = {}
rc = fc._cli_run(NS(job=_rc1, confirm="deadbeef"))
chk("消込 CLI: 誤 nonce は拒否（rc=2・本体を呼ばない）", rc == 2 and FakeClient.last == {})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_rc1, confirm=_m["nonce"]))
chk("消込 CLI: --confirm で本実行（dry_run=False・job_path が渡る＝result.json の置き場）",
    rc == 0 and FakeClient.last.get("dry_run") is False and FakeClient.last.get("job_path") == _rc1
    and not os.path.exists(_rc1 + ".approved"))
_rca = write_job("rc_adj.json", {"op": "reconcile_wallet_txns", "company_id": 1000002,
                                 "items": [{"wallet_txn_id": 1, "deals": [{"deal_id": 2, "amount": 3}],
                                            "adjustment_deal": {"partner_id": 4, "deal_lines": [
                                                {"account_item_id": 5, "tax_code": 136,
                                                 "amount": -1}]}}]})
FakeClient.last = {}
fc._cli_run(NS(job=_rca, confirm=None))
_lot = FakeClient.last.get("lot_id")
_m = json.load(open(_rca + ".approved", encoding="utf-8"))
chk("消込 CLI: 差額取引ありはロットIDを採番して sidecar に保存",
    bool(_lot) and _lot.startswith("L") and _m.get("lot_id") == _lot)
FakeClient.last = {}
fc._cli_run(NS(job=_rca, confirm=_m["nonce"]))
chk("消込 CLI: 本実行は sidecar のロットID（確認表と同じ）を使う", FakeClient.last.get("lot_id") == _lot)
fc._cli_run(NS(job=_rca, confirm=None))
_m = json.load(open(_rca + ".approved", encoding="utf-8"))
_jj = json.load(open(_rca, encoding="utf-8"))
_jj["items"][0]["adjustment_deal"]["deal_lines"][0]["amount"] = -2
json.dump(_jj, open(_rca, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
rc = fc._cli_run(NS(job=_rca, confirm=_m["nonce"]))
chk("消込 CLI: dry_run 後に差額行を書き換えると指紋不一致で拒否", rc == 2 and FakeClient.last == {})
for _name, _extra in (("綴り違いフラグ", {"stop_on_eror": True}), ("ids 混入", {"ids": [1]})):
    _p = write_job(f"rc_bad_{_name}.json", {"op": "reconcile_wallet_txns", "company_id": 1,
                                            "items": [{"wallet_txn_id": 1,
                                                       "deals": [{"deal_id": 2, "amount": 3}]}],
                                            **_extra})
    FakeClient.last = {}
    rc = fc._cli_run(NS(job=_p, confirm=None))
    chk(f"消込 CLI: job直下の未知キー（{_name}）は rc=2・本体を呼ばない",
        rc == 2 and FakeClient.last == {})
_p = write_job("rc_noitems.json", {"op": "reconcile_wallet_txns", "company_id": 1, "items": []})
FakeClient.last = {}
chk("消込 CLI: items 空は rc=2", fc._cli_run(NS(job=_p, confirm=None)) == 2 and FakeClient.last == {})
_rs = write_job("rs.json", {"op": "reset_wallet_txns", "company_id": 1000002, "ids": [5, 6],
                            "result_json": "/tmp/x.json.result.json"})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_rs, confirm=None))
_m = json.load(open(_rs + ".approved", encoding="utf-8"))
chk("reset CLI: dry_run に ids・result_json が渡る・ロットIDなし",
    rc == 0 and FakeClient.last.get("ids") == [5, 6] and FakeClient.last.get("dry_run") is True
    and FakeClient.last.get("result_json") == "/tmp/x.json.result.json" and _m.get("lot_id") is None)
FakeClient.last = {}
rc = fc._cli_run(NS(job=_rs, confirm=_m["nonce"]))
chk("reset CLI: --confirm で本実行", rc == 0 and FakeClient.last.get("dry_run") is False
    and FakeClient.last.get("job_path") == _rs)
fc._cli_run(NS(job=_rs, confirm=None))
_m = json.load(open(_rs + ".approved", encoding="utf-8"))
json.dump({"op": "reset_wallet_txns", "company_id": 1000002, "ids": [5, 7],
           "result_json": "/tmp/x.json.result.json"}, open(_rs, "w", encoding="utf-8"))
FakeClient.last = {}
chk("reset CLI: dry_run 後に ids を差し替えると拒否", fc._cli_run(NS(job=_rs, confirm=_m["nonce"])) == 2
    and FakeClient.last == {})
for _name, _job in (("ids 欠落", {}), ("result_json が文字列でない", {"ids": [1], "result_json": 1})):
    _p = write_job(f"rs_bad_{_name}.json", {"op": "reset_wallet_txns", "company_id": 1, **_job})
    FakeClient.last = {}
    chk(f"reset CLI: {_name} は rc=2", fc._cli_run(NS(job=_p, confirm=None)) == 2
        and FakeClient.last == {})
chk("_lot_wanted: reconcile は差額取引があるときだけ・既存 _LOT_OPS は常に・reset は採番しない",
    fc._lot_wanted("reconcile_wallet_txns", {"items": [{"adjustment_deal": {}}]}) is True
    and fc._lot_wanted("reconcile_wallet_txns", {"items": [{"wallet_txn_id": 1}]}) is False
    and fc._lot_wanted("reconcile_wallet_txns", {"items": "x"}) is False
    and fc._lot_wanted("bulk_create_deals", {}) is True
    and fc._lot_wanted("reset_wallet_txns", {"ids": [1]}) is False)


# ── (w2) 消込API フェーズ2 の CLI（create_deal / apply / ignore・2026-10-27） ──
_WT2_OPS = {"create_deal_from_wallet_txns", "apply_user_matchers", "ignore_wallet_txns"}
chk("フェーズ2 CLI: _VALID_OPS に登録・読取り専用ではない（確認ゲートを通る）",
    _WT2_OPS <= fc._VALID_OPS and not (_WT2_OPS & fc._READONLY_OPS))
chk("フェーズ2 CLI: create_private_deal は未実装（需要が出てから）・create_transfer は 2026-11-24 実装",
    not ({"create_private_deal_from_wallet_txns", "create_transfer", "create_private_deal"}
         & fc._VALID_OPS)
    and "create_transfer_from_wallet_txns" in fc._VALID_OPS
    and "create_transfer_from_wallet_txns" not in fc._READONLY_OPS)
# ── (w3) 明細から振替の CLI（2026-11-24）: 確認ゲート（dry_run → nonce → --confirm）を通る ──
_ct1 = write_job("ct_1.json", {"op": "create_transfer_from_wallet_txns", "company_id": 1000008,
                               "note": "明細から振替",
                               "items": [{"wallet_txn_id": 1,
                                          "transfer_from_line": {"walletable_type": "wallet",
                                                                 "walletable_id": 2},
                                          "transfer_to_lines": [{"walletable_type": "bank_account",
                                                                 "walletable_id": 3,
                                                                 "amount": 500}]}]})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_ct1, confirm=None))
_m = json.load(open(_ct1 + ".approved", encoding="utf-8"))
chk("create_transfer CLI: dry_run → sidecar・dry_run=True・ロットIDは採番しない（振替に管理番号が無い）",
    rc == 0 and FakeClient.last.get("op") == "create_transfer_from_wallet_txns"
    and FakeClient.last.get("dry_run") is True and _m.get("lot_id") is None)
FakeClient.last = {}
chk("create_transfer CLI: 誤 nonce は拒否",
    fc._cli_run(NS(job=_ct1, confirm="deadbeef")) == 2 and FakeClient.last == {})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_ct1, confirm=_m["nonce"]))
chk("create_transfer CLI: --confirm で本実行（job_path が渡る）",
    rc == 0 and FakeClient.last.get("dry_run") is False and FakeClient.last.get("job_path") == _ct1)
fc._cli_run(NS(job=_ct1, confirm=None))
_m = json.load(open(_ct1 + ".approved", encoding="utf-8"))
_jj = json.load(open(_ct1, encoding="utf-8"))
_jj["items"][0]["transfer_to_lines"][0]["amount"] = 501
json.dump(_jj, open(_ct1, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
chk("create_transfer CLI: dry_run 後に金額を書き換えると指紋不一致で拒否",
    fc._cli_run(NS(job=_ct1, confirm=_m["nonce"])) == 2 and FakeClient.last == {})
_cd1 = write_job("cd_1.json", {"op": "create_deal_from_wallet_txns", "company_id": 1000008,
                               "note": "明細から取引", "stop_on_error": False,
                               "items": [{"wallet_txn_id": 1, "partner_id": 2,
                                          "deal_lines": [{"account_item_id": 3, "tax_code": 136,
                                                          "amount": 500}]}]})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_cd1, confirm=None))
_m = json.load(open(_cd1 + ".approved", encoding="utf-8"))
_lot = FakeClient.last.get("lot_id")
chk("create_deal CLI: dry_run → sidecar・dry_run=True・ロットIDは常に採番（必ず新しい取引を作る）",
    rc == 0 and FakeClient.last.get("op") == "create_deal_from_wallet_txns"
    and FakeClient.last.get("dry_run") is True and bool(_lot) and _lot.startswith("L")
    and _m.get("lot_id") == _lot)
FakeClient.last = {}
rc = fc._cli_run(NS(job=_cd1, confirm="deadbeef"))
chk("create_deal CLI: 誤 nonce は拒否", rc == 2 and FakeClient.last == {})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_cd1, confirm=_m["nonce"]))
chk("create_deal CLI: --confirm で本実行（sidecar のロットID・job_path が渡る）",
    rc == 0 and FakeClient.last.get("dry_run") is False and FakeClient.last.get("lot_id") == _lot
    and FakeClient.last.get("job_path") == _cd1 and not os.path.exists(_cd1 + ".approved"))
fc._cli_run(NS(job=_cd1, confirm=None))
_m = json.load(open(_cd1 + ".approved", encoding="utf-8"))
_jj = json.load(open(_cd1, encoding="utf-8"))
_jj["items"][0]["deal_lines"][0]["amount"] = 501
json.dump(_jj, open(_cd1, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
chk("create_deal CLI: dry_run 後に行を書き換えると指紋不一致で拒否",
    fc._cli_run(NS(job=_cd1, confirm=_m["nonce"])) == 2 and FakeClient.last == {})
_cdx = write_job("cd_x.json", {"op": "create_deal_from_wallet_txns", "company_id": 1,
                               "allow_exempt_mismatch": True,
                               "items": [{"wallet_txn_id": 1, "partner_id": 2, "deal_lines": [
                                   {"account_item_id": 3, "tax_code": 189, "amount": 1}]}]})
FakeClient.last = {}
fc._cli_run(NS(job=_cdx, confirm=None))
chk("create_deal CLI: allow_exempt_mismatch が本体に渡る",
    FakeClient.last.get("allow_exempt_mismatch") is True)
for _name, _extra in (("綴り違いフラグ", {"stop_on_eror": True}), ("ids 混入", {"ids": [1]}),
                      ("wait_seconds 混入", {"wait_seconds": 5})):
    _p = write_job(f"cd_bad_{_name}.json", {"op": "create_deal_from_wallet_txns", "company_id": 1,
                                            "items": [{"wallet_txn_id": 1}], **_extra})
    FakeClient.last = {}
    chk(f"create_deal CLI: job直下の未知キー（{_name}）は rc=2・本体を呼ばない",
        fc._cli_run(NS(job=_p, confirm=None)) == 2 and FakeClient.last == {})
_p = write_job("cd_noitems.json", {"op": "create_deal_from_wallet_txns", "company_id": 1, "items": []})
FakeClient.last = {}
chk("create_deal CLI: items 空は rc=2", fc._cli_run(NS(job=_p, confirm=None)) == 2
    and FakeClient.last == {})

_ap = write_job("ap.json", {"op": "apply_user_matchers", "company_id": 1000003, "ids": [5, 6]})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_ap, confirm=None))
_m = json.load(open(_ap + ".approved", encoding="utf-8"))
chk("apply CLI: dry_run に ids・wait_seconds 既定60 が渡る・ロットIDなし",
    rc == 0 and FakeClient.last.get("op") == "apply_user_matchers"
    and FakeClient.last.get("ids") == [5, 6] and FakeClient.last.get("wait_seconds") == 60
    and FakeClient.last.get("dry_run") is True and _m.get("lot_id") is None)
FakeClient.last = {}
rc = fc._cli_run(NS(job=_ap, confirm=_m["nonce"]))
chk("apply CLI: --confirm で本実行", rc == 0 and FakeClient.last.get("dry_run") is False
    and FakeClient.last.get("job_path") == _ap)
_ap2 = write_job("ap2.json", {"op": "apply_user_matchers", "company_id": 1000003, "ids": [5, 6],
                              "wait_seconds": 15})
FakeClient.last = {}
fc._cli_run(NS(job=_ap2, confirm=None))
_m = json.load(open(_ap2 + ".approved", encoding="utf-8"))
chk("apply CLI: wait_seconds を本体に渡す", FakeClient.last.get("wait_seconds") == 15)
json.dump({"op": "apply_user_matchers", "company_id": 1000003, "ids": [5, 6], "wait_seconds": 30},
          open(_ap2, "w", encoding="utf-8"))
FakeClient.last = {}
rc = fc._cli_run(NS(job=_ap2, confirm=_m["nonce"]))
chk("apply CLI: wait_seconds は指紋に入れない（書き込む内容を変えない＝待ち時間だけの変更は承認済みのまま）",
    rc == 0 and FakeClient.last.get("wait_seconds") == 30)
fc._cli_run(NS(job=_ap2, confirm=None))
_m = json.load(open(_ap2 + ".approved", encoding="utf-8"))
json.dump({"op": "apply_user_matchers", "company_id": 1000003, "ids": [5, 7]},
          open(_ap2, "w", encoding="utf-8"))
FakeClient.last = {}
chk("apply CLI: dry_run 後に ids を差し替えると拒否",
    fc._cli_run(NS(job=_ap2, confirm=_m["nonce"])) == 2 and FakeClient.last == {})
for _name, _job in (("stop_on_error（1回のPOSTなので受けない）", {"ids": [1], "stop_on_error": True}),
                    ("ids 欠落", {}), ("ids 1001件", {"ids": list(range(1, 1002))}),
                    ("wait_seconds 負", {"ids": [1], "wait_seconds": -1}),
                    ("wait_seconds 601", {"ids": [1], "wait_seconds": 601}),
                    ("wait_seconds bool", {"ids": [1], "wait_seconds": True})):
    _p = write_job(f"ap_bad_{len(_job)}_{abs(hash(_name)) % 10000}.json",
                   {"op": "apply_user_matchers", "company_id": 1, **_job})
    FakeClient.last = {}
    chk(f"apply CLI: {_name} は rc=2・本体を呼ばない",
        fc._cli_run(NS(job=_p, confirm=None)) == 2 and FakeClient.last == {})

_ig = write_job("ig.json", {"op": "ignore_wallet_txns", "company_id": 1000008, "ids": [8],
                            "stop_on_error": True})
FakeClient.last = {}
rc = fc._cli_run(NS(job=_ig, confirm=None))
_m = json.load(open(_ig + ".approved", encoding="utf-8"))
chk("ignore CLI: dry_run に ids・stop_on_error が渡る・ロットIDなし",
    rc == 0 and FakeClient.last.get("op") == "ignore_wallet_txns" and FakeClient.last.get("ids") == [8]
    and FakeClient.last.get("stop_on_error") is True and _m.get("lot_id") is None)
FakeClient.last = {}
rc = fc._cli_run(NS(job=_ig, confirm=_m["nonce"]))
chk("ignore CLI: --confirm で本実行", rc == 0 and FakeClient.last.get("dry_run") is False)
for _name, _job in (("ids 欠落", {}), ("未知キー", {"ids": [1], "result_json": "x"})):
    _p = write_job(f"ig_bad_{len(_job)}.json", {"op": "ignore_wallet_txns", "company_id": 1, **_job})
    FakeClient.last = {}
    chk(f"ignore CLI: {_name} は rc=2", fc._cli_run(NS(job=_p, confirm=None)) == 2
        and FakeClient.last == {})
chk("_lot_wanted: create_deal は常に採番・apply / ignore は採番しない",
    fc._lot_wanted("create_deal_from_wallet_txns", {"items": []}) is True
    and fc._lot_wanted("apply_user_matchers", {"ids": [1]}) is False
    and fc._lot_wanted("ignore_wallet_txns", {"ids": [1]}) is False)

# ── (w) no_api_tag の CLI（2026-11-12） ──
chk("no_api_tag: 対象は既存の編集系5 op",
    fc._NO_API_TAG_OPS == {"edit_deal_details", "edit_deal_details_inplace", "bulk_update_deals",
                           "edit_manual_journal_details", "shift_issue_date"})
_nat_bad = []
for _op, _rest in _ex_ops.items():
    _p = write_job(f"nat_{_op}.json", {"op": _op, "company_id": 1000001, "no_api_tag": True,
                                       **_rest})
    FakeClient.last = {}
    _buf = io.StringIO()
    with contextlib.redirect_stdout(_buf), contextlib.redirect_stderr(_buf):
        _rc = fc._cli_run(NS(job=_p, confirm=None))
    _want_ok = _op in fc._NO_API_TAG_OPS
    if _want_ok and not (_rc == 0 and "API登録タグ: 付与しない（no_api_tag）" in _buf.getvalue()):
        _nat_bad.append((_op, "通らない", _rc))
    if not _want_ok and not (_rc == 2 and FakeClient.last == {}
                             and not os.path.exists(_p + ".approved")):
        _nat_bad.append((_op, "拒否されない", _rc))
chk(f"no_api_tag: 編集系は dry_run に1行出て通る・新規作成系/UM は rc=2（本体を呼ばない） / {_nat_bad}",
    not _nat_bad)
for _op, _rest in (("reconcile_wallet_txns", {"items": [{"wallet_txn_id": 1, "deals": []}]}),
                   ("create_deal_from_wallet_txns", {"items": [{"wallet_txn_id": 1}]}),
                   ("bulk_create_wallet_txns", {"items": [{}]})):
    _p = write_job(f"nat2_{_op}.json", {"op": _op, "company_id": 1000001, "no_api_tag": True,
                                        **_rest})
    FakeClient.last = {}
    chk(f"no_api_tag: {_op} で指定すると rc=2", fc._cli_run(NS(job=_p, confirm=None)) == 2
        and FakeClient.last == {})
_p = write_job("nat_str.json", {"op": "bulk_update_deals", "company_id": 1000001,
                                "no_api_tag": "yes", **_ex_ops["bulk_update_deals"]})
chk("no_api_tag: bool 以外は rc=2", fc._cli_run(NS(job=_p, confirm=None)) == 2)
_p = write_job("nat_false.json", {"op": "bulk_create_deals", "company_id": 1000001,
                                  "no_api_tag": False, **_ex_ops["bulk_create_deals"]})
chk("no_api_tag: false の明示は新規作成系でも通る（既定と同じ）",
    fc._cli_run(NS(job=_p, confirm=None)) == 0)


class _NatProbe(FakeClient):
    seen = None

    def bulk_update_deals(self, items, dry_run=False, validate=True, stop_on_error=False,
                          allow_exempt_mismatch=False):
        _NatProbe.seen = getattr(self, "no_api_tag", False)
        return super().bulk_update_deals(items, dry_run=dry_run, validate=validate,
                                         stop_on_error=stop_on_error,
                                         allow_exempt_mismatch=allow_exempt_mismatch)


_npc = _NatProbe(1000001)
_rc = fc._exec_op(_npc, "bulk_update_deals",
                  {"op": "bulk_update_deals", "no_api_tag": True, **_ex_ops["bulk_update_deals"]},
                  dry_run=True)
chk("no_api_tag: 実行中だけ client.no_api_tag=True・終われば元に戻る",
    _rc == 0 and _NatProbe.seen is True and getattr(_npc, "no_api_tag", False) is False)
_rc = fc._exec_op(_npc, "bulk_update_deals",
                  {"op": "bulk_update_deals", **_ex_ops["bulk_update_deals"]}, dry_run=True)
chk("no_api_tag: キーが無ければ client.no_api_tag は立たない", _NatProbe.seen is False)
_fp_e = {"op": "bulk_update_deals", "company_id": 1000001, **_ex_ops["bulk_update_deals"]}
chk("指紋: no_api_tag キーの無いジョブは改修前と同じ指紋（キーがあるときだけ core に入る）",
    fc._payload_fingerprint(_fp_job) == "cf377c57a9c35c2f"
    and fc._payload_fingerprint({**_fp_e, "no_api_tag": True}) != fc._payload_fingerprint(_fp_e))
_p = write_job("fp_nat.json", dict(_fp_e))
fc._cli_run(NS(job=_p, confirm=None))
_m = json.load(open(_p + ".approved", encoding="utf-8"))
json.dump({**_fp_e, "no_api_tag": True}, open(_p, "w", encoding="utf-8"), ensure_ascii=False)
chk("指紋: dry_run後に no_api_tag を後付けすると拒否(rc=2)",
    fc._cli_run(NS(job=_p, confirm=_m["nonce"])) == 2)

# ── (x) bulk_update_masters の CLI（2026-11-16） ──
import copy  # noqa: E402
chk("bulk_update_masters: _VALID_OPS に登録・読取り専用ではない・no_api_tag 対象外",
    "bulk_update_masters" in fc._VALID_OPS and "bulk_update_masters" not in fc._READONLY_OPS
    and "bulk_update_masters" not in fc._NO_API_TAG_OPS)
chk("_lot_wanted: bulk_update_masters は常に採番",
    fc._lot_wanted("bulk_update_masters", {"items": []}) is True)
_bum_items = [{"id": 900000001, "name": "定期1234567-03（理事長名義）", "old_name": "定期1234567-03"}]
_bum = {"op": "bulk_update_masters", "company_id": 99999999, "kind": "items", "note": "品目名に名義",
        "stop_on_error": True, "items": copy.deepcopy(_bum_items)}
_bp = write_job("bum.json", _bum)
FakeClient.last = {}
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    rc = fc._cli_run(NS(job=_bp, confirm=None))
_o = _buf.getvalue()
_m = json.load(open(_bp + ".approved", encoding="utf-8"))
_lot = FakeClient.last.get("lot_id")
chk("bulk_update_masters CLI: dry_run → rc=0・sidecar に lot_id・Fake に dry_run=True",
    rc == 0 and FakeClient.last.get("dry_run") is True and bool(_lot) and _lot.startswith("L")
    and _m.get("lot_id") == _lot and _m.get("op") == "bulk_update_masters")
chk("bulk_update_masters CLI: kind・items・stop_on_error・lot_id・job_path が本体に渡る",
    FakeClient.last.get("kind") == "items" and FakeClient.last.get("items") == _bum_items
    and FakeClient.last.get("stop_on_error") is True and FakeClient.last.get("job_path") == _bp
    and FakeClient.last.get("company_id") == 99999999)
chk("bulk_update_masters CLI: 確認表にマスタ用のロット文言が出て deals・MJ 用は出ない",
    "マスタには載せる欄が無い" in _o and "undo_job" in _o
    and "deals・MJ とも管理番号" not in _o and "find_lot" not in _o)
FakeClient.last = {}
rc = fc._cli_run(NS(job=_bp, confirm=_m["nonce"]))
chk("bulk_update_masters CLI: --confirm で本実行・同じ lot_id・sidecar 使い捨て",
    rc == 0 and FakeClient.last.get("dry_run") is False and FakeClient.last.get("lot_id") == _lot
    and not os.path.exists(_bp + ".approved"))
fc._cli_run(NS(job=_bp, confirm=None))
_m = json.load(open(_bp + ".approved", encoding="utf-8"))
_jj = json.load(open(_bp, encoding="utf-8"))
_jj["items"][0]["name"] = "定期1234567-03（別名義）"
json.dump(_jj, open(_bp, "w", encoding="utf-8"), ensure_ascii=False)
FakeClient.last = {}
chk("bulk_update_masters CLI: dry_run 後に items を変えると rc=2・本体を呼ばない",
    fc._cli_run(NS(job=_bp, confirm=_m["nonce"])) == 2 and FakeClient.last == {})
_bum_bad = []
for _name, _over in (("未知キー", {"skip_existing": True}), ("綴り違い", {"stop_on_eror": True}),
                     ("kind=partners", {"kind": "partners"}), ("kind 欠落", {"kind": None}),
                     ("kind 未知", {"kind": "account_items"}), ("items 空", {"items": []}),
                     ("items 非list", {"items": {"id": 1}}), ("no_api_tag true", {"no_api_tag": True})):
    _j = {**_bum, **_over}
    if _j.get("kind") is None:
        _j.pop("kind")
    _p = write_job(f"bum_bad_{abs(hash(_name)) % 100000}.json", _j)
    FakeClient.last = {}
    _eb = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(_eb):
        _rc = fc._cli_run(NS(job=_p, confirm=None))
    if not (_rc == 2 and FakeClient.last == {} and not os.path.exists(_p + ".approved")):
        _bum_bad.append((_name, _rc))
    if _name == "kind=partners" and "未実測" not in _eb.getvalue():
        _bum_bad.append((_name, "理由が出ない"))
chk(f"bulk_update_masters CLI: 未知キー・kind 不正（partners は理由つき）・items 空・no_api_tag は rc=2 / {_bum_bad}",
    not _bum_bad)
_fpb = {"op": "bulk_update_masters", "company_id": 99999999, "kind": "items",
        "items": copy.deepcopy(_bum_items)}
_fp0 = fc._payload_fingerprint(_fpb)
_fp_chg = []
for _name, _mut in (("name", lambda j: j["items"][0].__setitem__("name", "別名")),
                    ("old_name", lambda j: j["items"][0].__setitem__("old_name", "別旧名")),
                    ("kind", lambda j: j.__setitem__("kind", "tags")),
                    ("stop_on_error", lambda j: j.__setitem__("stop_on_error", True))):
    _j = copy.deepcopy(_fpb)
    _mut(_j)
    if fc._payload_fingerprint(_j) == _fp0:
        _fp_chg.append(_name)
chk(f"指紋: bulk_update_masters の name・old_name・kind・stop_on_error で変わる / 変わらない={_fp_chg}",
    not _fp_chg)
chk("指紋: note・lot_id では変わらない",
    fc._payload_fingerprint({**_fpb, "note": "メモ", "lot_id": "L1"}) == _fp0)
chk("指紋: 既存ジョブの指紋固定値は不変（cf377c57a9c35c2f）",
    fc._payload_fingerprint(_fp_job) == "cf377c57a9c35c2f")

# ── ローカル設定（利用者ごとの値・git 管理外。2026-12〜）──
# 設定ファイルは別プロセスで読ませる（モジュール読込時に1回だけ読むため）。HOME を空のフォルダに
# 向けて ~/.config/freee-mcp/local_config.json を見えなくし、本物の設定・認証ファイルに触れない。
import subprocess as _sp_lc  # noqa: E402
_lc_dir = tempfile.mkdtemp()
_lc_probe = ("import json,sys; sys.path.insert(0, sys.argv[1]); import freee_client as f; "
             "print(json.dumps({'tags': {str(k): v for k, v in f.API_TAG_IDS.items()}, "
             "'audit': str(f.AUDIT_LOG_DIR), 'repo_logs': str(f.REPO_ROOT / 'logs'), "
             "'selftest': f.SELFTEST_COMPANY_ID, 'path': str(f.local_config_path())}))")


def _lc_run(env_path=None):
    env = {k: v for k, v in os.environ.items() if k != "FREEE_LOCAL_CONFIG"}
    env["HOME"] = _lc_dir
    if env_path is not None:
        env["FREEE_LOCAL_CONFIG"] = env_path
    p = _sp_lc.run([sys.executable, "-c", _lc_probe, os.path.dirname(SPEC)],
                   capture_output=True, text=True, env=env)
    return json.loads(p.stdout or "{}"), p.stderr


_lc_none, _ = _lc_run()
chk("ローカル設定なし: タグ表は空・監査ログはリポジトリ直下 logs/・selftest 未設定",
    _lc_none.get("tags") == {} and _lc_none.get("audit") == _lc_none.get("repo_logs")
    and _lc_none.get("selftest") is None and _lc_none.get("path") == "None")
_lc_file = os.path.join(_lc_dir, "lc.json")
json.dump({"_comment": "説明", "api_tag_ids": {"_comment": "x", "1000001": 5000101, "abc": 1},
           "audit_log_dir": os.path.join(_lc_dir, "logs"), "selftest_company_id": 1000001},
          open(_lc_file, "w", encoding="utf-8"), ensure_ascii=False)
_lc_env, _ = _lc_run(_lc_file)
chk("ローカル設定あり（環境変数）: 数字キーだけ int で読み、'_' と数字でないキーは捨てる",
    _lc_env.get("tags") == {"1000001": 5000101})
chk("ローカル設定あり（環境変数）: 監査ログの場所・selftest の事業所が設定どおり",
    _lc_env.get("audit") == os.path.join(_lc_dir, "logs") and _lc_env.get("selftest") == 1000001)
_lc_miss, _lc_err = _lc_run(os.path.join(_lc_dir, "nothing.json"))
chk("ローカル設定: 環境変数のファイルが無ければ警告して設定なしで動く（既定の場所に落ちない）",
    _lc_miss.get("tags") == {} and "見つかりません" in _lc_err)
with open(os.path.join(_lc_dir, "broken.json"), "w", encoding="utf-8") as _f:
    _f.write("{壊れた")
_lc_bad, _lc_err = _lc_run(os.path.join(_lc_dir, "broken.json"))
chk("ローカル設定: 壊れた JSON でも落ちず設定なしで動く", _lc_bad.get("tags") == {} and "読めません" in _lc_err)

# ── 読取の道具 freee_get.py（2026-12-05〜・読取は MCP でなくこれ）: OpenAPI でパス・クエリを確かめる部分 ──
# 通信する部分（全件取り・GET だけ・標準出力）の検証は test_freee_get.py（本番 freee は叩かない）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import freee_get as _fg  # noqa: E402
_fg_spec = _fg.load_spec()
_fg_ep = _fg.find_endpoint(_fg_spec, "/api/1/deals")
chk("freee_get: deals は全件取りの対象（ページングあり・一覧キー deals）",
    bool(_fg_ep) and _fg_ep["paged"] and _fg_ep["list_key"] == "deals")
_fg_stop = []
for _fg_name, _fg_fn in (
        ("deals の start_date", lambda: _fg.check_query(_fg_ep, {"start_date": "2026-04-01"}, False)),
        ("wallet_txns の status", lambda: _fg.check_query(
            _fg.find_endpoint(_fg_spec, "/api/1/wallet_txns"), {"status": "1"}, False)),
        ("パスの事業所ID 違い", lambda: _fg.check_company(
            1, "/api/1/companies/2", _fg.find_endpoint(_fg_spec, "/api/1/companies/2"), {}))):
    try:
        _fg_fn()
    except _fg.StopBeforeSend:
        _fg_stop.append(_fg_name)
chk(f"freee_get: 知らないクエリ・事業所ID 違いは送らない / 止まった={_fg_stop}", len(_fg_stop) == 3)

print()
print(f"チェック件数: {_counts['ok'] + _counts['ng']}件 "
      f"(OK {_counts['ok']} / NG {_counts['ng']})")
for _n in _ng_names:
    print(f"  ❌ {_n}")
print("=== 全合格 ===" if ok_all else "=== 不合格あり ===")
sys.exit(0 if ok_all else 1)
