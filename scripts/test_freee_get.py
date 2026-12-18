#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""freee_get.py（読取専用の道具）の検証。本番 freee は叩かない。

FreeeClient._request（親クラスの HTTP の口）を差し替え、送った要求を記録して確かめる:
  - company_id 必須・--query やパスの事業所ID の食い違いは送らない
  - GET だけ（POST/PUT/DELETE は作りとして送れない）
  - 一覧は既定で全件（offset を回す）・ページング無しは1回だけ
  - クエリ名・型・選択肢・日付を OpenAPI で確かめ、合わなければ送らない
  - 標準出力は結果だけ（クライアントの print は標準エラーへ）
実行: python3 test_freee_get.py（終了コード 0＝全合格）
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import urllib.error

# 検証対象は「このテストと同じフォルダの freee_get.py」（先頭に足す＝別の場所の同名を拾わない）
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import freee_get as fg  # noqa: E402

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


# ── 親クラスの HTTP の口を差し替える（ネットに出ない） ──
CALLS = []
HANDLER = {"fn": None}
_orig_request = fg.FreeeClient._request


def _stub_request(self, method, path, query=None, body=None, company_query=True):
    q = dict(query or {})
    if company_query:
        q.setdefault("company_id", self.company_id)     # 本物と同じく company_id を付ける
    CALLS.append({"method": method, "path": path, "query": q, "body": body})
    print("トークンをリフレッシュしました")              # 本物の print が標準出力を汚さないことを見る
    if HANDLER["fn"]:
        return HANDLER["fn"](method, path, q)
    return {}


fg.FreeeClient._request = _stub_request


def ro_client(cid=1):
    c = fg.ReadOnlyFreeeClient.__new__(fg.ReadOnlyFreeeClient)   # 設定・トークンを読まない
    c.company_id = cid
    return c


def run(argv, handler=None, cid=1):
    """freee_get.run を回し (rc, stdout, stderr) を返す"""
    CALLS.clear()
    HANDLER["fn"] = handler
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = fg.run(argv, client=ro_client(cid))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def pages(key, total, size=100):
    """offset に応じて total 件を size 件ずつ返す一覧の偽物"""
    def h(method, path, q):
        off = int(q.get("offset", 0))
        lim = int(q.get("limit", size))
        n = max(0, min(lim, total - off))
        return {key: [{"id": off + i + 1, "amount": 1} for i in range(n)]}
    return h


# ── 0. スキーマが無いとき（スキーマの有無に関係なく走る） ──
_spec_path, _load_spec = fg.SPEC_PATH, fg.load_spec
fg.SPEC_PATH = fg.Path(tempfile.mkdtemp()) / "no-such-api-schema.json"


def _no_schema(path=None):
    """スキーマが無い環境の load_spec（読もうとしたら FileNotFoundError）"""
    raise FileNotFoundError(str(path or fg.SPEC_PATH))


fg.load_spec = _no_schema
rc, out, err = run(["--company-id", "1", "/api/1/foo/bar", "--no-spec", "--query", "anything=1"],
                   handler=lambda m, p, q: {"foo": {"id": 1}})
chk("スキーマなし＋--no-spec: スキーマを読まずに1回だけ GET（rc=0）",
    rc == 0 and len(CALLS) == 1 and "届きません" not in err)
rc, out, err = run(["--company-id", "1", "/api/1/deals"], handler=pages("deals", 5))
chk("スキーマなし: rc=2・要求ゼロ・「スキーマが無い／README／freee には送っていない」と分かる文言",
    rc == 2 and not CALLS and not out and "スキーマが無い" in err and "README" in err
    and "送っていません" in err and "届きません" not in err)
fg.SPEC_PATH, fg.load_spec = _spec_path, _load_spec

# OpenAPI スキーマ（freee/freee-api-schema）は公開版には同梱していない。無ければ理由を出して残りを飛ばす
if not os.path.isfile(fg.SPEC_PATH):
    print()
    print(f"チェック件数: {_counts['ok'] + _counts['ng']}件 (OK {_counts['ok']} / NG {_counts['ng']})")
    print("SKIP（以降は未実行）: OpenAPI スキーマ reference/openapi/v2020_06_15/open-api-3/api-schema.json が無い。"
          "README の手順で置いてから実行してください")
    sys.exit(0 if ok_all else 1)

spec = fg.load_spec()

# ── 1. OpenAPI の読み ──
ep = fg.find_endpoint(spec, "/api/1/deals")
chk("deals: ページングあり・一覧キー deals・上限100",
    ep and ep["paged"] and ep["list_key"] == "deals" and ep["max_limit"] == 100)
ep = fg.find_endpoint(spec, "/api/1/deals/5")
chk("deals/5 → /api/1/deals/{id}・一覧ではない",
    ep and ep["template"] == "/api/1/deals/{id}" and not ep["paged"] and ep["list_key"] is None)
