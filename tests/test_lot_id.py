"""ロットID（管理番号）付与のテスト — 実APIを一切叩かない

検証項目（仕様書 20260729_ロットID_ref_number付与.md のテスト観点）:
  1. dry_run でロットIDが表示される
  2. dry_run から本実行へ同じロットIDが引き継がれる（sidecar経由）
  3. ref_number 指定済み item が上書きされない
  4. MJ の description 追記で既存説明が保持される
  5. 監査ログの bulk_lot 行が1件だけ
  6. lot_id 未指定の既存 job.json が動く（後方互換・指紋不変）
  7. 既存の確認ゲート（dry_run → nonce → --confirm）が壊れていない

実行: python3 tests/test_lot_id.py
"""
import importlib.util
import io
import json
import re
import shutil
import sys
import tempfile
import unicodedata
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

# リポジトリ直下の scripts/ を import 元にする
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import freee_client as fc  # noqa: E402

RealClient = fc.FreeeClient
# API_TAG_IDS に登録済の事業所として扱う（作り物の値を表に足す＝タグ解決でGETが飛ばない）
COMPANY_ID = 1000007
fc.API_TAG_IDS[COMPANY_ID] = 5000107

_failures = []
_passes = []


def nfc(s: str) -> str:
    """ファイル名照合用の NFC 正規化（Dropbox配下は NFD 格納のため）"""
    return unicodedata.normalize("NFC", str(s))


def check(cond, label):
    if cond:
        _passes.append(label)
        print(f"  [OK] {label}")
    else:
        _failures.append(label)
        print(f"  [NG] {label}")


# ══════════════════════════════════════════════════════════
#  テスト用の偽クライアント（HTTPを一切行わない）
# ══════════════════════════════════════════════════════════
class FakeClient(RealClient):
    """post/get をスタブ化。ネットワークもトークン読込も行わない。"""

    def __init__(self, company_id: int):
        self.company_id = company_id
        self.posted = []          # (path, body) の記録
        self._next_id = 900000001

    def _request(self, *a, **kw):
        # 実APIが呼ばれたら即座に落とす（テストがHTTPしないことの物理担保）
        raise AssertionError("実APIが呼ばれた。テストでHTTPは厳禁")

    def get(self, path, query=None):
        if path.startswith("/api/1/companies/"):
            return {"company": {"display_name": "テスト事業所"}}
        return {}

    def post(self, path, body):
        self.posted.append((path, json.loads(json.dumps(body))))  # deep copy で記録
        oid = self._next_id
        self._next_id += 1
        key = ("deal" if path.endswith("/deals")
               else "manual_journal" if path.endswith("/manual_journals")
               else "wallet_txn" if path.endswith("/wallet_txns") else "transfer")
        obj = {"id": oid,
               "issue_date": body.get("issue_date") or body.get("date")}
        if key == "deal":
            obj["ref_number"] = body.get("ref_number")
            obj["amount"] = sum((d.get("amount") or 0) for d in body.get("details", []))
        return {key: obj}


_created = {}


class CapturingClient(FakeClient):
    """CLI が内部生成したインスタンスをテストから覗くためのラッパ"""

    def __init__(self, company_id: int):
        super().__init__(company_id)
        _created["last"] = self


def make_deal_item(day, amount, ref_number=None, desc=None):
    it = {
        "issue_date": f"2026-07-{day:02d}",
        "type": "expense",
        "details": [{"account_item_id": 100, "tax_code": 21, "amount": amount}],
    }
    if ref_number is not None:
        it["ref_number"] = ref_number
    if desc is not None:
        it["details"][0]["description"] = desc
    return it


def make_journal_item(day, amount, desc_debit=None, desc_credit=None):
    d = {"entry_side": "debit", "account_item_id": 100, "tax_code": 21, "amount": amount}
    c = {"entry_side": "credit", "account_item_id": 200, "tax_code": 21, "amount": amount}
    if desc_debit is not None:
        d["description"] = desc_debit
    if desc_credit is not None:
        c["description"] = desc_credit
    return {"issue_date": f"2026-07-{day:02d}", "details": [d, c]}


def write_job(tmp: Path, name: str, job: dict) -> str:
    p = tmp / name
    p.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(p)


