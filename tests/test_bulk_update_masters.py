# -*- coding: utf-8 -*-
"""bulk_update_masters（既存マスタの名称等の一括更新）のオフラインテスト

背景: 既存マスタ（品目名など）を一括で変える op が無かった（2026-11-16 追加）

freee API へは一切通信しない。FreeeClient は __new__ で生成し（__init__ はトークン読込を伴うので通さない）、
_fetch_all_masters / get / put をインスタンス属性で差し替える。get / put は「freee 側の状態」を持つ
モック（World）に対して動き、PUT の省略時挙動は OpenAPI どおり再現する
（carry 項目は省略で null・sections の long_name は省略で現在値維持）。
監査ログは fc._write_audit_log を差し替えて捕捉（logs/audit_*.jsonl に書かない）。
result.json は tempfile 配下の job_path の隣に出る。

実行: python3 tests/test_bulk_update_masters.py
"""
import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unicodedata
import urllib.error

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, _SCRIPTS)

import freee_client as fc  # noqa: E402
from freee_client import FreeeClient  # noqa: E402

COMPANY_ID = 99999999
FreeeClient._TAG_CACHE[COMPANY_ID] = 777  # タグ解決GETを封じる（念のため）

AUDIT = []
fc._write_audit_log = lambda rec: AUDIT.append(rec)  # 本番 logs/ を汚さない

TMPD = tempfile.mkdtemp(prefix="bum_test_")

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


def http_err(code, body=""):
    return urllib.error.HTTPError("https://api.freee.co.jp/x", code, "err", {},
                                  io.BytesIO(body.encode()))


_SINGULAR = {"items": "item", "tags": "tag", "sections": "section"}


class World:
    """freee 側のマスタ状態（kind 1種）。get / put / 一覧をモックする。"""

    def __init__(self, kind, rows, extra_list=None):
        self.kind = kind
        self.key = _SINGULAR[kind]
        self.rows = {r["id"]: dict(r) for r in rows}
        self.extra_list = list(extra_list or [])  # 一覧にだけ出る既存（別 id）
        self.puts = []
        self.gets = []
        self.get_err = {}   # id → 例外
        self.put_err = {}   # id → 例外
        self.put_mangle = {}  # id → レスポンスの name を差し替える
        self.list_fail = False

    def client(self):
        c = FreeeClient.__new__(FreeeClient)
        c.company_id = COMPANY_ID

        def _fetch(k, p, lk):
            if self.list_fail:
                raise RuntimeError("一覧GET失敗")
            return [copy.deepcopy(r) for r in self.rows.values()] + list(self.extra_list)

        def _get(path, query=None):
            _id = int(path.rsplit("/", 1)[1])
            self.gets.append((path, query))
            if _id in self.get_err:
                raise self.get_err[_id]
            if _id not in self.rows:
                raise http_err(404, '{"errors":[{"messages":["not found"]}]}')
            return {self.key: copy.deepcopy(self.rows[_id])}

        def _put(path, body, query=None):
            _id = int(path.rsplit("/", 1)[1])
            self.puts.append((path, copy.deepcopy(body)))
            if _id in self.put_err:
                raise self.put_err[_id]
            r = self.rows[_id]
            r["name"] = body["name"]
            carry = FreeeClient._MASTER_UPDATE_SPEC[self.kind]["carry"]
            for f in carry:
                r[f] = body.get(f)  # 省略は null（OpenAPI）
            for f in FreeeClient._MASTER_UPDATE_SPEC[self.kind]["fields"]:
                if f not in carry and f in body:
                    r[f] = body[f]  # long_name は省略で維持
            resp = copy.deepcopy(r)
            if _id in self.put_mangle:
                resp["name"] = self.put_mangle[_id]
            return {self.key: resp}

        c._fetch_all_masters = _fetch
        c.get = _get
        c.put = _put

        def _no_post(*a, **kw):
            raise AssertionError("POST が呼ばれてはいけない")

        c.post = _no_post
        c.delete = _no_post
        return c


_job_seq = [0]


def run(world, items, kind=None, **kw):
    """bulk_update_masters を実行し (出力, 結果, job_path) を返す。"""
    _job_seq[0] += 1
    job_path = kw.pop("job_path", os.path.join(TMPD, f"job_{_job_seq[0]}.json"))
    c = world.client()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = c.bulk_update_masters(kind or world.kind, items, job_path=job_path, **kw)
    return buf.getvalue(), res, job_path


def load_result(job_path):
    p = job_path + ".result.json"
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None


def item_row(_id, name, **kw):
    r = {"id": _id, "company_id": COMPANY_ID, "name": name,
         "shortcut1": None, "shortcut2": None}
    r.update(kw)
    return r


