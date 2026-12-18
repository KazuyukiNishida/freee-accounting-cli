# -*- coding: utf-8 -*-
"""
freee月次モニタリング — チェック判定ロジック（純関数）

設計方針（SPEC §4 / §11 / M2改修）:
  - ここには「判定」だけを置く。API取得は run_check.py が担当する。
  - 全関数は APIレスポンス相当の dict/list を受け取り dict を返す純関数
    → 合成データでオフラインテスト可能
  - 断定しない: note は「要確認候補」表現。件数は取得済み全件由来のみ。
  - **サイレント除外禁止**: 除外・降格したものは必ず note に件数か科目名を残す。

各チェックの戻り値は SPEC §5 のスキーマに従う:
    {"id", "severity"("red"/"yellow"/"green"/"na"), "count", "sample"(上位10件), "note"}

severity "na"（M2新設）:
  対象母数が0件で判定不能な状態。green（＝健全）と区別する。
  最も記帳が止まっている社が最も緑に見える誤読（レビュー cross_cutting 40/50）の是正。
  overall には影響させない。
"""

from collections import defaultdict
from datetime import date, datetime, timedelta

# ────────────────────────────────────────────────
# 既定閾値（社別に config の thresholds で上書き可能）
#   ここに無いキーが config から渡されたら merge_thresholds が警告する
#   （キー名の1文字違いがサイレント無視される事故の防止 / cross_cutting 30）
# ────────────────────────────────────────────────
DEFAULT_THRESHOLDS = {
    # ── C1 未処理明細 ──
    "c1_red_days": 45,             # 最古がこの日数超（red の必要条件）
    "c1_red_min_count": 10,        # red の追加条件その1: 件数
    "c1_red_min_amount": 100000,   # red の追加条件その2: 未処理額の絶対値合計
    "c1_recent_days": 90,          # 「うち直近N日発生」の集計幅
    "c1_scan_months_back": None,   # 未処理明細スキャンの遡り月数（None=全期間）
    "c1_scan_start": None,         # 同・開始日直接指定（YYYY-MM-DD）
    # ── C2 未決済deal ──
    "c2_red_overdue_days": 90,
    "c2_yellow_overdue_days": 30,
    "c2_no_duedate_grace_days": 30,  # due_date null の基準日 = issue_date + N日
    "c2_red_min_amount": 100000,     # 90日超がこの金額以上で red（少額のみなら yellow）
    "c2_long_stale_days": 365,       # 期首残系・期末系でもこの日数超は別枠で表示
    # ── C3 重複候補 ──
    "c3_months": 3,
    "c3_min_amount": 10000,        # これ未満の組は severity 対象外（noteに件数）
    # ── C4 未設定フィールド ──
    "c4_months": 2,
    # ── C5 前月比 ──
    "c5_ratio": 0.30,
    "c5_min_delta": 100000,
    "c5_exclude_account_patterns": [
        "租税公課", "法人税", "住民税", "事業税", "引当金", "累計額", "減価償却",
    ],
    # ── C6 残高 ──
    "c6_deposit_ratio": 0.30,
    "c6_deposit_min_delta": 100000,
    "c6_min_negative_amount": 10000,      # これ未満のマイナス残は note 件数のみ
    "c6_liability_red_amount": 1000000,   # 負債・純資産の借方残がこの額以上で red
    "c6_exclude_account_names": [],       # 社別に除外する科目名（完全一致）
    # ── C7 口座同期鮮度 ──
    "c7_yellow_days": 45,
    "c7_red_days": 90,
    "c7_exclude_walletable_ids": [],
    # ── C8 月次進捗 ──
    "c8_months": 12,
    "c8_stale_window_months": 24,  # 未処理最古を探す窓（窓外の残骸は note のみ）
    "c8_idle_months": 3,           # 直近Nヶ月の登録0件で red / 推定処理済月がNヶ月以上前で yellow
    "c8_skip_mj": False,           # True: /manual_journals を取得せず deal のみで推定
                                   #   （プラン/権限で 401 が返る社。既知の恒久事象＝errorsに積まない）
    # ── 消込待ちペア: 一括（1明細×複数deal＋手数料）。出金＝一括振込／入金＝まとめ入金 ──
    "group_window_days": 3,        # 明細日と deal 決済期日の許容ずれ（±日）
    "group_fee_max": 2000,         # 振込手数料とみなす差額の上限
                                   #   出金: 明細額 − deal合計／入金: deal合計 − 入金額（先方が差し引いた手数料）
    "group_overpay_max": 2,        # 入金側のみ: 入金額が deal合計を上回ってよい額（端数の過入金。0で無効）
    "group_subset": True,          # 全件で合わないとき、同じ期日×同じ取引先の部分集合も探すか
    "group_subset_fee_max": 0,     # 部分集合で許す差額（0＝ぴったり一致のみ。誤ヒット抑止）
    "group_max_deals": 12,         # 部分集合を探す（期日×取引先）まとまりの最大件数
    # ── 消込待ちペア: 1対1の日付ずれ ──
    "date_gap_days": 3,            # 金額一致で明細日と決済期日が ±N日ずれる組を、一意のときだけ拾う（0で無効）
    "date_gap_expense": False,     # 出金側にも日付ずれを使うか（既定は入金側だけ。答え合わせで出金は誤一致が多い）
    "sample_limit": 10,
}

SEVERITIES = ("green", "yellow", "red")
NA = "na"
_SEV_ORDER = {"green": 0, "yellow": 1, "red": 2}


# ════════════════════════════════════════════════
#  共通ユーティリティ（純関数）
# ════════════════════════════════════════════════

def merge_thresholds(overrides=None, on_unknown=None):
    """既定閾値に社別上書きをマージ。

    on_unknown(key, value) を渡すと DEFAULT_THRESHOLDS に無いキーで呼ばれる。
    thresholds は dict.update するだけなのでキー名を1文字間違えても例外にならず
    既定値で走ってしまう（サイレント無視）→ 呼び出し側でログ警告できるようにする。
    """
    th = dict(DEFAULT_THRESHOLDS)
    if overrides:
        for k, v in overrides.items():
            if k not in DEFAULT_THRESHOLDS and on_unknown:
                on_unknown(k, v)
            if v is not None:
                th[k] = v
    return th


def unknown_threshold_keys(overrides=None):
    """DEFAULT_THRESHOLDS に無いキーの一覧（設定ミス検出用）"""
    return [k for k in (overrides or {}) if k not in DEFAULT_THRESHOLDS]


def worst(severities):
    """最も重い severity を返す。"na"/None は判定に含めない。

    全部が "na"（＝母数0で判定不能）なら "na" を返す。
    """
    sevs = [s for s in severities if s in _SEV_ORDER]
    if sevs:
        return max(sevs, key=lambda s: _SEV_ORDER[s])
    if any(s == NA for s in (severities or [])):
        return NA
    return "green"


def damp_severity(severity, steps=1):
    """severityを steps 段階下げる（red→yellow→green=表示のみ）。"na" は据置"""
    if severity == NA or severity is None:
        return severity
    idx = _SEV_ORDER.get(severity, 0) - steps
    if idx < 0:
        idx = 0
    return SEVERITIES[idx]


def raise_severity(severity, floor):
    """severity を最低でも floor まで引き上げる（"na" は floor に置換）"""
    if severity == NA or severity is None:
        return floor
    return worst([severity, floor])


def parse_date(s):
    """'YYYY-MM-DD' → date。不正値は None"""
    if not s:
        return None
    if isinstance(s, date) and not isinstance(s, datetime):
        return s
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def days_between(older, newer):
    """older から newer までの日数。どちらか不正なら None"""
    a, b = parse_date(older), parse_date(newer)
    if a is None or b is None:
        return None
    return (b - a).days


def shift_days(d, delta):
    """'YYYY-MM-DD' を delta 日ずらす"""
    x = parse_date(d)
    return (x + timedelta(days=delta)).isoformat() if x else None


def month_key(s):
    """'YYYY-MM-DD' → 'YYYY-MM'"""
    d = parse_date(s)
    return f"{d.year:04d}-{d.month:02d}" if d else None


def add_months(year, month, delta):
    """(年, 月) に delta ヶ月を加算した (年, 月) を返す"""
    idx = (year * 12 + (month - 1)) + delta
    return idx // 12, idx % 12 + 1


def month_range_dates(year, month):
    """その月の初日・末日を 'YYYY-MM-DD' で返す"""
    first = date(year, month, 1)
    ny, nm = add_months(year, month, 1)
    last = date(ny, nm, 1) - timedelta(days=1)
    return first.isoformat(), last.isoformat()


def last_day_of(year, month):
    """その月の末日（日）"""
    return int(month_range_dates(year, month)[1][8:10])


def fiscal_year_of(year, month, fiscal_start_month):
    """暦年月 → freee の会計年度番号（＝期首が属する暦年）。

    実測で確定（2026-07 / 4社で検証）:
      7月始まり  FY 2025-07-01〜2026-06-30 → fiscal_year=2025
      4月始まり  FY 2026-04-01〜2027-03-31 → fiscal_year=2026
      10月始まり FY 2025-10-01〜2026-09-30 → fiscal_year=2025
      2月始まり  FY 2025-02-01〜2026-01-31 → fiscal_year=2025
    ※ M2以降は build_fiscal_context（実日付ベース）を優先し、本関数は
      current_fiscal_year が無い社のフォールバックとして使う。
    """
    if not fiscal_start_month:
        return year
    return year if month >= fiscal_start_month else year - 1


def fiscal_start_date_of(fiscal_start_month, ref_date):
    """ref_date が属する会計年度の期首日 'YYYY-MM-DD'（月加算ベースの簡易版）"""
    d = parse_date(ref_date)
    if d is None or not fiscal_start_month:
        return None
    fy = fiscal_year_of(d.year, d.month, fiscal_start_month)
    return date(fy, fiscal_start_month, 1).isoformat()


def settlement_month(fiscal_start_month):
    """決算月（期首月の前月）"""
    if not fiscal_start_month:
        return None
    return 12 if fiscal_start_month == 1 else fiscal_start_month - 1


