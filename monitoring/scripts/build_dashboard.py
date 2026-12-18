# -*- coding: utf-8 -*-
"""
freee月次モニタリング — 全事業所ダッシュボード生成（SPEC §6 / M3）

  python3 build_dashboard.py

入力（すべてローカルの既存ファイル。**freee API は一切叩かない**）:
  config/companies.json   … active 社の判定（正本）
  data/latest/<cid>.json  … 各社の最新スナップショット
  data/history.jsonl      … 1社1行の要約時系列

出力:
  dashboard/index.html    … 完全自己完結の静的HTML1ファイル

守ること:
  - 外部CDN・外部フォント・fetch・外部画像を一切参照しない（ローカルでダブルクリック可）
  - 表示対象は **config の active 社のみ**（latest/ に残っている inactive 社は出さない）
  - 断定しない（チェック結果は「要確認候補」。C8は「推定」表記のまま note 全文を出す）
  - 色だけに依存しない（× / △ / ○ / — の記号と件数をセル内に併記）
"""

import argparse
import html
import json
import math
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent          # monitoring/
CONFIG_PATH = BASE / "config" / "companies.json"
DATA_DIR = BASE / "data"
LATEST_DIR = DATA_DIR / "latest"
HISTORY_PATH = DATA_DIR / "history.jsonl"
OUT_PATH = BASE / "dashboard" / "index.html"

CHECK_ORDER = ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8")
CHECK_LABELS = {
    "C1": ("C1", "未処理明細"),
    "C2": ("C2", "未決済deal滞留"),
    "C3": ("C3", "重複deal候補"),
    "C4": ("C4", "未設定フィールド"),
    "C5": ("C5", "前月比異常"),
    "C6": ("C6", "残高スナップショット"),
    "C7": ("C7", "口座同期鮮度"),
    "C8": ("C8", "月次進捗（推定）"),
}

SEV_RANK = {"red": 3, "yellow": 2, "green": 1, "na": 0, None: 0, "": 0}
SEV_SYMBOL = {"red": "×", "yellow": "△", "green": "○", "na": "—"}
SEV_TEXT = {"red": "要対応", "yellow": "要確認", "green": "良好", "na": "評価不能"}
UNAVAILABLE = "取得不能"


# ════════════════════════════════════════════════
#  小物
# ════════════════════════════════════════════════

def esc(v):
    """HTMLエスケープ（None は空文字）"""
    return html.escape("" if v is None else str(v), quote=True)


def num(v):
    """金額・件数のカンマ区切り。None は「—」（0と区別する）"""
    if v is None:
        return "—"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return f"{v:,}"
    if isinstance(v, float):
        return f"{v:,.1f}" if abs(v - round(v)) > 1e-9 else f"{int(round(v)):,}"
    return str(v)


def pct(v):
    return "—" if v is None else f"{v:,.1f}%"


def sev_class(sev):
    return f"sev-{sev if sev in SEV_SYMBOL else 'na'}"


def sev_symbol(sev):
    return SEV_SYMBOL.get(sev, "—")


def sev_text(sev):
    return SEV_TEXT.get(sev, str(sev))


def side_text(v):
    return {"income": "入金", "expense": "出金"}.get(v, v or "—")


def type_text(v):
    return {"income": "収入", "expense": "支出"}.get(v, v or "—")


def joined(v):
    if isinstance(v, (list, tuple)):
        return "・".join(str(x) for x in v) if v else "—"
    return "—" if v in (None, "") else str(v)


def first_of(d, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


# ════════════════════════════════════════════════
#  読み込み
# ════════════════════════════════════════════════

def load_config():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return [c for c in cfg.get("companies", []) if c.get("active")]


def load_history():
    """company_id -> [要約行, ...]（ran_at 昇順）"""
    hist = {}
    if not HISTORY_PATH.exists():
        return hist
    for line in HISTORY_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        cid = row.get("company_id")
        if cid is None:
            continue
        hist.setdefault(cid, []).append(row)
    for rows in hist.values():
        rows.sort(key=lambda r: (r.get("ran_at") or "", r.get("date") or ""))
    return hist


def load_snapshots(active):
    """active 社ぶんだけ latest/ を読む。欠落は「取得不能」プレースホルダを立てる"""
    snaps, missing = [], []
    for cfg in active:
        cid = cfg["company_id"]
        path = LATEST_DIR / f"{cid}.json"
        if not path.exists():
            missing.append(cid)
            snaps.append({
                "company_id": cid, "name": cfg.get("name") or str(cid),
                "ran_at": None, "overall": UNAVAILABLE, "red_by": [],
                "fy_unregistered": None, "pending_settlement_pairs": 0,
                "checks": [], "balances": {}, "progress": {}, "context": {},
                "errors": [{"where": "build_dashboard",
                            "message": "data/latest にスナップショットがありません（未実行 or 実行失敗）"}],
            })
            continue
        snaps.append(json.loads(path.read_text(encoding="utf-8")))
    return snaps, missing


# ════════════════════════════════════════════════
#  優先度スコア
# ════════════════════════════════════════════════

def priority_score(snap, checks_by_id):
    """score = red_by本数×1000 + log10(C1+C2 の total_amount 合計 +1)×100 + 消込待ちペア数"""
    red_n = len(snap.get("red_by") or [])
    amount = 0
    for cid in ("C1", "C2"):
        amount += int(checks_by_id.get(cid, {}).get("total_amount") or 0)
    pairs = int(snap.get("pending_settlement_pairs") or 0)
    log_part = math.log10(abs(amount) + 1) * 100
    score = red_n * 1000 + log_part + pairs
    return score, {
        "red_n": red_n, "red_part": red_n * 1000,
        "amount": amount, "log_part": log_part,
        "pairs": pairs,
    }


def score_tooltip(parts, score):
    return (f"red根拠 {parts['red_n']}本×1000 = {parts['red_part']:,}"
            f" ＋ log10(C1+C2金額 {parts['amount']:,}+1)×100 = {parts['log_part']:.0f}"
            f" ＋ 消込待ちペア {parts['pairs']}"
            f" ＝ {score:.0f}")


# ════════════════════════════════════════════════
#  スパークライン（inline SVG・外部参照なし）
# ════════════════════════════════════════════════

def sparkline(values, width=132, height=26, color="#4a6fa5", labels=None):
    """値列を折れ線の inline SVG にする。2点未満は空文字

    ⚠ values に None（該当チェック未実施等）が混じる場合、values だけを
      フィルタすると labels との添字が1つずつズレてツールチップが別点の
      説明になる。**必ず zip してから None を落とす**。
    """
    pairs = [(v, (labels[i] if labels and i < len(labels) else ""))
             for i, v in enumerate(values) if v is not None]
    vals = [v for v, _ in pairs]
    labels = [lb for _, lb in pairs]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    pad = 3
    n = len(vals)
    step = (width - pad * 2) / (n - 1)
    pts = []
    for i, v in enumerate(vals):
        x = pad + step * i
        y = height - pad - (v - lo) / span * (height - pad * 2)
        pts.append((x, y))
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    dots = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2" fill="{color}">'
        f'<title>{esc((labels[i] if labels and i < len(labels) else ""))}</title></circle>'
        for i, (x, y) in enumerate(pts))
    return (f'<svg class="spark" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" role="img" aria-hidden="true">'
            f'<polyline points="{poly}" fill="none" stroke="{color}" stroke-width="1.4" '
            f'stroke-linejoin="round" stroke-linecap="round"/>{dots}</svg>')