# ════════════════════════════════════════════════════════════════════
print("=== 1. 基本: dry_run と本実行の PUT body ===")
w = World("items", [item_row(101, "定期1234567-03", code="A01")])
out, res, jp = run(w, [{"id": 101, "name": "定期1234567-03（理事長名義）",
                         "old_name": "定期1234567-03"}], dry_run=True)
check("dry_run: PUT を呼ばない", w.puts == [], f"{w.puts}")
check("dry_run: 旧名 → 新名 を出す",
      "DRY-RUN PUT items id=101  name: 定期1234567-03 → 定期1234567-03（理事長名義）" in out, out)
check("dry_run: 引継ぎ行に既存 code を出す", "引継ぎ: code='A01'" in out, out)
check("dry_run: 結果は dry_run=True・name_before/after",
      res == [{"index": 1, "id": 101, "success": None, "dry_run": True,
               "name_before": "定期1234567-03", "name_after": "定期1234567-03（理事長名義）",
               "changes": {}}], f"{res}")
check("dry_run: サマリ ✓0 ✗0 skip=0 dry-run=1", "→ 結果: ✓0 ✗0 skip=0 dry-run=1" in out, out)
check("dry_run: 冒頭の件数行と引継ぎ注記",
      "[bulk_update_masters items] 1件" in out and "既存値" in out, out)
check("dry_run: result.json を書かない・監査ログも書かない",
      load_result(jp) is None and AUDIT == [], f"{AUDIT}")
check("dry_run: 単体GET は company_id を明示",
      w.gets and w.gets[0] == ("/api/1/items/101", {"company_id": COMPANY_ID}), f"{w.gets}")

out, res, jp = run(w, [{"id": 101, "name": "定期1234567-03（理事長名義）",
                         "old_name": "定期1234567-03"}], lot_id="L20261116-aaaa0001")
check("本実行: PUT body = {company_id, name} ＋ 既存 code（None の shortcut は送らない）",
      w.puts == [("/api/1/items/101", {"company_id": COMPANY_ID,
                                       "name": "定期1234567-03（理事長名義）", "code": "A01"})],
      f"{w.puts}")
check("本実行: 結果 success=True・name_before/after・response",
      res[0]["success"] is True and res[0]["name_before"] == "定期1234567-03"
      and res[0]["name_after"] == "定期1234567-03（理事長名義）" and res[0]["response"]["id"] == 101,
      f"{res}")
check("本実行: ✓ 行に旧名 → 新名", "✓ id=101 定期1234567-03 → 定期1234567-03（理事長名義）" in out, out)
check("本実行: freee 側の code が null 化していない", w.rows[101]["code"] == "A01")

# ════════════════════════════════════════════════════════════════════
print("=== 2. null 化防止（carry）===")
w = World("items", [item_row(201, "品目A", shortcut1="ﾋﾝA", shortcut2="hina", code="C1"),
                    item_row(202, "品目B"),
                    {"id": 203, "company_id": COMPANY_ID, "name": "品目C"}])  # キー自体が無い
out, res, jp = run(w, [{"id": 201, "name": "品目A2"}, {"id": 202, "name": "品目B2"},
                       {"id": 203, "name": "品目C2"}])
b = {p: body for p, body in w.puts}
check("既存 shortcut1/shortcut2/code（非 None）は body に入る",
      b["/api/1/items/201"] == {"company_id": COMPANY_ID, "name": "品目A2", "shortcut1": "ﾋﾝA",
                                "shortcut2": "hina", "code": "C1"}, f"{b}")
check("既存が None の項目は body に入らない（None を送らない）",
      b["/api/1/items/202"] == {"company_id": COMPANY_ID, "name": "品目B2"}, f"{b}")
check("既存レコードにキーが無い項目も body に入らない",
      b["/api/1/items/203"] == {"company_id": COMPANY_ID, "name": "品目C2"}, f"{b}")
check("PUT 後も freee 側の shortcut/code が残る",
      w.rows[201]["shortcut1"] == "ﾋﾝA" and w.rows[201]["code"] == "C1")

w = World("items", [item_row(211, "品目D", shortcut1="old", code="C2")])
out, res, jp = run(w, [{"id": 211, "name": "品目D2", "shortcut1": "new"}])
check("ジョブで shortcut1 を指定 → その値が優先・他は引継ぎ",
      w.puts[0][1] == {"company_id": COMPANY_ID, "name": "品目D2", "shortcut1": "new", "code": "C2"},
      f"{w.puts}")

# ════════════════════════════════════════════════════════════════════
print("=== 3. name を変えず shortcut だけ変える ===")
w = World("items", [item_row(301, "品目E", shortcut1="a")])
out, res, jp = run(w, [{"id": 301, "shortcut1": "b"}], dry_run=True)
check("dry_run: name は（変更なし）・変更行を出す",
      "name: 品目E（変更なし）" in out and "変更: shortcut1 'a' → 'b'" in out, out)
