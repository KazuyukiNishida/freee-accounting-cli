#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""改修第2弾（A〜D）の完全オフラインセルフテスト。freee API への通信は一切行わない。

  A: 新op bulk_update_deals（dealヘッダのみ部分更新）
  B: edit_deal_details 系の Σ 表示・verify を符号付きに統一
  C: allow_bank_payments の opt-in（既定ブロック維持）
  D: _payload_fingerprint の穴埋め（ids・実行フラグ）

GET/PUT/POST はモックに差し替える。モックの put は freee の実挙動
（PUTは符号付きamount → GETは entry_side + 正値で返る）を再現する。

実行: python3 test_bulk_update_deals.py
"""
import copy
import io
import inspect
import os
import re
import sys
from contextlib import redirect_stdout

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, _SCRIPTS)

from freee_client import (  # noqa: E402
    FreeeClient, _VALID_OPS, _exec_op, _payload_fingerprint,
)

COMPANY_ID = 999
TAG_ID = 5555

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f"  … {detail}" if detail and not cond else ""))


def has(errors, needle):
    return any(needle in str(e) for e in (errors or []))


def new_client(company_id=COMPANY_ID):
    """__init__ を通さずインスタンス生成（トークン読込・通信を回避）"""
    c = FreeeClient.__new__(FreeeClient)
    c.company_id = company_id
    # api_tag_id の GET /tags を封じる（プロセス内キャッシュに直接載せる）
    FreeeClient._TAG_CACHE[company_id] = TAG_ID
    return c


class MockAPI:
    """deals の GET/PUT/POST モック。freee の符号⇔entry_side 変換を再現する。"""

    def __init__(self, deals=None):
        self.deals = {d["id"]: copy.deepcopy(d) for d in (deals or [])}
        self.puts = []
        self.posts = []

    def get(self, path, query=None):
        m = re.match(r"^/api/1/deals/(\d+)$", path)
        if m:
            did = int(m.group(1))
            if did not in self.deals:
                raise RuntimeError("API エラー 404: not found")
            return {"deal": copy.deepcopy(self.deals[did])}
        raise AssertionError(f"想定外のGET: {path}")

    def put(self, path, body, query=None):
        did = int(path.rsplit("/", 1)[1])
        self.puts.append((did, copy.deepcopy(body)))
        d = self.deals[did]
        for k in ("due_date", "issue_date", "partner_id", "ref_number", "type"):
            if k in body:
                d[k] = body[k]
        if "receipt_ids" in body:
            d["receipts"] = [{"id": r} for r in body["receipt_ids"]]
        # PUT(符号付き) → GET(entry_side + 正値) の復元。freee の実挙動そのもの
        out = []
        for x in body.get("details", []):
            amt = x.get("amount") or 0
            if d.get("type") == "expense":
                side = "credit" if amt < 0 else "debit"
            else:
                side = "debit" if amt < 0 else "credit"
            nd = dict(x)
            nd["amount"] = abs(amt)
            nd["entry_side"] = side
            out.append(nd)
        d["details"] = out
        d["amount"] = sum((x.get("amount") or 0) for x in body.get("details", []))
        return {"deal": copy.deepcopy(d)}

    def post(self, path, body, query=None):
        self.posts.append((path, copy.deepcopy(body)))
        return {"deal": {"id": 700 + len(self.posts), "issue_date": body.get("issue_date"),
                         "amount": sum((d.get("amount") or 0)
                                       for d in body.get("details", []))}}


def build(deals=None, company_id=COMPANY_ID):
    api = MockAPI(deals)
    c = new_client(company_id)
    c.get, c.put, c.post = api.get, api.put, api.post
    return c, api


def run(fn, *a, **kw):
    """stdout を捕まえて (戻り値, 出力文字列) を返す"""
    buf = io.StringIO()
    with redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


# 複合仕訳（給与型）: 借)給料手当 100,000 / 貸)預り金 8,210 → deal.amount = 91,790
# GET の単純合計は 108,210（＝旧実装が「Σamount」として出していた値）
COMPOSITE = {
    "id": 3900000006, "type": "expense", "amount": 91790,
    "issue_date": "2026-01-25", "due_date": None, "partner_id": 111,
    "ref_number": None,
    "details": [
        {"id": 501, "entry_side": "debit", "account_item_id": 803, "tax_code": 2,
         "amount": 100000, "vat": 0, "section_id": 12, "item_id": None,
         "description": "1月給与"},
        {"id": 502, "entry_side": "credit", "account_item_id": 189, "tax_code": 2,
         "amount": 8210, "vat": 0, "section_id": 12, "description": "源泉"},
    ],
    "receipts": [{"id": 91}, {"id": 92}],
    "payments": [{"id": 1, "amount": 91790}],
    "txn_number": "T-1", "status": "settled", "partner_code": "P1",
    "created_at": "2026-01-25", "updated_at": "2026-01-25",
}
SIMPLE = {
    "id": 3900000005, "type": "expense", "amount": 55000,
    "issue_date": "2026-01-28", "due_date": None, "partner_id": None,
    "details": [
        {"id": 601, "entry_side": "debit", "account_item_id": 600000002,
         "tax_code": 189, "amount": 55000, "vat": 5000},
    ],
    "receipts": [],
}
# Σ不変条件を満たさない壊れデータ（amount と 符号付きΣ が不一致）
BROKEN = {
    "id": 3900000007, "type": "expense", "amount": 12345,
    "issue_date": "2026-02-01", "details": [
        {"id": 701, "entry_side": "debit", "account_item_id": 1, "tax_code": 2,
         "amount": 99999},
    ],
}


# ══════════════════════════════════════════════════════════════
print("=== A-0. op登録・メソッド存在・シグネチャ ===")
check("_VALID_OPS に bulk_update_deals", "bulk_update_deals" in _VALID_OPS)
_c = new_client()
for m in ("bulk_update_deals", "_signed_detail_amount", "_signed_details_total"):
    check(f"存在: {m}", hasattr(_c, m))
sig = inspect.signature(FreeeClient.bulk_update_deals)
# 2026-10-27: 経過措置（控NN）の opt-in 引数 allow_exempt_mismatch を全編集op に追加
check("bulk_update_deals は既存編集op とシグネチャ互換",
      list(sig.parameters) == ["self", "items", "dry_run", "validate", "stop_on_error",
                               "allow_exempt_mismatch"],
      str(sig))
check("_DEAL_HEADER_UPDATABLE は5項目",
      FreeeClient._DEAL_HEADER_UPDATABLE ==
      ("due_date", "issue_date", "partner_id", "ref_number", "receipt_ids"),
      str(FreeeClient._DEAL_HEADER_UPDATABLE))


# ══════════════════════════════════════════════════════════════
print("=== A-1. ヘッダのみ受付（dry_run 表示） ===")
c, api = build([COMPOSITE, SIMPLE])
res, out = run(c.bulk_update_deals,
               [{"deal_id": 3900000005, "due_date": "2026-01-28"}], dry_run=True)
check("dry_run では PUT しない", api.puts == [], str(api.puts))
check("success は None（dry_run）", res[0]["success"] is None, str(res[0]))
check("dry_run 表示に変更ヘッダの old→new",
      "変更: {due_date: None→'2026-01-28'}" in out, out)
check("dry_run 表示に Σ(符号付き) と [不変]",
      "Σ(符号付き)=55,000 [不変]" in out, out)
check("dry_run 表示に証憑継承件数", "証憑0件継承" in out, out)

res, out = run(c.bulk_update_deals,
               [{"deal_id": 3900000006, "due_date": "2026-02-10", "partner_id": 222}],
               dry_run=True)
check("複合仕訳の Σ(符号付き) は deal.amount と一致（単純合計108,210ではない）",
      "Σ(符号付き)=91,790 [不変]" in out and "108,210" not in out, out)
check("複数ヘッダ項目が並ぶ",
      "due_date: None→'2026-02-10'" in out and "partner_id: 111→222" in out, out)
check("証憑2件を継承表示", "証憑2件継承" in out, out)


# ══════════════════════════════════════════════════════════════
print("=== A-2. details / changes / 空ヘッダ / 未知キー を拒否 ===")
c, api = build([SIMPLE])
res, out = run(c.bulk_update_deals,
               [{"deal_id": 3900000005, "details": [{"amount": 1}]}], dry_run=True)
check("details 指定は失敗", res[0]["success"] is False)
check("edit_deal_details へ誘導", has([res[0].get("error")], "edit_deal_details"), str(res[0]))
check("details 拒否時は GET すら不要（PUTなし）", api.puts == [])

res, _ = run(c.bulk_update_deals,
             [{"deal_id": 3900000005, "changes": {"601": {"tax_code": 2}}}], dry_run=True)
check("changes 指定は失敗", res[0]["success"] is False)
check("edit_deal_details_inplace へ誘導",
      has([res[0].get("error")], "edit_deal_details_inplace"), str(res[0]))

res, _ = run(c.bulk_update_deals, [{"deal_id": 3900000005}], dry_run=True)
check("ヘッダ項目ゼロは失敗", res[0]["success"] is False)
check("1つ以上必須の案内", has([res[0].get("error")], "1つ以上"), str(res[0]))

res, _ = run(c.bulk_update_deals,
             [{"deal_id": 3900000005, "type": "income"}], dry_run=True)
check("未対応フィールド(type)は失敗", res[0]["success"] is False)
check("未対応フィールド名を提示", has([res[0].get("error")], "type"), str(res[0]))

res, _ = run(c.bulk_update_deals, [{"due_date": "2026-01-01"}], dry_run=True)
check("deal_id 欠落は失敗", res[0]["success"] is False and "deal_id" in res[0]["error"])

res, _ = run(c.bulk_update_deals,
             [{"deal_id": 3900000005, "details": [{"amount": 1}]},
              {"deal_id": 3900000005, "due_date": "2026-01-28"}],
             dry_run=True, stop_on_error=True)
check("stop_on_error で後続を実行しない", len(res) == 1, str(res))

# ── 明示 null（クリア指定）の拒否（2026-07-31 追加） ──
#   freee は null による値のクリアを受け付けず _strip_none が PUT body から落とすため、
#   通すと「dry_run はクリアできる風に表示／実際は何も変わらない」＝確認表が嘘になる。
#   よって item 検証段階でエラー拒否する。
res, out = run(c.bulk_update_deals,
               [{"deal_id": 3900000005, "due_date": None}], dry_run=True)
check("due_date: null は失敗", res[0]["success"] is False, str(res[0]))
check("エラー文が『null によるクリアはfreee API非対応』＋Web UI案内",
      has([res[0].get("error")], "null によるクリアはfreee API非対応")
      and has([res[0].get("error")], "Web UI"), str(res[0]))
check("null_keys で拒否フィールドを返す", res[0].get("null_keys") == ["due_date"], str(res[0]))
check("null 拒否では PUT しない", api.puts == [], str(api.puts))
check("null 拒否では old→new の確認表を出さない", "変更: {" not in out, out)

res, _ = run(c.bulk_update_deals,
             [{"deal_id": 3900000005, "partner_id": None, "ref_number": None}], dry_run=True)
check("複数フィールドの null は全キーを列挙",
      res[0].get("null_keys") == ["partner_id", "ref_number"], str(res[0]))

res, _ = run(c.bulk_update_deals,
             [{"deal_id": 3900000005, "due_date": None},
              {"deal_id": 3900000005, "due_date": "2026-01-28"}], dry_run=True)
check("null item を拒否しても後続itemは続行",
      len(res) == 2 and res[0]["success"] is False and res[1]["success"] is None, str(res))

res, _ = run(c.bulk_update_deals,
             [{"deal_id": 3900000005, "due_date": None},
              {"deal_id": 3900000005, "due_date": "2026-01-28"}],
             dry_run=True, stop_on_error=True)
check("stop_on_error=True なら null 拒否で中断", len(res) == 1, str(res))


# ══════════════════════════════════════════════════════════════
print("=== A-3. Σ不変条件（明細を変えないopなので金額が動いたら中断） ===")
c, api = build([BROKEN])
res, out = run(c.bulk_update_deals,
               [{"deal_id": 3900000007, "due_date": "2026-02-05"}], dry_run=True)
check("Σ不一致の deal は失敗", res[0]["success"] is False, str(res[0]))
check("エラーに『データ不整合』", has(res[0].get("errors"), "データ不整合"), str(res[0]))
check("不変条件違反では PUT しない", api.puts == [])


# ══════════════════════════════════════════════════════════════
print("=== A-4. 本実行: 符号変換・id保持・タグ・証憑・verify ===")
c, api = build([COMPOSITE])
res, out = run(c.bulk_update_deals,
               [{"deal_id": 3900000006, "due_date": "2026-02-10"}], dry_run=False)
put_body = api.puts[0][1]
det = {d["id"]: d for d in put_body["details"]}
check("PUT は1回", len(api.puts) == 1)
check("credit行が負値で送られる", det[502]["amount"] == -8210, str(det[502]))
check("debit行は正値", det[501]["amount"] == 100000, str(det[501]))
check("entry_side は送らない（PUTに存在しないプロパティ）",
      all("entry_side" not in d for d in put_body["details"]), str(put_body["details"]))
check("detail_id を保持（in-place・行の作り直しなし）",
      sorted(det) == [501, 502], str(sorted(det)))
check("送信Σ(符号付き) == 既存 deal.amount",
      sum(d["amount"] for d in put_body["details"]) == 91790)
check("ヘッダ due_date が更新値", put_body.get("due_date") == "2026-02-10", str(put_body))
check("既存 issue_date / partner_id を継承",
      put_body.get("issue_date") == "2026-01-25" and put_body.get("partner_id") == 111,
      str(put_body))
check("証憑 receipt_ids を自動継承", put_body.get("receipt_ids") == [91, 92], str(put_body))
check("payments は送らない（銀行同期破壊防止）", "payments" not in put_body)
check("read-only を strip", not any(k in put_body for k in
                                    ("id", "txn_number", "amount", "status",
                                     "partner_code", "receipts", "created_at")),
      str(sorted(put_body)))
check("API登録タグを全明細に付与",
      all(TAG_ID in (d.get("tag_ids") or []) for d in put_body["details"]),
      str(put_body["details"]))
check("null は再帰strip（item_id: None が消える）",
      all("item_id" not in d for d in put_body["details"]), str(put_body["details"]))
check("verify 成功", res[0]["success"] is True and res[0]["verified"] is True, str(res[0]))
check("verify 出力は✓・4点を表示",
      "✓ verify" in out and "Σ(符号付き)=91,790/91,790" in out
      and "証憑=2/2" in out and "details=2/2" in out, out)
check("verify 出力に変更ヘッダ", "due_date: None→'2026-02-10'" in out, out)

# item側 receipt_ids 明示は既存継承より優先
c, api = build([COMPOSITE])
run(c.bulk_update_deals,
    [{"deal_id": 3900000006, "due_date": "2026-02-10", "receipt_ids": [77]}], dry_run=False)
check("item明示の receipt_ids が優先", api.puts[0][1].get("receipt_ids") == [77],
      str(api.puts[0][1].get("receipt_ids")))

# ヘッダ不一致を verify が検出する（PUTが効かなかったケース）
c, api = build([COMPOSITE])
orig_put = api.put


def put_ignoring_due_date(path, body, query=None):
    b = dict(body)
    b.pop("due_date", None)   # freee が無視した体
    return orig_put(path, b, query)


c.put = put_ignoring_due_date
res, out = run(c.bulk_update_deals,
               [{"deal_id": 3900000006, "due_date": "2026-02-10"}], dry_run=False)
check("ヘッダが反映されないと verified=False",
      res[0]["success"] is True and res[0]["verified"] is False, str(res[0]))
check("verify 出力に期待≠実際", "期待'2026-02-10'≠実際" in out, out)

# income deal（debit行が負値）
INC = {"id": 4001, "type": "income", "amount": 897900, "issue_date": "2026-03-01",
       "details": [
           {"id": 801, "entry_side": "credit", "account_item_id": 101, "tax_code": 21,
            "amount": 1000000, "vat": 90909},
           {"id": 802, "entry_side": "debit", "account_item_id": 250, "tax_code": 2,
            "amount": 102100, "vat": 0}],
       "receipts": []}
c, api = build([INC])
res, _ = run(c.bulk_update_deals, [{"deal_id": 4001, "ref_number": "R-99"}], dry_run=False)
d = {x["id"]: x for x in api.puts[0][1]["details"]}
check("income×debit行が負値", d[802]["amount"] == -102100, str(d[802]))
check("income×credit行は正値", d[801]["amount"] == 1000000, str(d[801]))
check("income deal も verify 成功", res[0]["verified"] is True, str(res[0]))


# ══════════════════════════════════════════════════════════════
print("=== A-5. _exec_op 経由（CLIディスパッチ） ===")
c, api = build([SIMPLE])
rc, out = run(_exec_op, c, "bulk_update_deals",
              {"op": "bulk_update_deals", "company_id": COMPANY_ID,
               "items": [{"deal_id": 3900000005, "due_date": "2026-01-28"}]},
              dry_run=True)
check("_exec_op が dispatch する（rc=0）", rc == 0, str(rc))
check("_exec_op 経由でも dry_run 表示", "DRY-RUN deal_id=3900000005" in out, out)
c, api = build([SIMPLE])
rc, out = run(_exec_op, c, "bulk_update_deals",
              {"op": "bulk_update_deals", "company_id": COMPANY_ID, "items": []},
              dry_run=True)
check("items 空は rc=2", rc == 2, str(rc))


# ══════════════════════════════════════════════════════════════
print("=== B-1. edit_deal_details の Σ 表示が両側符号付き ===")
# 複合仕訳の明細をそのまま送る（＝金額不変のはずのケース）
SIGNED_DETAILS = [
    {"id": 501, "account_item_id": 803, "tax_code": 2, "amount": 100000, "section_id": 12},
    {"id": 502, "account_item_id": 189, "tax_code": 2, "amount": -8210, "section_id": 12},
]
c, api = build([COMPOSITE])
res, out = run(c.edit_deal_details_bulk,
               [{"deal_id": 3900000006, "details": copy.deepcopy(SIGNED_DETAILS)}],
               dry_run=True, keep_detail_ids=True)
check("旧値側も符号付き（91,790→91,790）",
      "Σ(符号付き): 91,790→91,790" in out, out)
check("[不変] を表示", "[不変]" in out, out)
check("旧・単純合計 108,210 はもう出さない", "108,210" not in out, out)
check("results.old.details_total も符号付き",
      res[0]["old"]["details_total"] == 91790, str(res[0]["old"]))

# 金額が本当に動くケースは差分を表示する
CHANGED = copy.deepcopy(SIGNED_DETAILS)
CHANGED[0]["amount"] = 102000
c, api = build([COMPOSITE])
res, out = run(c.edit_deal_details_bulk,
               [{"deal_id": 3900000006, "details": CHANGED}],
               dry_run=True, keep_detail_ids=True)
check("金額が動くときは差分表示", "Σ(符号付き): 91,790→93,790" in out and "[差分 +2,000]" in out,
      out)
check("不変時のみ [不変]", "[不変]" not in out, out)

print("=== B-2. verify の合否も符号付き比較（正常ケースで⚠が出ない） ===")
c, api = build([COMPOSITE])
res, out = run(c.edit_deal_details_bulk,
               [{"deal_id": 3900000006, "details": copy.deepcopy(SIGNED_DETAILS)}],
               dry_run=False, keep_detail_ids=True)
check("複合仕訳でも verified=True（オオカミ少年化の解消）",
      res[0]["success"] is True and res[0]["verified"] is True, str(res[0]))
check("verify 行に ⚠ が出ない", "⚠" not in out, out)
check("verify 表示は Σ(符号付き)", "Σ(符号付き)=91,790/91,790" in out, out)
check("verify の after.details_total も符号付き",
      res[0]["after"]["details_total"] == 91790, str(res[0]["after"]))

# 送信と実際がズレたら従来どおり⚠（検知能力は落ちていない）
c, api = build([COMPOSITE])
orig_put2 = api.put


def put_dropping_row(path, body, query=None):
    b = copy.deepcopy(body)
    b["details"] = b["details"][:1]     # 1行落ちた体
    return orig_put2(path, b, query)


c.put = put_dropping_row
res, out = run(c.edit_deal_details_bulk,
               [{"deal_id": 3900000006, "details": copy.deepcopy(SIGNED_DETAILS)}],
               dry_run=False, keep_detail_ids=True)
check("本当の不整合は verified=False で検知", res[0]["verified"] is False, str(res[0]))
check("不整合時は ⚠ を出す", "⚠ verify" in out, out)

print("=== B-3. 符号復元ヘルパの規則（inplace と同一） ===")
S = FreeeClient._signed_detail_amount
check("expense×credit → 負", S({"entry_side": "credit", "amount": 100}, "expense") == -100)
check("expense×debit → 正", S({"entry_side": "debit", "amount": 100}, "expense") == 100)
check("income×debit → 負", S({"entry_side": "debit", "amount": 100}, "income") == -100)
check("income×credit → 正", S({"entry_side": "credit", "amount": 100}, "income") == 100)
check("amount=None は 0 扱い", S({"entry_side": "debit", "amount": None}, "expense") == 0)
check("_signed_details_total は COMPOSITE で deal.amount と一致",
      FreeeClient._signed_details_total(COMPOSITE["details"], "expense") == 91790)
check("_transform_details_inplace の符号規則と一致",
      FreeeClient._transform_details_inplace(COMPOSITE, {})["signed_total"]
      == FreeeClient._signed_details_total(COMPOSITE["details"], "expense"))


# ══════════════════════════════════════════════════════════════
print("=== C-1. validate_before_post の allow_bank_payments ===")
cli = new_client()
BANK_ITEM = {
    "type": "expense", "issue_date": "2026-06-01",
    "details": [{"account_item_id": 600000002, "tax_code": 189, "amount": 55000}],
    "payments": [{"date": "2026-06-01", "from_walletable_type": "bank_account",
                  "from_walletable_id": 7000004, "amount": 55000}],
}
check("既定（False）は従来どおりブロック",
      has(cli.validate_before_post(copy.deepcopy(BANK_ITEM), kind="deal"),
          "bank_account口座にpayments"))
check("エラー文が opt-in の付け方を案内",
      has(cli.validate_before_post(copy.deepcopy(BANK_ITEM), kind="deal"),
          "allow_bank_payments"))
check("True で通る",
      cli.validate_before_post(copy.deepcopy(BANK_ITEM), kind="deal",
                               allow_bank_payments=True) == [])
WALLET_ITEM = copy.deepcopy(BANK_ITEM)
WALLET_ITEM["payments"][0]["from_walletable_type"] = "wallet"
check("wallet(手動口座) payments は元々ブロックされない",
      cli.validate_before_post(WALLET_ITEM, kind="deal") == [])
check("他のバリデーションは無効化されない（issue_date欠落は依然エラー）",
      has(cli.validate_before_post({"type": "expense", "details": [],
                                    "payments": BANK_ITEM["payments"]},
                                   kind="deal", allow_bank_payments=True),
          "issue_date が必要"))

print("=== C-2. bulk_create_deals への透過・警告表示 ===")
c, api = build()
res, out = run(c.bulk_create_deals, [copy.deepcopy(BANK_ITEM)], dry_run=True)
check("既定はバリデーション失敗（dry_runすら通らない）", res[0]["success"] is False, str(res[0]))
check("警告行は出さない（opt-inしていない）", "opt-in" not in out, out)

c, api = build()
res, out = run(c.bulk_create_deals, [copy.deepcopy(BANK_ITEM)],
               dry_run=True, allow_bank_payments=True)
check("opt-in で dry_run 通過", res[0]["dry_run"] is True and res[0]["success"] is None,
      str(res[0]))
check("確認表の冒頭に赤字相当の警告行",
      "⚠ bank_account payments を明示許可（opt-in）" in out, out)
check("警告文に status=1 の事前確認義務",
      "消込待ち明細(status=1)" in out and "孤児化" in out, out)
check("警告は先頭行（DRY-RUN行より前）",
      out.index("opt-in") < out.index("DRY-RUN"), out)

c, api = build()
res, out = run(c.bulk_create_deals, [copy.deepcopy(BANK_ITEM)],
               dry_run=False, allow_bank_payments=True)
check("opt-in で本実行も通る（POST到達）", len(api.posts) == 1 and res[0]["success"] is True,
      str(res))

print("=== C-3. 他opへ波及しない ===")
for op in ("bulk_create_journals", "bulk_create_wallet_txns", "bulk_create_transfers"):
    p = inspect.signature(getattr(FreeeClient, op)).parameters
    check(f"{op} に allow_bank_payments は無い", "allow_bank_payments" not in p)
check("bulk_create_deals には有り",
      "allow_bank_payments" in inspect.signature(FreeeClient.bulk_create_deals).parameters)
check("_bulk_create の既定は False",
      inspect.signature(FreeeClient._bulk_create)
      .parameters["allow_bank_payments"].default is False)

# _exec_op が journals にフラグを渡さない（渡すと TypeError で落ちる）
c, api = build()
JOURNAL = {"issue_date": "2026-06-01",
           "details": [{"entry_side": "debit", "account_item_id": 1, "tax_code": 2,
                        "amount": 1000},
                       {"entry_side": "credit", "account_item_id": 2, "tax_code": 2,
                        "amount": 1000}]}
rc, out = run(_exec_op, c, "bulk_create_journals",
              {"op": "bulk_create_journals", "company_id": COMPANY_ID,
               "allow_bank_payments": True, "items": [copy.deepcopy(JOURNAL)]},
              dry_run=True)
check("journals ジョブに allow_bank_payments があっても TypeError にならない", rc == 0, out)
check("journals では opt-in 警告を出さない", "opt-in" not in out, out)

c, api = build()
rc, out = run(_exec_op, c, "bulk_create_deals",
              {"op": "bulk_create_deals", "company_id": COMPANY_ID,
               "items": [copy.deepcopy(BANK_ITEM)]}, dry_run=True)
check("_exec_op 既定（フラグ無し）は従来どおりブロック（rc=1）", rc == 1, out)
c, api = build()
rc, out = run(_exec_op, c, "bulk_create_deals",
              {"op": "bulk_create_deals", "company_id": COMPANY_ID,
               "allow_bank_payments": True, "items": [copy.deepcopy(BANK_ITEM)]},
              dry_run=True)
check("_exec_op が job.allow_bank_payments を透過（rc=0・警告あり）",
      rc == 0 and "opt-in" in out, out)


# ══════════════════════════════════════════════════════════════
print("=== D. _payload_fingerprint の穴埋め ===")
DEL_JOB = {"op": "bulk_delete_deals", "company_id": COMPANY_ID, "ids": [1, 2, 3]}
fp_ids = _payload_fingerprint(DEL_JOB)
check("ids 差し替えで指紋が変わる（dry_run後のすり替え封じ）",
      _payload_fingerprint({**DEL_JOB, "ids": [4, 5, 6]}) != fp_ids)
check("ids の並び替えでも指紋が変わる（順序も同一性の一部）",
      _payload_fingerprint({**DEL_JOB, "ids": [3, 2, 1]}) != fp_ids)
check("ids 1件追加で指紋が変わる",
      _payload_fingerprint({**DEL_JOB, "ids": [1, 2, 3, 4]}) != fp_ids)
check("同一 ids なら指紋は安定", _payload_fingerprint(dict(DEL_JOB)) == fp_ids)

CRE_JOB = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
           "items": [copy.deepcopy(BANK_ITEM)]}
fp_cre = _payload_fingerprint(CRE_JOB)
for flag, val in (("allow_bank_payments", True), ("keep_detail_ids", True),
                  ("skip_existing", False), ("stop_on_error", True),
                  ("verify_get", False)):
    check(f"{flag} を後付けすると指紋が変わる",
          _payload_fingerprint({**CRE_JOB, flag: val}) != fp_cre)
check("note の変更では指紋は変わらない（付帯情報）",
      _payload_fingerprint({**CRE_JOB, "note": "メモ"}) == fp_cre)
check("lot_id の有無では指紋は変わらない（設計どおり・回帰）",
      _payload_fingerprint({**CRE_JOB, "lot_id": "L20260101-deadbeef"}) == fp_cre)
check("op / company_id / items は従来どおり効く",
      _payload_fingerprint({**CRE_JOB, "company_id": 1}) != fp_cre
      and _payload_fingerprint({**CRE_JOB, "op": "bulk_create_journals"}) != fp_cre
      and _payload_fingerprint({**CRE_JOB, "items": []}) != fp_cre)


# ══════════════════════════════════════════════════════════════
ok = sum(1 for _, c_, _ in results if c_)
ng = len(results) - ok
print(f"\n=== 結果: PASS {ok} / FAIL {ng} （計 {len(results)}）===")
if ng:
    for n, c_, d in results:
        if not c_:
            print(f"  FAIL: {n}  {d}")
sys.exit(1 if ng else 0)