def history_block(rows):
    """履歴が3点未満なら「履歴蓄積中」。3点以上で総合とC1件数のスパークライン"""
    n = len(rows)
    if n < 3:
        return (f'<div class="hist-empty">履歴蓄積中（現在 {n} 点 / '
                f'3点以上で推移を表示）</div>')
    labels = [f"{(r.get('ran_at') or r.get('date') or '')[:16]}" for r in rows]
    overall_vals = [SEV_RANK.get(r.get("overall"), 0) for r in rows]
    c1_vals = [(r.get("counts") or {}).get("C1") for r in rows]
    ov_labels = [f"{labels[i]} 総合={sev_text(r.get('overall'))}" for i, r in enumerate(rows)]
    c1_labels = [f"{labels[i]} C1={num(c1_vals[i])}件" for i in range(n)]
    rows_html = [
        '<tr><th>総合</th><td>' + sparkline(overall_vals, color="#b0453f", labels=ov_labels)
        + f'</td><td class="hist-note">{esc(sev_text(rows[0].get("overall")))}'
          f' → {esc(sev_text(rows[-1].get("overall")))}</td></tr>',
        '<tr><th>C1件数</th><td>' + sparkline(c1_vals, color="#4a6fa5", labels=c1_labels)
        + f'</td><td class="hist-note">{num(c1_vals[0])} → {num(c1_vals[-1])} 件</td></tr>',
    ]
    return (f'<table class="hist"><caption>履歴 {n} 点（{esc(labels[0])} 〜 {esc(labels[-1])}）'
            f'</caption><tbody>{"".join(rows_html)}</tbody></table>')


# ════════════════════════════════════════════════
#  sample テーブル（チェックごとに列が違う）
# ════════════════════════════════════════════════
#  各列 = (ラベル, 取得キー候補..., 種別)
#  種別: text / num（右揃え・カンマ） / pct / side / type / list / sev

SAMPLE_COLUMNS = {
    "C1": [("日付", ("date",), "text"), ("金額", ("amount",), "num"),
           ("収支", ("entry_side",), "side"), ("口座", ("walletable",), "text"),
           ("摘要", ("description",), "text")],
    "C2": [("発生日", ("issue_date",), "text"), ("期日", ("due_date",), "text"),
           ("金額", ("abs_amount", "amount"), "num"), ("未決済額", ("due_amount",), "num"),
           ("収支", ("type",), "type"), ("取引先", ("partner",), "text"),
           ("経過日数", ("overdue_days",), "num"), ("区分", ("kind",), "text"),
           ("基準", ("basis",), "text")],
    "C3": [("発生日", ("issue_date",), "text"), ("取引先", ("partner",), "text"),
           ("金額", ("amount",), "num"), ("組内件数", ("count",), "num"),
           ("deal ID", ("deal_ids",), "ids"), ("参考のみ", ("reference_only",), "bool")],
    "C4": [("発生日", ("issue_date",), "text"), ("金額", ("amount",), "num"),
           ("収支", ("type",), "type"), ("取引先", ("partner",), "text"),
           ("管理番号", ("ref_number",), "text"), ("該当理由", ("reasons",), "list")],
    "C5": [("科目", ("name",), "text"), ("区分", ("category",), "text"),
           ("前月", ("prev",), "num"), ("当月", ("curr",), "num"),
           ("増減", ("delta",), "num"), ("増減率", ("ratio_pct",), "pct"),
           ("備考", ("flag",), "text")],
    "C6": [("科目", ("name",), "text"), ("区分", ("category",), "text"),
           ("BS区分", ("section",), "text"),
           ("前月末", ("opening_balance", "opening"), "num"),
           ("当月末", ("closing_balance", "closing"), "num"),
           ("増減", ("delta",), "num"), ("増減率", ("ratio_pct",), "pct"),
           ("理由", ("reason",), "text"), ("判定", ("level",), "sev")],
    "C7": [("口座", ("name",), "text"), ("種別", ("type",), "text"),
           ("同期状態", ("sync_status",), "text"),
           ("最終同期", ("last_synced_at",), "text"),
           ("最終明細日", ("last_txn_date",), "text"),
           ("鮮度基準日", ("freshness_basis",), "text"),
           ("経過日数", ("age_days",), "num"), ("判定", ("level",), "sev")],
    "C8": [("月", ("month",), "text"), ("登録件数(deal+MJ)", ("count",), "num")],
}


def cell_html(kind, value):
    if kind == "num":
        return f'<td class="n">{esc(num(value))}</td>'
    if kind == "pct":
        return f'<td class="n">{esc(pct(value))}</td>'
    if kind == "side":
        return f'<td>{esc(side_text(value))}</td>'
    if kind == "type":
        return f'<td>{esc(type_text(value))}</td>'
    if kind == "list":
        return f'<td>{esc(joined(value))}</td>'
    if kind == "ids":
        return f'<td class="mono">{esc(", ".join(str(x) for x in (value or [])) or "—")}</td>'
    if kind == "bool":
        return f'<td>{"はい" if value else "—"}</td>'
    if kind == "sev":
        return (f'<td class="{sev_class(value)} sevcell">'
                f'{esc(sev_symbol(value))} {esc(sev_text(value))}</td>')
    return f'<td>{esc(value if value not in (None, "") else "—")}</td>'