check("dry_run: changes に before/after", res[0]["changes"] == {"shortcut1": {"before": "a", "after": "b"}},
      f"{res}")
out, res, jp = run(w, [{"id": 301, "shortcut1": "b"}])
check("本実行: body の name は現在名", w.puts[0][1] == {"company_id": COMPANY_ID, "name": "品目E",
                                                     "shortcut1": "b"}, f"{w.puts}")
rj = load_result(jp)
u = rj["runs"][-1]["undo_job"]
check("undo_job: name を変えていない item は name/old_name を入れず変えた fields の旧値だけ",
      u["items"] == [{"id": 301, "shortcut1": "a"}], f"{u}")

# ════════════════════════════════════════════════════════════════════
print("=== 4. sections の long_name ===")
w = World("sections", [{"id": 401, "company_id": COMPANY_ID, "name": "本店", "long_name": "本店営業部",
                        "shortcut1": "HN", "shortcut2": None, "code": None}])
out, res, jp = run(w, [{"id": 401, "name": "本店2"}])
check("sections: long_name は指定が無ければ body に入らない（carry しない）・shortcut1 は引継ぎ",
      w.puts[0][1] == {"company_id": COMPANY_ID, "name": "本店2", "shortcut1": "HN"}, f"{w.puts}")
check("sections: long_name は PUT 後も維持（モック上）", w.rows[401]["long_name"] == "本店営業部")
out, res, jp = run(w, [{"id": 401, "long_name": "本店営業部2"}])
check("sections: long_name を指定したときだけ body に入る",
      w.puts[-1][1] == {"company_id": COMPANY_ID, "name": "本店2", "shortcut1": "HN",
                        "long_name": "本店営業部2"}, f"{w.puts}")
out, res, jp = run(w, [{"id": 401, "long_name": "x" * 256}], dry_run=True)
check("sections: long_name 256文字は ✗", res[0]["success"] is False and "255文字超" in res[0]["error"],
      f"{res}")

# ════════════════════════════════════════════════════════════════════
print("=== 5. NFC ===")
w = World("items", [item_row(501, "ガス代")])
nfd_new = unicodedata.normalize("NFD", "ガス代（本館）")
out, res, jp = run(w, [{"id": 501, "name": nfd_new}])
check("NFD の新 name は NFC で送られる",
      w.puts[0][1]["name"] == unicodedata.normalize("NFC", "ガス代（本館）")
      and w.puts[0][1]["name"] != nfd_new, f"{w.puts}")
w = World("items", [item_row(511, "品目X")],
          extra_list=[{"id": 512, "name": unicodedata.normalize("NFD", "ガス代")}])
out, res, jp = run(w, [{"id": 511, "name": "ガス代"}], dry_run=True)
check("既存が NFD でも同名判定が効く", res[0]["success"] is False and "id=512" in res[0]["error"],
      f"{res}")
# 現在名が NFD・新名が同じ表記の NFC → 「変更あり」（NFD 混入の是正に使える。レビューで仕様確定）
w = World("items", [item_row(521, unicodedata.normalize("NFD", "ガス代"))])
out, res, jp = run(w, [{"id": 521, "name": "ガス代"}], dry_run=True)
check("現在名 NFD・新名 NFC（同じ表記）→ 変更ありとして確認表に出る（正規化の注記つき）",
      res[0].get("dry_run") is True and "NFD → NFC の正規化" in out and w.puts == [], f"{res} {out}")
out, res, jp = run(w, [{"id": 521, "name": "ガス代"}])
check("NFD → NFC: 本実行で NFC の name が送られ ✓",
      res[0]["success"] is True and w.puts[0][1]["name"] == unicodedata.normalize("NFC", "ガス代")
      and w.rows[521]["name"] == unicodedata.normalize("NFC", "ガス代"), f"{res} {w.puts}")
out, res, jp = run(w, [{"id": 521, "name": "ガス代"}], dry_run=True)
check("NFD → NFC: 是正後にもう一度流すと skip（冪等）", res[0].get("skipped") is True, f"{res}")
w = World("items", [item_row(531, unicodedata.normalize("NFD", "ガス代"))],
          extra_list=[{"id": 532, "name": "ガス代"}])
out, res, jp = run(w, [{"id": 531, "name": "ガス代"}], dry_run=True)
check("NFD → NFC: NFC の同名が別 id に既にあるなら ✗（見た目同じの重複は改名では直せない）",
      res[0]["success"] is False and "id=532" in res[0]["error"], f"{res}")

