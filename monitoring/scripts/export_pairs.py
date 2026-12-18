# -*- coding: utf-8 -*-
"""消込待ちペアの集約出力 — 消込アシスト(Chrome拡張)へのデータ契約。

data/latest/*.json（active社のみ）から消込待ちペアを集めて
data/pairs.json を書き出す。run_check.py 全社実行の最終ステップから呼ばれる。

スキーマ（拡張側はこれだけを読む・後方互換を保つこと）:
{
  "generated_at": "2026-07-29T21:40:00",     # このファイルの生成時刻
  "companies": [
    {"company_id": 1000011, "name": "株式会社サンプル",
     "ran_at": "2026-07-29T18:26:35",         # チェック実行時刻（データ鮮度）
     "pairs_count": 17,
     "truncated": false,                       # 旧snapshotでsample上限に切られている場合true
     "pairs": [{"date": "2026-07-27", "amount": 1000,
                "wallet_txn_id": 2900000003, "deal_id": 3900000008},
               # ↓ 同日同額の銀行明細が複数あるペアにのみ付く任意キー（2026-09-23 追加）
               {"date": "2026-07-30", "amount": 50000,
                "wallet_txn_id": 2400000001, "deal_id": 3900000009,
                "ambiguous": true, "txn_candidates": 2},
               # ↓ 一括振込（1明細×複数deal＋手数料）にのみ付く任意キー（2026-09-24 追加）
               {"date": "2026-05-13", "amount": 300880,
                "wallet_txn_id": 2300000001, "deal_id": 3920000001,
                "group": true, "deal_ids": [3920000001, 3920000002, ...],
                "deals_amount": 300000, "fee": 880, "side": "expense",
                "group_basis": "batch"},
               # ↓ まとめ入金（入金1本×複数の収入deal）も同じ group キー（2026-09-29 追加）。
               #   fee は負値を取りうる（−1〜−2＝端数の過入金）
               {"date": "2026-07-23", "amount": 120001,
                "wallet_txn_id": 2900000004, "deal_id": 3800000015,
                "group": true, "deal_ids": [3800000015, 3800000017, 3800000016],
                "deals_amount": 120000, "fee": -1, "side": "income",
                "group_basis": "partner"},
               # ↓ 1対1の日付ずれにのみ付く任意キー（2026-09-29 追加）
               {"date": "2026-09-28", "amount": 33000,
                "wallet_txn_id": 2460000001, "deal_id": 3900000010, "date_gap": 1}, ...]}
  ]
}

ambiguous / txn_candidates（任意キー・後方互換）:
  同じ日付・同じ金額の未処理明細が複数あり、**どの明細と対応するかが一意でない**ペア。
  txn_candidates は同日同額の明細候補数。明細が1本だけのペアには**キー自体が付かない**
  （拡張の既存パースを壊さないため。未定義なら従来どおり＝一意とみなして良い）。
  拡張側の扱い: ambiguous=true は「消込候補（確度高い・オレンジ実線）」ではなく
  「複数候補（要確認）」として出す。**摘要で当たりを付けてから消込する**こと。
  実害未然の実例: 同日同額の2本の出金（取引先は別）に対し未決済dealは片方の1本だけ。
  並び順依存で誤ペアになっていた。

group / deal_ids / deals_amount / fee / side / group_basis（任意キー・後方互換）:
  1本の明細が**複数の未決済dealの合計（±差額）**に対応するペア。1明細につき1要素で、
  deal_ids が対応deal全件（金額の大きい順）。
  deal_id には deal_ids[0] を入れてある＝キーを知らない旧拡張でも1件分は正しく光る。
  side は明細の向き（2026-09-29 追加。無ければ "expense" とみなす＝09-24版は出金だけだった）:
    "expense" 出金＝一括振込・口座振替の複数月まとめ引落し等。
              fee ＝ 明細額 − deals_amount（0〜2,000。こちらが払った振込手数料）
              → 明細額 ＝ deals_amount ＋ fee
    "income"  入金＝取引先が複数請求をまとめて振り込む「まとめ入金」（2026-09-29 追加）。
              fee ＝ deals_amount − 明細額 → 明細額 ＝ deals_amount − fee
                0 < fee ≤ 2,000 … 先方が振込手数料を差し引いて入金
                fee < 0（−1〜−2）… 端数の過入金。**fee は負値を取りうる**
  fee ≠ 0 なら消込時に差額の処理が要る（手数料＝支払手数料の別取引／過入金＝売上等の別取引）。
  group_basis は探し方: batch＝同じ決済期日のdeal全件／partner＝同じ期日×同じ取引先の全件／
  subset＝同じ期日×同じ取引先の一部（手数料の差額なし。入金の端数の過入金のみ可）。
  入金側は partner → subset → batch の順（取引先ごとに振り込まれるため）。
  組合せが複数ありうる時は ambiguous: true と group_candidates: N が付く（txn_candidates は付かない）。
  拡張側の扱い: 詳細画面の消込タブで deal_ids 全件を強調し、差額を出す。
    fee の表示は side で分ける: 出金「手数料 N円」／入金 fee>0「振込手数料 N円（先方差引）」／
    入金 fee<0「過入金 N円」（**「手数料 −1」とは出さない**）。
  探し方の詳細と全社実測は checks.match_group_pairs の docstring。
  例: 振込代行の一括出金 ＝ 給与5人分 ＋ 手数料880（出金 fee=880）。
      取引先のまとめ入金 ＝ 3件の合計 − 振込手数料660（入金 fee=660）。
      取引先のまとめ入金 ＝ 3件の合計 ＋ 1円過入金（入金 fee=−1）。

date_gap（任意キー・後方互換・2026-09-29 追加）:
  1対1の**日付ずれ**ペア。金額は一致するが明細日と deal 決済期日が ±3日ずれている組で、
  明細から見ても deal から見ても候補が1つだけのものに限る。値は 明細日 − 決済期日（日数・符号あり。
  正＝期日より後に入出金）。group とは同時に付かない。
  明細には取引先が無いため取引先では絞れていない → 拡張は「日付ずれ」と明示し、
  消込タブで取引先を確かめてもらう。探し方は checks.match_date_gap_pairs の docstring。
  例: 仕入先の引落（明細日 9/28）⇔ 決済期日 9/27(日) の deal（date_gap=1）。
"""
import json
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent   # monitoring/
LATEST = BASE / "data" / "latest"
OUT = BASE / "data" / "pairs.json"
CONFIG = BASE / "config" / "companies.json"