# ════════════════════════════════════════════════
#  会計期コンテキスト（M2: fiscal_years の実日付を一次情報にする）
# ════════════════════════════════════════════════

def pick_fiscal_year(fiscal_years, today):
    """companies/{id}.fiscal_years から評価に使う会計年度を1つ選ぶ（純関数）。

    今日を含む会計年度 → 無ければ最新（start_date最大）の会計年度。
    build_config.py（config生成時）と run_check.py（実行毎の再取得）で共用する。
      ※ 2026-09-17 改修: 以前は build_config 実行時点の値が config に固定され、
        期替わり後も旧期のまま（5社で C5/C6 が旧期末月に巻戻し）。
        判定ロジックをここ1箇所に集約し、run_check が毎回 API から引き直す。

    戻り値: (採用したFY {"start_date","end_date"} or None, 今日を含むFYだったか)
    """
    fys = [f for f in (fiscal_years or []) if f.get("start_date")]
    if not fys:
        return None, False
    cur = [f for f in fys
           if f["start_date"] <= today <= (f.get("end_date") or "9999-12-31")]
    picked = cur[0] if cur else max(fys, key=lambda f: f["start_date"])
    return {"start_date": picked.get("start_date"), "end_date": picked.get("end_date")}, bool(cur)


def build_fiscal_context(fiscal_start_month, current_fiscal_year=None):
    """会計期の判定材料を実日付から直接導出する。

    月加算での推定（fiscal_start_month ± N）は設立日始まりの期で破綻する。
      例: 当期 2025-09-19〜2026-07-31（設立日始まり・決算月7月）の社
          start_date.month=9 から期首月を取ると 9 になるが、正しい期首月は 8。
    → **fiscal_year は start_date の年 / 決算月は end_date の月**から直接取る。

    戻り値:
      fiscal_start_month  : 期首月（end_date から導出した値を優先）
      settlement_month    : 決算月（end_date.month）
      start_date/end_date : 当期の実日付（無ければ None）
      fiscal_year         : freee の fiscal_year パラメータ（start_date の年）
      source              : "fiscal_years"（実日付）/ "fiscal_start_month"（月加算）
    """
    cfy = current_fiscal_year or {}
    start = parse_date(cfy.get("start_date"))
    end = parse_date(cfy.get("end_date"))

    if end:
        sm = end.month
        derived_fsm = 1 if sm == 12 else sm + 1
        source = "fiscal_years"
    else:
        sm = settlement_month(fiscal_start_month)
        derived_fsm = fiscal_start_month
        source = "fiscal_start_month"

    ctx = {
        "fiscal_start_month": derived_fsm or fiscal_start_month,
        "config_fiscal_start_month": fiscal_start_month,
        "settlement_month": sm,
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        "fiscal_year": start.year if start else None,
        "source": source,
    }
    if (fiscal_start_month and derived_fsm and fiscal_start_month != derived_fsm):
        ctx["fiscal_start_month_mismatch"] = (
            f"config={fiscal_start_month} / 実日付由来={derived_fsm}"
            f"（期末 {ctx['end_date']} から導出。実日付を採用）")
    return ctx


def fiscal_year_for(fiscal, year, month):
    """評価対象の暦年月に対する freee の fiscal_year パラメータ。

    当期の実日付レンジ内なら start_date の年をそのまま使う（月加算しない）。
    レンジ外（過年度・翌期）は期首月ベースの月加算にフォールバックする。
    """
    ctx = _as_fiscal_ctx(fiscal)
    start, end = parse_date(ctx.get("start_date")), parse_date(ctx.get("end_date"))
    if start and end:
        first = date(year, month, 1)
        _, last_s = month_range_dates(year, month)
        last = parse_date(last_s)
        if start <= last and first <= end:      # 当期に重なる月
            return start.year
    return fiscal_year_of(year, month, ctx.get("fiscal_start_month"))


def _as_fiscal_ctx(fiscal):
    """int（期首月）でも dict（コンテキスト）でも受け取れるようにする"""
    if isinstance(fiscal, dict):
        return fiscal
    return build_fiscal_context(fiscal, None)


def paginate_concat(fetch_page, limit=100, max_pages=2000, on_page=None):
    """offsetページングで全件を結合する共通ヘルパ。

    freee の limit truncation 罠（limit=100で打ち切られ「0件＝存在しない」と
    誤判定する事故）を1箇所に封じ込めるための関数。

    fetch_page(offset, limit) -> list を受け取り、返却件数が limit 未満に
    なるまで offset を進める。on_page(page_index, chunk) は各ページ取得後の
    フック（sleep・ログ用）。
    """
    out = []
    offset = 0
    for page in range(max_pages):
        chunk = fetch_page(offset, limit) or []
        out.extend(chunk)
        if on_page:
            on_page(page, chunk)
        if len(chunk) < limit:
            break
        offset += limit
    return out


def _fmt(n):
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return str(n)


def _pct(x):
    return "—" if x is None else f"{x * 100:.1f}%"


# ════════════════════════════════════════════════
#  C1: 未処理明細
# ════════════════════════════════════════════════

def check_c1(wallet_txns, today, walletable_names=None, scan_from=None, thresholds=None):
    """未処理（消込待ち = status 1）の口座明細。

    ⚠ freee API の GET /wallet_txns には status クエリパラメータが存在しない
      （OpenAPI確認 + 実測で確定）。status=1 を渡してもサイレント無視され全件
      返るため、**必ず取得後にクライアント側で status==1 を絞る**。

    M2改修（複合severity）: 最古日数の単軸だと「2012年の現金1,000円1件」の社と
    「101件・7ヶ月停止」の社が同じ red になり優先順位が消える（cross_cutting 7/58/68）。
      red = 最古が c1_red_days 超 **かつ**（件数 ≥ c1_red_min_count
            または 未処理額の絶対値合計 ≥ c1_red_min_amount）
      それ以外で1件以上 = yellow
    """
    th = merge_thresholds(thresholds)
    names = walletable_names or {}
    txns = wallet_txns or []
    fetched = len(txns)

    unproc = [t for t in txns if _as_int(t.get("status")) == 1]
    count = len(unproc)
    unproc.sort(key=lambda t: (t.get("date") or "9999-99-99"))
    oldest = unproc[0].get("date") if unproc else None
    age = days_between(oldest, today) if oldest else None
    total_amount = sum(abs(_as_int(t.get("amount"))) for t in unproc)
    stale_ratio = round(count / fetched, 4) if fetched else None

    recent_from = shift_days(today, -th["c1_recent_days"])
    recent = [t for t in unproc if (t.get("date") or "") >= (recent_from or "")]

    big = (count >= th["c1_red_min_count"]) or (total_amount >= th["c1_red_min_amount"])
    if fetched == 0:
        # M2設計原則: 母数0＝判定不能は green ではなく NA
        severity = NA
    elif count == 0:
        severity = "green"
    elif age is not None and age > th["c1_red_days"] and big:
        severity = "red"
    else:
        severity = "yellow"

    sample = [{
        "id": t.get("id"),
        "date": t.get("date"),
        "amount": t.get("amount"),
        "entry_side": t.get("entry_side"),
        "walletable": names.get(t.get("walletable_id"), t.get("walletable_id")),
        "description": t.get("description"),
    } for t in unproc[:th["sample_limit"]]]

    by_wallet = defaultdict(int)
    for t in unproc:
        by_wallet[names.get(t.get("walletable_id"), t.get("walletable_id"))] += 1
    top = sorted(by_wallet.items(), key=lambda kv: -kv[1])[:3]

    parts = [f"未処理明細 {count}件・合計 {_fmt(total_amount)}円（絶対値）"]
    if severity == NA:
        parts = ["取得0件＝判定不能（未同期・新規接続の可能性）"]
    if oldest:
        parts.append(f"最古 {oldest}（{age}日前）")
    parts.append(f"未処理率 {_pct(stale_ratio)}（取得 {fetched}件中 {count}件）"
                 f" ｜ うち直近{th['c1_recent_days']}日発生 {len(recent)}件")
    if count and severity == "yellow" and age is not None and age > th["c1_red_days"]:
        parts.append(f"最古は{th['c1_red_days']}日超だが件数{count}件・"
                     f"金額{_fmt(total_amount)}円が閾値未満のため yellow に留置")
    if top:
        parts.append("口座別: " + " / ".join(f"{k} {v}件" for k, v in top))
    parts.append(f"スキャン範囲 {scan_from or '全期間'}〜{today}（取得 {fetched}件を status==1 で絞込）")

    return {"id": "C1", "severity": severity, "count": count,
            "sample": sample, "note": " ｜ ".join(parts),
            "total_amount": total_amount, "stale_ratio": stale_ratio,
            "oldest_date": oldest, "recent_count": len(recent)}


# ════════════════════════════════════════════════
#  C2: 未決済deal滞留
# ════════════════════════════════════════════════

def classify_opening_deal(deal, fiscal):
    """期首残（開始残高）／期末決算整理 らしさのヒューリスティック。

    "opening": issue_date が期首日（期首月1日、または当期の実期首日）と一致
    "closing": issue_date が期末日（決算月の末日、または当期の実期末日）と一致
    None     : 通常取引

    ※ヒューリスティックであり断定しない（noteに明記して提示する）。
    ※M2追加: 実務で最も多い「前期末日に計上した繰越の未収・未払」を拾えるよう
      期末日一致を "closing"（期末決算整理系）として区分する（cross_cutting 38/45/75）。
    """
    ctx = _as_fiscal_ctx(fiscal)
    d = parse_date(deal.get("issue_date"))
    if d is None:
        return None

    fsm = ctx.get("fiscal_start_month")
    sm = ctx.get("settlement_month")
    start, end = parse_date(ctx.get("start_date")), parse_date(ctx.get("end_date"))

    if fsm and d.month == fsm and d.day == 1:
        return "opening"
    if start and (d.month, d.day) == (start.month, start.day):
        return "opening"
    if sm and d.month == sm and d.day == last_day_of(d.year, d.month):
        return "closing"
    if end and (d.month, d.day) == (end.month, end.day):
        return "closing"
    return None