# ════════════════════════════════════════════════════════════════════
print("=== 6. 同名 ===")
w = World("items", [item_row(601, "品目P"), item_row(602, "品目Q")])
out, res, jp = run(w, [{"id": 601, "name": "品目Q"}], dry_run=True)
check("既存の別 id と同名 → ✗", res[0]["success"] is False and "同名の既存itemsあり id=602" in res[0]["error"],
      f"{res}")
out, res, jp = run(w, [{"id": 601, "name": "品目Q"}])
check("本実行でも既存同名なら PUT しない", w.puts == [], f"{w.puts}")
check("事前検査 ✗ の本実行は「1件も更新していません」", "1件も更新していません" in out, out)
out, res, jp = run(w, [{"id": 601, "name": "品目P"}], dry_run=True)
check("自分自身の id と同名（＝変更なし）→ skip",
      res == [{"index": 1, "id": 601, "success": None, "skipped": True, "name": "品目P"}]
      and "スキップ(変更なし) id=601" in out, f"{res}")
out, res, jp = run(w, [{"id": 601, "name": "品目R"}, {"id": 602, "name": "品目R"}], dry_run=True)
check("ジョブ内同名 → 双方 ✗",
      [r["success"] for r in res] == [False, False] and all("ジョブ内で同名" in r["error"] for r in res),
      f"{res}")
out, res, jp = run(w, [{"id": 601, "name": "品目Q"}, {"id": 602, "name": "品目S"}], dry_run=True)
check("玉突き（相手も改名対象）→ ✗ と2本に分ける案内",
      res[0]["success"] is False and "玉突き" in res[0]["error"] and "2本" in res[0]["error"]
      and res[1].get("dry_run") is True, f"{res}")
w = World("items", [item_row(611, "定期1234567-03")],
          extra_list=[{"id": 612, "name": "定期1234567-03（旧）"}])
out, res, jp = run(w, [{"id": 611, "name": "定期1234567"}], dry_run=True)
check("包含関係（類似名）は ✗ にしない（改名であり新設しない）", res[0].get("dry_run") is True, f"{res}")

# ════════════════════════════════════════════════════════════════════
print("=== 7. old_name ===")
w = World("items", [item_row(701, "旧名A")])
out, res, jp = run(w, [{"id": 701, "name": "新名A", "old_name": "旧名A"}], dry_run=True)
check("old_name 一致 → 通る", res[0].get("dry_run") is True, f"{res}")
out, res, jp = run(w, [{"id": 701, "name": "新名A", "old_name": "別の名前"}], dry_run=True)
check("old_name 不一致 → ✗（ID取り違えの疑い）",
      res[0]["success"] is False and "旧名が一致しない" in res[0]["error"]
      and "ID取り違え" in res[0]["error"], f"{res}")
w.rows[701]["name"] = "新名A"
out, res, jp = run(w, [{"id": 701, "name": "新名A", "old_name": "旧名A"}], dry_run=True)
check("既に新名になっている → skip（old_name が食い違っても）", res[0].get("skipped") is True, f"{res}")
w = World("items", [item_row(711, unicodedata.normalize("NFD", "ガス代"))])
out, res, jp = run(w, [{"id": 711, "name": "ガス代2", "old_name": "ガス代"}], dry_run=True)
check("old_name は NFC 同士で比較", res[0].get("dry_run") is True, f"{res}")

# ════════════════════════════════════════════════════════════════════
print("=== 8. 入力不備 ===")
w = World("items", [item_row(n, f"品目{n}", code="C") for n in range(801, 806)])


def one_err(item, label, sub):
    o, r, _ = run(w, [item], dry_run=True)
    check(label, len(r) == 1 and r[0]["success"] is False and sub in r[0].get("error", ""), f"{r}")
    return o, r


o, r = one_err({"id": 801, "name": "x", "_old_name": "品目801"}, "未知キー _old_name → ✗", "未知キー")
check("未知キー _old_name: old_name に改名の案内", "`old_name`（アンダースコア無し）に改名" in r[0]["error"],
      r[0]["error"])
check("未知キー: 有効キー一覧を出す", "'shortcut1'" in r[0]["error"] and "'old_name'" in r[0]["error"],
      r[0]["error"])
one_err({"id": 801, "name": "x", "shortcut3": "a"}, "未知キー（shortcut3）→ ✗", "未知キー")
one_err({"id": 801, "long_name": "a"}, "items に long_name（sections 専用）→ 未知キー ✗", "未知キー")
one_err({"id": "801", "name": "x"}, "id 文字列 → ✗", "正の整数")
one_err({"id": True, "name": "x"}, "id bool → ✗", "正の整数")
one_err({"id": 0, "name": "x"}, "id 0 → ✗", "正の整数")
one_err({"name": "x"}, "id 欠落 → ✗", "正の整数")
one_err("品目801", "dict でない → ✗", "dict でない")
o, r, _ = run(w, [{"id": 802, "name": "x"}, {"id": 802, "name": "y"}], dry_run=True)
check("id 重複 → 該当 item すべて ✗", [x["success"] for x in r] == [False, False]
      and all("重複" in x["error"] for x in r), f"{r}")
