#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pairs_to_reconcile_job.py のテスト（通信なし）。

FreeeClient を継承したスタブで _request を差し替え、架空の明細・取引・科目に対して
1対1／まとめ（差額あり3パターン＋差額なし）／各種除外／合計式／GETのみ／CLI 出力 を確かめる。
実行: python3 monitoring/scripts/test_pairs_to_reconcile_job.py
"""
import json
import sys
import tempfile
import unicodedata
import urllib.error
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pairs_to_reconcile_job as M  # noqa: E402

CID = 99990001
TODAY = date(2026, 10, 27)
ACC_FEE, ACC_SALES, ACC_OTHER = 501, 502, 503

RESULTS = {"ok": 0, "ng": 0}


def check(name, cond, info=""):
    if cond:
        RESULTS["ok"] += 1
        print(f"  OK  {name}")
    else:
        RESULTS["ng"] += 1
        print(f"  NG  {name}  {info}")


# ── 架空の freee ──

def txn(i, d, amt, side="income", status=1, due=None):
    return {"id": i, "company_id": CID, "date": d, "amount": amt, "due_amount": amt if due is None else due,
            "entry_side": side, "walletable_type": "bank_account", "walletable_id": 1,
            "description": f"明細{i}", "status": status}


def deal(i, typ, due, partner=None, status="unsettled", section=None):
    return {"id": i, "company_id": CID, "type": typ, "issue_date": "2026-07-01", "due_date": "2026-07-31",
            "partner_id": partner, "amount": due, "due_amount": due, "status": status,
            "details": [{"id": i * 10, "account_item_id": 900, "tax_code": 129, "amount": due,
                         "entry_side": "credit" if typ == "income" else "debit", "section_id": section}]}


def ref_deal(i, typ, d, acc, amt, tax, partner=None):
    return {"id": i, "type": typ, "issue_date": d, "partner_id": partner, "amount": amt,
            "details": [{"account_item_id": acc, "tax_code": tax, "amount": amt,
                         "entry_side": "debit" if typ == "expense" else "credit"}]}


class World:
    def __init__(self):
        self.txns = {}
        self.deals = {}
        self.accounts = [{"id": ACC_FEE, "name": "支払手数料"}, {"id": ACC_SALES, "name": "売上高"},
                         {"id": ACC_OTHER, "name": "雑収入"}]
        self.refs = []          # 税区分の踏襲元（一覧GETで返す）

    def handler(self, method, path, query, body):
        if method != "GET":
            raise AssertionError(f"GET 以外が呼ばれた: {method} {path}")
        parts = path.strip("/").split("/")
        if path == "/api/1/account_items":
            return {"account_items": self.accounts}
        if path == "/api/1/deals":
            if (query or {}).get("offset", 0):
                return {"deals": []}
            acc = query.get("account_item_id")
            rows = [d for d in self.refs if any(x["account_item_id"] == acc for x in d["details"])]
            return {"deals": rows}
        if parts[:3] == ["api", "1", "wallet_txns"] and len(parts) == 4:
            t = self.txns.get(int(parts[3]))
            if t is None:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            return {"wallet_txn": t}
        if parts[:3] == ["api", "1", "deals"] and len(parts) == 4:
            d = self.deals.get(int(parts[3]))
            if d is None:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            return {"deal": d}
        raise AssertionError(f"想定外のGET: {path} {query}")


class StubClient(M.FreeeClient):
    """実 FreeeClient の get/get_all を使い、_request だけ差し替える（認証・通信なし）"""
    world = None
    instances = []

    def __init__(self, company_id):
        self.company_id = company_id
        self.calls = []
        StubClient.instances.append(self)

    def _request(self, method, path, query=None, body=None):
        self.calls.append({"method": method, "path": path, "query": query, "body": body})
        return StubClient.world.handler(method, path, query, body)


def make_world():
    w = World()
    # 1対1
    w.txns[1001] = txn(1001, "2026-08-20", 33000)
    w.deals[2001] = deal(2001, "income", 33000, partner=301)
    # まとめ 出金 + 手数料 880（batch・取引先は全員同じ）
    w.txns[1002] = txn(1002, "2026-05-13", 321880, side="expense")
    w.deals[2002] = deal(2002, "expense", 300000, partner=302, section=77)
    w.deals[2003] = deal(2003, "expense", 21000, partner=302, section=77)
    # まとめ 入金 先方差引 660（partner）
    w.txns[1003] = txn(1003, "2026-07-31", 653340)
    w.deals[2004] = deal(2004, "income", 500000, partner=303)
    w.deals[2005] = deal(2005, "income", 110000, partner=303)
    w.deals[2006] = deal(2006, "income", 44000, partner=303)
    # まとめ 入金 過入金 1円
    w.txns[1004] = txn(1004, "2026-08-06", 442016)
    w.deals[2007] = deal(2007, "income", 400000, partner=304)
    w.deals[2008] = deal(2008, "income", 42015, partner=304)
    # まとめ 差額なし
    w.txns[1005] = txn(1005, "2026-06-29", 1000000)
    w.deals[2009] = deal(2009, "income", 700000, partner=305)
    w.deals[2010] = deal(2010, "income", 300000, partner=305)
    # 除外系
    w.txns[1006] = txn(1006, "2026-07-30", 70000, side="expense")       # ambiguous
    w.deals[2011] = deal(2011, "expense", 70000, partner=306)
    w.txns[1007] = txn(1007, "2026-09-28", 38000, side="expense")       # date_gap
    w.deals[2012] = deal(2012, "expense", 38000, partner=307)
    w.txns[1008] = txn(1008, "2026-08-01", 5000, status=2)                # 明細 消込済み
    w.deals[2013] = deal(2013, "income", 5000, partner=308)
    w.txns[1009] = txn(1009, "2026-08-02", 6000)                          # deal 決済済み
    w.deals[2014] = deal(2014, "income", 6000, partner=309, status="settled")
    w.txns[1010] = txn(1010, "2026-08-03", 100880, side="expense")        # batch で取引先不一致
    w.deals[2015] = deal(2015, "expense", 60000, partner=310)
    w.deals[2016] = deal(2016, "expense", 40000, partner=311)
    w.txns[1011] = txn(1011, "2026-08-04", 7000)                          # 1対1 残額不一致
    w.deals[2017] = deal(2017, "income", 7700, partner=312)
    w.txns[1012] = txn(1012, "2026-08-05", 8000)                          # 向き不一致
    w.deals[2018] = deal(2018, "expense", 8000, partner=313)
    w.txns[1013] = txn(1013, "2026-08-06", 9000)                          # 残額変化（まとめ）
    w.deals[2019] = deal(2019, "income", 5000, partner=314)
    w.deals[2020] = deal(2020, "income", 3000, partner=314)               # 生成時は4000→今3000
    w.txns[1014] = txn(1014, "2026-08-07", 33000)                         # 重複（deal 2001 再使用）
    w.txns[1016] = txn(1016, "2026-08-08", 3000, due=1000)                # 明細 一部消込
    w.deals[2021] = deal(2021, "income", 3000, partner=315)
    # 1015 は 404（明細が削除済み）
    # 税区分の踏襲元
    w.refs = [
        ref_deal(5001, "expense", "2026-09-30", ACC_FEE, 3300, 137),           # 直近だが別額（決済手数料など）
        ref_deal(5002, "expense", "2026-06-30", ACC_FEE, 660, 136, partner=303),  # 同取引先・同額
        ref_deal(5003, "expense", "2026-05-31", ACC_FEE, 880, 136),             # 同額
        ref_deal(5004, "income", "2026-09-01", ACC_SALES, 1, 129),              # 過入金 1円の前例
        ref_deal(5005, "income", "2026-09-15", ACC_SALES, 50000, 129, partner=304),
    ]
    return w


def make_pairs(truncated=False):
    return {"generated_at": "2026-10-27T00:41:56", "companies": [
        {"company_id": 11111111, "name": "別法人", "ran_at": "x", "pairs_count": 1, "truncated": False,
         "pairs": [{"date": "2026-01-01", "amount": 1, "wallet_txn_id": 1, "deal_id": 1}]},
        {"company_id": CID, "name": "テスト法人", "ran_at": "2026-10-27T00:30:00", "pairs_count": 16,
         "truncated": truncated, "pairs": [
             {"date": "2026-08-20", "amount": 33000, "wallet_txn_id": 1001, "deal_id": 2001},
             {"date": "2026-07-30", "amount": 70000, "wallet_txn_id": 1006, "deal_id": 2011,
              "ambiguous": True, "txn_candidates": 2},
             {"date": "2026-09-28", "amount": 38000, "wallet_txn_id": 1007, "deal_id": 2012, "date_gap": 1},
             {"date": "2026-08-01", "amount": 5000, "wallet_txn_id": 1008, "deal_id": 2013},
             {"date": "2026-08-02", "amount": 6000, "wallet_txn_id": 1009, "deal_id": 2014},
             {"date": "2026-08-04", "amount": 7000, "wallet_txn_id": 1011, "deal_id": 2017},
             {"date": "2026-08-05", "amount": 8000, "wallet_txn_id": 1012, "deal_id": 2018},
             {"date": "2026-08-07", "amount": 33000, "wallet_txn_id": 1014, "deal_id": 2001},
             {"date": "2026-08-09", "amount": 4000, "wallet_txn_id": 1015, "deal_id": 2001},
             {"date": "2026-08-08", "amount": 3000, "wallet_txn_id": 1016, "deal_id": 2021},
             {"date": "2026-05-13", "amount": 321880, "wallet_txn_id": 1002, "deal_id": 2002, "group": True,
              "deal_ids": [2002, 2003], "deals_amount": 321000, "fee": 880, "side": "expense",
              "group_basis": "batch"},
             {"date": "2026-07-31", "amount": 653340, "wallet_txn_id": 1003, "deal_id": 2004, "group": True,
              "deal_ids": [2004, 2005, 2006], "deals_amount": 654000, "fee": 660, "side": "income",
              "group_basis": "partner"},
             {"date": "2026-08-06", "amount": 442016, "wallet_txn_id": 1004, "deal_id": 2007, "group": True,
              "deal_ids": [2007, 2008], "deals_amount": 442015, "fee": -1, "side": "income",
              "group_basis": "partner"},
             {"date": "2026-06-29", "amount": 1000000, "wallet_txn_id": 1005, "deal_id": 2009, "group": True,
              "deal_ids": [2009, 2010], "deals_amount": 1000000, "fee": 0, "side": "income",
              "group_basis": "partner"},
             {"date": "2026-08-03", "amount": 100880, "wallet_txn_id": 1010, "deal_id": 2015, "group": True,
              "deal_ids": [2015, 2016], "deals_amount": 100000, "fee": 880, "side": "expense",
              "group_basis": "batch"},
             {"date": "2026-08-06", "amount": 9000, "wallet_txn_id": 1013, "deal_id": 2019, "group": True,
              "deal_ids": [2019, 2020], "deals_amount": 9000, "fee": 0, "side": "income",
              "group_basis": "partner"},
         ]}]}


def run(world=None, pairs=None, **kw):
    StubClient.world = world or make_world()
    StubClient.instances = []
    c = StubClient(company_id=CID)
    r = M.JobBuilder(c, today=TODAY).build(pairs or make_pairs(), CID, **kw)
    return r, c


def items_by_txn(r):
    return {it["wallet_txn_id"]: it for it in r["job"]["items"]}


def excl_by_txn(r):
    return {e["wallet_txn_id"]: e for e in r["excluded"]}


def assert_common(name, r, c, world):
    items = r["job"]["items"]
    ok_sum = all(
        sum(d["amount"] for d in it["deals"])
        + sum(ln["amount"] for ln in (it.get("adjustment_deal") or {}).get("deal_lines", []))
        == world.txns[it["wallet_txn_id"]]["amount"] for it in items)
    check(f"{name}: 合計式 Σdeals＋Σadjustment＝明細金額（全{len(items)}件）", ok_sum)
    check(f"{name}: 通信は GET のみ", all(x["method"] == "GET" for x in c.calls),
          [x for x in c.calls if x["method"] != "GET"])
    check(f"{name}: tag_ids を書かない", "tag_ids" not in json.dumps(r["job"]))
    check(f"{name}: adjustment の issue_date＝明細日・partner_id あり", all(
        it["adjustment_deal"]["issue_date"] == world.txns[it["wallet_txn_id"]]["date"]
        and it["adjustment_deal"].get("partner_id")
        for it in items if it.get("adjustment_deal")))
    check(f"{name}: ジョブの形（op・company_id・stop_on_error）",
          r["job"]["op"] == "reconcile_wallet_txns" and r["job"]["company_id"] == CID
          and r["job"]["stop_on_error"] is False)
    check(f"{name}: 対象＋除外＝pairs 件数", len(items) + len(r["excluded"]) == r["pairs_count"],
          (len(items), len(r["excluded"]), r["pairs_count"]))


def test_default():
    print("■ 既定（フェーズ1: 1対1・差額なしのみ）")
    w = make_world()
    r, c = run(w)
    it, ex = items_by_txn(r), excl_by_txn(r)
    check("1対1 が対象", list(it) == [1001], list(it))
    check("1対1 の deals＝[{deal_id, amount: 明細金額}]・adjustment なし",
          it[1001] == {"wallet_txn_id": 1001, "deals": [{"deal_id": 2001, "amount": 33000}]}, it.get(1001))
    check("ambiguous は除外", ex[1006]["reason"] == M.R_AMBIGUOUS, ex.get(1006))
    check("date_gap は除外", ex[1007]["reason"] == M.R_DATE_GAP, ex.get(1007))
    check("group は除外（6組）", sum(1 for e in r["excluded"] if e["reason"] == M.R_GROUP) == 6)
    check("明細 status≠1 は除外", ex[1008]["reason"] == M.R_TXN_STATUS and "status=2" in ex[1008]["detail"])
    check("明細 一部消込（due≠amount）は除外", ex[1016]["reason"] == M.R_TXN_STATUS)
    check("取引 unsettled でない は除外", ex[1009]["reason"] == M.R_DEAL_STATUS, ex.get(1009))
    check("1対1 で残額≠明細金額 は除外", ex[1011]["reason"] == M.R_ONE_DIFF, ex.get(1011))
    check("向き不一致は除外", ex[1012]["reason"] == M.R_SIDE, ex.get(1012))
    check("同じ deal の再使用は除外（重複）", ex[1014]["reason"] == M.R_DUP, ex.get(1014))
    check("明細 404 は除外", ex[1015]["reason"] == M.R_TXN_NOT_FOUND, ex.get(1015))
    check("group を GET していない（事前除外）",
          not any(x["path"] in ("/api/1/wallet_txns/1002", "/api/1/deals/2002") for x in c.calls))
    check("差額ありは0件", r["n_adjust"] == 0)
    check("note に生成時刻・件数・除外数", "2026-10-27T00:41:56" in r["job"]["note"]
          and "16組" in r["job"]["note"] and "対象1件" in r["job"]["note"]
          and f"除外{len(r['excluded'])}件" in r["job"]["note"], r["job"]["note"])
    check("FreeeClient に company_id を明示", StubClient.instances[0].company_id == CID)
    assert_common("既定", r, c, w)


def test_group():
    print("■ --include-group（差額あり3パターン＋差額なし）")
    w = make_world()
    r, c = run(w, include_group=True)
    it, ex = items_by_txn(r), excl_by_txn(r)
    check("対象＝1対1 1件＋まとめ 4件", list(it) == [1001, 1002, 1003, 1004, 1005], list(it))
    # 出金 + 手数料
    a = it[1002]
    check("出金: deals は GET の due_amount", a["deals"] == [{"deal_id": 2002, "amount": 300000},
                                                         {"deal_id": 2003, "amount": 21000}], a["deals"])
    ln = a["adjustment_deal"]["deal_lines"][0]
    check("出金 x>0 → 支払手数料 +880・摘要「振込手数料」",
          ln["account_item_id"] == ACC_FEE and ln["amount"] == 880 and ln["description"] == "振込手数料", ln)
    check("出金: 税区分は同額の前例（deal 5003 tax136）を踏襲（直近の別額 tax137 より優先）", ln["tax_code"] == 136, ln)
    check("出金: 対象 deal の部門が揃えば section_id を付ける", ln.get("section_id") == 77, ln)
    check("出金: partner は deal の取引先（batch でも全件一致なら可）", a["adjustment_deal"]["partner_id"] == 302)
    # 入金 先方差引
    b = it[1003]
    ln = b["adjustment_deal"]["deal_lines"][0]
    check("入金 fee>0 → 支払手数料 −660・摘要「振込手数料（先方差引）」",
          ln["account_item_id"] == ACC_FEE and ln["amount"] == -660
          and ln["description"] == "振込手数料（先方差引）", ln)
    check("入金 先方差引: 同取引先・同額の前例 tax136", ln["tax_code"] == 136, ln)
    check("入金 先方差引: partner_id・issue_date",
          b["adjustment_deal"]["partner_id"] == 303 and b["adjustment_deal"]["issue_date"] == "2026-07-31")
    check("入金 先方差引: 部門なしの deal には section_id を付けない", "section_id" not in ln)
    # 入金 過入金
    ln = it[1004]["adjustment_deal"]["deal_lines"][0]
    check("入金 fee<0 → 売上高 +1・摘要「過入金」",
          ln["account_item_id"] == ACC_SALES and ln["amount"] == 1 and ln["description"] == "過入金", ln)
    check("過入金: 同額（1円）の前例 tax129 を踏襲", ln["tax_code"] == 129, ln)
    # 差額なし
    check("まとめ 差額なし → adjustment なし", "adjustment_deal" not in it[1005], it[1005])
    check("差額あり＝3件", r["n_adjust"] == 3, r["n_adjust"])
    check("batch で取引先が揃わない → 除外", ex[1010]["reason"] == M.R_PARTNER, ex.get(1010))
    check("残額が生成時から変化 → 除外", ex[1013]["reason"] == M.R_CHANGED, ex.get(1013))
    check("税区分混在の警告が出る（支払手数料 tax136/137）",
          any("支払手数料" in x and "混在" in x for x in r["warnings"]), r["warnings"])
    check("ambiguous / date_gap は --include-group だけでは除外のまま",
          ex[1006]["reason"] == M.R_AMBIGUOUS and ex[1007]["reason"] == M.R_DATE_GAP)
    assert_common("group", r, c, w)


def test_include_flags():
    print("■ --include-ambiguous / --include-date-gap")
    w = make_world()
    r, c = run(w, include_ambiguous=True, include_date_gap=True)
    it = items_by_txn(r)
    check("ambiguous・date_gap が 1対1 として対象", 1006 in it and 1007 in it, list(it))
    check("ambiguous の deals", it[1006]["deals"] == [{"deal_id": 2011, "amount": 70000}])
    check("group は除外のまま", all(e["reason"] == M.R_GROUP for e in r["excluded"] if e["group"]))
    assert_common("flags", r, c, w)


def test_account_unknown():
    print("■ 科目を決められない")
    w = make_world()
    w.accounts = [a for a in w.accounts if a["name"] != "支払手数料"]
    r, c = run(w, include_group=True)
    ex, it = excl_by_txn(r), items_by_txn(r)
    check("支払手数料が無い → 手数料の2件は除外", ex[1002]["reason"] == M.R_ACCOUNT
          and ex[1003]["reason"] == M.R_ACCOUNT, (ex.get(1002), ex.get(1003)))
    check("過入金（売上高）は影響なし", 1004 in it)
    w = make_world()
    w.refs = [x for x in w.refs if x["details"][0]["account_item_id"] != ACC_SALES]
    r, c = run(w, include_group=True)
    ex = excl_by_txn(r)
    check("売上高の前例が無い → 過入金は除外", ex[1004]["reason"] == M.R_ACCOUNT
          and "既存仕訳が" in ex[1004]["detail"], ex.get(1004))
    w = make_world()
    w.accounts.append({"id": 599, "name": "支払手数料"})
    r, c = run(w, include_group=True)
    check("同名の科目が2つ → 除外", excl_by_txn(r)[1002]["reason"] == M.R_ACCOUNT)
    w = make_world()
    w.accounts[1]["name"] = unicodedata.normalize("NFD", "売上高")   # macOS 由来の分解形が混ざっても当たる
    r, c = run(w, include_group=True)
    check("科目名は NFC 正規化して比較", 1004 in items_by_txn(r))


def test_partner_none():
    print("■ 取引先なし（partner 必須）")
    w = make_world()
    for i in (2004, 2005, 2006):
        w.deals[i]["partner_id"] = None
    r, c = run(w, include_group=True)
    check("deal に取引先が無い → 除外", excl_by_txn(r)[1003]["reason"] == M.R_PARTNER)


def test_truncated():
    print("■ truncated の事業所")
    w = make_world()
    r, c = run(w, pairs=make_pairs(truncated=True), include_group=True)
    check("全ペア除外（上限切れ）", not r["job"]["items"]
          and all(e["reason"] == M.R_TRUNCATED for e in r["excluded"]) and len(r["excluded"]) == 16)
    check("GET していない", not c.calls)
    r, c = run(make_world(), pairs=make_pairs(truncated=True), include_truncated=True)
    check("--include-truncated で変換", 1001 in items_by_txn(r))


def test_unknown_company():
    print("■ pairs.json に無い事業所")
    StubClient.world = make_world()
    try:
        M.JobBuilder(StubClient(company_id=42), today=TODAY).build(make_pairs(), 42)
        check("LookupError", False)
    except LookupError:
        check("LookupError", True)


def test_http_error_stops():
    print("■ 404 以外の HTTP エラーは全体停止")
    w = make_world()
    orig = w.handler

    def h(method, path, query, body):
        if path == "/api/1/wallet_txns/1001":
            raise urllib.error.HTTPError(path, 500, "Server Error", {}, None)
        return orig(method, path, query, body)
    w.handler = h
    try:
        run(w)
        check("500 で例外", False)
    except urllib.error.HTTPError as e:
        check("500 で例外", e.code == 500)


def test_main_cli():
    print("■ CLI（main）")
    with tempfile.TemporaryDirectory() as td:
        pairs_p = Path(td) / "pairs.json"
        pairs_p.write_text(json.dumps(make_pairs(), ensure_ascii=False), encoding="utf-8")
        out = Path(td) / "job.json"
        StubClient.world = make_world()
        rc = M.main(["--company-id", str(CID), "--out", str(out), "--pairs", str(pairs_p), "--include-group"],
                    client_factory=StubClient, today=TODAY)
        check("終了コード 0・ファイル出力", rc == 0 and out.exists(), rc)
        job = json.loads(out.read_text(encoding="utf-8"))
        check("出力ジョブ items 5件・差額あり3件", len(job["items"]) == 5
              and sum(1 for x in job["items"] if x.get("adjustment_deal")) == 3)
        check("note に生成時刻", "2026-10-27T00:41:56" in job["note"], job["note"])
        # 対象0件
        p2 = make_pairs()
        p2["companies"][1]["pairs"] = [x for x in p2["companies"][1]["pairs"] if x.get("group")]
        pairs_p.write_text(json.dumps(p2, ensure_ascii=False), encoding="utf-8")
        out2 = Path(td) / "job2.json"
        StubClient.world = make_world()
        rc = M.main(["--company-id", str(CID), "--out", str(out2), "--pairs", str(pairs_p)],
                    client_factory=StubClient, today=TODAY)
        check("対象0件 → 終了コード 2・書き出さない", rc == 2 and not out2.exists(), rc)
        rc = M.main(["--company-id", "42", "--out", str(out2), "--pairs", str(pairs_p)],
                    client_factory=StubClient, today=TODAY)
        check("事業所なし → 終了コード 1", rc == 1, rc)


if __name__ == "__main__":
    test_default()
    test_group()
    test_include_flags()
    test_account_unknown()
    test_partner_none()
    test_truncated()
    test_unknown_company()
    test_http_error_stops()
    test_main_cli()
    total = RESULTS["ok"] + RESULTS["ng"]
    if RESULTS["ng"]:
        print(f"\n✗ {RESULTS['ng']}/{total} 件 不合格")
        sys.exit(1)
    print(f"\n✓ 全 {total} 件合格")