ep = fg.find_endpoint(spec, "/api/1/account_items")
chk("account_items: ページング無し・一覧キー account_items",
    ep and not ep["paged"] and ep["list_key"] == "account_items")
chk("trial_bs: 一覧キーなし（up_to_date_reasons を一覧と取り違えない）",
    fg.find_endpoint(spec, "/api/1/reports/trial_bs")["list_key"] is None)
chk("user_matchers: 一覧キー data／user_matchers/{id} は一覧キーなし",
    fg.find_endpoint(spec, "/api/1/user_matchers")["list_key"] == "data"
    and fg.find_endpoint(spec, "/api/1/user_matchers/9")["list_key"] is None)
chk("文字どおりのパスを {id} より優先（expense_applications/form）",
    fg.find_endpoint(spec, "/api/1/expense_applications/form")["template"] == "/api/1/expense_applications/form")
chk("OpenAPI に無いパスは None（trial_bs_partners は実在しない＝404 を確認済み）",
    fg.find_endpoint(spec, "/api/1/reports/trial_bs_partners") is None)

# ── 2. 送る前に止める（要求ゼロ） ──
cases = [
    ("deals に start_date（知らないクエリ）", ["--company-id", "1", "/api/1/deals", "--query", "start_date=2026-04-01"]),
    ("--query company_id が違う", ["--company-id", "1", "/api/1/deals", "--query", "company_id=2"]),
    ("パスの事業所ID が違う（companies/{id}）", ["--company-id", "1", "/api/1/companies/2"]),
    ("パスの事業所ID が違う（taxes/companies/{company_id}）", ["--company-id", "1", "/api/1/taxes/companies/2"]),
    ("--no-spec でもパスの事業所ID を見る", ["--company-id", "1", "/api/1/companies/2/x", "--no-spec"]),
    ("会計 API の外", ["--company-id", "1", "/hr/api/v1/employees"]),
    ("パスに ?", ["--company-id", "1", "/api/1/deals?type=income"]),
    ("選択肢の外（type=expence）", ["--company-id", "1", "/api/1/deals", "--query", "type=expence"]),
    ("整数でない（partner_id=abc）", ["--company-id", "1", "/api/1/deals", "--query", "partner_id=abc"]),
    ("日付の形（start_issue_date=2026/4/1）", ["--company-id", "1", "/api/1/deals", "--query", "start_issue_date=2026/4/1"]),
    ("同じクエリを2回", ["--company-id", "1", "/api/1/deals", "--query", "type=income", "--query", "type=expense"]),
    ("全件取りで limit を渡す", ["--company-id", "1", "/api/1/deals", "--query", "limit=50"]),
    ("--one-page で上限超え（limit=101）", ["--company-id", "1", "/api/1/deals", "--one-page", "--query", "limit=101"]),
    ("ページング無しに --all", ["--company-id", "1", "/api/1/account_items", "--all"]),
    ("OpenAPI に無いパス", ["--company-id", "1", "/api/1/reports/trial_bs_partners"]),
    ("--no-spec に --all", ["--company-id", "1", "/api/1/foo", "--no-spec", "--all"]),
    ("company_id が 0", ["--company-id", "0", "/api/1/deals"]),
]
bad = []
for name, argv in cases:
    rc, out, err = run(argv, handler=pages("deals", 5))
    if rc != 2 or CALLS or out:
        bad.append((name, rc, len(CALLS)))
chk(f"送る前に止める {len(cases)} 通り（rc=2・要求ゼロ・標準出力なし） / 外れ={bad}", not bad)
rc, out, err = run(["--company-id", "1", "/api/1/deals", "--query", "start_date=2026-04-01"])
chk("知らないクエリのときは使えるクエリ名を案内する", "start_issue_date" in err)
rc, out, err = run(["/api/1/deals"])
chk("--company-id が無ければ argparse が止める（rc=2・要求ゼロ）", rc == 2 and not CALLS)

# ── 3. 一覧は既定で全件 ──
rc, out, err = run(["--company-id", "7", "/api/1/deals", "--query", "type=expense"],
                   handler=pages("deals", 237), cid=7)
data = json.loads(out) if rc == 0 else {}
chk("deals: 237件を全件（3回の GET）", rc == 0 and len(data.get("deals", [])) == 237 and len(CALLS) == 3)
chk("deals: offset 0/100/200・limit=100・company_id=7・type=expense を毎回送る",
    [c["query"].get("offset") for c in CALLS] == [0, 100, 200]
    and all(c["query"].get("limit") == 100 and c["query"].get("company_id") == 7
            and c["query"].get("type") == "expense" for c in CALLS))
chk("送ったのは GET だけ・body なし", all(c["method"] == "GET" and c["body"] is None for c in CALLS))
chk("標準出力は JSON だけ（クライアントの print は標準エラーへ）",
    out.lstrip().startswith("{") and "トークン" not in out and "トークン" in err)