def is_opening_balance_deal(deal, fiscal):
    """期首残系（開始残高）か。互換維持のための薄いラッパ"""
    return classify_opening_deal(deal, fiscal) == "opening"


def check_c2(deals, today, fiscal, partner_names=None, thresholds=None):
    """未決済deal（status='unsettled'）の滞留。期首残系・期末決算整理系を分離集計する。

    M2改修:
      (a) due_date null は「期日超過」でなく **滞留**（基準日 = issue_date + 猶予日数）
      (b) red は「90日超 かつ 金額 ≥ c2_red_min_amount」。少額のみなら yellow
      (c) 期末日一致を「期末決算整理系」として分離
      (d) 期首残系・期末系でも滞留 c2_long_stale_days 超は別枠で yellow 以上に出す
          （分離して監視から消さない＝サイレント除外の禁止）
      (e) total_amount を追加
    """
    th = merge_thresholds(thresholds)
    pnames = partner_names or {}
    ctx = _as_fiscal_ctx(fiscal)
    grace = th["c2_no_duedate_grace_days"]

    unsettled = [d for d in (deals or []) if (d.get("status") or "unsettled") == "unsettled"]

    normal, opening, closing = [], [], []
    for d in unsettled:
        kind = classify_opening_deal(d, ctx)
        (opening if kind == "opening" else closing if kind == "closing" else normal).append(d)

    def amount_of(d):
        return abs(_as_int(d.get("due_amount")) or _as_int(d.get("amount")))

    rows = []
    for d in normal:
        if d.get("due_date"):
            base, basis, label = d["due_date"], "due_date", "期日超過"
        else:
            base = shift_days(d.get("issue_date"), grace)
            basis, label = f"issue_date+{grace}日(期日なし)", "滞留"
        over = days_between(base, today)
        rows.append({
            "id": d.get("id"),
            "issue_date": d.get("issue_date"),
            "due_date": d.get("due_date"),
            "amount": d.get("amount"),
            "due_amount": d.get("due_amount"),
            "abs_amount": amount_of(d),
            "type": d.get("type"),
            "partner": pnames.get(d.get("partner_id"), d.get("partner_id")),
            "overdue_days": over if (over or 0) > 0 else 0,
            "basis": basis,
            "kind": label,
        })

    over90 = [r for r in rows if r["overdue_days"] > th["c2_red_overdue_days"]]
    over30 = [r for r in rows if r["overdue_days"] > th["c2_yellow_overdue_days"]]
    over90_big = [r for r in over90 if r["abs_amount"] >= th["c2_red_min_amount"]]

    # 期首残系・期末系のうち長期滞留（別枠。分離しても監視から消さない）
    long_stale = []
    for d, kind in [(x, "期首残系") for x in opening] + [(x, "期末決算整理系") for x in closing]:
        days = days_between(d.get("issue_date"), today)
        if days is not None and days > th["c2_long_stale_days"]:
            long_stale.append({
                "id": d.get("id"), "issue_date": d.get("issue_date"),
                "due_date": d.get("due_date"), "amount": d.get("amount"),
                "due_amount": d.get("due_amount"), "abs_amount": amount_of(d),
                "type": d.get("type"),
                "partner": pnames.get(d.get("partner_id"), d.get("partner_id")),
                "overdue_days": days, "basis": "issue_date", "kind": f"{kind}・長期滞留",
            })

    if not unsettled:
        severity = NA
    elif over90_big:
        severity = "red"
    elif over90 or over30:
        severity = "yellow"
    else:
        severity = "green"
    if long_stale:
        severity = raise_severity(severity, "yellow")

    rows.sort(key=lambda r: (-r["overdue_days"], -r["abs_amount"]))
    long_stale.sort(key=lambda r: -r["overdue_days"])
    total_amount = sum(r["abs_amount"] for r in rows)
    opening_amount = sum(amount_of(d) for d in opening)
    closing_amount = sum(amount_of(d) for d in closing)

    limit = th["sample_limit"]
    sample = rows[:limit]
    if long_stale:      # 別枠を必ず1件以上見せる（末尾を差し替え）
        keep = max(1, limit - min(3, len(long_stale)))
        sample = rows[:keep] + long_stale[:limit - keep]

    if not unsettled:
        note = "未決済deal 0件（母数0＝判定不能。記帳自体が止まっている可能性も含め要確認）"
    else:
        note = " ｜ ".join([
            f"未決済 {len(unsettled)}件・通常滞留 {len(rows)}件 合計 {_fmt(total_amount)}円",
            f"期日超過/滞留 {th['c2_yellow_overdue_days']}日超 {len(over30)}件 / "
            f"{th['c2_red_overdue_days']}日超 {len(over90)}件"
            f"（うち{_fmt(th['c2_red_min_amount'])}円以上 {len(over90_big)}件＝red条件）",
            f"期首残系 {len(opening)}件・{_fmt(opening_amount)}円 / "
            f"期末決算整理系 {len(closing)}件・{_fmt(closing_amount)}円 を分離"
            f"（issue_date が期首日/期末日と一致するヒューリスティック・要確認候補）",
            f"うち{th['c2_long_stale_days']}日超の長期滞留 {len(long_stale)}件は別枠で表示",
            f"due_date なしは issue_date+{grace}日 を基準にした「滞留」日数",
        ])

    return {"id": "C2", "severity": severity, "count": len(rows),
            "sample": sample, "note": note,
            "opening_balance_count": len(opening),
            "closing_adjust_count": len(closing),
            "long_stale_count": len(long_stale),
            "total_amount": total_amount,
            "opening_balance_amount": opening_amount,
            "closing_adjust_amount": closing_amount}


# ════════════════════════════════════════════════
#  C3: 重複deal候補
# ════════════════════════════════════════════════

def check_c3(dup_groups, period_label="", partner_names=None, thresholds=None,
             deal_count=None):
    """freee_client.detect_duplicates() の結果を severity 付きに整形する。

    detect_duplicates は (issue_date, partner_id, amount) が同一の deal 群を返す。
    **重複と断定はしない**（正当な同日同額同取引先の取引もあるため要確認候補）。

    M2改修:
      - c3_min_amount 未満の組は severity 対象外（振込手数料 154/220/330円 等が
        恒久 yellow を作る問題。cross_cutting 0/26/39/46/71）
      - partner_id 未設定の組も severity 対象外（「同一取引先」条件が実質無効に
        なりノイズ化するため sample 参考表示のみ）
      - 除外はサイレントにせず note に組数を残す
    """
    th = merge_thresholds(thresholds)
    pnames = partner_names or {}
    groups = list(dup_groups or [])

    effective, small, no_partner = [], [], []
    for g in groups:
        key = g.get("key") or {}
        amount = abs(_as_int(key.get("amount")))
        if amount < th["c3_min_amount"]:
            small.append(g)
        elif _is_blank_id(key.get("partner_id")):
            no_partner.append(g)
        else:
            effective.append(g)

    if deal_count == 0:
        severity = NA
    else:
        severity = "yellow" if effective else "green"

    def sort_key(g):
        return (-(g.get("count") or 0), -abs(_as_int((g.get("key") or {}).get("amount"))))

    effective.sort(key=sort_key)
    no_partner.sort(key=sort_key)

    def brief(g, ref=False):
        key = g.get("key") or {}
        return {
            "issue_date": key.get("issue_date"),
            "partner": pnames.get(key.get("partner_id"), key.get("partner_id")),
            "amount": key.get("amount"),
            "count": g.get("count"),
            "deal_ids": g.get("deal_ids"),
            "reference_only": True if ref else False,
        }

    limit = th["sample_limit"]
    sample = [brief(g) for g in effective[:limit]]
    if len(sample) < limit and no_partner:
        sample += [brief(g, ref=True) for g in no_partner[:limit - len(sample)]]

    if deal_count == 0:
        note = (f"対象期間{('（' + period_label + '）') if period_label else ''}の deal が0件"
                f"＝母数0で判定不能（記帳が止まっている可能性も含め要確認）")
    else:
        note = " ｜ ".join([
            f"同一(発生日×取引先×金額)の組 {len(effective)}組"
            f"{('・' + period_label) if period_label else ''}"
            + (f"（母数 deal {deal_count}件）" if deal_count is not None else ""),
            f"少額除外 {len(small)}組（{_fmt(th['c3_min_amount'])}円未満）",
            f"partner未設定組 {len(no_partner)}組(参考・severity対象外)",
            "正当な同日同額取引もあるため要確認候補（断定しない）",
        ])
    return {"id": "C3", "severity": severity, "count": len(effective),
            "sample": sample, "note": note,
            "small_excluded": len(small), "no_partner_groups": len(no_partner),
            "total_groups": len(groups)}


# ════════════════════════════════════════════════
#  C4: 未設定フィールド
# ════════════════════════════════════════════════

