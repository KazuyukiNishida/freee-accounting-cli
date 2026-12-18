# -*- coding: utf-8 -*-
"""③get_all（自動ページング）・④dry_runの借方貸方表示・⑤マスタ類似名ガード のオフラインテスト

3件の改修の検証:
  ③ 一覧の自動ページング        … FreeeClient.get_all()
  ④ 負値明細の貸借表示          … _bulk_create dry_run の貸借合計
  ⑤ 取引先などの類似名の警告    … bulk_create_masters の包含関係ガード

freee API へは一切通信しない。FreeeClient は __new__ で生成し（__init__ は
トークン読込＝ファイルI/O・リフレッシュを伴うので通さない）、get / post /
_fetch_all_masters をインスタンス属性で差し替える（関数属性はクラスの関数より
優先されるためモックとして機能する）。api_tag_id は property でクラス側の
_TAG_CACHE を見るので、キャッシュに種を入れてタグ解決GETを封じる。

実行: python3 tests/test_paging_and_masters.py
"""
import io
import os
import sys
import contextlib

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, _SCRIPTS)

import freee_client as fc  # noqa: E402
from freee_client import FreeeClient  # noqa: E402

COMPANY_ID = 99999999  # API_TAG_IDS に無いダミー（キャッシュ種で解決させる）
FreeeClient._TAG_CACHE[COMPANY_ID] = 777  # タグ解決GETを封じる

_n_ok = 0
_n_ng = 0
_ng_names = []


def check(name, cond, detail=""):
    global _n_ok, _n_ng
    if cond:
        _n_ok += 1
        print(f"  [PASS] {name}")
    else:
        _n_ng += 1
        _ng_names.append(name)
        print(f"  [FAIL] {name}" + (f"  … {detail}" if detail else ""))


def new_client():
    """ネットワーク・認証を通さない FreeeClient。post は呼ばれたら即失敗させる。"""
    c = FreeeClient.__new__(FreeeClient)
    c.company_id = COMPANY_ID

    def _no_post(*a, **kw):
        raise AssertionError("このテストで POST が呼ばれてはいけない（実通信禁止）")

    c.post = _no_post
    return c


# ════════════════════════════════════════════════════════════════════
print("=== ③ get_all: offset 自動ページング ===")
# ════════════════════════════════════════════════════════════════════

def paged_get(total_rows, key="wallet_txns", calls=None, page_cap=None):
    """全 total_rows 件を offset/limit で切り出して返すモック get。
    page_cap を渡すと「freee が limit を丸める」挙動（常に page_cap 件返す）を模す。
    行は都度生成する（total_rows を巨大にする安全弁テストでメモリを食わないため）。"""

    def _get(path, query=None):
        q = dict(query or {})
        if calls is not None:
            calls.append(q)
        off = int(q.get("offset", 0))
        lim = int(q.get("limit", 20))
        if page_cap is not None:
            lim = min(lim, page_cap)
        end = min(off + lim, total_rows)
        return {key: [{"id": n} for n in range(off, max(off, end))]}

    return _get


# (1) 250件 / limit=100 → 3リクエストで全件
calls = []
c = new_client()
c.get = paged_get(250, calls=calls)
rows = c.get_all("/api/1/wallet_txns", "wallet_txns", limit=100)
check("250件 limit=100 → 全250件を連結", len(rows) == 250, f"len={len(rows)}")
check("250件 → offset 0,100,200 の3回だけGET",
      [q["offset"] for q in calls] == [0, 100, 200], f"calls={[q['offset'] for q in calls]}")
check("行の中身が落ちていない（先頭/末尾のid）",
      rows[0]["id"] == 0 and rows[-1]["id"] == 249)

# (2) 境界: ちょうど limit の倍数（単発GETだと「ここで終わり」と誤判定する型）
calls = []
c = new_client()
c.get = paged_get(200, calls=calls)
rows = c.get_all("/api/1/wallet_txns", "wallet_txns", limit=100)
check("200件(limitの倍数) → 空ページを1回踏んで全200件",
      len(rows) == 200 and [q["offset"] for q in calls] == [0, 100, 200],
      f"len={len(rows)} calls={[q['offset'] for q in calls]}")