one_err({"id": 801, "name": "あ" * 31}, "name 31文字 → ✗（文字数を出す）", "31文字")
o, r, _ = run(w, [{"id": 801, "name": "あ" * 30}], dry_run=True)
check("name 30文字 → OK（境界値）", r[0].get("dry_run") is True, f"{r}")
one_err({"id": 801, "name": " 品目"}, "name 前空白 → ✗", "前後に空白")
one_err({"id": 801, "name": "品目　"}, "name 後ろ全角空白 → ✗", "前後に空白")
one_err({"id": 801, "name": ""}, "name 空文字 → ✗", "非空の文字列")
one_err({"id": 801, "name": "  "}, "name 空白のみ → ✗", "非空の文字列")
one_err({"id": 801, "name": None}, "name None → ✗", "非空の文字列")
one_err({"id": 801, "shortcut1": "a" * 21}, "shortcut1 21文字 → ✗", "20文字超")
o, r, _ = run(w, [{"id": 801, "shortcut1": "a" * 20}], dry_run=True)
check("shortcut1 20文字 → OK（境界値）", r[0].get("dry_run") is True, f"{r}")
one_err({"id": 801, "shortcut2": ""}, "shortcut2 空文字 → ✗（未設定に戻すのは未対応）", "未対応")
one_err({"id": 801, "shortcut2": None}, "shortcut2 None → ✗", "未対応")
one_err({"id": 801, "code": "A 01"}, "code 空白入り → ✗", "半角英数字")
one_err({"id": 801, "code": "Ａ01"}, "code 全角 → ✗", "半角英数字")
o, r, _ = run(w, [{"id": 801, "code": "A-0_1"}], dry_run=True)
check("code 英数字・ハイフン・アンダースコア → OK", r[0].get("dry_run") is True, f"{r}")
one_err({"id": 801}, "変更内容なし（id だけ）→ ✗", "変更内容なし")
one_err({"id": 801, "old_name": "品目801"}, "変更内容なし（old_name だけ）→ ✗", "変更内容なし")
one_err({"id": 801, "name": "x", "old_name": ""}, "old_name 空文字 → ✗", "old_name は非空")
o, r, _ = run(w, [{"id": 801, "name": "a", "_old_name": "z"}, {"id": 803, "name": "b"},
                  {"id": 804, "name": "c" * 31}], dry_run=True)
check("1件 ✗ でも残りの検査は続けて全部の ✗ を出す",
      [x["success"] for x in r] == [False, None, False] and r[1].get("dry_run") is True, f"{r}")

# ════════════════════════════════════════════════════════════════════
print("=== 9. GET エラー・別事業所 ===")
w = World("items", [item_row(901, "品目901"), item_row(903, "品目903")])
out, res, jp = run(w, [{"id": 901, "name": "a"}, {"id": 902, "name": "b"}, {"id": 903, "name": "c"}],
                   dry_run=True)
check("404 → その item だけ ✗・他は検査継続",
      [r["success"] for r in res] == [None, False, None] and "存在しない" in res[1]["error"], f"{res}")
w = World("items", [item_row(911, "品目911"), item_row(912, "品目912"), item_row(913, "品目913")])
w.get_err[912] = http_err(500, "internal")
out, res, jp = run(w, [{"id": 911, "name": "a"}, {"id": 912, "name": "b"}, {"id": 913, "name": "c"}],
                   dry_run=True)
check("500 → 全体停止（fatal・以降を検査しない）",
      len(res) == 2 and res[1]["success"] is False and res[1].get("fatal") is True
      and [g[0] for g in w.gets] == ["/api/1/items/911", "/api/1/items/912"]
      and "以降は検査していません" in out, f"{res} {w.gets}")
out, res, jp = run(w, [{"id": 911, "name": "a"}, {"id": 912, "name": "b"}, {"id": 913, "name": "c"}])
check("500 の本実行 → 1件も PUT しない", w.puts == [], f"{w.puts}")
w = World("items", [item_row(921, "品目921")])
w.get_err[921] = urllib.error.URLError("connection reset")
out, res, jp = run(w, [{"id": 921, "name": "a"}], dry_run=True)
check("通信断 → 全体停止", res[0].get("fatal") is True and "通信エラー" in res[0]["error"], f"{res}")
w = World("items", [item_row(931, "品目931")])
w.get_err[931] = http_err(401, "unauthorized")
out, res, jp = run(w, [{"id": 931, "name": "a"}], dry_run=True)
check("401 → 全体停止", res[0].get("fatal") is True, f"{res}")
w = World("items", [dict(item_row(941, "品目941"), company_id=12345)])
out, res, jp = run(w, [{"id": 941, "name": "a"}], dry_run=True)
check("別事業所の company_id → ✗", res[0]["success"] is False and "別事業所" in res[0]["error"], f"{res}")