def check_c4(deals, has_sections, period_label="", partner_names=None, thresholds=None):
    """直近期間のdealで partner_id / section_id / 摘要 / 品目 の未設定を検出。

    M2改修: count は **partner_null ∪ section_null** の deal 数にする。
      摘要空・品目未設定は銀行同期・自動登録ルール由来 deal の常態で全社ほぼ100%
      ヒットし、count が母数と一致して検知として機能しない（cross_cutting 5/47/59/70）。
      → note の内訳としてのみ残す（severity・count には使わない）。
    """
    th = merge_thresholds(thresholds)
    deals = deals or []

    no_partner, no_section, no_desc, no_item = [], [], [], []
    for d in deals:
        details = d.get("details") or []
        if _is_blank_id(d.get("partner_id")) and all(
                _is_blank_id(x.get("partner_id")) for x in details):
            no_partner.append(d)
        if has_sections and any(_is_blank_id(x.get("section_id")) for x in details):
            no_section.append(d)
        if any(not (x.get("description") or "").strip() for x in details):
            no_desc.append(d)
        if any(_is_blank_id(x.get("item_id")) for x in details):
            no_item.append(d)

    partner_ids = {d.get("id") for d in no_partner}
    section_ids = {d.get("id") for d in no_section}
    hit_ids = partner_ids | section_ids

    if not deals:
        severity = NA
    elif has_sections and no_section:
        severity = "red"
    elif no_partner:
        severity = "yellow"
    else:
        severity = "green"

    reasons_by_id = defaultdict(list)
    for lst, reason in ((no_section, "部門未設定"), (no_partner, "取引先未設定"),
                        (no_desc, "摘要空(参考)"), (no_item, "品目未設定(参考)")):
        for d in lst:
            reasons_by_id[d.get("id")].append(reason)

    hits = [d for d in deals if d.get("id") in hit_ids]
    hits.sort(key=lambda d: -abs(_as_int(d.get("amount"))))
    sample = [{
        "id": d.get("id"), "issue_date": d.get("issue_date"),
        "amount": d.get("amount"), "type": d.get("type"),
        "partner": partner_names.get(d.get("partner_id")) if partner_names else None,
        "ref_number": d.get("ref_number"),
        "reasons": reasons_by_id.get(d.get("id"), []),
    } for d in hits[:th["sample_limit"]]]

    if not deals:
        note = (f"検査 0件{('（' + period_label + '）') if period_label else ''}"
                f"＝母数0で判定不能（対象期間に deal の登録が無い）")
    else:
        note = " ｜ ".join([
            f"検査 {len(deals)}件{('（' + period_label + '）') if period_label else ''}中 "
            f"該当 {len(hit_ids)}件（取引先未設定 ∪ 部門未設定）",
            f"取引先未設定 {len(no_partner)}件 / 部門未設定 {len(no_section)}件"
            f"{'' if has_sections else '（部門運用なし＝対象外）'}",
            f"参考: 摘要空 {len(no_desc)}件 / 品目未設定 {len(no_item)}件"
            f"（同期・自動ルール由来dealの常態のため severity・count には使わない）",
        ])

    return {"id": "C4", "severity": severity, "count": len(hit_ids),
            "sample": sample, "note": note,
            "breakdown": {"partner_null": len(no_partner), "section_null": len(no_section),
                          "description_blank": len(no_desc), "item_null": len(no_item),
                          "checked": len(deals)}}


# ════════════════════════════════════════════════
#  C5: 前月比異常
# ════════════════════════════════════════════════

def monthly_amounts(pl_balances):
    """trial_pl の balances から「単月」の科目別金額を作る。

    ⚠ 実測で確定（2026-07）:
      trial_pl に start_month=M, end_month=M を指定しても closing_balance は
      **期首からMまでの累計**が返る。単月額は closing_balance - opening_balance。
        例: 収益科目 6月 opening=A closing=B → 単月 B−A（= credit_amount と一致）
      closing_balance をそのまま単月額として扱うと累計比較になり誤検知する。
    """
    out = {}
    for b in pl_balances or []:
        if b.get("total_line") or not b.get("account_item_id"):
            continue
        closing = _as_int(b.get("closing_balance"))
        opening = _as_int(b.get("opening_balance"))
        out[b["account_item_id"]] = {
            "name": b.get("account_item_name"),
            "category": b.get("account_category_name"),
            "amount": closing - opening,
        }
    return out


def matches_any(name, patterns):
    """科目名が除外パターン（部分一致）のいずれかに当たるか"""
    n = name or ""
    return any(p and p in n for p in (patterns or []))


def check_c5(pl_curr, pl_prev, curr_label="", prev_label="",
             is_settlement_month=False, curr_month_in_progress=False, thresholds=None,
             estimated_closed_month=None, fy_unregistered=False):
    """前月比 ±30% かつ 変動額10万円超 の科目を抽出。

    M2改修:
      (a) c5_exclude_account_patterns（租税公課・法人税・引当金・減価償却 等）を除外。
          lumpy 科目は納付月の有無で必ず±100%になり誤検知を量産する。除外科目名は note に明記
      (b) C8連動: 比較当月が推定処理済み月より後なら「記帳未了の可能性」で表示のみに降格
      (c) 決算月ダンパー適用時も該当科目を sample に残し「決算整理レビュー候補N科目」と明記
      (d) 前月がマイナスの科目は率を算定せず別掲（戻し仕訳等の疑い）
      (e) 当期FY未登録社（clamped）は na（評価不能）
    """
    th = merge_thresholds(thresholds)
    curr = monthly_amounts(pl_curr)
    prev = monthly_amounts(pl_prev)
    patterns = th["c5_exclude_account_patterns"]

    hits, negative_prev, excluded_names = [], [], []
    for aid in set(curr) | set(prev):
        meta = curr.get(aid) or prev.get(aid) or {}
        name = meta.get("name")
        c = curr.get(aid, {}).get("amount", 0)
        p = prev.get(aid, {}).get("amount", 0)
        delta = c - p
        if abs(delta) <= th["c5_min_delta"]:
            continue
        if matches_any(name, patterns):
            if name not in excluded_names:
                excluded_names.append(name)
            continue
        row = {"account_item_id": aid, "name": name, "category": meta.get("category"),
               "prev": p, "curr": c, "delta": delta, "ratio_pct": None}
        if p < 0:
            row["flag"] = "前月マイナス（戻し仕訳等の疑い）"
            negative_prev.append(row)
            continue
        if p == 0:
            ratio = None    # 前月ゼロ→率は算定不能。額基準のみで拾う
        else:
            ratio = delta / p
            if abs(ratio) < th["c5_ratio"]:
                continue
            row["ratio_pct"] = round(ratio * 100, 1)
        hits.append(row)

    hits.sort(key=lambda h: -abs(h["delta"]))
    negative_prev.sort(key=lambda h: -abs(h["delta"]))
    total = len(hits) + len(negative_prev)

    parts = [f"{prev_label} → {curr_label} の前月比で "
             f"±{int(th['c5_ratio'] * 100)}%かつ{_fmt(th['c5_min_delta'])}円超の科目 {len(hits)}件"
             + (f"（＋前月マイナスの別掲 {len(negative_prev)}件）" if negative_prev else "")]

    severity = "yellow" if total else "green"
    if not curr and not prev:
        severity = NA
        parts = [f"{prev_label} → {curr_label}: trial_pl に科目が0件＝母数0で判定不能"]

    if fy_unregistered and severity != NA:
        severity = NA
        parts.append(f"当期FY未登録・{curr_label}基準の過去評価のため評価不能(na)として扱う")

    if is_settlement_month and severity not in (NA, "green"):
        severity = damp_severity(severity, 1)
        parts.append(f"決算月のため severity を1段階抑制（決算整理で変動するのが正常）"
                     f"＝決算整理レビュー候補 {total}科目は sample に保持")
    elif is_settlement_month and total:
        parts.append(f"決算月＝決算整理レビュー候補 {total}科目（sampleに保持）")

    if estimated_closed_month and curr_label and curr_label > estimated_closed_month \
            and severity not in (NA, "green"):
        # M2設計原則: 判定不能（記帳未了で比較が成立しない）は green ではなく NA
        severity = NA
        parts.append(f"比較月 {curr_label} が推定処理済み月 {estimated_closed_month} より後"
                     f"＝記帳未了の可能性・判定保留（表示のみに降格）")

    if excluded_names:
        parts.append(f"除外科目 {len(excluded_names)}件: " + "・".join(excluded_names[:8])
                     + ("…" if len(excluded_names) > 8 else "")
                     + f"（c5_exclude_account_patterns による部分一致除外）")
    if curr_month_in_progress:
        parts.append("⚠当月は進行中（月末未到達）＝比較は不完全。要確認候補として扱う")
    parts.append("単月額は closing_balance − opening_balance で算定（trial_plのclosingは累計のため）")

    sample = (hits + negative_prev)[:th["sample_limit"]]
    return {"id": "C5", "severity": severity, "count": total,
            "sample": sample, "note": " ｜ ".join(parts),
            "negative_prev_count": len(negative_prev),
            "excluded_accounts": excluded_names}


# ════════════════════════════════════════════════
#  C6: 残高スナップショット
# ════════════════════════════════════════════════

# freee BS の階層: 明細行(total_line=None) の後に h=1 の合計行(資産/負債/純資産)が来る
_BS_SECTIONS = ("資産", "負債", "純資産")


def classify_bs_sections(bs_balances):
    """trial_bs の各明細行に 資産/負債/純資産 の区分を付ける（構造ベース）。

    freee は「明細行 → 小計 → h=1の大分類合計」の順で返す。累積した明細行を
    h=1 の合計行（account_category_name が 資産/負債/純資産）で確定させる。
    勘定科目カテゴリ名のハードコード表に依存しないので科目構成が変わっても壊れない。
    """
    out = []
    pending = []
    for b in bs_balances or []:
        cat = b.get("account_category_name")
        if b.get("total_line") and _as_int(b.get("hierarchy_level")) == 1 and cat in _BS_SECTIONS:
            for row in pending:
                out.append((row, cat))
            pending = []
        elif b.get("total_line"):
            continue  # 小計行は無視
        else:
            pending.append(b)
    for row in pending:  # 末尾に合計行が無い場合の取りこぼし防止
        out.append((row, None))
    return out


_C6_WATCH = ("未払金", "預り金", "仮払金", "仮受金", "買掛金", "売掛金")
_C6_WATCH_CATEGORIES = {"現金・預金": "現金及び預金", "売上債権": "売上債権",
                        "仕入債務": "仕入債務(買掛金)"}

# 資産の部に置かれる「評価勘定（控除項目）」はマイナス残が正常。
# 間接控除法の減価償却累計額・貸倒引当金などをマイナス残としてredにすると
# 該当社が恒久的にredになり検知が死ぬため除外する（実測: ある社で3件中2件が該当）。
# M2追加: 個人事業BSの「事業主貸」「事業主借」は資産の部に置かれるが実質は資本の
#   控除勘定でマイナス残が正常（個人事業の社で red 化していた）。
_C6_CONTRA_ASSET_MARKERS = ("引当金", "累計額", "事業主貸", "事業主借")