def sample_table(check_id, sample, count=None):
    if not sample:
        return '<div class="muted">該当なし（sample 0件）</div>'
    cols = SAMPLE_COLUMNS.get(check_id)
    if not cols:
        return f'<pre class="raw">{esc(json.dumps(sample, ensure_ascii=False, indent=1))}</pre>'
    used = []
    for label, keys, kind in cols:
        if any(first_of(r, *keys) is not None for r in sample if isinstance(r, dict)):
            used.append((label, keys, kind))
    if not used:
        used = cols
    head = "".join(f"<th>{esc(l)}</th>" for l, _, _ in used)
    body = []
    for r in sample:
        if not isinstance(r, dict):
            body.append(f'<tr><td colspan="{len(used)}">{esc(r)}</td></tr>')
            continue
        tds = "".join(cell_html(kind, first_of(r, *keys)) for _, keys, kind in used)
        body.append(f"<tr>{tds}</tr>")
    more = ""
    if isinstance(count, int) and count > len(sample):
        more = (f'<div class="muted">全 {count:,} 件のうち上位 {len(sample)} 件を表示'
                f'（全件は data/latest/ のスナップショットJSON）</div>')
    return (f'<table class="sample"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table>{more}')


# ════════════════════════════════════════════════
#  詳細パネル
# ════════════════════════════════════════════════

def metric_list(items):
    """[(ラベル, 値HTML)] を定義リストで"""
    cells = "".join(f'<div class="metric"><span class="mk">{esc(k)}</span>'
                    f'<span class="mv">{v}</span></div>' for k, v in items)
    return f'<div class="metrics">{cells}</div>'


def pending_pairs_block(snap):
    n = int(snap.get("pending_settlement_pairs") or 0)
    amb = int(snap.get("pending_settlement_pairs_ambiguous") or 0)
    grp = int(snap.get("pending_settlement_pairs_group") or 0)
    grp_in = int(snap.get("pending_settlement_pairs_group_income") or 0)
    gap = int(snap.get("pending_settlement_pairs_date_gap") or 0)
    sample = (snap.get("context") or {}).get("pending_pairs_sample") or []
    if not n and not sample:
        return ""

    def pair_note(p):
        if p.get("group"):
            n_deals = len(p.get("deal_ids") or [])
            fee = int(p.get("fee") or 0)
            if p.get("side") == "income":
                # まとめ入金（入金1本×複数deal・2026-09-29）。fee＝deal合計−入金額（負＝過入金）
                s = f'まとめ入金 deal{n_deals}件'
                if fee > 0:
                    s += f'−振込手数料{esc(num(fee))}'
                elif fee < 0:
                    s += f'＋過入金{esc(num(-fee))}'
            else:
                # 一括振込（1明細×複数deal＋手数料・2026-09-24）
                s = f'一括 deal{n_deals}件＋差額{esc(num(fee))}'
            if p.get("ambiguous"):
                s += f'・要確認（組合せ{esc(p.get("group_candidates"))}通り）'
            return s
        if p.get("date_gap") is not None:
            return f'日付ずれ {int(p["date_gap"]):+d}日（取引先を確認）'
        if p.get("ambiguous"):
            return "要確認（同日同額 " + esc(p.get("txn_candidates")) + "本）"
        return "—"

    def deal_cell(p):
        others = len(p.get("deal_ids") or []) - 1 if p.get("group") else 0
        return esc(p.get("deal_id")) + (f" 他{others}件" if others > 0 else "")

    rows = "".join(
        f'<tr><td>{esc(p.get("date"))}</td><td class="n">{esc(num(p.get("amount")))}</td>'
        f'<td class="mono">{esc(p.get("wallet_txn_id"))}</td>'
        f'<td class="mono">{deal_cell(p)}</td>'
        f'<td>{pair_note(p)}</td>'
        f'</tr>' for p in sample)
    table = (f'<table class="sample"><thead><tr><th>日付</th><th>金額</th>'
             f'<th>wallet_txn ID</th><th>deal ID</th><th>対応</th></tr></thead>'
             f'<tbody>{rows}</tbody></table>') if sample else ""
    # 同日同額の明細が複数あるペアは対応先が一意でない（誤消込の実害未然・2026-09-16）
    amb_note = (f'<p class="lead"><strong>うち {amb} 件は同日同額の明細が複数</strong>'
                f'＝どの明細と対応するかは一意ではありません。'
                f'摘要（取引先）で当たりを付けてから消込してください。</p>') if amb else ""
    # 一括振込: 1本の明細に複数dealを選んで消込し、差額（手数料）も処理する（2026-09-24 追加）
    grp_note = (f'<p class="lead"><strong>うち {grp - grp_in} 件は一括振込</strong>'
                f'＝1本の明細に複数の deal（＋手数料の差額）が対応します。'
                f'消込タブで該当 deal をすべて選び、差額の処理も忘れずに。</p>') if grp - grp_in else ""
    # まとめ入金: 取引先が複数請求をまとめて入金。振込手数料の差引・端数の過入金あり（2026-09-29 追加）
    grp_note += (f'<p class="lead"><strong>うち {grp_in} 件はまとめ入金</strong>'
                 f'＝1本の入金に複数の deal が対応します（先方が振込手数料を差し引いた分・'
                 f'端数の過入金は差額として別に処理）。</p>') if grp_in else ""
    # 日付ずれ: 金額一致・期日±数日で一意。明細に取引先が無いので取引先は確かめる（2026-09-29 追加）
    grp_note += (f'<p class="lead"><strong>うち {gap} 件は日付ずれ</strong>'
                 f'＝金額は一致、明細日と決済期日が数日ずれています。'
                 f'消込タブで取引先を確かめてから消込してください。</p>') if gap else ""
    return (f'<section class="box box-info"><h4>消込待ちペア {n} 件'
            f'{f"（うち要確認 {amb} 件）" if amb else ""}</h4>'
            f'<p class="lead">deal は登録済みで <strong>消込のみ未了</strong>。'
            f'C1（未処理明細）と C2（未決済deal）に同一事象が二重に出ている分です。'
            f'freee の Web UI で消込すれば両方が同時に解消します'
            f'（消込はユーザー担当・APIは消込非対応）。</p>{amb_note}{grp_note}{table}</section>')


