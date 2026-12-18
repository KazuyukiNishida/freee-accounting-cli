#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""消込アシストの pairs.json → 共通CLI op `reconcile_wallet_txns` のジョブJSON 変換（読み取り専用）

背景: 2026-10-26 に freee の消込API（reconcile 等）が公開されたことへの対応
方針:
  ① 消込アシスト（Chrome拡張）は表示のみ。消込は共通CLI（dry_run → 承認 → --confirm）で行う
  ② 差額（振込手数料・過入金）の科目は「その事業所の既存の同種仕訳」を踏襲。無ければそのペアは除外
  ③ フェーズ1は 1対1・差額なしだけ（既定）。まとめ（group）は --include-group で明示したときだけ

このスクリプトは **GET しかしない**（POST/PUT/DELETE は一切しない）。消込そのものは
出力したジョブを `python3 scripts/freee_client.py run <job.json>`（dry_run → 確認表 → --confirm）で行う。
op の中で pairs.json を読まないのは「確認表＝実際に書く内容」を指紋で担保するため。

──────────────────────────────────────────────
使い方
──────────────────────────────────────────────
  python3 monitoring/scripts/pairs_to_reconcile_job.py --company-id 1000002 --out <出力先.json>
      [--pairs <pairs.json>]        既定 monitoring/data/pairs.json（run_check.py 全社実行で日次生成）
      [--include-group]             まとめ（group: true＝1明細×複数deal）も対象にする。差額は adjustment_deal
      [--include-ambiguous]         ambiguous: true（同日同額の明細が複数・組合せが複数）も対象にする
      [--include-date-gap]          date_gap（1対1の日付ずれ・取引先未確認）も対象にする
      [--include-truncated]         pairs.json が上限切れ（truncated）の事業所でも変換する

  終了コード: 0＝ジョブを書いた／2＝対象0件（ジョブは書かない）／1＝入力エラー（事業所が pairs.json に無い等）
  GET が 404 以外で失敗したら（401/403/429/500 等）その場で止まる＝中途半端なジョブを書かない。

──────────────────────────────────────────────
出力（ジョブの形・確定）
──────────────────────────────────────────────
  {"op": "reconcile_wallet_txns", "company_id": 1000002, "stop_on_error": false,
   "note": "…pairs.json 生成時刻・件数・除外件数・差額の科目と根拠…",
   "items": [
     {"wallet_txn_id": 2900000001, "deals": [{"deal_id": 3900000001, "amount": 10000}]},
     {"wallet_txn_id": 2900000002,
      "deals": [{"deal_id": 3910000001, "amount": 20000}, {"deal_id": 3910000002, "amount": 5000}, ...],
      "adjustment_deal": {"issue_date": "2026-03-30", "partner_id": 800000001,
                          "deal_lines": [{"account_item_id": 600000001, "tax_code": 136,
                                          "amount": -770, "description": "振込手数料（先方差引）"}]}}]}
  - items の並びは pairs.json の並び（1対1 → まとめ の順に出てくる）
  - `tag_ids` は書かない（op 側が「API登録」タグを自動付与する）
  - 制約（全 item で成立を確認してから書く）:
      sum(deals.amount) + sum(adjustment_deal.deal_lines.amount) == 明細金額
      adjustment_deal.issue_date ＝ 明細日（明細日以前が API の条件）／partner_id 必須
  - 標準出力: 「対象 N 件／除外 M 件（理由別）／差額あり K 件」、除外一覧（明細ID・日付・金額・理由）、
    対象一覧、差額の科目・税区分とその根拠 deal

──────────────────────────────────────────────
変換の規則
──────────────────────────────────────────────
pairs.json の構造（ambiguous / group / deal_ids / deals_amount / fee / side / group_basis /
date_gap / truncated）は monitoring/scripts/export_pairs.py の docstring が正本。

1. 事前に除外（GET 前・既定）
   - truncated の事業所（ペア一覧が sample 上限で切れている）… 全ペア除外
   - group: true（まとめ）… --include-group が無ければ除外
   - ambiguous: true（どの明細／どの組合せか一意でない）… --include-ambiguous が無ければ除外
   - date_gap（日付ずれ。明細に取引先が無く取引先未確認）… --include-date-gap が無ければ除外
2. GET で現状を確認（pairs.json は日次生成で古い）
   - 明細を単体GET: status == 1（消込待ち）・due_amount == amount（一部消込なし）・
     金額と日付が pairs.json と一致。違えば除外
   - 各 deal を単体GET: status == "unsettled"・due_amount > 0・向きが一致
     （入金明細↔income／出金明細↔expense）。違えば除外
   - 404（削除済み）は除外。それ以外の HTTP エラーは全体停止