def is_contra_asset(name):
    """評価勘定（貸倒引当金・減価償却累計額・事業主貸借 等）か"""
    return any(m in (name or "") for m in _C6_CONTRA_ASSET_MARKERS)


def check_c6(bs_balances, period_label="", thresholds=None, fy_unregistered=False):
    """残高スナップショット。マイナス残（借方残）と預り金の異常増を検知。

    単月指定の trial_bs は opening_balance=月初残 / closing_balance=月末残 を返すので
    1回の取得で前月末比が取れる（実測確認済み）。

    M2改修:
      (a) 評価勘定マーカーに 事業主貸・事業主借 を追加
      (b) c6_min_negative_amount 未満は note 件数のみ（現金 △675円で red は過敏）
      (c) **負債のマイナス残（借方残）を検知**（従来は資産のみ＝検知漏れ。
          実例: 預り金・未払金の借方残が数百万円単位で残っていた社があった）
      (d) closing == opening のマイナス残（据置）は severity を1段降格
      (e) balances は科目が存在しない場合 0 でなく None（0残高と区別する）

    M2追補（2026-07-29 裁定）:
      (f) **純資産区分の借方残は severity 対象外**。繰越利益剰余金の欠損・自己株式など
          正常な借方残が大半で、税務実務上マイナス検知の価値がない。
          note に「純資産の借方残N件（欠損・自己株式等＝参考表示）」＋科目名・金額を残す。
    """
    th = merge_thresholds(thresholds)
    classified = classify_bs_sections(bs_balances)
    exclude_names = set(th["c6_exclude_account_names"] or [])

    balances = {k: None for k in _C6_WATCH}
    balances.update({v: None for v in _C6_WATCH_CATEGORIES.values()})

    negatives, contra, small, by_config, equity = [], [], [], [], []
    deposit = None

    for row, section in classified:
        name = row.get("account_item_name")
        cat = row.get("account_category_name")
        closing = _as_int(row.get("closing_balance"))
        opening = _as_int(row.get("opening_balance"))

        if cat in _C6_WATCH_CATEGORIES:
            key = _C6_WATCH_CATEGORIES[cat]
            balances[key] = (balances[key] or 0) + closing
        if name in _C6_WATCH:
            balances[name] = (balances[name] or 0) + closing
        if name == "預り金":
            deposit = {"opening": opening, "closing": closing}

        if closing >= 0 or section not in _BS_SECTIONS:
            continue

        entry = {"name": name, "category": cat, "section": section,
                 "closing_balance": closing, "opening_balance": opening}
        if name in exclude_names:
            by_config.append(entry)
            continue
        if is_contra_asset(name):
            contra.append(entry)          # 評価勘定＝正常なマイナス。件数だけ note に残す
            continue
        if section == "純資産":
            # 欠損（繰越利益剰余金のマイナス）・自己株式等＝正常な借方残。
            # severity には影響させず、科目名・金額を note に参考表示するのみ。
            entry["reason"] = "純資産の借方残（欠損・自己株式等＝参考表示・severity対象外）"
            equity.append(entry)
            continue
        if abs(closing) < th["c6_min_negative_amount"]:
            small.append(entry)           # 少額＝note件数のみ
            continue

        if section == "資産":
            level = "red"
            entry["reason"] = "資産のマイナス残"
        else:
            level = "red" if abs(closing) >= th["c6_liability_red_amount"] else "yellow"
            entry["reason"] = f"{section}の借方残（マイナス残）"
        if closing == opening:
            level = damp_severity(level, 1)
            entry["reason"] += "・据置（当月変動なし・過年度からの残置）"
        entry["level"] = level
        negatives.append(entry)

    severity = worst([e["level"] for e in negatives]) if negatives else "green"

    deposit_alert = None
    if deposit:
        delta = deposit["closing"] - deposit["opening"]
        base = abs(deposit["opening"])
        ratio = (delta / base) if base else None
        if delta > th["c6_deposit_min_delta"] and (ratio is None or ratio >= th["c6_deposit_ratio"]):
            deposit_alert = {"name": "預り金", "opening": deposit["opening"],
                             "closing": deposit["closing"], "delta": delta,
                             "ratio_pct": round(ratio * 100, 1) if ratio is not None else None,
                             "level": "yellow", "reason": "預り金の異常増"}
            severity = raise_severity(severity, "yellow")

    if not bs_balances:
        severity = NA
    if fy_unregistered:
        severity = NA

    negatives.sort(key=lambda e: e["closing_balance"])   # マイナスが大きい順
    sample = negatives[:th["sample_limit"]]
    if deposit_alert:
        sample = (sample + [deposit_alert])[:th["sample_limit"]]

    parts = [f"残高基準 {period_label}" if period_label else "残高スナップショット"]
    if not bs_balances:
        parts.append("trial_bs が0行＝母数0で判定不能")
    if fy_unregistered:
        parts.append(f"当期FY未登録・{period_label}基準の過去評価のため評価不能(na)として扱う")
    asset_neg = [e for e in negatives if e["section"] == "資産"]
    other_neg = [e for e in negatives if e["section"] != "資産"]
    parts.append(f"資産のマイナス残 {len(asset_neg)}件 / 負債の借方残 {len(other_neg)}件")
    if equity:
        eq_sorted = sorted(equity, key=lambda e: e["closing_balance"])
        parts.append(f"純資産の借方残 {len(equity)}件（欠損・自己株式等＝参考表示）: "
                     + "・".join(f"{x['name'] or '?'} △{_fmt(abs(x['closing_balance']))}円"
                                 for x in eq_sorted[:4])
                     + ("…" if len(equity) > 4 else ""))
    if contra:
        parts.append(f"評価勘定 {len(contra)}件は正常として除外: "
                     + "・".join(x["name"] or "?" for x in contra[:4])
                     + ("…" if len(contra) > 4 else ""))
    if by_config:
        parts.append(f"config除外(c6_exclude_account_names) {len(by_config)}件: "
                     + "・".join(x["name"] or "?" for x in by_config[:4]))
    if small:
        parts.append(f"少額除外 {len(small)}件（{_fmt(th['c6_min_negative_amount'])}円未満）: "
                     + "・".join(x["name"] or "?" for x in small[:4]))
    held = [e for e in negatives if e["closing_balance"] == e["opening_balance"]]
    if held:
        parts.append(f"うち据置（当月変動なし）{len(held)}件は severity を1段降格")
    if deposit_alert:
        parts.append(f"預り金が月初比 +{_fmt(deposit_alert['delta'])}円"
                     f"（{deposit_alert['ratio_pct']}%）＝異常増の要確認候補")

    return {"id": "C6", "severity": severity,
            "count": len(negatives) + (1 if deposit_alert else 0),
            "sample": sample, "note": " ｜ ".join(parts), "balances": dict(balances),
            "asset_negative_count": len(asset_neg),
            "liability_negative_count": len(other_neg),
            "equity_negative_count": len(equity),
            "equity_negatives": sorted(equity,
                                       key=lambda e: e["closing_balance"])[:th["sample_limit"]],
            "small_excluded": len(small), "contra_excluded": len(contra)}


# ════════════════════════════════════════════════
#  C7: 口座同期鮮度
# ════════════════════════════════════════════════

# OpenAPI確認済: GET /walletables は with_last_synced_at / with_sync_status で
#   last_synced_at(ISO8601) と sync_status を返す。SPECの「wallet_txns最大date代替」は不要。
#   sync_status: success / disabled / syncing / token_refresh_error / unsupported / other_error …
#   M2改修: エラー扱いを token_refresh_error 限定にすると other_error（実データに存在）を
#   取りこぼす＝サイレント検知漏れ。**"error" を含む値はすべてエラー扱い**にする。
_NON_SYNC_STATUSES = {"disabled", "unsupported"}


def is_sync_error(status):
    """sync_status がエラー系か（token_refresh_error / other_error / …）"""
    return "error" in str(status or "").lower()


def check_c7(walletables, today, txn_max_date_by_walletable=None, thresholds=None):
    """口座同期の鮮度。非同期（手動）口座は除外する。

    M2改修:
      (a) sync_status に "error" を含む値はすべてエラー扱い。note に生の status 値と経過日数
      (b) 鮮度判定の基準日 = max(last_synced_at, その口座の最終明細日)
          （同期は回っているが明細が無いだけの口座を誤検知しない / 逆に
            last_synced_at が古くても明細が新しければ実質同期できている）
      (c) c7_exclude_walletable_ids で社別に除外可（除外件数は note に残す）
    """
    th = merge_thresholds(thresholds)
    txmax = txn_max_date_by_walletable or {}
    exclude_ids = {str(x) for x in (th["c7_exclude_walletable_ids"] or [])}

    stale, excluded, errors, config_excluded = [], [], [], []
    for w in walletables or []:
        status = w.get("sync_status")
        synced_at = w.get("last_synced_at")
        last_txn = txmax.get(w.get("id")) or None
        synced_date = str(synced_at)[:10] if synced_at else None
        # 鮮度の基準日 = 同期日時と最終明細日の新しい方
        basis = max([x for x in (synced_date, last_txn) if x], default=None)
        row = {
            "id": w.get("id"), "name": w.get("name"), "type": w.get("type"),
            "sync_status": status, "last_synced_at": synced_at,
            "last_txn_date": last_txn, "freshness_basis": basis,
        }
        if str(w.get("id")) in exclude_ids:
            config_excluded.append(row)
            continue
        if status in _NON_SYNC_STATUSES or (status is None and synced_at is None):
            excluded.append(row)
            continue

        age = days_between(basis, today) if basis else None
        row["age_days"] = age
        if is_sync_error(status):
            row["level"] = "red"
            errors.append(row)
            continue
        if age is None or age >= th["c7_red_days"]:
            row["level"] = "red"
            stale.append(row)
        elif age >= th["c7_yellow_days"]:
            row["level"] = "yellow"
            stale.append(row)

    if errors or any(r["level"] == "red" for r in stale):
        severity = "red"
    elif stale:
        severity = "yellow"
    else:
        severity = "green"

    sample = (errors + sorted(stale, key=lambda r: -(r.get("age_days") or 9999)))[:th["sample_limit"]]
    parts = [f"同期対象 {len(walletables or []) - len(excluded) - len(config_excluded)}口座中 "
             f"鮮度低下 {len(stale)}件 / 同期エラー {len(errors)}件"]
    if errors:
        parts.append("エラー内訳: " + " / ".join(
            f"{r['name']}[{r['sync_status']}] {r['age_days']}日前" for r in errors[:5]))
    parts.append(f"非同期(手動)口座 {len(excluded)}件は除外")
    if config_excluded:
        parts.append(f"config除外(c7_exclude_walletable_ids) {len(config_excluded)}件: "
                     + "・".join(str(r["name"]) for r in config_excluded[:4]))
    parts.append(f"鮮度の基準日 = max(last_synced_at, 最終明細日)"
                 f"（{th['c7_yellow_days']}日=yellow / {th['c7_red_days']}日=red）")
    return {"id": "C7", "severity": severity, "count": len(stale) + len(errors),
            "sample": sample, "note": " ｜ ".join(parts),
            "error_count": len(errors), "excluded_count": len(excluded) + len(config_excluded)}