# ════════════════════════════════════════════════════════════════════
print("=== 10. tags の API登録 ===")
w = World("tags", [{"id": 1001, "company_id": COMPANY_ID, "name": "API登録", "shortcut1": None,
                    "shortcut2": None}])
out, res, jp = run(w, [{"id": 1001, "name": "API登録（旧）"}], dry_run=True)
check("tags: 「API登録」の改名 → ✗", res[0]["success"] is False and "改名不可" in res[0]["error"], f"{res}")
out, res, jp = run(w, [{"id": 1001, "shortcut1": "API"}], dry_run=True)
check("tags: 「API登録」の shortcut だけの変更は通る", res[0].get("dry_run") is True, f"{res}")
out, res, jp = run(w, [{"id": 1001, "code": "A"}], dry_run=True)
check("tags: code は対象外（未知キー ✗）", res[0]["success"] is False and "未知キー" in res[0]["error"],
      f"{res}")

# ════════════════════════════════════════════════════════════════════
print("=== 11. 一覧 GET 失敗 → 中止 ===")
w = World("items", [item_row(1101, "品目")])
w.list_fail = True
out, res, jp = run(w, [{"id": 1101, "name": "a"}])
check("一覧 GET 失敗 → 中止・PUT なし・単体GETもしない",
      w.puts == [] and w.gets == [] and res[0]["index"] == 0 and res[0]["success"] is False
      and "同名チェックができないため中止" in out, f"{res} {out}")

# ════════════════════════════════════════════════════════════════════
print("=== 12. 本実行のエラー処理 ===")
w = World("items", [item_row(n, f"品目{n}") for n in (1201, 1202, 1203)])
w.put_err[1202] = http_err(400, '{"errors":[{"messages":["名前が重複しています"]}]}')
AUDIT.clear()
out, res, jp = run(w, [{"id": 1201, "name": "a"}, {"id": 1202, "name": "b"}, {"id": 1203, "name": "c"}],
                   lot_id="L1")
check("PUT 400 → 本文を出して次へ進む",
      [r["success"] for r in res] == [True, False, True] and len(w.puts) == 3
      and "名前が重複しています" in out and res[1].get("http_status") == 400, f"{res}")
check("result.json の失敗 item: error / http_status / posted",
      [x for x in load_result(jp)["runs"][-1]["items"] if x["id"] == 1202][0].get("posted") is True)

w = World("items", [item_row(n, f"品目{n}") for n in (1211, 1212, 1213)])
w.put_err[1212] = http_err(400, "bad")
out, res, jp = run(w, [{"id": 1211, "name": "a"}, {"id": 1212, "name": "b"}, {"id": 1213, "name": "c"}],
                   stop_on_error=True)
check("stop_on_error=True → 400 で止まる", len(w.puts) == 2 and len(res) == 2, f"{res}")

w = World("items", [item_row(n, f"品目{n}") for n in (1221, 1222, 1223)])
w.put_err[1222] = http_err(503, "maintenance")
out, res, jp = run(w, [{"id": 1221, "name": "a"}, {"id": 1222, "name": "b"}, {"id": 1223, "name": "c"}])
check("PUT 5xx → 全体停止（リトライしない）",
      len(w.puts) == 2 and res[-1].get("fatal") is True and "全体停止" in out, f"{res}")
check("全体停止でも成功分の undo_job は残る",
      load_result(jp)["runs"][-1]["undo_job"]["items"] == [{"id": 1221, "name": "品目1221",
                                                           "old_name": "a"}])

w = World("items", [item_row(1231, "品目1231")])
w.put_mangle[1231] = "全然違う名前"
AUDIT.clear()
out, res, jp = run(w, [{"id": 1231, "name": "a"}], lot_id="L-mangle")
check("レスポンスの name が違う → ✗（posted）",
      res[0]["success"] is False and res[0].get("posted") is True and "想定と違う" in res[0]["error"],
      f"{res}")
# 照合で ✗ でも PUT は 200＝書き換わっている → 取消の手掛かり（undo_job・監査ログ）には載せる
_rn = load_result(jp)["runs"][-1]
check("照合 ✗ の item も undo_job に載る（旧名へ戻す・old_name は実際に返った名前）",
      _rn["undo_job"]["items"] == [{"id": 1231, "name": "品目1231", "old_name": "全然違う名前"}],
      f"{_rn.get('undo_job')}")