3. 1対1: deals = [{deal_id, amount: 明細金額}]。deal の残額（due_amount）≠ 明細金額なら除外
   （差額ありの 1対1 は pairs.json の作り方上ありえない＝残額が動いた）
4. まとめ（--include-group）: deals = deal_ids 各件の **GET した due_amount**（pairs.json の値は使わない）
   差額 x = 明細金額 − Σdue_amount。pairs.json 生成時の差額（出金 +fee／入金 −fee）と違えば
   「残額が変化」として除外（別の消込が途中で入った可能性）。x ≠ 0 なら adjustment_deal を作る:
     出金（side=expense）  0 <  x ≤ 2,000 → 支払手数料 amount=+x  摘要「振込手数料」
     入金 fee>0（先方差引） −2,000 ≤ x < 0 → 支払手数料 amount=x（負値） 摘要「振込手数料（先方差引）」
     入金 fee<0（過入金）  0 <  x ≤ 2     → 売上高   amount=+x  摘要「過入金」
     それ以外 → 除外（差額が想定外）。上限は checks.py の group_fee_max / group_overpay_max と同じ
   - 科目: GET /api/1/account_items で名前（NFC 正規化）が「支払手数料」／「売上高」に完全一致する科目。
     0件・複数件なら除外（科目を決められない）
   - 税区分: その事業所の既存 deal（直近 730日・GET /api/1/deals?account_item_id=…）の同科目明細の
     tax_code を踏襲。候補の選び方（上ほど優先）:
       同じ取引先かつ同じ金額 → 同じ金額 → 同じ取引先 → 発生日が新しい
     （支払手数料には決済手数料など税区分の違う仕訳が混ざりうるため、振込手数料と同額の仕訳を優先する）
     候補が無ければ除外（科目を決められない）。候補内で税区分が混在するときは警告を出す
   - partner_id: 対象 deal の partner_id がすべて同じ（None なし）ならそれ。
     group_basis が batch/subset で取引先が揃わない・partner なし → 除外（取引先が一つに決まらない＝要確認）
   - section_id: 対象 deal の全明細の部門が1つに揃っているときだけ付ける（部門必須の事業所対策）。
     揃わなければ付けず警告
   - issue_date: 明細日
5. ジョブ内の重複: 同じ明細・同じ deal が2回出たら後の方を除外

──────────────────────────────────────────────
テスト
──────────────────────────────────────────────
  python3 monitoring/scripts/test_pairs_to_reconcile_job.py   （通信なし・FreeeClient の _request をスタブ）