# (2b) 100件ちょうど = 実害の型（単発GETなら「100件で全部」と誤読する）
c = new_client()
c.get = paged_get(101, calls=None)
rows = c.get_all("/api/1/wallet_txns", "wallet_txns", limit=100)
check("101件 → 2ページ目の1件を取りこぼさない（truncate罠の本体）", len(rows) == 101,
      f"len={len(rows)}")

# (3) 0件
calls = []
c = new_client()
c.get = paged_get(0, calls=calls)
rows = c.get_all("/api/1/wallet_txns", "wallet_txns", limit=100)
check("0件 → [] を返しGETは1回だけ", rows == [] and len(calls) == 1, f"calls={len(calls)}")

# (4) 絞込パラメータが全ページに引き継がれる／offset は開始位置になる
calls = []
c = new_client()
c.get = paged_get(250, calls=calls)
rows = c.get_all("/api/1/wallet_txns", "wallet_txns",
                 params={"walletable_type": "bank_account", "walletable_id": 7000004,
                         "start_date": "2026-03-01"}, limit=100)
check("params が全ページに引き継がれる",
      all(q.get("walletable_id") == 7000004 and q.get("start_date") == "2026-03-01"
          for q in calls) and len(calls) == 3, f"calls={calls}")
calls = []
c = new_client()
c.get = paged_get(250, calls=calls)
rows = c.get_all("/api/1/wallet_txns", "wallet_txns", params={"offset": 100}, limit=100)
check("params の offset は開始位置として使われる",
      [q["offset"] for q in calls] == [100, 200] and len(rows) == 150,
      f"calls={[q['offset'] for q in calls]} len={len(rows)}")

# (5) params に limit を入れたら ValueError（引数との二重指定を黙って飲まない）
c = new_client()
c.get = paged_get(10)
try:
    c.get_all("/api/1/wallet_txns", "wallet_txns", params={"limit": 50})
    check("params の limit は ValueError", False, "例外が出なかった")
except ValueError as e:
    check("params の limit は ValueError", "limit" in str(e))

# (6) limit の型・範囲ガード
for bad in (0, -1, "100", 1.5, True, None):
    c = new_client()
    c.get = paged_get(10)
    try:
        c.get_all("/api/1/wallet_txns", "wallet_txns", limit=bad)
        check(f"limit={bad!r} は ValueError", False, "例外が出なかった")
    except ValueError:
        check(f"limit={bad!r} は ValueError", True)

# (7) key 名を間違えて list 以外が返るケースを黙って [] にしない
c = new_client()
c.get = lambda path, query=None: {"wallet_txn": {"id": 1}}
try:
    c.get_all("/api/1/wallet_txns", "wallet_txn", limit=100)
    check("key が list でない → ValueError", False, "例外が出なかった")
except ValueError as e:
    check("key が list でない → ValueError", "list" in str(e))

# (8) 安全弁: 常に満ページを返す壊れた応答でも offset>50000 で打切り（無限ループ防止）
calls = []
c = new_client()
c.get = paged_get(10 ** 9, calls=calls, page_cap=10000)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rows = c.get_all("/api/1/wallet_txns", "wallet_txns", limit=10000)
out = buf.getvalue()
check("安全弁: offset>50000 で打切り（6リクエストで停止）",
      [q["offset"] for q in calls] == [0, 10000, 20000, 30000, 40000, 50000],
      f"calls={[q['offset'] for q in calls]}")
check("安全弁: 打切り時に警告を出す（サイレント欠落にしない）",
      "打切り" in out and "50000" in out, f"out={out!r}")
check("安全弁: 打切りまでに取得した分は返す", len(rows) == 60000, f"len={len(rows)}")