# ════════════════════════════════════════════════
#  C8: 月次進捗（ヒューリスティック・断定しない）
# ════════════════════════════════════════════════

def check_c8(deal_month_counts, mj_month_counts, unprocessed_dates, today,
             eval_month=None, thresholds=None):
    """処理済みらしい最終月を推定し、記帳停止・遅延に severity を付ける。

    M2改修:
      (a) cutoff は「直近 c8_stale_window_months ヶ月窓内の未処理最古」。
          窓外の残骸（2012年の現金1件 等）で指標が死ぬのを防ぐ。
          窓外の残骸は note に「窓外に古い未処理残骸あり(最古…)」と残す
      (b) severity を付与:
            直近 c8_idle_months ヶ月の deal+MJ 登録が0件 → red（記帳停止の疑い）
            estimated_closed_month が評価月の c8_idle_months ヶ月以上前 → yellow
            推定不能 → yellow（判定不能）
    **推定であり断定ではない**（noteに「推定」を必ず含める）。

    M2追補（2026-07-29）:
      (c) thresholds["c8_skip_mj"]=True の社は /manual_journals がプラン/権限で 401。
          MJ を取らず deal のみで推定し、note にその旨を明記する
          （既知の恒久事象なので errors には積まない＝run_check.py 側で取得自体をスキップ）。
    """
    th = merge_thresholds(thresholds)
    counts = defaultdict(int)
    for m, n in (deal_month_counts or {}).items():
        counts[m] += _as_int(n)
    for m, n in (mj_month_counts or {}).items():
        counts[m] += _as_int(n)

    if isinstance(unprocessed_dates, str):
        unprocessed_dates = [unprocessed_dates]
    dates = sorted(d for d in (unprocessed_dates or []) if d)

    d0 = parse_date(today)
    wy, wm = add_months(d0.year, d0.month, -(th["c8_stale_window_months"] - 1))
    window_from = date(wy, wm, 1).isoformat()
    in_window = [x for x in dates if x >= window_from]
    out_window = [x for x in dates if x < window_from]

    oldest_in_window = in_window[0] if in_window else None
    cutoff = month_key(oldest_in_window) if oldest_in_window else None

    active = sorted(m for m, n in counts.items() if n > 0)
    candidates = [m for m in active if (cutoff is None or m < cutoff)]
    estimated = candidates[-1] if candidates else None

    # 直近Nヶ月の登録件数（記帳停止の判定）
    recent_months = []
    for i in range(th["c8_idle_months"]):
        y, m = add_months(d0.year, d0.month, -i)
        recent_months.append(f"{y:04d}-{m:02d}")
    recent_total = sum(counts.get(m, 0) for m in recent_months)

    base = eval_month or f"{d0.year:04d}-{d0.month:02d}"
    lag_months = None
    if estimated:
        try:
            ey, em = int(estimated[:4]), int(estimated[5:7])
            by, bm = int(base[:4]), int(base[5:7])
            lag_months = (by * 12 + bm) - (ey * 12 + em)
        except (ValueError, TypeError):
            lag_months = None

    if recent_total == 0:
        severity = "red"
    elif estimated is None:
        severity = "yellow"
    elif lag_months is not None and lag_months >= th["c8_idle_months"]:
        severity = "yellow"
    else:
        severity = "green"

    if estimated:
        note = f"〜{estimated}月まで処理済みと推定"
    elif active:
        note = (f"推定できず（登録のある最新月 {active[-1]} だが未処理明細が "
                f"{cutoff} から残存）")
    else:
        note = "推定できず（対象期間に deal/MJ の登録が無い）"
    if cutoff:
        note += f" ｜ 窓内の未処理最古は {oldest_in_window}（{cutoff}）"
    if out_window:
        note += (f" ｜ 窓外（{window_from}より前）に古い未処理残骸あり"
                 f"(最古 {out_window[0]}・{len(out_window)}件)＝推定からは除外")
    note += (f" ｜ 直近{th['c8_idle_months']}ヶ月(deal+MJ)の登録 {recent_total}件"
             + (f"＝記帳停止の疑い" if recent_total == 0 else ""))
    if lag_months is not None and lag_months >= th["c8_idle_months"]:
        note += f" ｜ 評価月 {base} に対し推定処理済月が {lag_months}ヶ月前＝遅延の疑い"
    if th["c8_skip_mj"]:
        note += " ｜ MJ API権限なし（プラン）＝dealのみで推定"
    note += " ｜ ヒューリスティック推定であり断定ではない"

    return {"id": "C8", "severity": severity, "count": len(active),
            "sample": [{"month": m, "count": counts[m]} for m in active[-12:]],
            "note": note, "estimated_closed_month": estimated,
            "recent_activity_count": recent_total,
            "lag_months": lag_months,
            "mj_skipped": bool(th["c8_skip_mj"]),
            "out_of_window_count": len(out_window),
            "out_of_window_oldest": out_window[0] if out_window else None}


# ════════════════════════════════════════════════
#  消込待ちペア（C1 × C2 の突合）
# ════════════════════════════════════════════════

def match_pending_pairs(wallet_txns, unsettled_deals, thresholds=None):
    """未処理明細(status=1)と未決済dealを (日付 × 金額絶対値) で突合する。

    「銀行明細を消費せず deal だけ作った」状態＝消込1回で両方消える組。
    C1 と C2 が同一事象を二重に赤くしている問題（cross_cutting 9/16/33/51）を
    可視化するための集計。**二重計上との判別はしない**（要確認候補として件数のみ）。

    deal側の突合キー（2026-08-04 改修）:
      発生日≠決済日・分割決済で銀行に出るのは残額側、という実態に合わせる
      （実測: due_date が issue_date から5〜8日ずれ、給与の分割決済で
      due_amount が amount の1/10以下）。
        日付 = due_date（決済期日）→ 無ければ issue_date にフォールバック
        金額 = due_amount（未決済残額）→ None なら amount にフォールバック
      金額0（due_amount=0＝完全決済済みの混入等）は0円明細との誤ペアを防ぐため除外。

    出力契約: pairs の date / amount は **wallet_txn 側（銀行明細側）の値**。
      Chrome拡張「freee消込アシスト」が date/amount をフォールバック突合に
      使うため、deal 側のキーに置き換えない。

    あいまいフラグ（2026-09-23 改修）:
      同日同額の**銀行明細が複数**あるキーから成立したペアには
      `ambiguous: true` と `txn_candidates: <明細候補数>` を付ける。
      deal が1本でも明細側が複数なら、どの明細と対応するかは一意でない
      （実害未然: 同日同額の出金明細が2本（取引先は別）、未決済dealは片方の1本だけ。
        並び順依存でもう一方の明細×そのdealがペアになり、拡張では
        「確度高い」表示で出ていた）。
      明細が1本だけのペアには付けない（＝既存スキーマのまま・後方互換）。
      ※ 摘要・取引先名での絞り込み（別案）は半角カナ変換の精度検証が
        必要なため見送り。ここでは「一意でない」事実だけを残す。

    一括振込ペア（2026-09-24 追加）:
      1対1で成立しなかった出金明細について match_group_pairs で
      「1明細 × 複数deal ＋ 手数料」の組合せを探し、pairs の末尾に足す
      （group: true。キーの意味は match_group_pairs の docstring）。
      count は1対1と一括の合計、group_count は一括の件数。
      ambiguous_count は従来どおり**1対1の同日同額あいまいだけ**を数える
      （note の「同日同額あいまい」表記と意味を揃えるため）。

    まとめ入金ペア（2026-09-29 追加）:
      match_group_pairs を入金側（入金明細 × 未決済の収入deal）にも広げた。
      group_income_count はそのうち入金側の件数（group_count に含まれる）。

    日付ずれペア（2026-09-29 追加）:
      ここまでで残った明細・dealについて match_date_gap_pairs で
      「金額一致・明細日と決済期日が ±date_gap_days」を一意のときだけ拾う（date_gap を付ける）。
      date_gap_count はその件数（count に含まれる）。
    """
    th = merge_thresholds(thresholds)
    bucket = defaultdict(list)
    for t in (wallet_txns or []):
        if _as_int(t.get("status")) != 1:
            continue
        bucket[(t.get("date"), abs(_as_int(t.get("amount"))))].append(t)

    pairs, used = [], defaultdict(int)
    for d in (unsettled_deals or []):
        if (d.get("status") or "unsettled") != "unsettled":
            continue
        deal_amount = _deal_open_amount(d)
        if deal_amount == 0:
            continue
        key = (d.get("due_date") or d.get("issue_date"), deal_amount)
        cand = bucket.get(key) or []
        idx = used[key]
        if idx < len(cand):
            used[key] += 1
            t = cand[idx]
            # date/amount は銀行明細側の値（＝bucketキーと同値。拡張の突合契約）
            p = {"date": t.get("date"), "amount": abs(_as_int(t.get("amount"))),
                 "wallet_txn_id": t.get("id"), "deal_id": d.get("id")}
            if len(cand) > 1:
                # 同日同額の明細が複数 → この対応は一意でない（拡張は「複数候補」表示に）
                p["ambiguous"] = True
                p["txn_candidates"] = len(cand)
            pairs.append(p)

    amb_count = sum(1 for p in pairs if p.get("ambiguous"))
    groups = match_group_pairs(wallet_txns, unsettled_deals,
                               used_txn_ids={p["wallet_txn_id"] for p in pairs},
                               used_deal_ids={p["deal_id"] for p in pairs},
                               thresholds=thresholds)
    pairs += groups
    gaps = match_date_gap_pairs(wallet_txns, unsettled_deals,
                                used_txn_ids={p["wallet_txn_id"] for p in pairs},
                                used_deal_ids={i for p in pairs
                                               for i in (p.get("deal_ids") or [p["deal_id"]])},
                                thresholds=thresholds)
    pairs += gaps

    # pairs(全件) は消込アシスト(Chrome拡張)へのデータ契約用。sample は表示用の上限つき
    return {"count": len(pairs), "sample": pairs[:th["sample_limit"]], "pairs": pairs,
            "ambiguous_count": amb_count,
            "group_count": len(groups),
            "group_income_count": sum(1 for g in groups if g.get("side") == "income"),
            "group_ambiguous_count": sum(1 for g in groups if g.get("ambiguous")),
            "date_gap_count": len(gaps)}