"""
import argparse
import json
import sys
import unicodedata
import urllib.error
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent            # monitoring/scripts/
MONITORING = HERE.parent                           # monitoring/
PROJECT = MONITORING.parent                        # freee-project/
DEFAULT_PAIRS = MONITORING / "data" / "pairs.json"

sys.path.insert(0, str(PROJECT / "scripts"))
from freee_client import FreeeClient  # noqa: E402

OP = "reconcile_wallet_txns"

# 差額の上限（checks.py DEFAULT の group_fee_max / group_overpay_max と同じ値）
FEE_MAX = 2000
OVERPAY_MAX = 2

ACCOUNT_FEE = "支払手数料"
ACCOUNT_SALES = "売上高"
DESC_FEE = "振込手数料"
DESC_FEE_DEDUCTED = "振込手数料（先方差引）"
DESC_OVERPAY = "過入金"

REF_LOOKBACK_DAYS = 730   # 税区分の踏襲元を探す期間（今日から遡る日数）

# 除外理由（集計キー）
R_TRUNCATED = "上限切れの事業所（truncated）"
R_GROUP = "まとめ（group）"
R_AMBIGUOUS = "あいまい（候補が複数）"
R_DATE_GAP = "日付ずれ（date_gap・取引先未確認）"
R_TXN_NOT_FOUND = "明細が見つからない（404）"
R_TXN_STATUS = "明細が消込待ちでない"
R_TXN_MISMATCH = "明細の金額・日付が pairs.json と不一致"
R_DEAL_NOT_FOUND = "取引が見つからない（404）"
R_DEAL_STATUS = "取引が未決済でない"
R_SIDE = "入出金の向きが不一致"
R_ONE_DIFF = "1対1で取引残額≠明細金額"
R_CHANGED = "残額が pairs.json 生成時から変化"
R_DIFF_RANGE = "差額が想定外"
R_PARTNER = "取引先が一つに決まらない（要確認）"
R_ACCOUNT = "科目を決められない"
R_DUP = "ジョブ内で重複"

TXN_STATUS_LABEL = {1: "消込待ち", 2: "消込済み", 3: "無視"}


def _nfc(s) -> str:
    return unicodedata.normalize("NFC", str(s or "")).strip()


def _int(v):
    """freee の ID は int/str が混在して返ることがある → 比較前に int 化（None はそのまま）。"""
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


class _NotFound(Exception):
    pass


class JobBuilder:
    """pairs.json の1事業所分を reconcile_wallet_txns ジョブへ変換する（GET のみ）。"""

    def __init__(self, client, today: date = None):
        self.c = client
        self.today = today or date.today()
        self._account_items = None
        self._ref_rows = {}          # account_item_id -> [(deal, detail), ...]
        self.warnings = []

    # ── GET ヘルパ ──

    def _get_one(self, path: str, key: str) -> dict:
        try:
            res = self.c.get(path)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise _NotFound(path)
            raise
        obj = (res or {}).get(key)
        if not obj:
            raise _NotFound(path)
        return obj

    def get_txn(self, txn_id) -> dict:
        return self._get_one(f"/api/1/wallet_txns/{txn_id}", "wallet_txn")

    def get_deal(self, deal_id) -> dict:
        return self._get_one(f"/api/1/deals/{deal_id}", "deal")

    def account_item_id(self, name: str):
        """名前（NFC・完全一致）で科目IDを引く。戻り値 (id, None) / (None, 理由)。"""
        if self._account_items is None:
            res = self.c.get("/api/1/account_items") or {}
            self._account_items = res.get("account_items") or []
        hits = [a for a in self._account_items if _nfc(a.get("name")) == _nfc(name)]
        if len(hits) == 1:
            return _int(hits[0].get("id")), None
        if not hits:
            return None, f"科目「{name}」がこの事業所に無い"
        return None, f"科目「{name}」が{len(hits)}件ある（{[a.get('id') for a in hits]}）"

    def _reference_rows(self, account_id) -> list:
        if account_id not in self._ref_rows:
            since = (self.today - timedelta(days=REF_LOOKBACK_DAYS)).isoformat()
            deals = self.c.get_all("/api/1/deals", "deals",
                                   {"account_item_id": account_id, "start_issue_date": since})
            rows = []
            for d in deals:
                for det in d.get("details") or []:
                    if _int(det.get("account_item_id")) == account_id and det.get("tax_code") is not None:
                        rows.append((d, det))
            self._ref_rows[account_id] = rows
        return self._ref_rows[account_id]

    def reference_tax(self, account_name: str, partner_id, amount_abs: int):
        """既存の同科目仕訳から tax_code を踏襲する。
        戻り値 (account_id, tax_code, 根拠文字列, 警告 or None) / (None, None, 理由, None)。"""
        aid, why = self.account_item_id(account_name)
        if aid is None:
            return None, None, why, None
        rows = self._reference_rows(aid)
        if not rows:
            return None, None, (f"{account_name}の既存仕訳が直近{REF_LOOKBACK_DAYS}日に無い"
                                f"（税区分を踏襲できない）"), None

        def rank(r):
            d, det = r
            same_p = partner_id is not None and _int(d.get("partner_id")) == partner_id
            same_a = abs(int(det.get("amount") or 0)) == amount_abs
            return (same_p and same_a, same_a, same_p, d.get("issue_date") or "", _int(d.get("id")) or 0)

        d, det = max(rows, key=rank)
        tax = _int(det.get("tax_code"))
        same_p = partner_id is not None and _int(d.get("partner_id")) == partner_id
        same_a = abs(int(det.get("amount") or 0)) == amount_abs
        how = "・".join(x for x in (("同取引先" if same_p else ""), ("同額" if same_a else "")) if x) or "直近"
        basis = (f"{account_name}(id {aid}) tax {tax} ← deal {d.get('id')} "
                 f"{d.get('issue_date')} {abs(int(det.get('amount') or 0)):,}円［{how}］")
        cnt = Counter(_int(x[1].get("tax_code")) for x in rows)
        warn = None
        if len(cnt) > 1:
            mix = "・".join(f"tax{k}×{v}" for k, v in cnt.most_common())
            warn = (f"{account_name}の既存仕訳（直近{REF_LOOKBACK_DAYS}日）で税区分が混在（{mix}）"
                    f"→ 各行の採用 tax と根拠 deal を対象一覧で確認すること")
        return aid, tax, basis, warn

    # ── 変換本体 ──

    def build(self, pairs_doc: dict, company_id: int, include_group=False, include_ambiguous=False,
              include_date_gap=False, include_truncated=False) -> dict:
        comp = next((c for c in pairs_doc.get("companies") or []
                     if _int(c.get("company_id")) == company_id), None)
        if comp is None:
            raise LookupError(f"pairs.json に company_id={company_id} が無い"
                              f"（消込待ちペア0件の事業所・非active の事業所は載らない）")
        pairs = comp.get("pairs") or []
        items, targets, excluded = [], [], []
        used_txn, used_deal = set(), set()
        bases = Counter()

        def exclude(p, reason, detail=""):
            excluded.append({"wallet_txn_id": p.get("wallet_txn_id"), "date": p.get("date"),
                             "amount": p.get("amount"), "reason": reason, "detail": detail,
                             "group": bool(p.get("group"))})

        for p in pairs:
            # 1. 事前除外（GET 前）
            if comp.get("truncated") and not include_truncated:
                exclude(p, R_TRUNCATED, "--include-truncated で対象化")
                continue
            pre = []
            if p.get("group") and not include_group:
                pre.append((R_GROUP, f"deal {len(p.get('deal_ids') or [])}件・差額 {p.get('fee', 0)}"
                                     f"・{p.get('group_basis', '')}（--include-group で対象化）"))
            if p.get("ambiguous") and not include_ambiguous:
                n = p.get("txn_candidates") or p.get("group_candidates")
                pre.append((R_AMBIGUOUS, f"候補{n}（--include-ambiguous で対象化）"))
            if p.get("date_gap") and not include_date_gap:
                pre.append((R_DATE_GAP, f"明細日−期日={p.get('date_gap')}日（--include-date-gap で対象化）"))
            if pre:
                exclude(p, pre[0][0], " ／ ".join(f"{r}: {d}" if i else d for i, (r, d) in enumerate(pre)))
                continue

            # 2. 明細の現状
            try:
                t = self.get_txn(p["wallet_txn_id"])
            except _NotFound:
                exclude(p, R_TXN_NOT_FOUND)
                continue
            t_amount = int(t.get("amount") or 0)
            if _int(t.get("status")) != 1:
                st = _int(t.get("status"))
                exclude(p, R_TXN_STATUS, f"status={st}（{TXN_STATUS_LABEL.get(st, '?')}）")
                continue
            if t.get("due_amount") is not None and int(t["due_amount"]) != t_amount:
                exclude(p, R_TXN_STATUS, f"一部消込済み（未消込 {int(t['due_amount']):,}／明細 {t_amount:,}）")
                continue
            if t_amount != int(p.get("amount") or 0) or (t.get("date") or "") != (p.get("date") or ""):
                exclude(p, R_TXN_MISMATCH, f"GET {t.get('date')} {t_amount:,}")
                continue
            side = t.get("entry_side")
            if p.get("group") and p.get("side", "expense") != side:
                exclude(p, R_SIDE, f"pairs.json side={p.get('side', 'expense')}／明細 {side}")
                continue

            # 3. deal の現状
            ids = [_int(x) for x in (p.get("deal_ids") or [p.get("deal_id")])] if p.get("group") \
                else [_int(p.get("deal_id"))]
            deals, bad = [], None
            for did in ids:
                try:
                    d = self.get_deal(did)
                except _NotFound:
                    bad = (R_DEAL_NOT_FOUND, f"deal {did}")
                    break
                if d.get("status") != "unsettled" or int(d.get("due_amount") or 0) <= 0:
                    bad = (R_DEAL_STATUS, f"deal {did} status={d.get('status')} 残{int(d.get('due_amount') or 0):,}")
                    break
                if d.get("type") != side:
                    bad = (R_SIDE, f"明細 {side}／deal {did} {d.get('type')}")
                    break
                deals.append(d)
            if bad:
                exclude(p, *bad)
                continue
            if used_txn & {_int(t.get("id"))} or used_deal & {_int(d.get("id")) for d in deals}:
                exclude(p, R_DUP, "同じ明細または同じ取引が前の行で使われている")
                continue

            item = {"wallet_txn_id": _int(t.get("id")),
                    "deals": [{"deal_id": _int(d.get("id")), "amount": int(d["due_amount"])} for d in deals]}
            row = {"wallet_txn_id": item["wallet_txn_id"], "date": t.get("date"), "amount": t_amount,
                   "side": side, "n_deals": len(deals), "diff": 0, "group": bool(p.get("group")),
                   "adjust": "", "description": (t.get("description") or "")[:24]}

            if not p.get("group"):
                # 1対1（date_gap・ambiguous を含む）
                if int(deals[0]["due_amount"]) != t_amount:
                    exclude(p, R_ONE_DIFF, f"deal 残 {int(deals[0]['due_amount']):,}／明細 {t_amount:,}")
                    continue
                item["deals"][0]["amount"] = t_amount
            else:
                # まとめ
                x = t_amount - sum(int(d["due_amount"]) for d in deals)
                fee = int(p.get("fee") or 0)
                expected = fee if side == "expense" else -fee
                if x != expected:
                    exclude(p, R_CHANGED, f"差額 生成時 {expected:+,}／現在 {x:+,}"
                                          f"（Σ残 {sum(int(d['due_amount']) for d in deals):,}）")
                    continue
                row["diff"] = x
                if x != 0:
                    if side == "expense" and 0 < x <= FEE_MAX:
                        acc, desc = ACCOUNT_FEE, DESC_FEE
                    elif side == "income" and -FEE_MAX <= x < 0:
                        acc, desc = ACCOUNT_FEE, DESC_FEE_DEDUCTED
                    elif side == "income" and 0 < x <= OVERPAY_MAX:
                        acc, desc = ACCOUNT_SALES, DESC_OVERPAY
                    else:
                        exclude(p, R_DIFF_RANGE, f"{side} 差額 {x:+,}")
                        continue
                    partners = {_int(d.get("partner_id")) for d in deals}
                    if len(partners) != 1 or None in partners:
                        exclude(p, R_PARTNER, f"group_basis={p.get('group_basis')} 取引先 {sorted(map(str, partners))}")
                        continue
                    pid = partners.pop()
                    aid, tax, basis, warn = self.reference_tax(acc, pid, abs(x))
                    if aid is None:
                        exclude(p, R_ACCOUNT, basis)
                        continue
                    if warn and warn not in self.warnings:
                        self.warnings.append(warn)
                    line = {"account_item_id": aid, "tax_code": tax, "amount": x, "description": desc}
                    secs = {_int(det.get("section_id")) for d in deals for det in (d.get("details") or [])}
                    if len(secs) == 1 and None not in secs:
                        line["section_id"] = secs.pop()
                    elif secs - {None}:
                        self.warnings.append(f"明細 {item['wallet_txn_id']}: 対象 deal の部門が揃わない"
                                             f"（{sorted(map(str, secs))}）→ adjustment に部門を付けない")
                    item["adjustment_deal"] = {"issue_date": t.get("date"), "partner_id": pid,
                                               "deal_lines": [line]}
                    row["adjust"] = f"{acc} {x:+,} tax{tax}（{basis.split('← ')[-1]}）"
                    bases[f"{acc} tax{tax}"] += 1

            # 合計式（API の制約）を書く前に必ず確認
            total = sum(d["amount"] for d in item["deals"]) + sum(
                ln["amount"] for ln in (item.get("adjustment_deal") or {}).get("deal_lines", []))
            if total != t_amount:   # ここに来るのはバグ
                raise AssertionError(f"合計式不成立 明細 {item['wallet_txn_id']}: {total} != {t_amount}")

            used_txn.add(item["wallet_txn_id"])
            used_deal.update(d["deal_id"] for d in item["deals"])
            items.append(item)
            targets.append(row)

        n_adj = sum(1 for it in items if it.get("adjustment_deal"))
        n_group = sum(1 for r in targets if r["group"])
        reasons = Counter(e["reason"] for e in excluded)
        flags = [f for f, on in (("group", include_group), ("ambiguous", include_ambiguous),
                                 ("date_gap", include_date_gap), ("truncated", include_truncated)) if on]
        note = (f"消込アシスト pairs.json（生成 {pairs_doc.get('generated_at')}・チェック実行 {comp.get('ran_at')}）"
                f" {comp.get('name')} {len(pairs)}組 → 対象{len(items)}件（1対1 {len(items) - n_group}・"
                f"まとめ {n_group}・差額あり {n_adj}）／除外{len(excluded)}件"
                + (f"（{'・'.join(f'{k}{v}' for k, v in reasons.most_common())}）" if excluded else "")
                + f"／含める指定: {'・'.join(flags) if flags else 'なし（フェーズ1: 1対1・差額なし）'}"
                + (f"／差額の科目: {'・'.join(f'{k}×{v}' for k, v in bases.items())}" if bases else ""))
        job = {"op": OP, "company_id": company_id, "stop_on_error": False, "note": note, "items": items}
        return {"job": job, "company_name": comp.get("name"), "ran_at": comp.get("ran_at"),
                "generated_at": pairs_doc.get("generated_at"), "pairs_count": len(pairs),
                "targets": targets, "excluded": excluded, "n_adjust": n_adj,
                "reasons": reasons, "warnings": list(self.warnings)}


def print_report(r: dict, company_id: int, out_path=None):
    print(f"【pairs.json → 消込ジョブ】{r['company_name']}（{company_id}）"
          f" pairs.json 生成 {r['generated_at']}／チェック実行 {r['ran_at']}")
    print(f"  pairs {r['pairs_count']}組 → 対象 {len(r['targets'])} 件／除外 {len(r['excluded'])} 件／"
          f"差額あり {r['n_adjust']} 件")
    if r["excluded"]:
        print("【除外の理由別】")
        for k, v in r["reasons"].most_common():
            print(f"  {k}: {v}件")
        print("【除外一覧】")
        print(f"  {'明細ID':>12} {'日付':<10} {'金額':>11}  理由")
        for e in r["excluded"]:
            amt = f"{int(e['amount'] or 0):,}"
            det = f"  {e['detail']}" if e["detail"] else ""
            print(f"  {e['wallet_txn_id']!s:>12} {e['date']!s:<10} {amt:>11}  {e['reason']}{det}")
    if r["targets"]:
        print("【対象一覧】")
        print(f"  {'明細ID':>12} {'日付':<10} {'金額':>11} 向き    取引数 差額      差額の処理")
        for t in r["targets"]:
            side = "入金" if t["side"] == "income" else "出金"
            print(f"  {t['wallet_txn_id']!s:>12} {t['date']!s:<10} {t['amount']:>11,} {side}  "
                  f"{t['n_deals']:>4}   {t['diff']:>+6,}  {t['adjust'] or '-'}  {t['description']}")
    for w in r["warnings"]:
        print(f"⚠ {w}")
    if out_path:
        print(f"出力: {out_path}")
        print(f"次: python3 scripts/freee_client.py run \"{out_path}\"（dry_run → 確認表 → 承認 → --confirm）")


def _parse(argv):
    ap = argparse.ArgumentParser(description="消込アシストの pairs.json → reconcile_wallet_txns ジョブJSON（GETのみ）")
    ap.add_argument("--company-id", type=int, required=True)
    ap.add_argument("--out", required=True, help="出力するジョブJSONのパス")
    ap.add_argument("--pairs", default=str(DEFAULT_PAIRS), help=f"既定 {DEFAULT_PAIRS}")
    ap.add_argument("--include-group", action="store_true", help="まとめ（group）も対象にする")
    ap.add_argument("--include-ambiguous", action="store_true", help="ambiguous も対象にする")
    ap.add_argument("--include-date-gap", action="store_true", help="date_gap（日付ずれ）も対象にする")
    ap.add_argument("--include-truncated", action="store_true", help="truncated の事業所でも変換する")
    return ap.parse_args(argv)


def main(argv=None, client_factory=FreeeClient, today: date = None) -> int:
    a = _parse(argv)
    pairs_path = Path(a.pairs)
    out_path = Path(a.out)
    if not pairs_path.exists():
        print(f"pairs.json が無い: {pairs_path}")
        return 1
    if not out_path.parent.is_dir():
        print(f"出力先フォルダが無い: {out_path.parent}")
        return 1
    doc = json.loads(pairs_path.read_text(encoding="utf-8"))
    client = client_factory(company_id=a.company_id)   # company_id は常に明示
    try:
        r = JobBuilder(client, today=today).build(
            doc, a.company_id, include_group=a.include_group, include_ambiguous=a.include_ambiguous,
            include_date_gap=a.include_date_gap, include_truncated=a.include_truncated)
    except LookupError as e:
        print(str(e))
        return 1
    if not r["job"]["items"]:
        print_report(r, a.company_id)
        print("対象0件のためジョブは書き出さない")
        return 2
    out_path.write_text(json.dumps(r["job"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print_report(r, a.company_id, out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