chk("期間で絞らない deals の全件取りにはヒントを出す", "start_issue_date" in err)
rc, out, err = run(["--company-id", "1", "/api/1/user_matchers", "--count"], handler=pages("data", 150))
chk("user_matchers: 一覧キー data で全件（150件・2回の GET）", rc == 0 and out.strip() == "150" and len(CALLS) == 2)

# ── 4. ページング無し・1ページだけ ──
rc, out, err = run(["--company-id", "1", "/api/1/account_items", "--count"],
                   handler=lambda m, p, q: {"account_items": [{"id": i} for i in range(130)]})
chk("account_items: 1回の GET・limit/offset を付けない・130件",
    rc == 0 and out.strip() == "130" and len(CALLS) == 1
    and "limit" not in CALLS[0]["query"] and "offset" not in CALLS[0]["query"])
rc, out, err = run(["--company-id", "1", "/api/1/deals", "--one-page", "--query", "limit=50", "--count"],
                   handler=pages("deals", 500))
chk("--one-page: 1回の GET・limit=50 をそのまま・50件ちょうどなら続きがあると警告",
    rc == 0 and len(CALLS) == 1 and CALLS[0]["query"].get("limit") == "50" and "続きがあります" in err)

# ── 5. 表・件数・ファイル ──
trial = {"trial_bs": {"company_id": 1, "balances": [
    {"account_item_name": "現金", "closing_balance": 10}, {"account_item_name": "普通預金", "closing_balance": 20}]},
    "up_to_date": True, "up_to_date_reasons": []}
rc, out, err = run(["--company-id", "1", "/api/1/reports/trial_bs", "--table",
                    "--fields", "account_item_name,closing_balance"], handler=lambda m, p, q: trial)
chk("trial_bs --table: balances を行にする", rc == 0 and out.splitlines()[0] == "account_item_name\tclosing_balance"
    and len(out.splitlines()) == 3 and "普通預金\t20" in out)
rc, out, err = run(["--company-id", "1", "/api/1/reports/trial_bs", "--count"], handler=lambda m, p, q: trial)
chk("trial_bs --count: balances の行数", rc == 0 and out.strip() == "2")
with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "sub", "x.json")
    rc, out, err = run(["--company-id", "1", "/api/1/deals", "--out", path], handler=pages("deals", 3))
    ok = rc == 0 and not out and os.path.exists(path) and len(json.load(open(path))["deals"]) == 3
chk("--out: ファイルに書き、標準出力には出さない", ok)
rc, out, err = run(["--company-id", "1", "/api/1/foo/bar", "--no-spec", "--query", "anything=1"],
                   handler=lambda m, p, q: {"foo": {"id": 1}})
chk("--no-spec: 1回だけ GET・クエリはそのまま", rc == 0 and len(CALLS) == 1 and CALLS[0]["query"].get("anything") == "1")

# ── 6. エラー・安全弁 ──
def _raise401(m, p, q):
    e = urllib.error.HTTPError("https://api.freee.co.jp" + p, 401, "Unauthorized", None, None)  # type: ignore[arg-type]
    setattr(e, "freee_body", '{"message":"expired"}')   # 本物の _request と同じく本文を載せる
    raise e


rc, out, err = run(["--company-id", "1", "/api/1/account_items"], handler=_raise401)
chk("401: rc=1・認証切れの案内・標準出力なし", rc == 1 and "認証切れ" in err and not out)
_cap = fg.GET_ALL_CAP
setattr(fg, "GET_ALL_CAP", 150)
rc, out, err = run(["--company-id", "1", "/api/1/deals"], handler=pages("deals", 300))
setattr(fg, "GET_ALL_CAP", _cap)
chk("全件取りの安全弁を超えたら rc=3・結果を出さない", rc == 3 and not out and "絞って" in err)

# ── 7. 書込みは作りとして送れない ──
c = ro_client(1)
CALLS.clear()
blocked = []
for name, fn in (("_request POST", lambda: c._request("POST", "/api/1/deals", body={"a": 1})),
                 ("_request GET+body", lambda: c._request("GET", "/api/1/deals", body={"a": 1})),
                 ("post", lambda: c.post("/api/1/deals", {"a": 1})),
                 ("put", lambda: c.put("/api/1/deals/1", {"a": 1})),
                 ("delete", lambda: c.delete("/api/1/deals/1"))):
    try:
        fn()
    except RuntimeError:
        blocked.append(name)
chk(f"POST・body つき・post/put/delete は例外で止まり、要求ゼロ / 止まった={blocked}",
    len(blocked) == 5 and not CALLS)
chk("make_client は読取専用のクライアントを返す型", issubclass(fg.ReadOnlyFreeeClient, fg.FreeeClient))

fg.FreeeClient._request = _orig_request
print()
print(f"チェック件数: {_counts['ok'] + _counts['ng']}件 (OK {_counts['ok']} / NG {_counts['ng']})")
for n in _ng:
    print(f"  ❌ {n}")
print("=== 全合格 ===" if ok_all else "=== 不合格あり ===")
sys.exit(0 if ok_all else 1)