check("照合 ✗ の item は監査ログ bulk_lot の ids と unverified_ids に載る",
      len(AUDIT) == 1 and AUDIT[0]["ids"] == [1231] and AUDIT[0].get("unverified_ids") == [1231]
      and AUDIT[0]["count"] == 1, f"{AUDIT}")

w = World("items", [item_row(n, f"品目{n}") for n in (1241, 1242, 1243)])
w.put_err[1241] = http_err(503, "maintenance")
out, res, jp = run(w, [{"id": 1241, "name": "a"}, {"id": 1242, "name": "b"}, {"id": 1243, "name": "c"}])
check("途中で止めたら残り件数を出す（全体停止・残り2件）",
      len(w.puts) == 1 and "残り 2件は PUT していません" in out, out)
w = World("items", [item_row(n, f"品目{n}") for n in (1251, 1252)])
w.put_err[1252] = http_err(503, "maintenance")
out, res, jp = run(w, [{"id": 1251, "name": "a"}, {"id": 1252, "name": "b"}])
check("最後の1件で止まったときは「残り」を出さない", "PUT していません" not in out, out)

# コードを使わない設定の事業所（GET に code キーが無い）で code を指定 → dry_run で ✗
w = World("items", [item_row(1261, "品目1261")])  # item_row は code キーを持たない
out, res, jp = run(w, [{"id": 1261, "name": "x", "code": "A01"}], dry_run=True)
check("code キーの無い事業所で code を指定 → ✗（送る前に止める）",
      res[0]["success"] is False and "コードを使う設定になっていない" in res[0]["error"]
      and w.puts == [], f"{res}")
w = World("items", [item_row(1262, "品目1262", code=None)])  # キーはあるが未設定
out, res, jp = run(w, [{"id": 1262, "code": "A01"}], dry_run=True)
check("code キーがあり値が null の事業所では code を指定できる",
      res[0].get("dry_run") is True and res[0]["changes"] == {"code": {"before": None, "after": "A01"}},
      f"{res}")

# 空だった項目に値を入れただけ（op で戻せる変更が無い）→ undo_job は None・undo_manual に列挙
w = World("items", [item_row(1271, "品目1271")])
out, res, jp = run(w, [{"id": 1271, "shortcut1": "S1"}])
_rn = load_result(jp)["runs"][-1]
check("戻せる変更が無いとき undo_job は None・undo_manual に列挙・案内も Web UI",
      res[0]["success"] is True and _rn["undo_job"] is None
      and _rn["undo_manual"] == [{"id": 1271, "field": "shortcut1", "after": "S1"}]
      and "op で戻せる変更なし" in out, f"{_rn} {out}")

# ════════════════════════════════════════════════════════════════════
print("=== 13. 記録（result.json・監査ログ）===")
w = World("items", [item_row(1301, "旧1301", shortcut1="s_old", code="K1"),
                    item_row(1302, "旧1302"),
                    item_row(1303, "同じ1303")])
AUDIT.clear()
out, res, jp = run(w, [{"id": 1301, "name": "新1301", "shortcut1": "s_new"},
                       {"id": 1302, "name": "新1302", "shortcut2": "added"},
                       {"id": 1303, "name": "同じ1303"}], lot_id="L20261116-bbbb0002")
rj = load_result(jp)
rn = rj["runs"][-1]
check("result.json: run に op / kind / lot_id",
      rn["op"] == "bulk_update_masters" and rn["kind"] == "items" and rn["lot_id"] == "L20261116-bbbb0002",
      f"{rn}")
it1 = [x for x in rn["items"] if x["id"] == 1301][0]
check("result.json: before / after は name と全 fields",
      it1["before"] == {"name": "旧1301", "shortcut1": "s_old", "shortcut2": None, "code": "K1"}
      and it1["after"] == {"name": "新1301", "shortcut1": "s_new", "shortcut2": None, "code": "K1"}
      and "ts" in it1 and it1["success"] is True, f"{it1}")
check("result.json: skip は記録しない（PUT した item だけ）", len(rn["items"]) == 2, f"{rn['items']}")
u = rn["undo_job"]
check("undo_job: op / kind / company_id / note（lot_id）",
      u["op"] == "bulk_update_masters" and u["kind"] == "items" and u["company_id"] == COMPANY_ID
      and u["note"] == "取消: L20261116-bbbb0002", f"{u}")
check("undo_job: name と old_name が入れ替わる・変えた fields の旧値",
      u["items"] == [{"id": 1301, "name": "旧1301", "old_name": "新1301", "shortcut1": "s_old"},
                     {"id": 1302, "name": "旧1302", "old_name": "新1302"}], f"{u}")