def match_group_pairs(wallet_txns, unsettled_deals, used_txn_ids=(), used_deal_ids=(),
                      thresholds=None):
    """一括（1明細 × 複数deal ＋ 差額）の組合せを探す。出金側と入金側を別々に解く。

    出金＝一括振込（2026-09-24）:
      実例: 給与を個人別の未決済dealで登録すると、
      振込代行の一括出金1本（例 5人分の合計 ＋ 手数料990）が
      1対1の突合では永久にペアにならない。
    入金＝まとめ入金（2026-09-29）:
      実例: 売上を「1物件＝1取引」で入れると、取引先が複数物件を
      まとめて振り込む入金（例 3件の合計 − 振込手数料660、
      3件の合計 ＋ 1円過入金）が1対1では永久にペアにならない。

    差額 fee の向き（**出金と入金で逆**。どちらも「消込時に別取引で処理する額」）:
      出金: fee = 明細額 − deal合計      0〜group_fee_max（こちらが上乗せで払った振込手数料）
      入金: fee = deal合計 − 入金額      0〜group_fee_max（先方が差し引いた振込手数料）
                                        −group_overpay_max〜−1（端数の過入金。負値）

    探し方（誤ヒットを抑えるため、当初案の「期日±3日の部分和」より狭くしている）:
      - 対象: 1対1で使われなかった未処理明細 × 同じく未使用の未決済deal を**同じ向き**で
        （出金明細 × 支出deal／入金明細 × 収入deal）
      - dealは**決済期日ごとのまとまり**で扱う（一括振込は同じ期日の支払を1回で出す）。
        明細日から ±group_window_days 以内の期日のまとまりだけを見る。期日をまたぐ組合せは作らない
      - 段階的に探し、最初に解が出た段で止める（差額が上の範囲に収まれば解）:
          batch  : 同じ期日のdeal全件（2件以上）         例: 給与5人分の振込代行
          partner: 同じ期日×同じ取引先のdeal全件（2件以上） 例: 同じ仕入先の請求2本を1回で支払
          subset : 同じ期日×同じ取引先のdealの一部（2件以上・group_subset=True の時だけ、
                   group_max_deals 件以下のまとまりに限る）。手数料側の差額は group_subset_fee_max
                   （既定0＝ぴったり一致のみ。入金側の端数の過入金は許す）。口座振替で2か月分まとめて引かれる等
        段の順番: 出金 batch → partner → subset／入金 partner → subset → batch
        （入金は取引先ごとに振り込まれるため取引先のまとまりを先に見る。batch は同じ期日に
          別々の取引先の入金が並ぶと誤一致しやすいので最後）
      - 同じ段で解が複数（別の期日・別の取引先・部分集合の複数解）なら、差額（絶対値）が小さい→期日が近い順に
        1つ選び ambiguous: true / group_candidates: N を付ける（＝要確認。断定しない）
      - 採用したdealは他の明細で使わない。**解が1通りの明細から先に確定**して解き直し、
        最後まで複数解の残った明細だけを日付順に割り当てる
      全社実測（2026-09-24・28社・未処理明細2026-01〜）:
        当初案どおり（期日±3日の全dealプールで部分和・差額2,000まで）だと22件成立し、
        Amazon購入が別々の取引先2件に一致する等、取引先をまたぐ偶然の一致が大半だった。
        この方式では8件・全件一意: ある社の給与振込3件（batch・差額880/1,100/990）、
        別の社の同一取引先2請求の合算1件（partner・差額0）と口座振替4本（同額×2か月・差額0）。
        部分集合に差額を許すと、行政書士への振込66,000が口座振替先のdeal2件＋1,540に
        誤一致して正しい組のdealを奪ったため、部分集合は差額0に限っている。
      入金側の答え合わせ（2026-09-29・28社・2025-07〜の決済済み収入dealを「消込前」に巻き戻し、
        入金明細を処理済みも含め全部開いた厳しい条件）:
        一括107組が実際の消込（同じ日付・同じ口座）と一致・不一致0（他3組は日付と金額は一致で
        口座だけ別＝決済を別口座に付けている社）。1対1で組めないまとめ入金の実例64件は全部拾えた。
        取引先をまたぐ組33件もすべて実際に1入金で消込されていた（口座振替の収納代行「ｺｳﾌﾘ 4ｹﾝ」、
        国保連の入金を取引先2マスタに分けている等）＝入金側でも batch を残した根拠。
        出金側の結果は改修前と同一（101組）。

    戻り値: pairs に足す dict のリスト。1対1ペアと同じキーに以下を足す（任意キー・後方互換）:
      {"date", "amount", "wallet_txn_id"     # 明細側の値（1対1ペアと同じ契約）
       "deal_id":  deal_ids[0]               # 旧拡張が読んでも壊れないよう代表1件
       "group": True, "deal_ids": [...],     # 対応する deal 全件（金額の大きい順）
       "deals_amount": 300000,               # deal 未決済残額の合計
       "fee": 990,                           # 差額（向きは上の「差額 fee の向き」。入金側は負値あり）
       "side": "expense" | "income",         # 明細の向き（2026-09-29 追加）
       "group_basis": "batch" | "partner" | "subset",
       ("ambiguous": True, "group_candidates": N)}
    """
    th = merge_thresholds(thresholds)
    groups = []
    for side in ("expense", "income"):
        groups += _match_group_side(side, wallet_txns, unsettled_deals,
                                    set(used_txn_ids or ()), set(used_deal_ids or ()), th)
    groups.sort(key=lambda g: (g["date"] or "", _as_int(g["wallet_txn_id"])))
    return groups


# 一括ペアを探す段の順番（入金は取引先のまとまりが先。match_group_pairs の docstring）
_GROUP_STAGES = {"expense": ("batch", "partner", "subset"),
                 "income": ("partner", "subset", "batch")}


def _match_group_side(side, wallet_txns, unsettled_deals, used_txn_ids, taken, th):
    """match_group_pairs の片側（side＝"expense"/"income"）。taken は採用済みdeal IDの集合（更新する）"""
    win = int(th["group_window_days"])
    fee_max = int(th["group_fee_max"])
    sub_fee_max = int(th["group_subset_fee_max"])
    over_max = int(th["group_overpay_max"]) if side == "income" else 0

    # 決済期日のまとまり: 期日 → [(deal, 未決済残額)]
    batches = defaultdict(list)
    for d in (unsettled_deals or []):
        if (d.get("status") or "unsettled") != "unsettled" or d.get("type") != side:
            continue
        if d.get("id") in taken:
            continue
        amt = _deal_open_amount(d)
        due = parse_date(d.get("due_date") or d.get("issue_date"))
        if amt and due:
            batches[due].append((d, amt))

    txns = [t for t in (wallet_txns or [])
            if _as_int(t.get("status")) == 1 and t.get("id") not in used_txn_ids
            and _txn_side(t) == side and _as_int(t.get("amount"))]
    txns.sort(key=lambda t: (t.get("date") or "", _as_int(t.get("id"))))

    def fee_of(amt, members):
        s = sum(a for _, a in members)
        return amt - s if side == "expense" else s - amt

    def fits(amt, members):
        return -over_max <= fee_of(amt, members) <= fee_max

    def solve(t):
        """明細1本の解 → (段, [(gap, due, members)] 良い順)。解なしは (None, [])"""
        td = parse_date(t.get("date"))
        amt = abs(_as_int(t.get("amount")))
        if td is None:
            return None, []
        found = {"batch": [], "partner": [], "subset": []}
        for due, members in batches.items():
            gap = abs((due - td).days)
            if gap > win:
                continue
            free = [m for m in members if m[0].get("id") not in taken]
            if len(free) >= 2 and fits(amt, free):
                found["batch"].append((gap, due, free))
            by_partner = defaultdict(list)
            for m in free:
                if not _is_blank_id(m[0].get("partner_id")):
                    by_partner[m[0].get("partner_id")].append(m)
            for pm in by_partner.values():
                # 全件＝取引先1社だけのまとまりは batch と同じ集合（先に見た段の解が採られる）
                if len(pm) >= 2 and fits(amt, pm):
                    found["partner"].append((gap, due, pm))
                if th["group_subset"] and 2 < len(pm) <= th["group_max_deals"]:
                    # 部分集合の合計の範囲: 出金 amt−sub_fee_max〜amt／入金 amt−over_max〜amt+sub_fee_max
                    lo, hi = ((amt - sub_fee_max, amt) if side == "expense"
                              else (amt - over_max, amt + sub_fee_max))
                    found["subset"] += [(gap, due, c) for c in _subset_sums(pm, lo, hi)]
        basis = next((k for k in _GROUP_STAGES[side] if found[k]), None)
        if basis is None:
            return None, []
        return basis, sorted(found[basis],
                             key=lambda s: (abs(fee_of(amt, s[2])), s[0], s[1]))

    def assign(t, basis, sols):
        amt = abs(_as_int(t.get("amount")))
        chosen = sorted(sols[0][2], key=lambda m: (-m[1], _as_int(m[0].get("id"))))
        ids = [m[0].get("id") for m in chosen]
        taken.update(ids)
        g = {"date": t.get("date"), "amount": amt, "wallet_txn_id": t.get("id"),
             "deal_id": ids[0], "group": True, "deal_ids": ids,
             "deals_amount": sum(a for _, a in chosen), "fee": fee_of(amt, chosen),
             "side": side, "group_basis": basis}
        if len(sols) > 1:
            g["ambiguous"] = True
            g["group_candidates"] = len(sols)
        return g

    # 解が1通りの明細から確定させ、その分のdealを外して解き直す（繰り返し）。
    # 日付順の貪欲だと、解が複数ある明細が先に別の明細の唯一解のdealを取ってしまう
    # （実測: 同日の口座振替4本で、ある明細 X が A+B を取り、
    #   別の明細 2A・2B が成立しなくなった。正解は X=C×2）
    groups, rest = [], list(txns)
    while True:
        progress, left = False, []
        for t in rest:
            basis, sols = solve(t)
            if len(sols) == 1:
                groups.append(assign(t, basis, sols))
                progress = True
            elif sols:
                left.append(t)
        rest = left
        if not progress:
            break
    # 残りは解が複数＝要確認。日付順に最良の1つを割り当てる
    for t in rest:
        basis, sols = solve(t)
        if sols:
            groups.append(assign(t, basis, sols))
    return groups