def closing_review_block(snap, checks_by_id):
    ctx = snap.get("context") or {}
    if not ctx.get("is_settlement_month"):
        return ""
    c5 = checks_by_id.get("C5") or {}
    sample = c5.get("sample") or []
    if not sample:
        return ""
    ev = (ctx.get("evaluated_months") or {})
    rows = "".join(
        f'<tr><td>{esc(s.get("name"))}</td><td>{esc(s.get("category") or "—")}</td>'
        f'<td class="n">{esc(num(s.get("prev")))}</td>'
        f'<td class="n">{esc(num(s.get("curr")))}</td>'
        f'<td class="n">{esc(num(s.get("delta")))}</td>'
        f'<td class="n">{esc(pct(s.get("ratio_pct")))}</td>'
        f'<td>{esc(s.get("flag") or "—")}</td></tr>' for s in sample)
    total = c5.get("count")
    total = len(sample) if total is None else total
    shown = ("" if total <= len(sample)
             else f'・上位 {len(sample)} 科目を表示')
    return (f'<section class="box box-review"><h4>決算整理レビュー候補 '
            f'{total} 科目（決算月ダンパー適用{shown}）</h4>'
            f'<p class="lead">評価月 {esc(ev.get("curr") or "—")} は決算月のため、'
            f'前月比の振れは決算整理仕訳による正常変動の可能性があります'
            f'（severity は抑制済み・以下は<strong>要確認候補</strong>）。</p>'
            f'<table class="sample"><thead><tr><th>科目</th><th>区分</th><th>前月</th>'
            f'<th>当月</th><th>増減</th><th>増減率</th><th>備考</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></section>')


BALANCE_ORDER = ["現金及び預金", "売上債権", "売掛金", "仕入債務(買掛金)", "買掛金",
                 "未払金", "預り金", "仮払金", "仮受金"]


def balances_block(balances):
    if not balances:
        return '<section class="box"><h4>残高</h4><div class="muted">残高データなし</div></section>'
    keys = [k for k in BALANCE_ORDER if k in balances]
    keys += [k for k in balances if k not in keys]
    rows = "".join(
        f'<tr><th>{esc(k)}</th>'
        f'<td class="n{" null" if balances[k] is None else ""}">'
        f'{esc(num(balances[k]))}</td></tr>' for k in keys)
    return (f'<section class="box"><h4>残高（当月末 closing_balance）</h4>'
            f'<table class="sample bal"><tbody>{rows}</tbody></table>'
            f'<div class="muted">「—」は該当科目なし（0円とは区別）</div></section>')


def progress_block(snap, checks_by_id):
    c8 = checks_by_id.get("C8") or {}
    prog = snap.get("progress") or {}
    est = prog.get("estimated_closed_month") or c8.get("estimated_closed_month")
    lag = prog.get("lag_months") if prog.get("lag_months") is not None else c8.get("lag_months")
    recent = (prog.get("recent_activity_count")
              if prog.get("recent_activity_count") is not None
              else c8.get("recent_activity_count"))
    months = c8.get("sample") or []
    last3 = months[-3:]
    last3_html = " / ".join(f'{esc(m.get("month"))} {esc(num(m.get("count")))}件' for m in last3) or "—"
    items = [
        ("処理済み推定月", f'{esc(est or "算定不能")}'),
        ("遅延ヶ月", f'{esc(num(lag)) if lag is not None else "—"}'),
        ("直近3ヶ月の登録件数(deal+MJ)", f'{esc(num(recent))}'),
        ("直近3ヶ月の内訳", last3_html),
    ]
    if c8.get("mj_skipped"):
        items.append(("MJ取得", "スキップ（プラン/権限で /manual_journals 不可＝deal のみで推定）"))
    return (f'<section class="box"><h4>C8 月次進捗（ヒューリスティック推定・断定ではない）</h4>'
            f'{metric_list(items)}</section>')


def _error_line(e):
    """errors レコードのキー揺れを吸収する（where/check/stage・message/error）。

    スナップショット側のスキーマは変えず、レンダラでフォールバックする。
    endpoint / status があれば併記して原因追跡できるようにする。
    """
    where = e.get("where") or e.get("check") or e.get("stage") or ""
    msg = e.get("message") or e.get("error")
    if not msg:
        msg = json.dumps(e, ensure_ascii=False)
    extra = []
    if e.get("endpoint"):
        extra.append(str(e["endpoint"]))
    if e.get("status") is not None:
        extra.append(f'status={e["status"]}')
    tail = f'（{" / ".join(extra)}）' if extra else ""
    return (f'<li><span class="mono">{esc(where)}</span> '
            f'{esc(msg)}{esc(tail)}</li>')


def errors_block(errors):
    if not errors:
        return ""
    rows = "".join(_error_line(e) for e in errors)
    return (f'<section class="box box-error"><h4>取得エラー {len(errors)} 件'
            f'（この社の一部チェックは評価できていません）</h4><ul>{rows}</ul></section>')


def context_block(snap):
    ctx = snap.get("context") or {}
    ev = ctx.get("evaluated_months") or {}
    fy = ctx.get("current_fiscal_year") or {}
    items = [
        ("基準日", esc(ctx.get("today"))),
        ("会計期", f'{esc(fy.get("start_date") or "—")} 〜 {esc(fy.get("end_date") or "—")}'
                   f'（{esc(ctx.get("fiscal_source") or "—")}）'),
        ("評価月", f'当月 {esc(ev.get("curr") or "—")} / 前月 {esc(ev.get("prev") or "—")}'),
        ("決算月", esc(num(ctx.get("settlement_month")))),
        ("部門運用", "あり" if ctx.get("has_sections") else "なし"),
        ("当期FY未登録による巻戻し", "あり" if ctx.get("clamped_to_fy_end") else "なし"),
        ("当月が進行中", "はい" if ctx.get("curr_month_in_progress") else "いいえ"),
        ("C1スキャン範囲", esc(ctx.get("c1_scan_from"))),
        ("APIリクエスト数", esc(num(ctx.get("api_requests")))),
    ]
    if ctx.get("unknown_threshold_keys"):
        items.append(("未知の閾値キー", esc(joined(ctx["unknown_threshold_keys"]))))
    return f'<section class="box"><h4>取得条件</h4>{metric_list(items)}</section>'