# (9) 罠の出所がドキュメントされている（次の人が理由を辿れる）
doc = FreeeClient.get_all.__doc__ or ""
check("get_all docstring に truncation罠の由来（limit=100 / サイレントに落とす / 実害）",
      "limit=100" in doc and "サイレント" in doc and "2度誤判定" in doc)
check("get() docstring が get_all へ誘導している（単発GETの len==limit 裁定）",
      "get_all" in (FreeeClient.get.__doc__ or ""))


# ════════════════════════════════════════════════════════════════════
print("=== ④ dry_run: deal の借方/貸方/差引 表示 ===")
# ════════════════════════════════════════════════════════════════════

def dry_run(kind, items, **kw):
    """_bulk_create を dry_run で回して標準出力を返す（POSTは封じてある）。"""
    path, resp_key = {
        "deal": ("/api/1/deals", "deal"),
        "journal": ("/api/1/manual_journals", "manual_journal"),
        "wallet_txn": ("/api/1/wallet_txns", "wallet_txn"),
        "transfer": ("/api/1/transfers", "transfer"),
    }[kind]
    c = new_client()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = c._bulk_create(items, path, kind, resp_key, dry_run=True, **kw)
    return buf.getvalue(), res


# 実例と同じ形（借方・貸方とも数千万円の複合仕訳。金額は作り物）
mixed_deal = {
    "type": "expense", "issue_date": "2026-07-01", "amount": 30000000,
    "details": [
        {"account_item_id": 1, "tax_code": 138, "amount": 41234567},
        {"account_item_id": 2, "tax_code": 138, "amount": -11234567},
    ],
}
out, res = dry_run("deal", [mixed_deal])
check("deal: 1行目の amount 表示は従来どおり",
      "DRY-RUN deal 2026-07-01 amount=30,000,000" in out, f"out={out!r}")
check("deal: 2行目に 借方/貸方/差引/明細数（実例と一致）",
      "借方 41,234,567 / 貸方 11,234,567 / 差引 30,000,000 （2明細）" in out, f"out={out!r}")
check("deal: dry_run の戻り値は従来どおり", res[0].get("dry_run") is True and
      res[0].get("success") is None)

# 全行借方（貸方ゼロ）
out, _ = dry_run("deal", [{"type": "expense", "issue_date": "2026-07-01", "amount": 300,
                           "details": [{"account_item_id": 1, "tax_code": 21, "amount": 100},
                                       {"account_item_id": 2, "tax_code": 21, "amount": 200}]}])
check("deal: 全行正値 → 貸方0・差引=借方",
      "借方 300 / 貸方 0 / 差引 300 （2明細）" in out, f"out={out!r}")

# 貸方のほうが大きい（差引が負）
out, _ = dry_run("deal", [{"type": "expense", "issue_date": "2026-07-01", "amount": -500,
                           "details": [{"account_item_id": 1, "tax_code": 21, "amount": 100},
                                       {"account_item_id": 2, "tax_code": 21, "amount": -600}]}])
check("deal: 差引が負のときも符号付きで出る",
      "借方 100 / 貸方 600 / 差引 -500 （2明細）" in out, f"out={out!r}")

# body.amount 欠落（details 合計から算出）でも貸借は正しい
out, _ = dry_run("deal", [{"type": "expense", "issue_date": "2026-07-01",
                           "details": [{"account_item_id": 1, "tax_code": 21, "amount": 1000},
                                       {"account_item_id": 2, "tax_code": 21, "amount": -400}]}])
check("deal: body.amount 欠落でも 借方/貸方/差引 が出る",
      "amount=600" in out and "借方 1,000 / 貸方 400 / 差引 600 （2明細）" in out, f"out={out!r}")

# amount が None/文字列/bool でも落ちない（確認表が出ないほうが事故）
out, _ = dry_run("deal", [{"type": "expense", "issue_date": "2026-07-01", "amount": 100,
                           "details": [{"account_item_id": 1, "tax_code": 21, "amount": 100},
                                       {"account_item_id": 2, "tax_code": 21, "amount": None},
                                       {"account_item_id": 3, "tax_code": 21, "amount": True}]}])
