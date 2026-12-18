#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""freee会計の読取（GET）専用の道具 — company_id を毎回明示して読む

なぜ作ったか（2026-12-05）:
  freee の MCP（freee-mcp）は、今選ばれている事業所と違う company_id の要求を
  「company_id の不整合」で拒否する（9/1 以降の他社への GET 113件がすべて拒否）。
  事業所の切替（set_current_company）は使わない（複数の作業が同時に使うと選択中の事業所を取り違える）。
  そこで読取は中央の FreeeClient（freee_client.py。トークンは同じファイルを共有・自動更新）で行う。

使い方:
  python3 freee_get.py --company-id 1000010 /api/1/account_items
  python3 freee_get.py --company-id 1000010 /api/1/deals \\
      --query start_issue_date=2026-04-01 --query end_issue_date=2026-04-30
  python3 freee_get.py --company-id 1000010 /api/1/reports/trial_bs --query fiscal_year=2026 --table
  python3 freee_get.py --company-id 1000010 /api/1/wallet_txns --query walletable_type=bank_account \\
      --query walletable_id=123 --query start_date=2026-03-01 --query end_date=2026-03-31 --count
  python3 freee_get.py --company-id 1000010 /api/1/deals --query type=expense --out /path/deals.json

  --all       全件取り（get_all）。一覧のエンドポイントでは指定しなくても既定で全件
  --one-page  1ページだけ（--query limit= / offset= を自分で渡すとき）
  --table     表（タブ区切り）で出す。列は --fields a,b,c（省略時は先頭の8列）
  --count     件数だけ出す
  --out FILE  JSON をファイルに書く（標準出力には何も出さない）
  --no-spec   OpenAPI に無いパスを1回だけ GET する（クエリの確かめもしない。新しいエンドポイント用）

守ること（道具の作りで強制する）:
  - company_id 必須。--query の company_id やパスの事業所ID（/companies/{id} 等）が違えば送らない
  - GET だけ（POST/PUT/DELETE/PATCH は作りとして送れない。書込みは freee_client.py run の
    dry_run → ユーザーの承認 → --confirm）
  - 会計 API（/api/1/...）だけ
  - 一覧（OpenAPI で limit と offset を持つもの）は既定で全件（get_all・1ページ100件）。
    freee は limit を超えた分を黙って落とすため、1ページで「該当なし」と言う事故を防ぐ
  - クエリ名・型・選択肢・日付の形を OpenAPI（reference/openapi/）で確かめ、合わなければ送らない。
    freee は知らないクエリを黙って無視して全件返す（deals の期間に start_date を渡す事故など）
  - 標準出力は結果だけ（件数などの要約・警告・トークン更新の知らせは標準エラー）

終了コード:
  0 取れた
  1 freee がエラーを返した・通信できない（401 は認証切れ＝作業を止めて呼び出し元に知らせる）
  2 送る前に止めた（引数・クエリの誤り。freee には何も送っていない）
  3 全件取りの安全弁（50,000件超）で打ち切った（期間・口座で絞って取り直す。結果は出さない）
