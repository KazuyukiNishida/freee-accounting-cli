#!/usr/bin/env python3
"""freee_client.py CLI ディスパッチャの検証。
本番freeeは叩かず FreeeClient をFakeに差し替えてゲート全経路を確認。"""
import importlib.util
import json
import os
import sys
import tempfile

# リポジトリ直下の scripts/ の freee_client.py を検証対象にする
_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
SPEC = os.path.join(_SCRIPTS, "freee_client.py")
spec = importlib.util.spec_from_file_location("freee_client", SPEC)
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)

ok_all = True


def chk(name, cond):
    global ok_all
    ok_all &= bool(cond)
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


# ── 2. FreeeClient を Fake に差し替えてゲート検証 ──
class FakeClient:
    last = {}

    def __init__(self, company_id):
        self.company_id = company_id

    def get(self, path, query=None):
        return {"company": {"display_name": "テスト法人"}}

    # 2026-07-31: 本体の bulk_create_deals に lot_id/job_path（2026-07-29 ロットID導入）と
    # allow_bank_payments（2026-07-31 opt-in）が増えており、旧シグネチャのままだと
    # _exec_op からの呼び出しが TypeError で落ちていた（テスト側の置き去り）。追随させる。
    def bulk_create_deals(self, items, dry_run=False, validate=True, stop_on_error=False,
                          lot_id=None, job_path=None, allow_bank_payments=False,
                          allow_exempt_mismatch=False):
        # 2026-10-27: allow_exempt_mismatch（インボイス経過措置 控NN の opt-in）にも追随
        FakeClient.last = {"op": "bulk_create_deals", "dry_run": dry_run, "n": len(items),
                           "lot_id": lot_id, "allow_bank_payments": allow_bank_payments,
                           "allow_exempt_mismatch": allow_exempt_mismatch}
        print(f"  [FAKE] bulk_create_deals dry_run={dry_run} n={len(items)}")
        return [{"index": i, "success": None if dry_run else True} for i in range(len(items))]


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

print()
print("=== 全合格 ===" if ok_all else "=== 不合格あり ===")
sys.exit(0 if ok_all else 1)