def checks_block(checks):
    out = []
    for c in checks:
        cid = c.get("id")
        code, label = CHECK_LABELS.get(cid, (cid, ""))
        extra = []
        for k, v in c.items():
            if k in ("id", "severity", "count", "sample", "note"):
                continue
            if k == "equity_negatives":
                continue
            if isinstance(v, (list, dict)):
                continue
            extra.append((k, esc(num(v)) if isinstance(v, (int, float)) and not isinstance(v, bool)
                          else esc(v)))
        eq = c.get("equity_negatives") or []
        eq_html = ""
        if eq:
            rows = "".join(
                f'<tr><td>{esc(e.get("name"))}</td><td>{esc(e.get("category") or "—")}</td>'
                f'<td class="n">{esc(num(e.get("opening_balance")))}</td>'
                f'<td class="n">{esc(num(e.get("closing_balance")))}</td>'
                f'<td>{esc(e.get("reason"))}</td></tr>' for e in eq)
            eq_html = (f'<div class="subhead">純資産の借方残 {len(eq)} 件（参考表示・severity対象外）</div>'
                       f'<table class="sample"><thead><tr><th>科目</th><th>区分</th>'
                       f'<th>前月末</th><th>当月末</th><th>理由</th></tr></thead>'
                       f'<tbody>{rows}</tbody></table>')
        out.append(
            f'<section class="box check">'
            f'<h4><span class="chip {sev_class(c.get("severity"))}">'
            f'{esc(sev_symbol(c.get("severity")))} {esc(sev_text(c.get("severity")))}</span>'
            f'<span class="ccode">{esc(code)}</span> {esc(label)}'
            f'<span class="ccount">{esc(num(c.get("count")))} 件</span></h4>'
            f'<p class="note">{esc(c.get("note") or "")}</p>'
            f'{metric_list(extra) if extra else ""}'
            f'{sample_table(cid, c.get("sample") or [], c.get("count"))}'
            f'{eq_html}</section>')
    return "".join(out)


def detail_panel(snap, checks_by_id, hist_rows, colspan):
    parts = [
        f'<div class="detail-inner">',
        f'<div class="detail-head">{esc(snap.get("name"))}'
        f'<span class="cid">company_id {esc(snap.get("company_id"))}</span>'
        f'<span class="ranat">取得 {esc(snap.get("ran_at") or "—")}</span></div>',
        errors_block(snap.get("errors") or []),
        pending_pairs_block(snap),
        closing_review_block(snap, checks_by_id),
        f'<section class="box"><h4>履歴（history.jsonl）</h4>{history_block(hist_rows)}</section>',
        progress_block(snap, checks_by_id),
        balances_block(snap.get("balances") or {}),
        context_block(snap),
        checks_block(snap.get("checks") or []),
        "</div>",
    ]
    return (f'<tr class="detail-row" hidden><td colspan="{colspan}">'
            f'{"".join(p for p in parts if p)}</td></tr>')


# ════════════════════════════════════════════════
#  マトリクス行
# ════════════════════════════════════════════════

def matrix_cell(check):
    if not check:
        return '<td class="c sev-na" title="未算定">—</td>'
    sev = check.get("severity")
    cnt = check.get("count")
    body = sev_symbol(sev)
    if isinstance(cnt, int) and cnt > 0:
        body += f'<span class="cnt">{cnt:,}</span>'
    code, label = CHECK_LABELS.get(check.get("id"), (check.get("id"), ""))
    tip = f'{code} {label}：{sev_text(sev)} / {num(cnt)}件'
    return (f'<td class="c {sev_class(sev)}" title="{esc(tip)}" '
            f'data-sev="{esc(sev or "na")}">{body}</td>')


def badges(snap, checks_by_id):
    out = []
    if snap.get("fy_unregistered"):
        out.append('<span class="badge b-fy" title="当期の会計年度がfreee未登録。C5/C6は評価不能(na)">FY未登録</span>')
    if snap.get("errors"):
        out.append(f'<span class="badge b-err" title="取得エラーあり（詳細は行を開く）">'
                   f'エラーあり {len(snap["errors"])}</span>')
    c8 = checks_by_id.get("C8") or {}
    if c8.get("severity") == "red":
        out.append('<span class="badge b-stop" title="C8 red：直近の登録がほぼ無い＝記帳が止まっている疑い">記帳停止疑い</span>')
    return "".join(out)


def build_rows(snaps, hist, colspan):
    rows = []
    for snap in snaps:
        checks_by_id = {c["id"]: c for c in snap.get("checks") or []}
        score, parts = priority_score(snap, checks_by_id)
        unavailable = snap.get("overall") == UNAVAILABLE
        rows.append({
            "snap": snap, "checks": checks_by_id, "score": score, "parts": parts,
            "unavailable": unavailable,
        })
    # 既定ソート: 取得不能を最上部（SPEC §6 サイレント欠落防止）→ 以降スコア降順
    rows.sort(key=lambda r: (0 if r["unavailable"] else 1, -r["score"]))

    html_rows = []
    for r in rows:
        snap, ck = r["snap"], r["checks"]
        overall = snap.get("overall")
        osev = overall if overall in SEV_SYMBOL else "na"
        red_by = snap.get("red_by") or []
        otip = (f'総合 {sev_text(osev) if not r["unavailable"] else UNAVAILABLE}'
                + (f'（red根拠: {", ".join(red_by)}）' if red_by else ""))
        data_attrs = [
            f'data-sort-score="{r["score"]:.4f}"',
            f'data-sort-name="{esc(snap.get("name") or "")}"',
            f'data-sort-overall="{SEV_RANK.get(osev, 0) * 1000 + len(red_by)}"',
            # SPEC §6: 取得不能はどの列でソートしても最上部（JS側の最外殻タイブレーカー）
            f'data-sort-unavailable="{1 if r["unavailable"] else 0}"',
        ]
        for cid in CHECK_ORDER:
            c = ck.get(cid) or {}
            v = SEV_RANK.get(c.get("severity"), 0) * 1_000_000_000 + int(c.get("count") or 0)
            data_attrs.append(f'data-sort-{cid.lower()}="{v}"')
        cells = "".join(matrix_cell(ck.get(cid)) for cid in CHECK_ORDER)
        html_rows.append(
            f'<tr class="co-row{" unavailable" if r["unavailable"] else ""}" '
            f'{" ".join(data_attrs)} tabindex="0" role="button" aria-expanded="false">'
            f'<td class="c score" title="{esc(score_tooltip(r["parts"], r["score"]))}">'
            f'{r["score"]:.0f}</td>'
            f'<td class="co"><span class="tw">▸</span>'
            f'<span class="cname">{esc(snap.get("name"))}</span>'
            f'<span class="cid">{esc(snap.get("company_id"))}</span>'
            f'{badges(snap, ck)}</td>'
            f'<td class="c ov {sev_class(osev)}" title="{esc(otip)}">'
            f'{esc(UNAVAILABLE) if r["unavailable"] else esc(sev_symbol(osev))}'
            + (f'<span class="cnt">{len(red_by)}</span>' if red_by else "")
            + f'</td>{cells}</tr>')
        html_rows.append(detail_panel(snap, ck, hist.get(snap["company_id"], []), colspan))
    return html_rows, rows