check("deal: amount が None/bool でも落ちず 0 扱い",
      "借方 100 / 貸方 0 / 差引 100 （3明細）" in out, f"out={out!r}")

# 複数件でも各itemごとに出る
out, _ = dry_run("deal", [mixed_deal, mixed_deal])
check("deal: 複数itemなら各行の下に出る", out.count("借方 41,234,567 / 貸方") == 2, f"out={out!r}")

# ── 他 kind への非影響 ──
out, _ = dry_run("journal", [{"issue_date": "2026-07-01", "details": [
    {"entry_side": "debit", "account_item_id": 1, "tax_code": 21, "amount": 1000},
    {"entry_side": "credit", "account_item_id": 2, "tax_code": 21, "amount": 1000}]}])
check("journal: 従来表示のまま（貸借合計行を足していない）",
      "DRY-RUN journal 2026-07-01 amount=2,000" in out and "差引" not in out, f"out={out!r}")

out, _ = dry_run("transfer", [{"date": "2026-06-22", "amount": 200000,
                               "from_walletable_type": "wallet", "from_walletable_id": 1234,
                               "to_walletable_type": "wallet", "to_walletable_id": 5678}])
check("transfer: 口座の向き表示が壊れていない",
      "DRY-RUN transfer 2026-06-22 amount=200,000 wallet:1234 → wallet:5678" in out
      and "差引" not in out, f"out={out!r}")

out, _ = dry_run("wallet_txn", [{"date": "2026-06-22", "amount": 5000, "entry_side": "income",
                                 "walletable_id": 1, "walletable_type": "wallet"}])
check("wallet_txn: 従来表示のまま",
      "DRY-RUN wallet_txn 2026-06-22 amount=5,000" in out and "差引" not in out, f"out={out!r}")

# ── 警告文の言い換え（検知条件は不変） ──
c = new_client()
errs = c.validate_before_post(
    {"type": "expense", "issue_date": "2026-07-01",
     "details": [{"account_item_id": 1, "entry_side": "credit", "amount": 100}]}, kind="deal")
check("expense×credit: 検知は継続（既存substringを維持）",
      any("expense deal で entry_side='credit' は無視されます" in e for e in errs), f"{errs}")
check("expense×credit: 文言に『貸借は amount の符号』の趣旨が入った",
      any("entry_side を使わず" in e and "借方=正・貸方=負" in e for e in errs), f"{errs}")
errs = c.validate_before_post(
    {"type": "income", "issue_date": "2026-07-01",
     "details": [{"account_item_id": 1, "entry_side": "debit", "amount": 100}]}, kind="deal")
check("income×debit: 検知は継続（既存substringを維持）",
      any("income deal で entry_side='debit' は無視されます" in e for e in errs), f"{errs}")
check("income×debit: 文言に『貸借は amount の符号』の趣旨が入った",
      any("entry_side を使わず" in e and "借方=正・貸方=負" in e for e in errs), f"{errs}")
errs = c.validate_before_post(
    {"type": "income", "issue_date": "2026-07-01",
     "details": [{"account_item_id": 1, "entry_side": "credit", "amount": 100}]}, kind="deal")
check("income×credit(正規の売上) → 誤検出しない（検知条件は不変）", errs == [], f"{errs}")


# ════════════════════════════════════════════════════════════════════
print("=== ⑤ bulk_create_masters: 類似名（包含関係）ガード ===")
# ════════════════════════════════════════════════════════════════════

def masters(kind, items, existing, **kw):
    """bulk_create_masters を既存マスタ差し替えで実行し (出力, 結果, POST試行) を返す。"""
    c = FreeeClient.__new__(FreeeClient)
    c.company_id = COMPANY_ID
    posted = []
    c._fetch_all_masters = lambda k, p, lk: list(existing)

    def _post(path, body, query=None):
        posted.append(body)
        return {kind[:-1] if kind.endswith("s") else kind: {"id": 900 + len(posted)}}

    c.post = _post
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = c.bulk_create_masters(kind, items, **kw)
    return buf.getvalue(), res, posted