def run_cli(job_path, confirm=None, lot_id=None):
    """本物のCLIパーサを通して _cli_run を実行し (rc, stdout) を返す。"""
    argv = ["run", job_path]
    if confirm:
        argv += ["--confirm", confirm]
    if lot_id:
        argv += ["--lot-id", lot_id]
    ns = fc._build_cli().parse_args(argv)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ns.func(ns)
    return rc, buf.getvalue()


def read_sidecar(job_path):
    return json.loads(Path(job_path + ".approved").read_text(encoding="utf-8"))


def audit_lot_rows(audit_dir: Path):
    """監査ログから event=bulk_lot の行を集める（ファイル名は NFC 正規化して照合）"""
    rows = []
    if not audit_dir.exists():
        return rows
    for f in sorted(audit_dir.iterdir()):
        name = nfc(f.name)
        if not (name.startswith("audit_") and name.endswith(".jsonl")):
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("event") == "bulk_lot":
                rows.append(r)
    return rows


LOT_RE = re.compile(r"L\d{8}-[0-9a-f]{8}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="lotid_test_"))
    audit_dir = tmp / "logs"
    fc.AUDIT_LOG_DIR = audit_dir       # 本番 logs/ を汚さない
    fc.FreeeClient = CapturingClient   # CLI 生成のクライアントを偽物に差し替え

    today = datetime.now().strftime("%Y%m%d")

    # ── 1. dry_run でロットIDが表示される ─────────────────
    print("\n[1] dry_run でロットIDが表示される")
    job = {"op": "bulk_create_deals", "company_id": COMPANY_ID, "note": "テスト",
           "items": [make_deal_item(1, 1000), make_deal_item(2, 2000)]}
    jp = write_job(tmp, "job_t1.json", job)
    rc, out = run_cli(jp)
    m = LOT_RE.search(out)
    check(rc == 0, "dry_run の戻り値 rc=0")
    check(m is not None, "出力にロットID形式 L{YYYYMMDD}-{nonce} が現れる")
    check(bool(m) and m.group(0).startswith(f"L{today}-"), f"日付部が本日 {today}")
    check("ロットID:" in out, "ロットID の見出しが確認表に載る")
    check(_created["last"].posted == [], "dry_run では1件もPOSTしない")

    # ── 2. dry_run から本実行へ同じロットID（sidecar経由） ─
    print("\n[2] dry_run から本実行へ同じロットIDが引き継がれる")
    side = read_sidecar(jp)
    dry_lot = m.group(0)
    check(side.get("lot_id") == dry_lot, "sidecar に dry_run と同一の lot_id が保存される")
    rc2, out2 = run_cli(jp, confirm=side["nonce"])
    posted = _created["last"].posted
    check(rc2 == 0, "本実行の戻り値 rc=0")
    check(len(posted) == 2, f"2件POSTされた（実際 {len(posted)}）")
    check(all(b.get("ref_number") == dry_lot for _, b in posted),
          "全dealの ref_number が dry_run 表示のロットIDと一致")
    check(dry_lot in out2, "本実行の出力にも同一のロットIDが出る")
    check(f"L{today}-{side['nonce']}" == dry_lot,
          "ロットIDは nonce 由来（新しい採番機構を作っていない）")

    # ── 3. ref_number 指定済み item は上書きされない ───────
    print("\n[3] ref_number 指定済み item が上書きされない")
    job = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
           "items": [make_deal_item(3, 3000, ref_number="ユーザー指定-001"),
                     make_deal_item(4, 4000),
                     make_deal_item(5, 5000, ref_number="")]}  # 空文字は未指定扱い
    jp3 = write_job(tmp, "job_t3.json", job)
    run_cli(jp3)
    s3 = read_sidecar(jp3)
    run_cli(jp3, confirm=s3["nonce"])
    refs = [b.get("ref_number") for _, b in _created["last"].posted]
    check(refs[0] == "ユーザー指定-001", "既存 ref_number を保持（上書きしない）")
    check(refs[1] == s3["lot_id"], "未指定 item にはロットIDが付く")
    check(refs[2] == s3["lot_id"], "空文字 ref_number は未指定扱いでロットIDが付く")

    # ── 4. MJ のロットIDは管理番号 ref_number へ（2026-10-27 仕様変更） ────
    # 旧仕様は「MJ に ref_number が無い」前提で details[].description 末尾に [lot_id] を
    # 追記していたが、MJ にも 2026-07-03 から ref_number（maxLength 20）があると判明。
    # deal と同じく ref_number に載せ、備考には追記しない（過去ロットは find_lot が備考で拾う）
    print("\n[4] MJ のロットIDは ref_number へ（備考は無改変）")
    job = {"op": "bulk_create_journals", "company_id": COMPANY_ID,
           "items": [make_journal_item(
               30, 6000, desc_debit="R7期末 未払消費税計上 未払消費税等", desc_credit=None)]}
    jp4 = write_job(tmp, "job_t4.json", job)
    run_cli(jp4)
    s4 = read_sidecar(jp4)
    run_cli(jp4, confirm=s4["nonce"])
    mj_body = _created["last"].posted[0][1]
    d0, d1 = mj_body["details"][0], mj_body["details"][1]
    lot4 = s4["lot_id"]
    check(mj_body.get("ref_number") == lot4, "MJ も ref_number にロットID（dry_run と同一ID）")
    check(d0["description"] == "R7期末 未払消費税計上 未払消費税等",
          "既存説明はそのまま（[lot_id] を追記しない）")
    check("description" not in d1, "説明なしの明細に備考を作らない")
    kept = FakeClient._apply_lot_id(
        {"ref_number": "決算-01", "details": [{}]}, "journal", lot4)
    check(kept["ref_number"] == "決算-01", "MJ の既存 ref_number は上書きしない")
    orig = json.loads(Path(jp4).read_text(encoding="utf-8"))
    check("ref_number" not in orig["items"][0],
          "job.json 側の items は書き換わらない（非破壊）")

    # ── 5. 監査ログの bulk_lot 行が1件だけ ────────────────
    print("\n[5] 監査ログの bulk_lot 行がロット単位で1件だけ")
    shutil.rmtree(audit_dir, ignore_errors=True)
    job = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
           "items": [make_deal_item(6, 6000), make_deal_item(7, 7000),
                     make_deal_item(8, 8000)]}
    jp5 = write_job(tmp, "job_t5.json", job)
    run_cli(jp5)
    s5 = read_sidecar(jp5)
    run_cli(jp5, confirm=s5["nonce"])
    rows = audit_lot_rows(audit_dir)
    check(len(rows) == 1, f"bulk_lot 行は1件（実際 {len(rows)}件）")
    if rows:
        r = rows[0]
        check(r["lot_id"] == s5["lot_id"], "bulk_lot.lot_id が sidecar と一致")
        check(r["count"] == 3 and len(r["ids"]) == 3, "count と ids がともに3件")
        check(all(isinstance(i, int) for i in r["ids"]), "ids は作成された整数IDの配列")
        check(r["total_amount"] == 21000, f"total_amount は21,000（実際 {r['total_amount']}）")
        check(r["company_id"] == COMPANY_ID and r["kind"] == "deal",
              "company_id と kind が正しい")
        check(r["job"] == jp5, "job にジョブJSONのパスが残る")
    shutil.rmtree(audit_dir, ignore_errors=True)
    run_cli(write_job(tmp, "job_t5b.json", job))
    check(len(audit_lot_rows(audit_dir)) == 0, "dry_run では bulk_lot を書かない")

    shutil.rmtree(audit_dir, ignore_errors=True)
    job = {"op": "bulk_create_journals", "company_id": COMPANY_ID,
           "items": [make_journal_item(20, 5000), make_journal_item(21, 3000)]}
    jp5c = write_job(tmp, "job_t5c.json", job)
    run_cli(jp5c)
    s5c = read_sidecar(jp5c)
    run_cli(jp5c, confirm=s5c["nonce"])
    rows = audit_lot_rows(audit_dir)
    check(len(rows) == 1 and rows[0]["kind"] == "journal", "MJ でも bulk_lot は1件")
    check(bool(rows) and rows[0]["total_amount"] == 8000,
          "MJ の total_amount は借方合計8,000（貸借の二重計上なし）")

    # ── 6. 後方互換 ───────────────────────────────────────
    print("\n[6] 後方互換（lot_id 未指定の既存 job.json）")
    bak = SCRIPTS_DIR / "tmp" / "freee_client_bak_20260729.py"
    # 改修前の freee_client.py の控え（公開版リポジトリには含めていない）。無ければ比較の1件だけ飛ばす
    old = None
    if bak.is_file():
        spec = importlib.util.spec_from_file_location("freee_client_bak", bak)
        old = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(old)
    else:
        print(f"  SKIP 改修前との指紋比較（控え {bak.name} が無い）")
    sample_jobs = [
        {"op": "bulk_create_deals", "company_id": COMPANY_ID,
         "items": [make_deal_item(1, 1000)], "note": "メモ"},
        {"op": "shift_issue_date", "company_id": COMPANY_ID,
         "date_rule": {"kind": "fixed", "date": "2026-03-31"},
         "client_filter": [{"field": "partner_id", "op": "eq", "value": 1}]},
        {"op": "bulk_create_masters", "company_id": COMPANY_ID, "kind": "items",
         "items": [{"name": "テスト品目"}]},
    ]
    # 【2026-07-31 仕様変更】旧: 「既存 job の指紋が改修前(freee_client_bak_20260729)と完全一致」
    #   を検証していたが、_payload_fingerprint の core に
    #   ids / keep_detail_ids / allow_bank_payments / skip_existing / stop_on_error / verify_get
    #   を追加したため、**全ジョブの指紋が改修前と変わるのが正**（既存 sidecar は無効化され再
    #   dry_run が必要になる。これは意図した破壊的変更）。
    #   理由: ids が core に無く、delete系ジョブは dry_run 後に ids を差し替えても指紋が一致して
    #   --confirm が通る穴があった（確認表に出した対象と別のIDを削除できた）。実行フラグも同様に
    #   後付けで挙動を変えられた（allow_bank_payments を承認後に付けてブロック解除、等）。
    #   → 「改修前と一致」ではなく「意図した差分だけが出ている」ことを検証する形に置換する。
    if old is not None:
        diff = [j for j in sample_jobs
                if fc._payload_fingerprint(j) != old._payload_fingerprint(j)]
        check(len(diff) == len(sample_jobs),
              "指紋は改修前と変わる（ids・実行フラグを core に追加した仕様変更・要再dry_run）")
    # 指紋の安定性（同一 job なら何度計算しても同じ）と、付帯情報での不変は維持されている
    check(all(fc._payload_fingerprint(j) == fc._payload_fingerprint(dict(j))
              for j in sample_jobs), "同一 job の指紋は安定（再現性）")
    check(fc._payload_fingerprint({**sample_jobs[1], "note": "別メモ"})
          == fc._payload_fingerprint(sample_jobs[1]),
          "note の変更では指紋は変わらない（付帯情報は core 外のまま）")
    j = dict(sample_jobs[0])
    fp_before = fc._payload_fingerprint(j)
    j["lot_id"] = "L20260101-deadbeef"
    check(fc._payload_fingerprint(j) == fp_before,
          "lot_id を足しても指紋は不変（確認ゲートの誤発火なし）")
    # 新規に塞いだ穴の回帰（詳細ケースは tests/test_bulk_update_deals.py）
    del_job = {"op": "bulk_delete_deals", "company_id": COMPANY_ID, "ids": [1, 2, 3]}
    check(fc._payload_fingerprint(del_job)
          != fc._payload_fingerprint({**del_job, "ids": [4, 5, 6]}),
          "ids を差し替えると指紋不一致（dry_run後のすり替えを塞ぐ）")
    check(fc._payload_fingerprint(sample_jobs[0])
          != fc._payload_fingerprint({**sample_jobs[0], "allow_bank_payments": True}),
          "allow_bank_payments の後付けで指紋不一致")

    job = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
           "items": [make_deal_item(9, 9000)]}
    jp6 = write_job(tmp, "job_t6.json", job)
    run_cli(jp6)
    sp = Path(jp6 + ".approved")
    meta = json.loads(sp.read_text(encoding="utf-8"))
    nonce6 = meta["nonce"]
    del meta["lot_id"]  # 改修前に作られた sidecar を再現
    sp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    rc6, out6 = run_cli(jp6, confirm=nonce6)
    check(rc6 == 0, "旧 sidecar（lot_id キー無し）でも本実行が通る")
    check(bool(_created["last"].posted)
          and "ref_number" not in _created["last"].posted[0][1],
          "旧 sidecar では ref_number を付けない（従来どおりの挙動）")

    c = FakeClient(COMPANY_ID)
    buf = io.StringIO()
    with redirect_stdout(buf):
        res = c.bulk_create_deals([make_deal_item(10, 1000)], dry_run=False)
    check(res[0]["success"] is True, "ライブラリ直呼び bulk_create_deals（lot_id未指定）が動く")
    check("ref_number" not in c.posted[0][1], "lot_id 未指定なら ref_number は付かない")
    check("ロットID" not in buf.getvalue(), "lot_id 未指定ならロットID表示も出ない")

    job = {"op": "bulk_create_wallet_txns", "company_id": COMPANY_ID,
           "items": [{"date": "2026-07-01", "walletable_id": 1,
                      "walletable_type": "wallet", "amount": 100, "entry_side": "income"}]}
    jp6d = write_job(tmp, "job_t6d.json", job)
    rc, out = run_cli(jp6d)
    check("ロットID" not in out, "wallet_txns ではロットIDを採番も表示もしない（対象外）")
    check(read_sidecar(jp6d).get("lot_id") is None, "wallet_txns の sidecar は lot_id=None")

    # ── 7. 確認ゲートが壊れていない ────────────────────────
    print("\n[7] 確認ゲート（dry_run → nonce → --confirm）の健全性")
    job = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
           "items": [make_deal_item(11, 1100)]}
    jp7 = write_job(tmp, "job_t7.json", job)

    Path(jp7 + ".approved").unlink(missing_ok=True)
    rc, _ = run_cli(jp7, confirm="deadbeef")
    check(rc == 2, "sidecar 無しの --confirm を拒否（rc=2）")

    run_cli(jp7)
    s7 = read_sidecar(jp7)
    rc, _ = run_cli(jp7, confirm="00000000")
    check(rc == 2, "nonce 不一致を拒否（rc=2）")
    check(_created["last"].posted == [], "nonce 不一致では1件もPOSTしない")

    job["items"][0]["details"][0]["amount"] = 9999
    write_job(tmp, "job_t7.json", job)
    rc, _ = run_cli(jp7, confirm=s7["nonce"])
    check(rc == 2, "dry_run 後に job を変更したら指紋不一致で拒否（rc=2）")
    check(not Path(jp7 + ".approved").exists(), "指紋不一致で sidecar を破棄する")

    run_cli(jp7)
    s7b = read_sidecar(jp7)
    rc, _ = run_cli(jp7, confirm=s7b["nonce"])
    check(rc == 0, "正しい nonce なら本実行が通る")
    check(not Path(jp7 + ".approved").exists(), "本実行後に sidecar を削除（使い捨て）")

    badjob = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
              "items": [{"type": "expense",
                         "details": [{"account_item_id": 1, "tax_code": 21, "amount": 1}]}]}
    jp7e = write_job(tmp, "job_t7e.json", badjob)
    rc, _ = run_cli(jp7e)
    check(rc != 0, "バリデーションNGの dry_run は rc!=0")
    check(not Path(jp7e + ".approved").exists(), "dry_run 失敗時は sidecar を作らない")

    job = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
           "items": [make_deal_item(12, 1200)]}
    jp7f = write_job(tmp, "job_t7f.json", job)
    run_cli(jp7f)
    s7f = read_sidecar(jp7f)
    rc, _ = run_cli(jp7f, confirm=s7f["nonce"], lot_id="L20990101-cafebabe")
    check(rc == 2, "承認時と異なる --lot-id での本実行を中止（rc=2）")
    check(_created["last"].posted == [], "中止時は1件もPOSTしない")
    rc, _ = run_cli(jp7f, confirm=s7f["nonce"], lot_id=s7f["lot_id"])
    check(rc == 0, "承認時と同一の --lot-id なら本実行できる")

    job = {"op": "bulk_create_deals", "company_id": COMPANY_ID,
           "items": [make_deal_item(13, 1300)]}
    jp7g = write_job(tmp, "job_t7g.json", job)
    rc, out = run_cli(jp7g, lot_id="L20260729-11112222")
    check("L20260729-11112222" in out, "--lot-id の明示指定が dry_run に反映される")
    s7g = read_sidecar(jp7g)
    run_cli(jp7g, confirm=s7g["nonce"])
    check(_created["last"].posted[0][1]["ref_number"] == "L20260729-11112222",
          "明示したロットIDで登録される")

    # ── まとめ ────────────────────────────────────────────
    shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + "=" * 56)
    print(f" 合格 {len(_passes)} / 失敗 {len(_failures)}")
    if _failures:
        for f in _failures:
            print(f"   [NG] {f}")
        return 1
    print(" 全項目パス（実APIへの POST/PUT/DELETE は0件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