def export():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    active = {c["company_id"]: c for c in cfg["companies"] if c.get("active")}

    companies = []
    for cid, c in sorted(active.items()):
        p = LATEST / f"{cid}.json"
        if not p.exists():
            continue
        snap = json.loads(p.read_text(encoding="utf-8"))
        ctx = snap.get("context") or {}
        count = snap.get("pending_settlement_pairs") or 0
        # 全件リスト（M3以降のsnapshot）が無ければ表示用sampleでフォールバック
        pairs = ctx.get("pending_pairs_full")
        truncated = False
        if pairs is None:
            pairs = ctx.get("pending_pairs_sample") or []
            truncated = count > len(pairs)
        if not count:
            continue
        companies.append({
            "company_id": cid,
            "name": snap.get("name") or c.get("name"),
            "ran_at": snap.get("ran_at"),
            "pairs_count": count,
            "truncated": truncated,
            "pairs": pairs,
        })

    out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "companies": companies,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(x["pairs_count"] for x in companies)
    return {"path": str(OUT), "companies": len(companies), "total_pairs": total,
            "truncated_companies": sum(1 for x in companies if x["truncated"])}


if __name__ == "__main__":
    r = export()
    print(f"pairs.json 出力: {r['companies']}社 / ペア計{r['total_pairs']}件 / "
          f"上限切れ(旧snapshot) {r['truncated_companies']}社 → {r['path']}")