YUTARO = [{"id": 111, "name": "花太郎"}]

# (1) 実例: 既存「花太郎」がある状態で「山田花太郎」を作ろうとする
out, res, posted = masters("partners", [{"name": "山田花太郎"}], YUTARO)
check("partners: 新規⊃既存（山田花太郎 vs 花太郎）→ 作成せずエラー",
      posted == [] and res[0]["success"] is False, f"res={res} posted={posted}")
check("partners: 既存候補の id・name を提示",
      "id=111" in out and "花太郎" in out, f"out={out!r}")
check("partners: 解除方法（force_create）を案内", "force_create" in out, f"out={out!r}")
check("partners: results に similar 候補を載せる",
      res[0].get("similar") == [{"id": 111, "name": "花太郎"}], f"res={res}")
check("partners: サマリは ✓0 ✗1", "✓0 ✗1" in out, f"out={out!r}")

# (2) 逆包含（既存が長い）
out, res, posted = masters("partners", [{"name": "花太郎"}],
                           [{"id": 222, "name": "山田花太郎"}])
check("partners: 既存⊃新規（花太郎 vs 山田花太郎）→ 作成せずエラー",
      posted == [] and res[0]["success"] is False and "id=222" in out, f"out={out!r}")

# (3) dry_run でも止まる（確認表の段階で気づける＝承認前に潰す）
out, res, posted = masters("partners", [{"name": "山田花太郎"}], YUTARO, dry_run=True)
check("partners: dry_run でも類似名で止まる",
      res[0]["success"] is False and "DRY-RUN" not in out, f"out={out!r}")

# (4) 完全一致は従来どおり skip（エラーにしない）
out, res, posted = masters("partners", [{"name": "花太郎"}], YUTARO)
check("partners: 完全一致は skip（エラーではない）",
      res[0].get("skipped") is True and res[0]["success"] is None and posted == []
      and "スキップ(既存)" in out, f"out={out!r}")

# (4b) 完全一致 + skip_existing=False は従来どおり作成できる（類似名ガードは同名を対象外）
out, res, posted = masters("partners", [{"name": "花太郎"}], YUTARO, skip_existing=False)
check("partners: 完全一致×skip_existing=False は作成（同名は包含判定の対象外）",
      len(posted) == 1 and res[0]["success"] is True, f"res={res}")

# (5) 2文字未満は比較対象外（1文字が何にでも当たる誤検知を避ける）
out, res, posted = masters("partners", [{"name": "山田花太郎"}], [{"id": 333, "name": "田"}])
check("partners: 既存が1文字 → 包含判定の対象外（作成される）",
      len(posted) == 1 and res[0]["success"] is True, f"res={res} out={out!r}")
out, res, posted = masters("partners", [{"name": "田"}], [{"id": 334, "name": "山田"}])
check("partners: 新規が1文字 → 包含判定の対象外（作成される）",
      len(posted) == 1 and res[0]["success"] is True, f"res={res}")
out, res, posted = masters("partners", [{"name": "山田"}], [{"id": 335, "name": "山田商店"}])
check("partners: 2文字なら検知する（境界値）",
      posted == [] and res[0]["success"] is False, f"res={res}")

# (6) force_create で通過（意図的に別マスタを作る場合）
out, res, posted = masters("partners", [{"name": "山田花太郎"}], YUTARO, force_create=True)
check("partners: force_create=True で作成できる",
      len(posted) == 1 and res[0]["success"] is True and "類似名" not in out, f"out={out!r}")

# (7) items も対象
out, res, posted = masters("items", [{"name": "医薬品仕入"}], [{"id": 444, "name": "医薬品"}])
check("items: 対象kind（包含関係で止まる）",
      posted == [] and res[0]["success"] is False and "id=444" in out, f"out={out!r}")

# (8) tags / sections は対象外（短い共通語の誤検知過多を避ける裁定）
out, res, posted = masters("tags", [{"name": "API登録2"}], [{"id": 555, "name": "API登録"}])
check("tags: 対象外（包含でも作成される）",
      len(posted) == 1 and res[0]["success"] is True, f"res={res} out={out!r}")