# ════════════════════════════════════════════════
#  ヘッダサマリ
# ════════════════════════════════════════════════

def summarize(rows):
    s = {"total": len(rows), "red": 0, "yellow": 0, "green": 0, "na": 0,
         "unavailable": 0, "pairs": 0, "fy_unregistered": 0, "errors": 0,
         "amount": 0}
    for r in rows:
        snap = r["snap"]
        ov = snap.get("overall")
        if r["unavailable"]:
            s["unavailable"] += 1
        elif ov in ("red", "yellow", "green", "na"):
            s[ov] += 1
        s["pairs"] += int(snap.get("pending_settlement_pairs") or 0)
        if snap.get("fy_unregistered"):
            s["fy_unregistered"] += 1
        if snap.get("errors"):
            s["errors"] += 1
        s["amount"] += r["parts"]["amount"]
    return s


def summary_html(s, ran_at):
    def card(cls, label, value, tip=""):
        return (f'<div class="card {cls}" title="{esc(tip)}">'
                f'<div class="cv">{esc(value)}</div>'
                f'<div class="cl">{esc(label)}</div></div>')
    cards = [
        card("k-red", "red（要対応）", f'{s["red"]} 社'),
        card("k-yellow", "yellow（要確認）", f'{s["yellow"]} 社'),
        card("k-green", "green（良好）", f'{s["green"]} 社'),
    ]
    if s["na"]:
        cards.append(card("k-na", "na（評価不能）", f'{s["na"]} 社'))
    cards += [
        card("k-plain", "消込待ちペア（全社計）", f'{s["pairs"]:,} 件',
             "deal登録済み・消込のみ未了。Web UIの消込で C1/C2 が同時解消"),
        card("k-plain", "FY未登録", f'{s["fy_unregistered"]} 社',
             "当期の会計年度がfreee未登録＝C5/C6が評価不能"),
        card("k-err" if (s["errors"] or s["unavailable"]) else "k-plain",
             "取得エラー", f'{s["errors"] + s["unavailable"]} 社',
             "スナップショット取得に失敗した社（詳細は行を開く）"),
    ]
    return (f'<div class="summary">{"".join(cards)}</div>'
            f'<div class="sub">対象 {s["total"]} 社（config の active 社のみ）'
            f' ／ データ基準日時 <strong>{esc(ran_at or "—")}</strong>'
            f' ／ C1+C2 滞留金額 全社計 {s["amount"]:,} 円</div>')


# ════════════════════════════════════════════════
#  CSS / JS
# ════════════════════════════════════════════════