def match_date_gap_pairs(wallet_txns, unsettled_deals, used_txn_ids=(), used_deal_ids=(),
                         thresholds=None):
    """1対1の日付ずれ（金額一致・明細日と決済期日が ±date_gap_days）を一意のときだけ拾う。

    2026-09-29 追加。入金予定日で登録した売上に1日ずれて入金される
    （例: 予定6/30 → 入金6/29）、口座振替が休日で翌営業日に落ちる
    （例: 期日8/27 → 明細8/28）等。

    条件（誤ヒットを抑えるため両方向で一意に限る）:
      - 1対1・一括で使われなかった未処理明細 × 未決済deal を**同じ向き**で
        （入金明細 × 収入deal。出金明細 × 支出deal は date_gap_expense=True の社だけ）
      - 金額（明細の絶対値 ＝ deal 未決済残額）が一致し、|明細日 − 決済期日| ≤ date_gap_days
      - その明細から見て候補dealが1本だけ、かつ そのdealから見て候補明細が1本だけ
      ※ 当初案は「同じ取引先」も条件にしていたが、明細には取引先が無い（摘要の半角カナのみ）ため
        取引先では絞れない。代わりに両方向の一意性で絞り、拡張で「日付ずれ」と明示して確認を促す
    出金側を既定で外した理由（2026-09-29 答え合わせ・全社・決済済みdealを巻き戻して再現）:
      出金で成立した日付ずれ10件はすべて実際の消込と不一致だった。典型はカード決済のdealと
      数日後のカード代金の口座振替（同額）が組になるもの（摘要「ｺｳｻﾞﾌﾘｶｴ <カード会社>」等）。
      入金側は2件（どちらも決済を同期口座でない別口座に付けている社）で、1件は摘要と取引先が一致。
      実データでは出金の正解例もある（仕入先の引落 期日9/27(日)→9/28）ので、
      社別に date_gap_expense=True で有効にできるようにしてある

    戻り値: pairs に足す dict のリスト。1対1ペアと同じキーに
      "date_gap": 明細日 − 決済期日（日数。正＝期日より後に入出金）を足す（任意キー・後方互換）
    """
    th = merge_thresholds(thresholds)
    win = int(th["date_gap_days"])
    if win <= 0:
        return []
    used_txn_ids = set(used_txn_ids or ())
    used_deal_ids = set(used_deal_ids or ())
    sides = ("income", "expense") if th["date_gap_expense"] else ("income",)

    # (向き, 金額) → [(deal, 決済期日)]
    deal_idx = defaultdict(list)
    for d in (unsettled_deals or []):
        if (d.get("status") or "unsettled") != "unsettled" or d.get("id") in used_deal_ids:
            continue
        if d.get("type") not in sides:
            continue
        amt = _deal_open_amount(d)
        due = parse_date(d.get("due_date") or d.get("issue_date"))
        if amt and due:
            deal_idx[(d.get("type"), amt)].append((d, due))

    by_txn, by_deal = {}, defaultdict(list)
    for t in (wallet_txns or []):
        if _as_int(t.get("status")) != 1 or t.get("id") in used_txn_ids:
            continue
        td = parse_date(t.get("date"))
        amt = abs(_as_int(t.get("amount")))
        if td is None or not amt:
            continue
        cands = [(d, (td - due).days) for d, due in deal_idx.get((_txn_side(t), amt), [])
                 if abs((td - due).days) <= win]
        if cands:
            by_txn[t.get("id")] = (t, cands)
            for d, _ in cands:
                by_deal[d.get("id")].append(t.get("id"))

    pairs = []
    for t, cands in by_txn.values():
        if len(cands) != 1:
            continue
        d, gap = cands[0]
        if len(by_deal[d.get("id")]) != 1:
            continue
        pairs.append({"date": t.get("date"), "amount": abs(_as_int(t.get("amount"))),
                      "wallet_txn_id": t.get("id"), "deal_id": d.get("id"), "date_gap": gap})
    pairs.sort(key=lambda p: (p["date"] or "", _as_int(p["wallet_txn_id"])))
    return pairs


def _subset_sums(members, lo, hi, max_solutions=10):
    """members[(deal, 金額)] の2件以上・全件未満の部分集合で、合計が lo〜hi のものを列挙。

    金額の大きい順に深さ優先で探し、残り全部を足しても lo に届かない枝／hi を超えた枝を刈る。
    解は max_solutions 件で打ち切る（ここで要るのは「一意かどうか」まで）。
    """
    items = sorted(members, key=lambda m: -m[1])
    suffix = [0] * (len(items) + 1)
    for i in range(len(items) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + items[i][1]
    out, pick = [], []

    def dfs(i, s):
        if len(out) >= max_solutions:
            return
        if lo <= s <= hi and 2 <= len(pick) < len(items):
            out.append(list(pick))
        for j in range(i, len(items)):
            a = items[j][1]
            if s + a > hi:
                continue
            if s + suffix[j] < lo:
                break
            pick.append(items[j])
            dfs(j + 1, s + a)
            pick.pop()

    dfs(0, 0)
    return out


def annotate_pending_pairs(c1, c2, pairs):
    """C1・C2 の note に消込待ちペア件数を付記する（両方に同じ事実を残す）"""
    n = (pairs or {}).get("count") or 0
    if not n:
        return n
    amb = (pairs or {}).get("ambiguous_count") or 0
    grp = (pairs or {}).get("group_count") or 0
    grp_in = (pairs or {}).get("group_income_count") or 0
    grp_amb = (pairs or {}).get("group_ambiguous_count") or 0
    gap = (pairs or {}).get("date_gap_count") or 0
    msg = f"うち消込待ちペア {n}件（deal登録済み・消込のみ未了＝C1とC2で同一事象の可能性）"
    if amb:
        msg += (f"／うち同日同額あいまい {amb}件"
                f"（同じ日付・同じ金額の明細が複数＝対応先が一意でない。消込前に摘要で確認）")
    if grp - grp_in:
        msg += f"／うち一括振込 {grp - grp_in}件（1明細に複数dealと手数料）"
    if grp_in:
        msg += f"／うちまとめ入金 {grp_in}件（1入金に複数deal・振込手数料差引や端数の過入金を含む）"
    if grp_amb:
        msg += f"／うち一括の組合せ複数 {grp_amb}件＝要確認"
    if gap:
        msg += f"／うち日付ずれ {gap}件（金額一致・明細日と決済期日が数日ずれ＝取引先を確かめて消込）"
    for c in (c1, c2):
        if c and isinstance(c.get("note"), str):
            c["note"] += " ｜ " + msg
            c["pending_settlement_pairs"] = n
            if amb:
                c["pending_settlement_pairs_ambiguous"] = amb
            if grp:
                c["pending_settlement_pairs_group"] = grp
            if grp_in:
                c["pending_settlement_pairs_group_income"] = grp_in
            if gap:
                c["pending_settlement_pairs_date_gap"] = gap
    return n


# ════════════════════════════════════════════════
#  総合判定
# ════════════════════════════════════════════════

def overall_severity(checks):
    """各チェックの最悪値。severity が None（未算定）と "na"（判定不能）は無視。

    全チェックが na なら "na"（＝この社は評価できていない）を返す。
    """
    return worst([c.get("severity") for c in (checks or [])])


def red_by(checks):
    """red 判定の根拠になったチェックIDの一覧"""
    return [c.get("id") for c in (checks or []) if c.get("severity") == "red"]


# ── 内部ヘルパ ──

def _deal_open_amount(d):
    """deal の未決済残額（due_amount 優先・None なら amount）の絶対値"""
    due_amount = d.get("due_amount")
    return abs(_as_int(d.get("amount") if due_amount is None else due_amount))


def _txn_side(t):
    """明細の入出金区分。entry_side が無ければ金額の符号で判定する"""
    side = t.get("entry_side")
    if side in ("income", "expense"):
        return side
    return "expense" if _as_int(t.get("amount")) < 0 else "income"


def _as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _is_blank_id(v):
    """freee の未設定ID（None / 0 / 空文字）判定。int/str混在に耐える"""
    if v is None or v == "":
        return True
    try:
        return int(v) == 0
    except (TypeError, ValueError):
        return False
