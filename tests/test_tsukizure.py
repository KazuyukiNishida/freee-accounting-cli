#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""detect_tsukizure（月ズレ検出）の検出ロジックをオフライン検証する。

freee API は一切叩かない（合成データのみ）。検証対象は freee_client.py の純関数:
  _ts_norm_desc / _ts_detect_s1 / _ts_detect_s2 / _ts_detect_s3 / 日付ヘルパ
実データ（既知の15件）での再現性検証はリポジトリ外の検証スクリプトが担う。

実行: python3 tests/test_tsukizure.py
"""
import importlib.util
import os
import sys

SPEC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts",
                    "freee_client.py")
spec = importlib.util.spec_from_file_location("freee_client", SPEC)
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)

ok_all = True
_counts = {"ok": 0, "ng": 0}
_ng = []


def chk(name, cond):
    global ok_all
    ok_all &= bool(cond)
    _counts["ok" if cond else "ng"] += 1
    if not cond:
        _ng.append(name)
    print(("✅" if cond else "❌") + " " + name)


def txn(tid, date, amount, desc, status, wid=1, side="expense", wname="普通預金"):
    return {"id": tid, "walletable_id": wid, "walletable_name": wname,
            "walletable_type": "bank_account", "date": date, "amount": amount,
            "entry_side": side, "status": status, "description": desc,
            "rule_matched": True, "due_amount": 0}


def deal(did, issue, amount, status="settled", due=None, pays=(), pid=100):
    return {"id": did, "issue_date": issue, "due_date": due, "status": status,
            "amount": amount, "partner_id": pid,
            "payments": [{"id": 900 + i, "date": d, "amount": amount}
                         for i, d in enumerate(pays)]}


# ══════════ 0. 日付・正規化ヘルパ ══════════
chk("月初遡り: 2026-09-23 −6か月 → 2026-03-01",
    fc._ts_month_start_back("2026-09-23", 6) == "2026-03-01")
chk("月初遡り: 年跨ぎ 2026-01-15 −6か月 → 2025-07-01",
    fc._ts_month_start_back("2026-01-15", 6) == "2025-07-01")
chk("月初遡り: 1月境界 2026-03-01 −3か月 → 2025-12-01",
    fc._ts_month_start_back("2026-03-01", 3) == "2025-12-01")
chk("日付シフト: 2026-09-23 −30日 → 2026-08-24",
    fc._ts_shift_days("2026-09-23", -30) == "2026-08-24")
chk("実日数差: 月末月初をまたいでも実日数",
    fc._ts_diff_days("2026-08-03", "2026-07-31") == 3)
chk("中央値: 奇数/偶数/空", (fc._ts_median([3, 1, 2]) == 2
                          and fc._ts_median([1, 2, 3, 4]) == 2.5
                          and fc._ts_median([]) is None))

# 摘要正規化: 空白（半角・全角）除去、末尾の数字・日付記号剥がし、先頭12文字
chk("摘要正規化: 半角空白と末尾日付を落として同一キー",
    fc._ts_norm_desc("ｺｳｻﾞﾌﾘｶｴ  ｼﾞﾔﾂｸｽ 0731")
    == fc._ts_norm_desc("ｺｳｻﾞﾌﾘｶｴ ｼﾞﾔﾂｸｽ 0827"))
chk("摘要正規化: 全角空白も除去される（\\u3000）",
    fc._ts_norm_desc("ﾔﾏﾀﾞ　ﾀﾛｳ") == fc._ts_norm_desc("ﾔﾏﾀﾞ ﾀﾛｳ"))
chk("摘要正規化: NFD（濁点分離）でも同一キー",
    fc._ts_norm_desc("カイポケ") == fc._ts_norm_desc("カイポケ"))
chk("摘要正規化: 先頭12文字で切る",
    fc._ts_norm_desc("ABCDEFGHIJKLMNOPQR") == "ABCDEFGHIJKL")
chk("摘要正規化: 末尾の年月日・括弧も剥がす（「7月」「8月」は同一キー）",
    fc._ts_norm_desc("チンリヨウ 7月") == fc._ts_norm_desc("チンリヨウ 8月")
    == "チンリヨウ")
# 検出の限界（参照実装どおり・意図した挙動）: 末尾に非対象文字が残る形（「◯月分」等）は
# 月違いが別キーになる＝S1で拾えない。摘要が毎月変わるものは元々検出対象外（報告書4章）
chk("摘要正規化: 「7月分」型は別キーになる（既知の限界。12文字内に月が入る場合）",
    fc._ts_norm_desc("チンリヨウ（7月分）") != fc._ts_norm_desc("チンリヨウ（8月分）"))
chk("摘要正規化: None/空文字で落ちない",
    fc._ts_norm_desc(None) == "" and fc._ts_norm_desc("") == "")

# ══════════ 1. S1 ══════════
CUT = "2026-08-24"   # as_of=2026-09-23 / s1_min_days=30 相当

# 基本形: 7/27未処理 + 8/27処理済（カード代金の口座振替の実例と同型）
base = [txn(1, "2026-06-27", 120000, "ｺｳｻﾞﾌﾘｶｴ ｼﾞﾔﾂｸｽ 0627", 2),
        txn(2, "2026-07-27", 120000, "ｺｳｻﾞﾌﾘｶｴ ｼﾞﾔﾂｸｽ 0727", 1),
        txn(3, "2026-08-27", 120000, "ｺｳｻﾞﾌﾘｶｴ ｼﾞﾔﾂｸｽ 0827", 2)]
m, s = fc._ts_detect_s1(base, CUT)
chk("S1: 取り残し1件を検出（摘要の末尾日付差を吸収）", len(m) == 1 and m[0]["txn_id"] == 2)
chk("S1: より新しい処理済明細の日付を持つ", m and m[0]["later_done_dates"] == ["2026-08-27"])
chk("S1: 少額枠は空", s == [])

# 月ズレなし（全件処理済）＝誤検知ゼロ
clean = [txn(1, "2026-06-27", 120000, "ｼﾞﾔﾂｸｽ 0627", 2),
         txn(2, "2026-07-27", 120000, "ｼﾞﾔﾂｸｽ 0727", 2),
         txn(3, "2026-08-27", 120000, "ｼﾞﾔﾂｸｽ 0827", 2)]
m2, s2 = fc._ts_detect_s1(clean, CUT)
chk("S1: 全件処理済なら0件（誤検知ゼロ）", m2 == [] and s2 == [])

# 未処理が最新＝後に処理済がない → 検出しない（単なる未処理は月ズレではない）
tail = [txn(1, "2026-06-27", 5000, "ﾃｽﾄ", 2), txn(2, "2026-07-27", 5000, "ﾃｽﾄ", 1)]
chk("S1: 未処理より新しい処理済が無ければ検出しない",
    fc._ts_detect_s1(tail, CUT)[0] == [])

# 30日境界（cutoff 当日は対象・翌日は対象外）
bnd = [txn(1, "2026-08-24", 50000, "ｷﾞﾘ", 1), txn(2, "2026-08-25", 50000, "ｷﾞﾘ", 1),
       txn(3, "2026-09-10", 50000, "ｷﾞﾘ", 2)]
mb, _ = fc._ts_detect_s1(bnd, CUT)
chk("S1: 30日境界=cutoff当日は検出・翌日は除外",
    [r["txn_id"] for r in mb] == [1])

# 1,000円境界（1000は主リスト・999は少額枠）
sml = [txn(1, "2026-07-01", 1000, "ｾﾆ", 1), txn(2, "2026-07-01", 999, "ｾﾆB", 1),
       txn(3, "2026-08-01", 1000, "ｾﾆ", 2), txn(4, "2026-08-01", 999, "ｾﾆB", 2)]
ms, ss = fc._ts_detect_s1(sml, CUT)
chk("S1: 1,000円境界は主リスト・999円は少額枠",
    [r["txn_id"] for r in ms] == [1] and [r["txn_id"] for r in ss] == [2])

# 口座違い・entry_side違い・金額違いは同系列にしない
mix = [txn(1, "2026-07-27", 30000, "ﾄﾞｳｶﾞｸ", 1, wid=1),
       txn(2, "2026-08-27", 30000, "ﾄﾞｳｶﾞｸ", 2, wid=2),                 # 別口座
       txn(3, "2026-07-28", 40000, "ｻｲﾄﾞ", 1, side="expense"),
       txn(4, "2026-08-28", 40000, "ｻｲﾄﾞ", 2, side="income"),           # 別entry_side
       txn(5, "2026-07-29", 50000, "ｷﾝｶﾞｸ", 1),
       txn(6, "2026-08-29", 50001, "ｷﾝｶﾞｸ", 2)]                        # 別金額
chk("S1: 口座/entry_side/金額が違えば同系列にせず検出しない",
    fc._ts_detect_s1(mix, CUT)[0] == [])

# status=3(無視)/4(対象外) は「処理済」扱いにしない
ign = [txn(1, "2026-07-27", 60000, "ﾌﾃｷ", 1), txn(2, "2026-08-27", 60000, "ﾌﾃｷ", 3),
       txn(3, "2026-08-28", 60000, "ﾌﾃｷ", 4)]
chk("S1: status=3/4 は処理済に数えない", fc._ts_detect_s1(ign, CUT)[0] == [])

# NSユウセン型（複数月連続ズレ）＝未処理が複数でも全件出す
multi = [txn(1, "2026-04-05", 4158, "ｺｳｻﾞﾌﾘｶｴ NS ﾕｳｾﾝ", 1),
         txn(2, "2026-05-05", 4158, "ｺｳｻﾞﾌﾘｶｴ NS ﾕｳｾﾝ", 1),
         txn(3, "2026-06-05", 4158, "ｺｳｻﾞﾌﾘｶｴ NS ﾕｳｾﾝ", 2)]
mm, _ = fc._ts_detect_s1(multi, CUT)
chk("S1: 連続ズレは未処理を全件列挙", sorted(r["txn_id"] for r in mm) == [1, 2])

# 金額降順ソート
srt = [txn(1, "2026-07-01", 10000, "A", 1), txn(2, "2026-08-01", 10000, "A", 2),
       txn(3, "2026-07-02", 90000, "B", 1), txn(4, "2026-08-02", 90000, "B", 2)]
chk("S1: 金額降順で並ぶ",
    [r["amount"] for r in fc._ts_detect_s1(srt, CUT)[0]] == [90000, 10000])

# ══════════ 2. S2 ══════════
# due_date あり: 決済−期日=31日 → 検出 / 19日 → 非検出（境界20日は検出）
d_due = [deal(11, "2026-07-15", 120000, due="2026-07-27", pays=["2026-08-27"]),
         deal(12, "2026-08-15", 120000, due="2026-08-27", pays=["2026-09-15"], pid=101)]
r2 = fc._ts_detect_s2(d_due, days_margin=20)
chk("S2(期日): 31日遅れを検出・19日遅れは非検出",
    [x["deal_id"] for x in r2] == [11] and r2[0]["lag_days"] == 31)
chk("S2(期日): basis=due_date", r2 and r2[0]["basis"] == "due_date")
bnd2 = [deal(13, "2026-07-01", 5000, due="2026-07-10", pays=["2026-07-30"])]  # 20日
chk("S2(期日): 境界20日は検出", len(fc._ts_detect_s2(bnd2, days_margin=20)) == 1)
bnd3 = [deal(14, "2026-07-01", 5000, due="2026-07-10", pays=["2026-07-29"])]  # 19日
chk("S2(期日): 境界19日は非検出", fc._ts_detect_s2(bnd3, days_margin=20) == [])

# due_date なし: 群の中央値+20日で判定（中央値30日の群に61日が1本）
grp = [deal(21, "2026-04-01", 88000, pays=["2026-05-01"]),
       deal(22, "2026-05-01", 88000, pays=["2026-05-31"]),
       deal(23, "2026-06-01", 88000, pays=["2026-07-01"]),
       deal(24, "2026-07-01", 88000, pays=["2026-08-31"])]
r3 = fc._ts_detect_s2(grp, days_margin=20, recurring_min=3)
chk("S2(期日なし): 中央値+20日超の1本だけ検出",
    [x["deal_id"] for x in r3] == [24] and r3[0]["basis"] == "median")
chk("S2(期日なし): 群が recurring_min 未満なら判定しない",
    fc._ts_detect_s2(grp[:2] + [grp[3]], days_margin=20, recurring_min=4) == [])
chk("S2: 決済日が正常な群は0件（誤検知ゼロ）",
    fc._ts_detect_s2(grp[:3], days_margin=20, recurring_min=3) == [])
chk("S2: 未決済deal・payments無しは対象外",
    fc._ts_detect_s2([deal(31, "2026-04-01", 1000, status="unsettled",
                           due="2026-04-30"),
                      deal(32, "2026-04-01", 1000, due="2026-04-30")],
                     days_margin=20) == [])
chk("S2: 複数決済は最終決済日で判定",
    fc._ts_detect_s2([deal(33, "2026-07-01", 7000, due="2026-07-05",
                           pays=["2026-07-06", "2026-08-30"])],
                     days_margin=20)[0]["payment_date"] == "2026-08-30")
chk("S2: partner名を解決（deals の partner_name は常に null）",
    fc._ts_detect_s2(d_due, days_margin=20,
                     partner_names={100: "株式会社ジャックス"})[0]["partner"]
    == "株式会社ジャックス")

# ══════════ 3. S3 ══════════
s3d = [deal(41, "2026-07-15", 120000, status="unsettled", due="2026-07-27"),
       deal(42, "2026-08-15", 120000, status="unsettled", due="2026-08-27"),
       deal(43, "2026-08-15", 10120, status="unsettled", due="2026-08-27", pid=102),
       deal(44, "2026-07-15", 99999, pays=["2026-07-27"], due="2026-07-27", pid=103)]
r4 = fc._ts_detect_s3(s3d, min_deals=2)
chk("S3: 同partner同額の未決済2本を1群として検出",
    len(r4) == 1 and r4[0]["count"] == 2 and r4[0]["deal_ids"] == [41, 42])
chk("S3: 未決済1本だけの群は検出しない（1本は正常）",
    all(x["amount"] != 10120 for x in r4))
chk("S3: settled は対象外", all(x["amount"] != 99999 for x in r4))
chk("S3: min_deals=3 にすると2本群は落ちる", fc._ts_detect_s3(s3d, min_deals=3) == [])
chk("S3: 発生日昇順で列挙", r4[0]["issue_dates"] == ["2026-07-15", "2026-08-15"])
chk("S3: partner名を解決",
    fc._ts_detect_s3(s3d, min_deals=2,
                     partner_names={100: "テスト取引先"})[0]["partner"] == "テスト取引先")

# ══════════ 4. 月ズレなしデータ一式で3系統すべて0件 ══════════
clean_txns = [txn(i, f"2026-0{m}-27", 50000, "ｾｲｼﾞﾕﾝ", 2)
              for i, m in enumerate((4, 5, 6, 7, 8), start=1)]
clean_deals = [deal(50 + i, f"2026-0{m}-15", 50000, due=f"2026-0{m}-27",
                    pays=[f"2026-0{m}-27"])
               for i, m in enumerate((4, 5, 6, 7, 8), start=1)]
c1, c1s = fc._ts_detect_s1(clean_txns, CUT)
chk("誤検知ゼロ: 正常データで S1/S2/S3 すべて0件",
    c1 == [] and c1s == [] and fc._ts_detect_s2(clean_deals, days_margin=20) == []
    and fc._ts_detect_s3(clean_deals, min_deals=2) == [])

# ══════════ 5. 表示関数が落ちないこと（空・非空とも） ══════════
try:
    fc._ts_print_s1(m, s, limit_rows=1)
    fc._ts_print_s1([], [], limit_rows=1)
    fc._ts_print_s2(r2, limit_rows=1)
    fc._ts_print_s2([], limit_rows=1)
    fc._ts_print_s3(r4, limit_rows=1)
    fc._ts_print_s3([], limit_rows=1)
    chk("表示関数: 空/非空・limit_rows超過でも例外なし", True)
except Exception as e:
    chk(f"表示関数: 例外 {e!r}", False)

# ══════════ 6. op登録・関門バイパスの静的確認 ══════════
chk("op登録: detect_tsukizure が _VALID_OPS にある",
    "detect_tsukizure" in fc._VALID_OPS)
chk("op登録: _READONLY_OPS ⊆ _VALID_OPS",
    fc._READONLY_OPS <= fc._VALID_OPS)
chk("op登録: detect_tsukizure は読取り専用扱い",
    "detect_tsukizure" in fc._READONLY_OPS)
chk("op登録: ロットID採番対象ではない",
    "detect_tsukizure" not in fc._LOT_OPS)
src = open(SPEC, encoding="utf-8").read()
body = src.split("def detect_tsukizure", 1)[1].split("\n# ═", 1)[0]
chk("読取り専用: メソッド本体に post/put/delete 呼出しが無い",
    not any(t in body for t in ("self.post(", "self.put(", "self.delete(",
                                "_request(\"POST", "_request('POST")))

print()
print(f"チェック件数: {_counts['ok'] + _counts['ng']}件 "
      f"(OK {_counts['ok']} / NG {_counts['ng']})")
for n in _ng:
    print(f"  ❌ {n}")
print("=== 全合格 ===" if ok_all else "=== 不合格あり ===")
sys.exit(0 if ok_all else 1)