CSS = """
:root{
  --red:#d64545; --red-bg:#fdeceb; --red-fg:#9b2c2c;
  --yellow:#e6a817; --yellow-bg:#fdf5e2; --yellow-fg:#7d5a05;
  --green:#3d9970; --green-bg:#ecf6f1; --green-fg:#25664a;
  --na:#f1f1f0; --na-fg:#8a8a86;
  --ink:#1f2328; --sub:#5c6370; --line:#dcdfe4; --bg:#ffffff; --panel:#f7f8fa;
}
*{box-sizing:border-box}
body{margin:0;padding:14px 16px 60px;background:var(--bg);color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"Hiragino Sans","Hiragino Kaku Gothic ProN",
  "Yu Gothic UI","Meiryo",sans-serif;font-size:13px;line-height:1.45;
  font-variant-numeric:tabular-nums;-webkit-print-color-adjust:exact;print-color-adjust:exact}
h1{font-size:17px;margin:0 0 2px}
.head-note{color:var(--sub);font-size:11.5px;margin:0 0 10px}
.summary{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 6px}
.card{border:1px solid var(--line);border-radius:5px;padding:5px 11px;min-width:104px;background:#fff}
.card .cv{font-size:17px;font-weight:700;line-height:1.15}
.card .cl{font-size:10.5px;color:var(--sub);white-space:nowrap}
.card.k-red{border-color:var(--red);background:var(--red-bg)} .card.k-red .cv{color:var(--red-fg)}
.card.k-yellow{border-color:var(--yellow);background:var(--yellow-bg)} .card.k-yellow .cv{color:var(--yellow-fg)}
.card.k-green{border-color:var(--green);background:var(--green-bg)} .card.k-green .cv{color:var(--green-fg)}
.card.k-na{background:var(--na)} .card.k-na .cv{color:var(--na-fg)}
.card.k-err{border-color:var(--red);background:var(--red-bg)} .card.k-err .cv{color:var(--red-fg)}
.sub{color:var(--sub);font-size:11.5px;margin:0 0 12px}

table.matrix{border-collapse:collapse;width:100%;font-size:12px}
table.matrix th,table.matrix td{border:1px solid var(--line);padding:1px 5px}
table.matrix thead th{position:sticky;top:0;z-index:3;background:#eef0f3;font-size:11px;
  font-weight:600;white-space:nowrap;cursor:pointer;user-select:none;padding:3px 5px;text-align:center}
table.matrix thead th .sub{display:block;font-weight:400;font-size:9.5px;color:var(--sub);margin:0}
table.matrix thead th:hover{background:#e2e6ec}
table.matrix thead th.th-co{text-align:left;left:0;z-index:4}
th .arrow{color:var(--sub);font-size:9px;margin-left:2px}
tr.co-row{cursor:pointer;height:23px}
tr.co-row:hover td{background:#f3f6fb}
tr.co-row:focus{outline:2px solid #4a6fa5;outline-offset:-2px}
tr.co-row.open td.co{font-weight:700}
tr.co-row.unavailable td.co{background:#efefee}
td.co{white-space:nowrap;max-width:340px;overflow:hidden;text-overflow:ellipsis;background:#fff;
  position:sticky;left:0;z-index:1}
td.co .tw{display:inline-block;width:11px;color:var(--sub);font-size:10px}
tr.co-row.open td.co .tw{transform:rotate(90deg)}
td.co .cname{font-weight:600}
td.co .cid{color:var(--sub);font-size:10px;margin-left:5px}
td.c{text-align:center;white-space:nowrap;font-weight:600}
td.c .cnt{font-weight:400;font-size:10.5px;margin-left:3px;color:#333}
td.score{text-align:right;color:#333;font-weight:600;font-size:11px;background:#fafbfc}
td.ov{font-size:13px}
.sev-red{background:var(--red-bg);color:var(--red-fg)}
.sev-yellow{background:var(--yellow-bg);color:var(--yellow-fg)}
.sev-green{background:var(--green-bg);color:var(--green-fg)}
.sev-na{background:var(--na);color:var(--na-fg)}
.badge{display:inline-block;font-size:9.5px;padding:0 5px;margin-left:5px;border-radius:8px;
  border:1px solid var(--line);vertical-align:1px;font-weight:600}
.b-fy{background:#eceff3;color:#4a5260}
.b-err{background:var(--red-bg);color:var(--red-fg);border-color:var(--red)}
.b-stop{background:#f3e8f6;color:#6b3a7a;border-color:#c9a7d4}

tr.detail-row>td{padding:0;background:var(--panel);border:1px solid var(--line)}
.detail-inner{padding:10px 12px 14px}
.detail-head{font-weight:700;font-size:14px;margin-bottom:8px}
.detail-head .cid{font-weight:400;color:var(--sub);font-size:11px;margin-left:8px}
.detail-head .ranat{font-weight:400;color:var(--sub);font-size:11px;margin-left:8px}
.box{background:#fff;border:1px solid var(--line);border-radius:5px;padding:8px 10px;margin:0 0 8px}
.box h4{margin:0 0 5px;font-size:12.5px;display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.box .lead{margin:0 0 6px;font-size:11.5px;color:#333}
.box-info{border-left:3px solid #4a6fa5}
.box-review{border-left:3px solid var(--yellow)}
.box-error{border-left:3px solid var(--red);background:var(--red-bg)}
.box-error h4{color:var(--red-fg)}
.box-error ul{margin:4px 0 0 16px;padding:0;font-size:11.5px}
.chip{font-size:10.5px;padding:0 6px;border-radius:9px;border:1px solid currentColor;font-weight:700}
.ccode{font-weight:700}
.ccount{color:var(--sub);font-weight:400;font-size:11px}
.note{margin:0 0 6px;font-size:11.5px;color:#333;white-space:pre-wrap;word-break:break-word}
.subhead{font-size:11px;color:var(--sub);margin:7px 0 3px;font-weight:600}
.metrics{display:flex;flex-wrap:wrap;gap:4px 16px;margin:0 0 6px}
.metric{font-size:11px}
.metric .mk{color:var(--sub);margin-right:5px}
.metric .mv{font-weight:600}
table.sample{border-collapse:collapse;font-size:11px;margin-top:3px;max-width:100%}
table.sample th,table.sample td{border:1px solid var(--line);padding:1px 6px;text-align:left;
  vertical-align:top;max-width:330px;overflow-wrap:anywhere}
table.sample thead th{background:#f0f2f5;font-weight:600;white-space:nowrap}
table.sample td.n{text-align:right;white-space:nowrap}
table.sample td.n.null{color:var(--na-fg)}
table.sample td.sevcell{white-space:nowrap;font-weight:600}
table.sample.bal th{background:#f7f8fa;font-weight:600;white-space:nowrap}
table.sample.bal td.n{min-width:120px}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:10.5px}
.muted{color:var(--sub);font-size:11px}
.hist{border-collapse:collapse;font-size:11px}
.hist caption{text-align:left;color:var(--sub);font-size:10.5px;padding-bottom:2px}
.hist th{text-align:left;color:var(--sub);font-weight:600;padding:0 8px 0 0;white-space:nowrap}
.hist td{padding:0 8px 0 0}
.hist-note{color:var(--sub);white-space:nowrap}
.hist-empty{color:var(--sub);font-size:11px}
.spark{vertical-align:middle}
pre.raw{font-size:10.5px;background:#f4f5f7;padding:6px;overflow:auto;max-height:240px}
.foot{color:var(--sub);font-size:10.5px;margin-top:16px;border-top:1px solid var(--line);padding-top:6px}
.legend{color:var(--sub);font-size:11px;margin:0 0 6px;display:flex;gap:12px;flex-wrap:wrap}
.legend .lg{display:inline-flex;align-items:center;gap:4px}
.legend .sw{display:inline-block;padding:0 5px;border:1px solid var(--line);border-radius:3px;font-weight:700}
.wrap{overflow-x:auto}

@media print{
  body{padding:0;font-size:10px}
  .matrix thead th,td.co{position:static}
  tr.co-row{page-break-inside:avoid}
  tr.detail-row>td{background:#fff}
  .box{page-break-inside:avoid}
}
"""

