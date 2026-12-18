# -*- coding: utf-8 -*-
"""
freee月次モニタリング — チェック実行本体（GETのみ・書込みゼロ）

  python3 run_check.py                     # config の active 全社
  python3 run_check.py --company-id 1000004
  python3 run_check.py --dry               # 取得計画だけ表示（APIは叩かない）

出力（SPEC §5）:
  data/snapshots/<YYYY-MM-DD>/<company_id>.json
  data/latest/<company_id>.json
  data/history.jsonl   （1社1行の要約）
  logs/run_YYYYMMDD.log

守ること:
  - POST/PUT/DELETE は一切呼ばない（GETのみ）
  - 全リストは offset ページング（limit truncation 罠）
  - GET後は len() をログ出力
  - wallet_txns の status はクエリで効かない → 取得後にクライアント側で絞る
  - 1社の失敗は errors に記録して続行（全体を止めない）
  - 401 のときだけ トークン再取得→**1回だけ**再試行（GETは副作用が無いため。
    書込みの自動リトライ禁止は POST/PUT の重複登録リスクが理由なので
    GET には適用されない）
"""

import argparse
import json
import sys
import time
import traceback
import urllib.error
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent      # monitoring/
PROJECT = BASE.parent                               # freee-project/
sys.path.insert(0, str(PROJECT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from freee_client import FreeeClient  # noqa: E402
import checks as K                     # noqa: E402

CONFIG_PATH = BASE / "config" / "companies.json"
DATA_DIR = BASE / "data"
LOG_DIR = BASE / "logs"
SLEEP = 0.1          # リクエスト毎の待機（レートリミット 3000req/時 への配慮）
DEALS_LIMIT = 100    # OpenAPI maximum
TXNS_LIMIT = 100     # OpenAPI maximum
MJ_LIMIT = 500       # OpenAPI maximum
CHECK_ORDER = ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8")


# ════════════════════════════════════════════════
#  ログ
# ════════════════════════════════════════════════

class Logger:
    def __init__(self, path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = self.path.open("a", encoding="utf-8")

    def __call__(self, msg, level="情報"):
        line = f"{datetime.now().strftime('%H:%M:%S')} [{level}] {msg}"
        print(line)
        self.fh.write(line + "\n")
        self.fh.flush()

    def close(self):
        self.fh.close()


# ════════════════════════════════════════════════
#  取得層（APIアクセスはすべてここに集約）
# ════════════════════════════════════════════════

class FetchError(RuntimeError):
    """取得失敗。endpoint 名を必ず持たせる（errors から原因箇所が特定できるように）"""

    def __init__(self, endpoint, status, detail=""):
        self.endpoint = endpoint
        self.status = status
        self.detail = str(detail)[:300]
        super().__init__(f"endpoint={endpoint} HTTP {status}"
                         + (f": {self.detail}" if self.detail else ""))


def error_record(stage, e):
    """errors 配列に積む1件（FetchError なら endpoint・status も残す）"""
    rec = {"stage": stage, "error": f"{type(e).__name__}: {e}"}
    if isinstance(e, FetchError):
        rec["endpoint"] = e.endpoint
        rec["status"] = e.status
    return rec


class Fetcher:
    """GET専用の薄いラッパ。リクエスト数を数え、sleepとlen()ログを担保する。"""

    def __init__(self, company_id, log):
        self.company_id = company_id
        self.client = FreeeClient(company_id)
        self.log = log
        self.requests = 0
        self.retries_401 = 0

    # ── トークン再取得（freee_client の機構をそのまま使う） ──
    def _refresh_token(self):
        """401 時のトークン再取得。

        1. tokens.json を再読込（別プロセスが既に更新していればそれを採用）
        2. access_token が変わっていなければ自分で _refresh()
           （invalid_grant＝他プロセス先行更新の競合は _refresh 内で吸収される）
        """
        c = self.client
        old = (c._tokens or {}).get("access_token")
        try:
            c._load_tokens()
        except Exception:
            pass
        if (c._tokens or {}).get("access_token") == old:
            c._refresh()

    def get(self, path, query=None):
        q = dict(query or {})
        q["company_id"] = self.company_id     # 社別インスタンスでも常に明示
        time.sleep(SLEEP)
        self.requests += 1
        try:
            return self.client.get(path, dict(q))
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise FetchError(path, e.code, getattr(e, "reason", "")) from e
            self.log(f"    401 Unauthorized: {path} → トークン再取得して1回だけ再試行", "注意")
            try:
                self._refresh_token()
            except Exception as re:
                raise FetchError(path, 401,
                                 f"トークン再取得に失敗 {type(re).__name__}: {re}") from e
            self.retries_401 += 1
            time.sleep(SLEEP)
            self.requests += 1
            try:
                return self.client.get(path, dict(q))
            except urllib.error.HTTPError as e2:
                raise FetchError(path, e2.code,
                                 f"401リトライ後も失敗 {getattr(e2, 'reason', '')}") from e2

    def guarded(self, label, fn):
        """client の高水準メソッド（load_context 等）用の 401 リトライラッパ"""
        try:
            return fn()
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise FetchError(label, e.code, getattr(e, "reason", "")) from e
            self.log(f"    401 Unauthorized: {label} → トークン再取得して1回だけ再試行", "注意")
            self._refresh_token()
            self.retries_401 += 1
            try:
                return fn()
            except urllib.error.HTTPError as e2:
                raise FetchError(label, e2.code,
                                 f"401リトライ後も失敗 {getattr(e2, 'reason', '')}") from e2

    def paged(self, path, key, query=None, limit=100, label=""):
        """offsetページングで全件取得。limit truncation 罠の封じ込め。"""
        def fetch_page(offset, lim):
            res = self.get(path, {**(query or {}), "limit": lim, "offset": offset})
            return res.get(key, [])

        out = K.paginate_concat(fetch_page, limit=limit)
        self.log(f"    GET {path} {label} → len()={len(out)}件 "
                 f"({(len(out) // limit) + 1}ページ)")
        return out

    def total_count(self, path, query=None):
        """meta.total_count だけを limit=1 で安く取る（deals のみ meta を持つ）"""
        res = self.get(path, {**(query or {}), "limit": 1, "offset": 0})
        return (res.get("meta") or {}).get("total_count")


# ════════════════════════════════════════════════
#  会計期間の解決
# ════════════════════════════════════════════════

def refresh_fiscal_year(cfg, fetch_company, today, log):
    """当期の会計年度を API（companies/{id}.fiscal_years）から実行毎に引き直す。

    2026-09-17 改修: config の current_fiscal_year は build_config.py 実行時点で固定され、
    期替わり後に更新されなかった（ある社で 2025-07〜2026-06 のまま →
    clamped_to_fy_end=true で C5/C6 が R9期の月を評価していなかった。同症状5社）。
    launchd 週次実行で自動的に新しい期へ追従させるため、config は予備値に格下げする。

    fetch_company: () -> company dict（テストで差し替え可能にするため関数で受ける）
    戻り値: (FY差替え済みの cfg コピー, info)
      info = {"source": "api" | "config(API取得失敗)" | "config(fiscal_years空)",
              "config_fiscal_year": ...,
              "changed": bool, "error": Exception or None}
    """
    cfg_fy = cfg.get("current_fiscal_year")
    info = {"source": "config(API取得失敗)", "config_fiscal_year": cfg_fy,
            "changed": False, "error": None}
    try:
        company = fetch_company() or {}
        picked, _ = K.pick_fiscal_year(company.get("fiscal_years"), today)
    except Exception as e:
        info["error"] = e
        log(f"    companies/{{id}} の取得に失敗 → config の会計年度"
            f"（{(cfg_fy or {}).get('start_date')}〜{(cfg_fy or {}).get('end_date')}）で代替"
            f"※期替わり未反映の可能性: {e}", "注意")
        return dict(cfg), info
    if not picked:
        # 取得自体は成功している（source を「取得失敗」にすると診断を誤らせる）
        info["source"] = "config(fiscal_years空)"
        info["error"] = RuntimeError("fiscal_years が空")
        log("    companies/{id}.fiscal_years が空 → config の会計年度で代替", "注意")
        return dict(cfg), info

    info["source"] = "api"
    new = dict(cfg)
    new["current_fiscal_year"] = picked
    if picked != cfg_fy:
        info["changed"] = True
        log(f"    会計年度を API から更新: config {(cfg_fy or {}).get('start_date')}〜"
            f"{(cfg_fy or {}).get('end_date')} → API {picked['start_date']}〜{picked['end_date']}"
            f"（config はキャッシュ。build_config.py の再実行は不要）")
    return new, info


def detect_unregistered_companies(config_companies, fetch_companies, log):
    """接続全社（GET /api/1/companies）と config を突合し、config に無い接続社を警告する。

    2026-09-16 追加: config 生成後に接続した事業所は
    誰かが build_config.py を回すまで監視対象外で、pairs.json にも載らないため
    Chrome拡張「freee消込アシスト」が無言で効かない。1リクエストで検知だけする。

    **config への自動追記はしない**（監視対象と active は利用者が手で管理する方針。
    勝手に足すと除外指定した社が復活する）。全社実行の末尾で報せるだけ。

    fetch_companies: () -> [company dict]（テストで差し替えられるよう関数で受ける）
    戻り値: [{"company_id":…, "name":…}]（config に無い接続社・API失敗時は空）
    """
    try:
        api = fetch_companies() or []
    except Exception as e:
        log(f"接続社の突合に失敗（GET /companies・監視対象の欠落を検知できていない）: "
            f"{type(e).__name__}: {e}", "警告")
        return []
    known = {c.get("company_id") for c in (config_companies or [])}
    missing = [{"company_id": c.get("id"),
                "name": (c.get("display_name") or c.get("name") or "").strip()}
               for c in api if c.get("id") not in known]
    if not missing:
        log(f"接続社の突合: API {len(api)}社 / config {len(known)}社 → 未登録なし")
        return []
    log(f"接続社の突合: API {len(api)}社 / config {len(known)}社 → 未登録 {len(missing)}社", "警告")
    for m in missing:
        log(f"⚠ 未登録の接続社: {m['company_id']} {m['name']}"
            f"（build_config.py の実行で追加候補になります）", "警告")
    return missing


def resolve_period(cfg, today):
    """C5/C6 が対象とする「当月」「前月」と会計年度を決める。

    M2改修: 期の算定は fiscal_years の**実日付**を一次情報にする
    （fiscal_year=start_dateの年 / 決算月=end_dateの月）。月加算での推定は
    設立日始まりの期（例 2025-09-19〜2026-07-31）で破綻するため。

    freee は今日を含む会計年度が未登録のことがある（実測: 33社中14社）。
    その場合は当期末月まで巻き戻して「当期の当月」とする（＝評価不能状態）。
    """
    fctx = K.build_fiscal_context(cfg.get("fiscal_start_month"),
                                  cfg.get("current_fiscal_year"))
    fy_end = fctx.get("end_date")

    ref = today
    clamped = False
    if fy_end and fy_end < today:
        ref = fy_end
        clamped = True

    d = K.parse_date(ref)
    curr = (d.year, d.month)

    # 進行中月（月末未到達）は前月比が不完全になるため「最後に完了した月」を当月として扱う
    # （M2決定 2026-07-29: 前月vs前々月方式。C6のBS前月末比も同じ完了月基準に統一）
    _, last_day = K.month_range_dates(curr[0], curr[1])
    shifted = (not clamped) and (today < last_day)
    if shifted:
        curr = K.add_months(curr[0], curr[1], -1)
    prev = K.add_months(curr[0], curr[1], -1)

    return {
        "fiscal": fctx,
        "fiscal_start_month": fctx.get("fiscal_start_month"),
        "settlement_month": fctx.get("settlement_month"),
        "curr": curr, "prev": prev,
        "curr_fy": K.fiscal_year_for(fctx, curr[0], curr[1]),
        "prev_fy": K.fiscal_year_for(fctx, prev[0], prev[1]),
        "curr_label": f"{curr[0]:04d}-{curr[1]:02d}",
        "prev_label": f"{prev[0]:04d}-{prev[1]:02d}",
        "clamped_to_fy_end": clamped,
        # 完了月ペアで比較するため進行中比較は発生しない（キーは互換のため維持）
        "curr_month_in_progress": False,
        "shifted_to_completed_month": shifted,
        "is_settlement_month": (fctx.get("settlement_month") in (curr[1], prev[1])),
    }


# ════════════════════════════════════════════════
#  1社分の実行
# ════════════════════════════════════════════════

def build_plan(cfg, today, log=None):
    """--dry 用の取得計画（と実行時のパラメータ）"""
    overrides = cfg.get("thresholds") or {}

    def warn_unknown(key, value):
        msg = (f"thresholds に未知のキー {key!r}={value!r} が指定されています"
               f"（DEFAULT_THRESHOLDS に無い＝サイレント無視される）"
               f" company_id={cfg.get('company_id')}")
        if log:
            log(msg, "注意")
        else:
            print("⚠ " + msg)

    th = K.merge_thresholds(overrides, on_unknown=warn_unknown)
    period = resolve_period(cfg, today)
    fctx = period["fiscal"]

    d = K.parse_date(today)
    c3_from = date(*K.add_months(d.year, d.month, -(th["c3_months"] - 1)), 1).isoformat()
    c4_from = date(*K.add_months(d.year, d.month, -(th["c4_months"] - 1)), 1).isoformat()
    c8_from = date(*K.add_months(d.year, d.month, -(th["c8_months"] - 1)), 1).isoformat()

    # C1 のスキャン範囲: 既定は全期間（SPEC「全期間だがoffsetページング」）
    # 社別 thresholds で c1_scan_start / c1_scan_months_back により短縮可能
    c1_from = th.get("c1_scan_start")
    if not c1_from and th.get("c1_scan_months_back"):
        back = int(th["c1_scan_months_back"])
        c1_from = date(*K.add_months(d.year, d.month, -back), 1).isoformat()

    return {
        "thresholds": th, "period": period, "fiscal": fctx,
        "fiscal_start_month": fctx.get("fiscal_start_month"),
        "c1_from": c1_from, "c3_from": c3_from, "c4_from": c4_from, "c8_from": c8_from,
        "plan": [
            f"C1/C7 GET /walletables (with_last_synced_at, with_sync_status, with_balance)",
            f"C1    GET /wallet_txns 全ページ（{c1_from or '全期間'}〜）→ 取得後 status==1 で絞込"
            f"  ※status クエリは freee 側に存在せずサイレント無視される",
            f"C2    GET /deals?status=unsettled 全ページ"
            f"（期首日{fctx.get('start_date') or '—'}・期末日{fctx.get('end_date') or '—'}"
            f"／決算月{fctx.get('settlement_month')} で期首残系・期末決算整理系を分離）",
            f"C3/C4 GET /deals?start_issue_date={c3_from} 全ページ（C4は{c4_from}以降を再利用）",
            f"C8    GET /deals meta.total_count ×{th['c8_months']}ヶ月（{c8_from}〜）"
            + (" ＋ GET /manual_journals はスキップ（c8_skip_mj=true・MJ API権限なし）"
               if th["c8_skip_mj"] else
               f" ＋ GET /manual_journals（{c8_from}〜）全ページ")
            + "  ※C5より先に実行（C5降格判定に使う）",
            f"C5    GET /reports/trial_pl fiscal_year={period['curr_fy']} "
            f"start_month=end_month={period['curr'][1]}（当月）",
            f"C5    GET /reports/trial_pl fiscal_year={period['prev_fy']} "
            f"start_month=end_month={period['prev'][1]}（前月）",
            f"C6    GET /reports/trial_bs fiscal_year={period['curr_fy']} "
            f"start_month=end_month={period['curr'][1]}（opening=前月末 / closing=当月末）",
        ],
    }


def run_company(cfg, today, log):
    cid = cfg["company_id"]
    name = cfg.get("name") or str(cid)
    log(f"── {cid} {name} ──")

    errors = []
    checks = {}
    balances = {}
    progress = {}
    f = Fetcher(cid, log)

    # 会計年度は config（生成時点のキャッシュ）でなく API から毎回引き直す
    cfg, fy_info = refresh_fiscal_year(
        cfg, lambda: f.get(f"/api/1/companies/{cid}").get("company", {}), today, log)
    if fy_info["error"] is not None:
        # サイレントに旧期で評価しない（取得失敗は errors に残してダッシュボードに出す）
        errors.append(error_record("fiscal_years", fy_info["error"]))

    plan = build_plan(cfg, today, log)
    th, period = plan["thresholds"], plan["period"]
    fctx = plan["fiscal"]
    overrides = cfg.get("thresholds") or {}

    fy_unregistered = bool(period["clamped_to_fy_end"])
    if fy_unregistered:
        log(f"    今日を含む会計年度が未登録 → 当期末月に巻き戻して評価 "
            f"（当月={period['curr_label']} / 前月={period['prev_label']}）"
            f"※C5・C6 は評価不能(na)として扱う", "注意")
    if period.get("shifted_to_completed_month"):
        log(f"    進行中月を避け完了月ペアで比較 "
            f"（当月={period['curr_label']} / 前月={period['prev_label']}）")
    if fctx.get("fiscal_start_month_mismatch"):
        log(f"    期首月の乖離: {fctx['fiscal_start_month_mismatch']}", "注意")

    # ── マスタ（取引先名・口座名の解決用） ──
    partner_names, walletable_names, walletables = {}, {}, []
    try:
        ctx = f.guarded("/api/1/partners(load_context)",
                        lambda: f.client.load_context(["partners"]))
        f.requests += max(1, len(ctx.get("partners", [])) // 100 + 1)
        partner_names = {i: p.get("name") for i, p in (ctx.get("partners_by_id") or {}).items()}
        log(f"    partners → len()={len(partner_names)}件")
    except Exception as e:
        errors.append(error_record("partners", e))

    try:
        res = f.get("/api/1/walletables", {"with_last_synced_at": "true",
                                           "with_sync_status": "true",
                                           "with_balance": "true"})
        walletables = res.get("walletables", [])
        walletable_names = {w.get("id"): w.get("name") for w in walletables}
        log(f"    GET /walletables → len()={len(walletables)}件")
    except Exception as e:
        errors.append(error_record("walletables", e))

    # ── C1: 未処理明細 ──
    txns = []
    try:
        q = {}
        if plan["c1_from"]:
            q["start_date"] = plan["c1_from"]
        txns = f.paged("/api/1/wallet_txns", "wallet_txns", q,
                       limit=TXNS_LIMIT, label="(C1 未処理明細)")
        checks["C1"] = K.check_c1(txns, today, walletable_names, plan["c1_from"], overrides)
        log(f"    C1={checks['C1']['severity']} 未処理 {checks['C1']['count']}件"
            f"・{checks['C1']['total_amount']:,}円")
    except Exception as e:
        errors.append(error_record("C1", e))
        log(f"    C1 取得失敗: {e}", "エラー")

    # ── C2: 未決済deal ──
    unsettled = []
    try:
        unsettled = f.paged("/api/1/deals", "deals", {"status": "unsettled"},
                            limit=DEALS_LIMIT, label="(C2 未決済deal)")
        checks["C2"] = K.check_c2(unsettled, today, fctx, partner_names, overrides)
        log(f"    C2={checks['C2']['severity']} 未決済 {len(unsettled)}件"
            f"（期首残系 {checks['C2']['opening_balance_count']}件・"
            f"期末決算整理系 {checks['C2']['closing_adjust_count']}件を分離／"
            f"長期滞留 {checks['C2']['long_stale_count']}件）")
    except Exception as e:
        errors.append(error_record("C2", e))
        log(f"    C2 取得失敗: {e}", "エラー")

    # ── 消込待ちペア（C1 × C2） ──
    pairs = {"count": 0, "sample": []}
    try:
        if txns and unsettled:
            pairs = K.match_pending_pairs(txns, unsettled, overrides)
            K.annotate_pending_pairs(checks.get("C1"), checks.get("C2"), pairs)
            amb = pairs.get("ambiguous_count") or 0
            grp = pairs.get("group_count") or 0
            grp_in = pairs.get("group_income_count") or 0
            gap = pairs.get("date_gap_count") or 0
            log(f"    消込待ちペア {pairs['count']}件（C1明細×C2 dealの日付×金額一致）"
                + (f" ｜ うち同日同額あいまい {amb}件（対応先が一意でない）" if amb else "")
                + (f" ｜ うち一括振込 {grp - grp_in}件（1明細×複数deal＋手数料）" if grp - grp_in else "")
                + (f" ｜ うちまとめ入金 {grp_in}件（1入金×複数deal・手数料差引/過入金）" if grp_in else "")
                + (f" ｜ うち日付ずれ {gap}件（金額一致・期日±数日）" if gap else ""))
    except Exception as e:
        errors.append(error_record("pending_pairs", e))

    # ── C3 / C4: 直近dealsを1回の取得で共用 ──
    deals3m, deals3m_ok = [], False
    try:
        deals3m = f.paged("/api/1/deals", "deals", {"start_issue_date": plan["c3_from"]},
                          limit=DEALS_LIMIT, label=f"(C3/C4 {plan['c3_from']}〜)")
        deals3m_ok = True
    except Exception as e:
        errors.append(error_record("deals(C3/C4)", e))
        log(f"    C3/C4 deals取得失敗: {e}", "エラー")

    if deals3m_ok:
        try:
            dups = f.client.detect_duplicates(deals=deals3m)
            checks["C3"] = K.check_c3(dups, f"{plan['c3_from']}〜{today}", partner_names,
                                      overrides, deal_count=len(deals3m))
            log(f"    C3={checks['C3']['severity']} 重複候補 {checks['C3']['count']}組"
                f"（少額除外 {checks['C3']['small_excluded']}組 / "
                f"partner未設定 {checks['C3']['no_partner_groups']}組）")
        except Exception as e:
            errors.append(error_record("C3", e))

        try:
            deals2m = [d for d in deals3m if (d.get("issue_date") or "") >= plan["c4_from"]]
            checks["C4"] = K.check_c4(deals2m, bool(cfg.get("has_sections")),
                                      f"{plan['c4_from']}〜{today}", partner_names, overrides)
            log(f"    C4={checks['C4']['severity']} 検査{len(deals2m)}件中 "
                f"該当{checks['C4']['count']}件 {checks['C4']['breakdown']}")
        except Exception as e:
            errors.append(error_record("C4", e))

    # ── C7: 口座同期鮮度 ──
    try:
        txmax = defaultdict(str)
        for t in txns:
            wid, dt = t.get("walletable_id"), t.get("date") or ""
            if dt > txmax[wid]:
                txmax[wid] = dt
        checks["C7"] = K.check_c7(walletables, today, dict(txmax), overrides)
        log(f"    C7={checks['C7']['severity']} 鮮度低下・エラー {checks['C7']['count']}口座"
            f"（同期エラー {checks['C7']['error_count']}件）")
    except Exception as e:
        errors.append(error_record("C7", e))

    # ── C8: 月次進捗（推定）※C5より先に実行する（C5の降格判定に使う） ──
    estimated_closed_month = None
    try:
        d = K.parse_date(today)
        deal_counts, mj_counts = {}, defaultdict(int)
        for i in range(th["c8_months"]):
            y, m = K.add_months(d.year, d.month, -i)
            s, e = K.month_range_dates(y, m)
            n = f.total_count("/api/1/deals", {"start_issue_date": s, "end_issue_date": e})
            deal_counts[f"{y:04d}-{m:02d}"] = n or 0
        if th["c8_skip_mj"]:
            # プラン/権限で /manual_journals が 401 を返す社（既知の恒久事象）。
            # 取得自体をスキップし errors には積まない。deal のみで推定する。
            log("    C8 MJ取得をスキップ（c8_skip_mj=true・MJ API権限なし＝dealのみで推定）")
        else:
            mjs = f.paged("/api/1/manual_journals", "manual_journals",
                          {"start_issue_date": plan["c8_from"]}, limit=MJ_LIMIT, label="(C8 MJ)")
            for mj in mjs:
                mk = K.month_key(mj.get("issue_date"))
                if mk:
                    mj_counts[mk] += 1
        unprocessed_dates = [t.get("date") for t in txns if K._as_int(t.get("status")) == 1]
        checks["C8"] = K.check_c8(deal_counts, dict(mj_counts), unprocessed_dates, today,
                                  eval_month=period["curr_label"], thresholds=overrides)
        estimated_closed_month = checks["C8"].get("estimated_closed_month")
        progress = {"estimated_closed_month": estimated_closed_month,
                    "recent_activity_count": checks["C8"].get("recent_activity_count"),
                    "lag_months": checks["C8"].get("lag_months")}
        log(f"    C8={checks['C8']['severity']} {checks['C8']['note'][:70]}")
    except Exception as e:
        errors.append(error_record("C8", e))
        log(f"    C8 取得失敗: {e}", "エラー")

    # ── C5: 前月比 ──
    try:
        pl_curr = f.get("/api/1/reports/trial_pl", {
            "fiscal_year": period["curr_fy"],
            "start_month": period["curr"][1], "end_month": period["curr"][1],
        }).get("trial_pl", {}).get("balances", [])
        pl_prev = f.get("/api/1/reports/trial_pl", {
            "fiscal_year": period["prev_fy"],
            "start_month": period["prev"][1], "end_month": period["prev"][1],
        }).get("trial_pl", {}).get("balances", [])
        log(f"    GET /reports/trial_pl 当月 len()={len(pl_curr)} / 前月 len()={len(pl_prev)}")
        checks["C5"] = K.check_c5(pl_curr, pl_prev, period["curr_label"], period["prev_label"],
                                  period["is_settlement_month"], period["curr_month_in_progress"],
                                  overrides, estimated_closed_month=estimated_closed_month,
                                  fy_unregistered=fy_unregistered)
        log(f"    C5={checks['C5']['severity']} 該当科目 {checks['C5']['count']}件"
            f"（除外 {len(checks['C5']['excluded_accounts'])}科目）"
            f"{'（決算月ダンパー適用）' if period['is_settlement_month'] else ''}")
    except Exception as e:
        errors.append(error_record("C5", e))
        log(f"    C5 取得失敗: {e}", "エラー")

    # ── C6: 残高 ──
    try:
        bs = f.get("/api/1/reports/trial_bs", {
            "fiscal_year": period["curr_fy"],
            "start_month": period["curr"][1], "end_month": period["curr"][1],
        }).get("trial_bs", {}).get("balances", [])
        log(f"    GET /reports/trial_bs len()={len(bs)}行")
        checks["C6"] = K.check_c6(bs, period["curr_label"], overrides,
                                  fy_unregistered=fy_unregistered)
        balances = checks["C6"].pop("balances", {})
        log(f"    C6={checks['C6']['severity']} マイナス残等 {checks['C6']['count']}件"
            f"（資産 {checks['C6']['asset_negative_count']} / "
            f"負債 {checks['C6']['liability_negative_count']}"
            f" ／純資産 {checks['C6']['equity_negative_count']}件は参考表示・severity対象外）")
    except Exception as e:
        errors.append(error_record("C6", e))
        log(f"    C6 取得失敗: {e}", "エラー")

    result_checks = [checks[i] for i in CHECK_ORDER if i in checks]
    snapshot = {
        "company_id": cid,
        "name": name,
        "ran_at": datetime.now().isoformat(timespec="seconds"),
        "overall": K.overall_severity(result_checks),
        "red_by": K.red_by(result_checks),
        "fy_unregistered": fy_unregistered,
        "pending_settlement_pairs": pairs.get("count", 0),
        # 同日同額の明細が複数あり対応先が一意でないペアの件数（2026-09-23）
        "pending_settlement_pairs_ambiguous": pairs.get("ambiguous_count", 0),
        # うち一括（1明細×複数deal＋差額）の件数（2026-09-24・09-29から入金側を含む）
        "pending_settlement_pairs_group": pairs.get("group_count", 0),
        # うち入金側のまとめ入金／1対1の日付ずれの件数（2026-09-29）
        "pending_settlement_pairs_group_income": pairs.get("group_income_count", 0),
        "pending_settlement_pairs_date_gap": pairs.get("date_gap_count", 0),
        "checks": result_checks,
        "balances": balances,
        "progress": progress,
        "errors": errors,
        "context": {
            "today": today,
            "fiscal_start_month": fctx.get("fiscal_start_month"),
            "fiscal_start_month_config": cfg.get("fiscal_start_month"),
            "settlement_month": fctx.get("settlement_month"),
            "fiscal_source": fctx.get("source"),
            "current_fiscal_year": cfg.get("current_fiscal_year"),      # 評価に使った期（API優先）
            "current_fiscal_year_source": fy_info["source"],
            "current_fiscal_year_config": fy_info["config_fiscal_year"],  # config のキャッシュ値（診断用）
            "evaluated_months": {"curr": period["curr_label"], "prev": period["prev_label"],
                                 "curr_fiscal_year": period["curr_fy"],
                                 "prev_fiscal_year": period["prev_fy"]},
            "clamped_to_fy_end": period["clamped_to_fy_end"],
            "curr_month_in_progress": period["curr_month_in_progress"],
            "is_settlement_month": period["is_settlement_month"],
            "has_sections": bool(cfg.get("has_sections")),
            "c1_scan_from": plan["c1_from"] or "全期間",
            "c3_from": plan["c3_from"], "c4_from": plan["c4_from"], "c8_from": plan["c8_from"],
            "unknown_threshold_keys": K.unknown_threshold_keys(overrides),
            "api_requests": f.requests,
            "retries_401": f.retries_401,
            "pending_pairs_sample": pairs.get("sample", []),
            # 全件リスト＝消込アシスト(Chrome拡張)への契約データ (export_pairs.py が集約)
            "pending_pairs_full": pairs.get("pairs", []),
        },
    }
    log(f"    総合={snapshot['overall']}"
        f"{('（red根拠: ' + ','.join(snapshot['red_by']) + '）') if snapshot['red_by'] else ''}"
        f" / APIリクエスト {f.requests}件 / errors {len(errors)}件")
    return snapshot


# ════════════════════════════════════════════════
#  保存
# ════════════════════════════════════════════════

def save(snapshot, today):
    snap_dir = DATA_DIR / "snapshots" / today
    snap_dir.mkdir(parents=True, exist_ok=True)
    latest_dir = DATA_DIR / "latest"
    latest_dir.mkdir(parents=True, exist_ok=True)

    body = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
    (snap_dir / f"{snapshot['company_id']}.json").write_text(body, encoding="utf-8")
    (latest_dir / f"{snapshot['company_id']}.json").write_text(body, encoding="utf-8")

    summary = {
        "ran_at": snapshot["ran_at"],
        "date": today,
        "company_id": snapshot["company_id"],
        "name": snapshot["name"],
        "overall": snapshot["overall"],
        "red_by": snapshot.get("red_by", []),
        "fy_unregistered": snapshot.get("fy_unregistered"),
        "pending_settlement_pairs": snapshot.get("pending_settlement_pairs"),
        "pending_settlement_pairs_ambiguous": snapshot.get("pending_settlement_pairs_ambiguous"),
        "pending_settlement_pairs_group": snapshot.get("pending_settlement_pairs_group"),
        "pending_settlement_pairs_group_income": snapshot.get("pending_settlement_pairs_group_income"),
        "pending_settlement_pairs_date_gap": snapshot.get("pending_settlement_pairs_date_gap"),
        "counts": {c["id"]: c.get("count") for c in snapshot["checks"]},
        "severities": {c["id"]: c.get("severity") for c in snapshot["checks"]},
        "estimated_closed_month": (snapshot.get("progress") or {}).get("estimated_closed_month"),
        "balances": snapshot.get("balances", {}),
        "errors": len(snapshot.get("errors", [])),
        "api_requests": (snapshot.get("context") or {}).get("api_requests"),
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with (DATA_DIR / "history.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, ensure_ascii=False) + "\n")


# ════════════════════════════════════════════════
#  main
# ════════════════════════════════════════════════

def main():
    ap = argparse.ArgumentParser(description="freee月次モニタリング チェック実行（GETのみ）")
    ap.add_argument("--company-id", type=int, help="1社だけ実行")
    ap.add_argument("--dry", action="store_true", help="取得計画のみ表示（APIを叩かない）")
    ap.add_argument("--today", help="基準日(YYYY-MM-DD)。既定は本日")
    args = ap.parse_args()

    today = args.today or datetime.now().strftime("%Y-%m-%d")
    log = Logger(LOG_DIR / f"run_{today.replace('-', '')}.log")
    started = time.time()

    try:
        cfg_all = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        log(f"config が見つかりません: {CONFIG_PATH}（先に build_config.py を実行）", "エラー")
        return 1

    companies = cfg_all.get("companies", [])
    if args.company_id:
        targets = [c for c in companies if c["company_id"] == args.company_id]
        if not targets:
            log(f"config に company_id={args.company_id} がありません", "エラー")
            return 1
    else:
        targets = [c for c in companies if c.get("active")]

    log("=" * 62)
    log(f"実行開始 基準日={today} 対象={len(targets)}社 "
        f"（config全{len(companies)}社 / active {sum(1 for c in companies if c.get('active'))}社）")

    if args.dry:
        log("※ --dry は API を叩かないため、会計年度は config のキャッシュ値で表示"
            "（本実行では companies/{id}.fiscal_years を毎回引き直す）")
        for cfg in targets:
            plan = build_plan(cfg, today, log)
            log(f"── {cfg['company_id']} {cfg.get('name')} （取得計画）")
            log(f"    期首月={plan['fiscal_start_month']}"
                f"(config={cfg.get('fiscal_start_month')}) "
                f"決算月={plan['period']['settlement_month']} "
                f"部門運用={cfg.get('has_sections')} "
                f"当月={plan['period']['curr_label']}(FY{plan['period']['curr_fy']}) "
                f"前月={plan['period']['prev_label']}(FY{plan['period']['prev_fy']}) "
                f"決算月ダンパー={plan['period']['is_settlement_month']} "
                f"当期FY未登録={plan['period']['clamped_to_fy_end']}")
            for line in plan["plan"]:
                log(f"      - {line}")
        log(f"--dry のため API は叩いていません")
        log.close()
        return 0

    ok, ng = 0, 0
    for cfg in targets:
        try:
            snap = run_company(cfg, today, log)
            save(snap, today)
            ok += 1
            if snap.get("errors"):
                ng += 1
        except Exception as e:
            ng += 1
            log(f"── {cfg['company_id']} {cfg.get('name')}: 致命的失敗のためスキップ "
                f"{type(e).__name__}: {e}", "エラー")
            log(traceback.format_exc(), "エラー")
            failed = {
                "company_id": cfg["company_id"], "name": cfg.get("name"),
                "ran_at": datetime.now().isoformat(timespec="seconds"),
                "overall": "取得不能", "red_by": [], "checks": [], "balances": {},
                "progress": {},
                "errors": [error_record("run_company", e)],
            }
            try:
                save(failed, today)
            except Exception:
                pass

    elapsed = time.time() - started
    log(f"実行終了 成功{ok}社 / 何らかのエラーあり{ng}社 / 所要 {elapsed:.1f}秒")

    # ── ダッシュボード生成（全社実行の最終ステップ） ──
    # 失敗してもチェック結果の保存には影響させない（保存は既に完了している）
    if not args.company_id:
        try:
            import build_dashboard
            r = build_dashboard.build()
            s = r["summary"]
            log(f"ダッシュボード生成 {r['path']}"
                f"（{r['company_count']}社 / {r['size']:,}バイト / "
                f"red {s['red']} yellow {s['yellow']} green {s['green']} na {s['na']} "
                f"取得不能 {s['unavailable']} / 消込待ちペア {s['pairs']}件）")
            if r["missing"]:
                log(f"ダッシュボード: latest 欠落 {r['missing']}", "警告")
        except Exception as e:
            log(f"ダッシュボード生成に失敗（チェック結果の保存には影響なし）: "
                f"{type(e).__name__}: {e}", "警告")
        # 消込アシスト(Chrome拡張)向け pairs.json（失敗しても本体に影響させない）
        try:
            import export_pairs
            r = export_pairs.export()
            log(f"pairs.json 出力 {r['companies']}社 / ペア計{r['total_pairs']}件")
        except Exception as e:
            log(f"pairs.json 出力に失敗（チェック結果の保存には影響なし）: "
                f"{type(e).__name__}: {e}", "警告")
            log(traceback.format_exc(), "警告")

        # ── 未登録の接続社の検知（実行サマリ末尾＝ログを tail したとき最初に目に入る位置） ──
        # config への自動追記はしない。build_config.py の実行判断はユーザーに委ねる
        seed_src = targets or companies
        if seed_src:
            seed = seed_src[0]["company_id"]     # /companies 自体は社に依らないが認証に1社必要
            detect_unregistered_companies(
                companies,
                lambda: Fetcher(seed, log).get("/api/1/companies").get("companies", []),
                log)

    log("=" * 62)
    log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