out, res, posted = masters("sections", [{"name": "本店営業部"}], [{"id": 556, "name": "本店"}])
check("sections: 対象外（包含でも作成される）",
      len(posted) == 1 and res[0]["success"] is True, f"res={res}")

# (9) 候補が多いときは5件まで＋残数
many = [{"id": 600 + n, "name": f"花太郎{n}"} for n in range(8)]
out, res, posted = masters("partners", [{"name": "花太郎"}], many)
check("partners: 候補は5件まで提示し残数を出す",
      out.count("既存候補:") == 5 and "他 3件（計8件）" in out, f"out={out!r}")
check("partners: results.similar は全件持つ（提示は5件でも記録は省略しない）",
      len(res[0]["similar"]) == 8, f"res={res}")

# (10) 複数itemのうち1件でも当たれば全件作らない（中途半端なマスタを残さない）
out, res, posted = masters("partners", [{"name": "佐藤太郎"}, {"name": "山田花太郎"}], YUTARO)
check("partners: 1件当たったら他のitemも作らない（全件停止）",
      posted == [] and len(res) == 1 and res[0]["index"] == 2, f"res={res}")

# (11) NFC 正規化後に判定される（NFD の「花太郎」でも当たる）
import unicodedata  # noqa: E402
nfd_new = unicodedata.normalize("NFD", "山田花太郎ガ")
out, res, posted = masters("partners", [{"name": nfd_new}],
                           [{"id": 777, "name": unicodedata.normalize("NFD", "花太郎ガ")}])
check("partners: NFD混入でも NFC正規化後に包含判定される",
      posted == [] and res[0]["success"] is False, f"res={res} out={out!r}")

# (12) 既存一覧の取得に失敗したら従来どおり素通り（GET失敗で作成不能にはしない）
c = FreeeClient.__new__(FreeeClient)
c.company_id = COMPANY_ID
posted = []


def _boom(k, p, lk):
    raise RuntimeError("GET失敗")


c._fetch_all_masters = _boom
c.post = lambda path, body, query=None: (posted.append(body) or {"partner": {"id": 901}})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    res = c.bulk_create_masters("partners", [{"name": "山田花太郎"}])
check("partners: 既存一覧GET失敗時は従来どおり作成（ガードはスキップ・警告のみ）",
      len(posted) == 1 and "取得に失敗" in buf.getvalue(), f"out={buf.getvalue()!r}")

# (13) 指紋: force_create が core に入っている（dry_run後の後付け解除を封鎖）
base = {"op": "bulk_create_masters", "company_id": COMPANY_ID, "kind": "partners",
        "items": [{"name": "山田花太郎"}]}
check("指紋: force_create で指紋が変わる",
      fc._payload_fingerprint(base) != fc._payload_fingerprint({**base, "force_create": True}))
check("指紋: force_create 以外の付帯情報では変わらない（note）",
      fc._payload_fingerprint(base) == fc._payload_fingerprint({**base, "note": "メモ"}))
check("指紋: 同一jobで安定",
      fc._payload_fingerprint(base) == fc._payload_fingerprint(dict(base)))

# (14) CLI からフラグが渡る（_exec_op の配線）
import inspect  # noqa: E402
src = inspect.getsource(fc._exec_op)
check("_exec_op が job の force_create を bulk_create_masters に渡している",
      'force_create=job.get("force_create", False)' in src)
check("bulk_create_masters のシグネチャに force_create がある",
      "force_create" in inspect.signature(FreeeClient.bulk_create_masters).parameters)


print()
print("=" * 60)
print(f"合計 {_n_ok + _n_ng}件 / PASS {_n_ok} / FAIL {_n_ng}")
for n in _ng_names:
    print(f"  ❌ {n}")
print("全項目パス（freee API への通信は0件）" if not _n_ng else "不合格あり")
sys.exit(1 if _n_ng else 0)