JS = """
(function(){
  var tbody=document.getElementById('matrix-body');
  if(!tbody){return;}
  var pairs=[],kids=tbody.children,i;
  for(i=0;i<kids.length;i++){
    if(kids[i].classList.contains('co-row')){pairs.push([kids[i],kids[i+1]]);}
  }
  /* 行クリックでアコーディオン開閉 */
  function toggle(row,detail){
    var open=!row.classList.contains('open');
    row.classList.toggle('open',open);
    row.setAttribute('aria-expanded',open?'true':'false');
    detail.hidden=!open;
  }
  pairs.forEach(function(p){
    p[0].addEventListener('click',function(){toggle(p[0],p[1]);});
    p[0].addEventListener('keydown',function(e){
      if(e.key==='Enter'||e.key===' '){e.preventDefault();toggle(p[0],p[1]);}
    });
  });

  /* 列ヘッダクリックで再ソート */
  var state={key:'score',dir:-1};
  function apply(){
    var key=state.key,dir=state.dir;
    var sorted=pairs.slice().sort(function(a,b){
      /* 最外殻タイブレーカー: 取得不能は dir に関係なく常に最上部（SPEC §6） */
      var au=parseFloat(a[0].getAttribute('data-sort-unavailable'))||0;
      var bu=parseFloat(b[0].getAttribute('data-sort-unavailable'))||0;
      if(au!==bu){return bu-au;}
      var av=a[0].getAttribute('data-sort-'+key),bv=b[0].getAttribute('data-sort-'+key);
      var r;
      if(key==='name'){r=String(av).localeCompare(String(bv),'ja');}
      else{r=parseFloat(av)-parseFloat(bv);}
      if(r===0){r=parseFloat(a[0].getAttribute('data-sort-score'))
                 -parseFloat(b[0].getAttribute('data-sort-score'));}
      return r*dir;
    });
    var frag=document.createDocumentFragment();
    sorted.forEach(function(p){frag.appendChild(p[0]);frag.appendChild(p[1]);});
    tbody.appendChild(frag);
    var ths=document.querySelectorAll('#matrix thead th[data-key]');
    for(var j=0;j<ths.length;j++){
      var a=ths[j].querySelector('.arrow');
      if(a){a.textContent=(ths[j].getAttribute('data-key')===key)?(dir<0?'\\u25BC':'\\u25B2'):'';}
      ths[j].setAttribute('aria-sort',
        ths[j].getAttribute('data-key')===key?(dir<0?'descending':'ascending'):'none');
    }
  }
  var ths=document.querySelectorAll('#matrix thead th[data-key]');
  for(i=0;i<ths.length;i++){
    (function(th){
      th.addEventListener('click',function(){
        var k=th.getAttribute('data-key');
        var def=(k==='name')?1:-1;
        state.dir=(state.key===k)?-state.dir:def;
        state.key=k;
        apply();
      });
    })(ths[i]);
  }
  apply();
})();
"""


# ════════════════════════════════════════════════
#  組み立て
# ════════════════════════════════════════════════

def header_cells():
    ths = ['<th class="th-co th-score" data-key="score" aria-sort="descending" '
           'title="優先度スコア = red根拠本数×1000 ＋ log10(C1+C2金額+1)×100 ＋ 消込待ちペア数">'
           '優先<span class="arrow"></span><span class="sub">score</span></th>',
           '<th class="th-co" data-key="name" title="会社名で並べ替え">会社'
           '<span class="arrow"></span><span class="sub">company_id</span></th>',
           '<th data-key="overall" title="総合severityで並べ替え">総合'
           '<span class="arrow"></span><span class="sub">red根拠数</span></th>']
    for cid in CHECK_ORDER:
        code, label = CHECK_LABELS[cid]
        ths.append(f'<th data-key="{cid.lower()}" title="{esc(code + " " + label)}">'
                   f'{esc(code)}<span class="arrow"></span>'
                   f'<span class="sub">{esc(label)}</span></th>')
    return "".join(ths)


LEGEND = ('<div class="legend">'
          '<span class="lg"><span class="sw sev-red">×</span>red（要対応）</span>'
          '<span class="lg"><span class="sw sev-yellow">△</span>yellow（要確認）</span>'
          '<span class="lg"><span class="sw sev-green">○</span>green（良好）</span>'
          '<span class="lg"><span class="sw sev-na">—</span>na（母数0・FY未登録等で評価不能）</span>'
          '<span class="lg">行クリックで社別詳細／列ヘッダクリックで並べ替え</span>'
          '</div>')


def build(out_path=None):
    """ダッシュボードHTMLを生成して {path, company_count, size, summary} を返す"""
    out_path = Path(out_path) if out_path else OUT_PATH
    active = load_config()
    snaps, missing = load_snapshots(active)
    hist = load_history()

    colspan = 3 + len(CHECK_ORDER)
    html_rows, rows = build_rows(snaps, hist, colspan)
    s = summarize(rows)
    ran_at = max((r["snap"].get("ran_at") or "" for r in rows), default="") or None
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")

    doc = (
        "<!DOCTYPE html>\n"
        '<html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>freee月次モニタリング ダッシュボード</title>"
        f"<style>{CSS}</style></head><body>"
        "<h1>freee月次モニタリング — 全事業所ダッシュボード</h1>"
        f'<p class="head-note">生成 {esc(generated)}'
        f"（既存スナップショットからの再構成・freee APIは未使用）"
        f" ／ 表示は config の active 社のみ ／ 各チェックは<strong>要確認候補</strong>であり断定ではありません</p>"
        f"{summary_html(s, ran_at)}"
        f"{LEGEND}"
        f'<div class="wrap"><table class="matrix" id="matrix">'
        f"<thead><tr>{header_cells()}</tr></thead>"
        f'<tbody id="matrix-body">{"".join(html_rows)}</tbody></table></div>'
        f'<p class="foot">入力: config/companies.json（active {len(active)}社）'
        f" ／ data/latest/*.json ／ data/history.jsonl"
        f"{('　※スナップショット欠落: ' + ', '.join(str(m) for m in missing)) if missing else ''}"
        f"　生成: monitoring/scripts/build_dashboard.py</p>"
        f"<script>{JS}</script></body></html>\n"
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")
    return {"path": str(out_path), "company_count": len(rows),
            "size": len(doc.encode("utf-8")), "summary": s, "ran_at": ran_at,
            "missing": missing}


def main():
    ap = argparse.ArgumentParser(
        description="freee月次モニタリング ダッシュボード生成（APIは叩かない）")
    ap.add_argument("--out", help="出力先HTML（既定: monitoring/dashboard/index.html）")
    args = ap.parse_args()
    r = build(args.out)
    s = r["summary"]
    print(f"生成: {r['path']}")
    print(f"  対象 {r['company_count']}社 / {r['size']:,}バイト / データ基準 {r['ran_at']}")
    print(f"  red {s['red']}社 / yellow {s['yellow']}社 / green {s['green']}社"
          f" / na {s['na']}社 / 取得不能 {s['unavailable']}社")
    print(f"  消込待ちペア {s['pairs']}件 / FY未登録 {s['fy_unregistered']}社"
          f" / 取得エラー {s['errors']}社")
    if r["missing"]:
        print(f"  ※ latest 欠落: {r['missing']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