check("undo_manual: 空だった項目に入れた値を列挙",
      rn.get("undo_manual") == [{"id": 1302, "field": "shortcut2", "after": "added"}], f"{rn}")
check("監査ログ: bulk_lot 行が1行だけ", len(AUDIT) == 1, f"{AUDIT}")
a = AUDIT[0] if AUDIT else {}
check("監査ログ: event / op / lot_id / kind / company_id / count / ids",
      a.get("event") == "bulk_lot" and a.get("op") == "bulk_update_masters"
      and a.get("lot_id") == "L20261116-bbbb0002" and a.get("kind") == "items"
      and a.get("company_id") == COMPANY_ID and a.get("count") == 2 and a.get("ids") == [1301, 1302]
      and a.get("job") == jp and a.get("source") == "freee_client", f"{a}")
check("監査ログ: changes に before / after",
      a.get("changes", [{}])[0] == {"id": 1301, "before": it1["before"], "after": it1["after"]}, f"{a}")
check("出力: ロット記録と取消の案内", "→ ロット記録: L20261116-bbbb0002 / 2件" in out
      and "undo_job" in out, out)

AUDIT.clear()
w = World("items", [item_row(1311, "旧")])
out, res, jp = run(w, [{"id": 1311, "name": "新"}])
check("lot_id が None でも監査ログを書く・note は run_id",
      len(AUDIT) == 1 and AUDIT[0]["lot_id"] is None
      and load_result(jp)["runs"][-1]["undo_job"]["note"].startswith("取消: 2"), f"{AUDIT}")
AUDIT.clear()
w = World("items", [item_row(1321, "旧")])
out, res, jp = run(w, [{"id": 1321, "name": "旧"}])
check("全件 skip の本実行: 監査ログも result.json も書かない",
      AUDIT == [] and load_result(jp) is None and w.puts == [], f"{AUDIT}")

# ════════════════════════════════════════════════════════════════════
print("=== 14. kind 不正 ===")
for k in ("partners", "account_items"):
    c = World("items", []).client()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            c.bulk_update_masters(k, [{"id": 1, "name": "a"}], dry_run=True)
        raised = None
    except ValueError as e:
        raised = str(e)
    check(f"kind={k} → ValueError", raised is not None
          and (k != "partners" or "未対応" in raised), f"{raised}")
c = World("items", []).client()
for bad in ([], None, {"id": 1}):
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            c.bulk_update_masters("items", bad)
        ok_ = False
    except ValueError:
        ok_ = True
    check(f"items={bad!r} → ValueError", ok_)

# ════════════════════════════════════════════════════════════════════
print("=== 15. undo_job を通すと元に戻る（往復）===")
orig = [item_row(1501, "定期-01", shortcut1="ﾃｲｷ", code="T1"),
        item_row(1502, "定期-02"),
        item_row(1503, "定期-03", shortcut2="x2")]
w = World("items", orig)
_ALLK = ("name", "shortcut1", "shortcut2", "code")


def _norm(rows):
    """キー無しと None を同一視して比較する（モックの PUT が carry 項目を None で埋めるため）"""
    return {k: {f: r.get(f) for f in _ALLK} for k, r in rows.items()}


snap0 = _norm(w.rows)
out, res, jp = run(w, [{"id": 1501, "name": "定期-01（名義）", "old_name": "定期-01", "code": "T9"},
                       {"id": 1502, "name": "定期-02（名義）"},
                       {"id": 1503, "shortcut2": "y2"}], lot_id="L20261116-cccc0003")
check("往復: 本実行は3件とも成功", [r["success"] for r in res] == [True, True, True], f"{res}")
undo = load_result(jp)["runs"][-1]["undo_job"]
check("往復: undo_manual は無い（全部の旧値が非 None）", "undo_manual" not in load_result(jp)["runs"][-1])
out2, res2, jp2 = run(w, undo["items"], kind=undo["kind"], dry_run=True)
check("往復: undo_job の dry_run が通る（✗ なし）", all(r["success"] is not False for r in res2), out2)
out2, res2, jp2 = run(w, undo["items"], kind=undo["kind"])
check("往復: undo_job の本実行で freee 側が元の状態に戻る", _norm(w.rows) == snap0,
      f"{_norm(w.rows)} != {snap0}")
out3, res3, _ = run(w, undo["items"], kind=undo["kind"], dry_run=True)
check("往復: 取消をもう一度流すと全件 skip（冪等）", all(r.get("skipped") for r in res3), f"{res3}")


print()
print("=" * 60)
print(f"合計 {_n_ok + _n_ng}件 / PASS {_n_ok} / FAIL {_n_ng}")
for n in _ng_names:
    print(f"  ❌ {n}")
print("全項目パス（freee API への通信は0件）" if not _n_ng else "不合格あり")
sys.exit(1 if _n_ng else 0)