"""
import argparse
import contextlib
import json
import re
import sys
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC_PATH = HERE.parent / "reference" / "openapi" / "v2020_06_15" / "open-api-3" / "api-schema.json"
PAGE_SIZE = 100            # 1ページの件数（manual_journals は limit=500 で欠落した実害あり＝100 に固定）
GET_ALL_CAP = 50000        # freee_client.get_all の安全弁（offset>50000 で打切り）と同じ値
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
INT_RE = re.compile(r"^-?\d+$")
# 期間で絞らずに全件取ると重い一覧（ヒントを出すだけ。止めない）
HEAVY_LISTS = {
    "/api/1/deals": ("start_issue_date", "end_issue_date"),
    "/api/1/manual_journals": ("start_issue_date", "end_issue_date"),
    "/api/1/wallet_txns": ("start_date", "end_date"),
    "/api/1/transfers": ("start_date", "end_date"),
}

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from freee_client import FreeeClient  # noqa: E402  中央のクライアント（トークンの扱いは CLI と同じ）


class StopBeforeSend(Exception):
    """freee に送る前に止める理由（終了コード 2）"""


# ============================================================
# 読取専用のクライアント（書込みは作りとして送れない）
# ============================================================
class ReadOnlyFreeeClient(FreeeClient):
    """FreeeClient の GET だけを使う。GET 以外・body つきの要求は送る前に例外"""

    def _request(self, method, path, query=None, body=None, company_query=True):
        if str(method).upper() != "GET" or body is not None:
            raise RuntimeError("freee_get.py は GET だけです（書込みは freee_client.py run の "
                               "dry_run → ユーザーの承認 → --confirm）")
        return super()._request("GET", path, query=query, body=None, company_query=company_query)

    def post(self, *a, **k):
        raise RuntimeError("freee_get.py は GET だけです（post は使えません）")

    def put(self, *a, **k):
        raise RuntimeError("freee_get.py は GET だけです（put は使えません）")

    def delete(self, *a, **k):
        raise RuntimeError("freee_get.py は GET だけです（delete は使えません）")


def make_client(company_id):
    """クライアントを作る口（テストで差し替える）"""
    return ReadOnlyFreeeClient(company_id)


# ============================================================
# OpenAPI（一次情報）でパスとクエリを確かめる
# ============================================================
_SPEC_CACHE = {}


def load_spec(path=SPEC_PATH):
    key = str(path)
    if key not in _SPEC_CACHE:
        with open(path, encoding="utf-8") as f:
            _SPEC_CACHE[key] = json.load(f)
    return _SPEC_CACHE[key]


def _resolve(spec, obj):
    for _ in range(20):
        if not (isinstance(obj, dict) and "$ref" in obj):
            break
        o = spec
        for k in obj["$ref"].split("/")[1:]:
            o = o[k]
        obj = o
    return obj


def find_endpoint(spec, path):
    """実際のパス（/api/1/deals/123）に合う GET の定義を返す。無ければ None。
    戻り値 dict: template・query（名前→schema と required）・path_params・paged・max_limit・list_key"""
    segs = path.strip("/").split("/")
    best = None
    for tpl, ops in (spec.get("paths") or {}).items():
        if not isinstance(ops, dict) or "get" not in ops:
            continue
        tsegs = tpl.strip("/").split("/")
        if len(tsegs) != len(segs):
            continue
        params, ok = {}, True
        for t, s in zip(tsegs, segs):
            m = re.fullmatch(r"\{(\w+)\}", t)
            if m:
                params[m.group(1)] = s
            elif t != s:
                ok = False
                break
        # 文字どおり一致する部分が多いもの（=プレースホルダの少ないもの）を選ぶ
        if ok and (best is None or len(params) < len(best[2])):
            best = (tpl, ops, params)
    if best is None:
        return None
    tpl, ops, path_params = best
    g = ops["get"]
    query = {}
    for p in list(ops.get("parameters") or []) + list(g.get("parameters") or []):
        p = _resolve(spec, p)
        if p.get("in") == "query" and p.get("name"):
            query[p["name"]] = {"schema": _resolve(spec, p.get("schema") or {}),
                                "required": bool(p.get("required"))}
    paged = "limit" in query and "offset" in query
    max_limit = query.get("limit", {}).get("schema", {}).get("maximum") if "limit" in query else None
    list_key = None
    try:
        sch = _resolve(spec, g["responses"]["200"]["content"]["application/json"]["schema"])
        props = {k: _resolve(spec, v) for k, v in (sch.get("properties") or {}).items()}
        arrays = [k for k, v in props.items() if v.get("type") == "array"]
        others = [k for k in props if k not in arrays and k not in ("meta", "total_count")]
        last = [s for s in tpl.strip("/").split("/") if not s.startswith("{")][-1]
        # 一覧キー: パスの末尾と同じ名前の配列。無ければ「配列が1つだけで、ほかに中身の項目が無い」ときのその配列
        # （trial_bs の up_to_date_reasons・user_matchers/{id} の default_tag_names のような
        #   添え物の配列を一覧と取り違えない）
        if last in arrays:
            list_key = last
        elif len(arrays) == 1 and not others:
            list_key = arrays[0]
    except (KeyError, TypeError, IndexError):
        pass
    return {"template": tpl, "query": query, "path_params": path_params,
            "paged": paged, "max_limit": max_limit, "list_key": list_key}


def _same_value(want, got):
    """enum の値と比べる（true/True・1/"1" を同じに扱う）"""
    if isinstance(want, bool):
        return str(want).lower() == str(got).lower()
    return str(want) == str(got)


def check_query(ep, query, one_page):
    """クエリを OpenAPI と照らす。合わなければ StopBeforeSend（freee には送らない）"""
    known = ep["query"]
    for name, val in query.items():
        if name not in known:
            valid = ", ".join(sorted(n for n in known if n != "company_id")) or "（なし）"
            raise StopBeforeSend(
                f"クエリ「{name}」は {ep['template']} にありません（freee は知らないクエリを黙って無視して"
                f"全件返すので送りません）。使えるのは: {valid}")
        sch = known[name]["schema"]
        typ = sch.get("type")
        if typ == "array":
            raise StopBeforeSend(f"クエリ「{name}」は配列です。この道具では扱いません（freee_client.py から読む）")
        if typ == "integer" and not INT_RE.match(val):
            raise StopBeforeSend(f"クエリ「{name}」は整数です: {val!r}")
        if typ == "boolean" and val.lower() not in ("true", "false"):
            raise StopBeforeSend(f"クエリ「{name}」は true / false です: {val!r}")
        enum = sch.get("enum")
        if enum and not any(_same_value(e, val) for e in enum):
            raise StopBeforeSend(f"クエリ「{name}」の値 {val!r} は使えません（使えるのは: "
                                 f"{', '.join(str(e).lower() if isinstance(e, bool) else str(e) for e in enum)}）")
        if typ == "string" and name.endswith("_date") and not DATE_RE.match(val):
            raise StopBeforeSend(f"クエリ「{name}」は YYYY-MM-DD で書きます: {val!r}")
    missing = [n for n, v in known.items() if v["required"] and n != "company_id" and n not in query]
    if missing:
        raise StopBeforeSend(f"{ep['template']} には必須のクエリがあります: {', '.join(missing)}")
    if ep["paged"] and not one_page and ("limit" in query or "offset" in query):
        raise StopBeforeSend("limit / offset は全件取りでは道具が回します。自分で渡すときは --one-page を付けます")
    if "limit" in query and ep.get("max_limit") and int(query["limit"]) > int(ep["max_limit"]):
        raise StopBeforeSend(f"limit の上限は {ep['max_limit']} です（超えると freee が黙って丸め、取りこぼします）")


def check_company(cid, path, ep, query):
    """company_id を確かめる。--query やパスの事業所ID が --company-id と違えば止める"""
    if "company_id" in query:
        if str(query["company_id"]) != str(cid):
            raise StopBeforeSend(f"--query company_id={query['company_id']} が --company-id {cid} と違います")
    pp = (ep or {}).get("path_params") or {}
    tpl = (ep or {}).get("template") or ""
    ids = []
    if "company_id" in pp:
        ids.append(pp["company_id"])
    if tpl == "/api/1/companies/{id}":
        ids.append(pp.get("id"))
    if ep is None:                                      # --no-spec: パスの形だけで見る
        m = re.match(r"^/api/1/(?:taxes/)?companies/([^/]+)", path)
        if m:
            ids.append(m.group(1))
    for v in ids:
        if str(v) != str(cid):
            raise StopBeforeSend(f"パスの事業所ID {v} が --company-id {cid} と違います")


def check_path(path):
    if not path.startswith("/api/1/"):
        raise StopBeforeSend(f"会計 API のパス（/api/1/...）だけ読めます: {path!r}")
    if any(c in path for c in "?#") or ".." in path or "//" in path or re.search(r"\s", path):
        raise StopBeforeSend(f"パスに ? # .. 空白は入れません（クエリは --query k=v）: {path!r}")
    return path.rstrip("/")


def parse_query(items):
    q = {}
    for it in items or []:
        if "=" not in it:
            raise StopBeforeSend(f"--query は k=v の形で書きます: {it!r}")
        k, v = it.split("=", 1)
        k = k.strip()
        if not k:
            raise StopBeforeSend(f"--query の名前が空です: {it!r}")
        if k in q:
            raise StopBeforeSend(f"--query の {k} が2回あります（配列のクエリはこの道具では扱いません）")
        q[k] = v.strip()
    return q


# ============================================================
# 取得と出力
# ============================================================
def main_rows(resp, list_key):
    """表・件数に使う行（一覧＝その配列・レポート＝balances・単体＝1行）"""
    if not isinstance(resp, dict):
        return resp if isinstance(resp, list) else [resp]
    if list_key and isinstance(resp.get(list_key), list):
        return resp[list_key]
    objs = [v for k, v in resp.items() if isinstance(v, dict) and k != "meta"]
    if len(objs) == 1 and isinstance(objs[0].get("balances"), list):
        return objs[0]["balances"]
    if len(objs) == 1:
        return [objs[0]]
    return [resp]


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        s = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        return s if len(s) <= 60 else s[:57] + "..."
    return re.sub(r"[\t\r\n]+", " ", str(v))


def render_table(rows, fields=None, max_fields=8):
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return "（0件）\n"
    if not fields:
        fields = []
        for k, v in rows[0].items():
            if v is None or isinstance(v, (str, int, float, bool)):
                fields.append(k)
            if len(fields) >= max_fields:
                break
    out = ["\t".join(fields)]
    for r in rows:
        out.append("\t".join(_cell(r.get(f)) for f in fields))
    return "\n".join(out) + "\n"


def fetch(cid, path, query, ep, want_all, one_page, client=None):
    """freee から取る。戻り値 (resp, rows の件数, 全件取りか)。
    クライアントの print（トークン更新・API エラー）は標準エラーへ回す＝標準出力を結果だけにする"""
    client = client or make_client(cid)
    with contextlib.redirect_stdout(sys.stderr):
        if ep is not None and ep["paged"] and not one_page:
            key = ep["list_key"]
            if not key:
                raise StopBeforeSend(f"{ep['template']} の一覧キーが OpenAPI から分かりません。--one-page で読みます")
            rows = client.get_all(path, key, params=dict(query), limit=min(PAGE_SIZE, ep["max_limit"] or PAGE_SIZE))
            return {key: rows}, len(rows), True
        if want_all:
            raise StopBeforeSend("このエンドポイントはページングがありません（1回の GET で全件）。--all を外します")
        resp = client.get(path, dict(query) if query else None)
        return resp, None, False


def build_parser():
    ap = argparse.ArgumentParser(
        prog="freee_get.py",
        description="freee会計の読取（GET）専用。company_id 必須・一覧は全件・クエリは OpenAPI で確かめる")
    ap.add_argument("--company-id", type=int, required=True, help="事業所ID（必須）")
    ap.add_argument("path", help="例 /api/1/deals・/api/1/reports/trial_bs・/api/1/deals/123")
    ap.add_argument("--query", "-q", action="append", default=[], metavar="k=v", help="クエリ（くり返し可）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--all", action="store_true", help="全件取り（一覧では既定）")
    mode.add_argument("--one-page", action="store_true", help="1ページだけ（limit/offset を自分で渡す）")
    out = ap.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true", help="JSON で出す（既定）")
    out.add_argument("--table", action="store_true", help="表（タブ区切り）で出す")
    out.add_argument("--count", action="store_true", help="件数だけ出す")
    ap.add_argument("--fields", default="", help="--table の列（カンマ区切り）")
    ap.add_argument("--out", default="", help="JSON をこのファイルに書く")
    ap.add_argument("--no-spec", action="store_true",
                    help="OpenAPI に無いパスを1回だけ GET する（クエリの確かめもしない）")
    return ap


def run(argv=None, client=None, spec=None):
    args = build_parser().parse_args(argv)
    cid = args.company_id

    def log(msg):
        print(f"[freee_get] {msg}", file=sys.stderr)

    try:
        if cid <= 0:
            raise StopBeforeSend(f"--company-id は正の整数です: {cid}")
        path = check_path(args.path)
        query = parse_query(args.query)
        if args.no_spec:
            # --no-spec のときはスキーマを読まない（スキーマが無い環境でも使える）
            ep = None
            if args.all:
                raise StopBeforeSend("--no-spec では全件取りはできません（一覧キーと上限が分からないため）")
        else:
            if spec is None and not Path(SPEC_PATH).is_file():
                raise StopBeforeSend(
                    f"OpenAPI スキーマが無いのでパスとクエリを確かめられません（{SPEC_PATH}）。"
                    f"入手方法は README の「OpenAPI スキーマの入手」。"
                    f"確かめずに1回だけ読むなら --no-spec")
            ep = find_endpoint(spec if spec is not None else load_spec(SPEC_PATH), path)
            if ep is None:
                raise StopBeforeSend(f"{path} の GET は OpenAPI（reference/openapi/）にありません。パスを確かめるか、"
                                     f"新しいエンドポイントなら --no-spec（1回だけ GET・クエリの確かめなし）")
        check_company(cid, path, ep, query)
        query.pop("company_id", None)                   # company_id は FreeeClient が付ける
        if ep is not None:
            check_query(ep, query, args.one_page)
            heavy = HEAVY_LISTS.get(ep["template"])
            if heavy and ep["paged"] and not args.one_page and not any(k in query for k in heavy):
                log(f"ヒント: 期間（{heavy[0]} / {heavy[1]}）で絞ると速い（今は全期間を全件取り）")
        resp, n, all_mode = fetch(cid, path, query, ep, args.all, args.one_page, client=client)
    except StopBeforeSend as e:
        log(f"止めました（freee には送っていません）: {e}")
        return 2
    except urllib.error.HTTPError as e:
        body = getattr(e, "freee_body", "") or ""
        log(f"freee がエラーを返しました: HTTP {e.code} {body[:300]}")
        if e.code == 401:
            log("認証切れ。作業を止めて呼び出し元（依頼した人・プログラム）に知らせてください。"
                "トークンのファイルは読まないこと")
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log(f"freee に届きません: {type(e).__name__}: {e}")
        return 1

    if all_mode and n is not None and n > GET_ALL_CAP:
        log(f"全件取りの安全弁で打ち切りました（{n}件・上限 {GET_ALL_CAP}）。期間・口座で絞って取り直してください。結果は出しません")
        return 3

    rows = main_rows(resp, ep["list_key"] if ep else None)
    count = n if n is not None else len(rows)
    how = f"全件（{PAGE_SIZE}件ずつ）" if all_mode else "1回の GET"
    log(f"company_id={cid} GET {path} → {count}件（{how}）")
    if ep is not None and ep["paged"] and args.one_page:
        if "limit" not in query:
            log("⚠ limit を付けていないので freee の既定の件数で切れています。全件が要るなら --one-page を外す")
        elif count >= int(query["limit"]):
            log(f"⚠ 1ページ分（{query['limit']}件）ちょうどです。続きがあります。全件が要るなら --one-page を外す")

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(resp, f, ensure_ascii=False, indent=1)
        log(f"保存: {args.out}")
        return 0
    if args.count:
        print(count)
    elif args.table:
        fields = [x.strip() for x in args.fields.split(",") if x.strip()] or None
        sys.stdout.write(render_table(rows, fields))
    else:
        print(json.dumps(resp, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(run())
