# -*- coding: utf-8 -*-
"""
monitoring/config/companies.json を生成する（GETのみ・書込みゼロ）

SPEC §3:
  - GET /api/1/companies で接続全社を取得し reference/company_mapping.md と突合
  - 決算期は GET /api/1/companies/{id} の fiscal_years（期首日）を一次情報とし、
    取れなければ mapping の「決算期」列（例 "7-6月" → 7）、それも無ければ null + warning
  - has_sections は GET /api/1/sections が1件以上か
  - folder は mapping に無い情報なので空文字（後でユーザーが補完）
  - current_fiscal_year は**生成時点のキャッシュ（予備値）**。run_check.py は実行毎に
    companies/{id}.fiscal_years を引き直すので、期替わりのたびに本スクリプトを回す必要はない
  - 既存 config の手設定（folder・thresholds・active・name）は引継ぐ。
    active は新規社のみ INACTIVE_NAMES で判定／name は API 名で上書きしない（同名2社の区別）
  - has_sections だけは常に API 実態（sections の有無）で上書きする。部門を作っただけで
    付与率が実質0の社は手で false にしているため、上書き時は warning を出す（要確認）

使い方:
    python3 build_config.py            # 生成して config/companies.json を書き出す
    python3 build_config.py --dry      # 取得だけして差分・warningを表示（書き出さない）
"""

import argparse
import json
import re
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent           # monitoring/
PROJECT = BASE.parent                                    # freee-project/
sys.path.insert(0, str(PROJECT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from freee_client import FreeeClient, LOCAL_CONFIG  # noqa: E402
import checks as K                     # noqa: E402

MAPPING_MD = PROJECT / "reference" / "company_mapping.md"
CONFIG_PATH = BASE / "config" / "companies.json"
SLEEP = 0.1

# 利用者ごとの値はローカル設定 "monitoring" から読む（freee_client.load_local_config）。
_MON_CFG = LOCAL_CONFIG.get("monitoring") or {}
# 月次モニタリング対象外（active: false）で生成する事業所名（"inactive_names"。無ければ全社 active）
INACTIVE_NAMES = list(_MON_CFG.get("inactive_names") or [])
# GET /api/1/companies を呼ぶためにクライアントを起こす事業所（mapping が空のときだけ使う。"seed_company_id"）
SEED_COMPANY_ID = _MON_CFG.get("seed_company_id")


def normalize(name):
    """全角スペース・表記ゆれを吸収した照合キー。

    NFKC正規化（全角英数→半角・全角スペース→半角）＋全空白除去＋小文字化。
    """
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", str(name))
    s = re.sub(r"\s+", "", s)
    return s.lower()


def parse_mapping(md_path):
    """company_mapping.md の表を {id: {"name":..., "kubun":..., "fiscal":...}} に"""
    rows = {}
    if not md_path.exists():
        return rows
    for line in md_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 2 or not cells[0].isdigit():
            continue
        rows[int(cells[0])] = {
            "name": cells[1],
            "kubun": cells[2] if len(cells) > 2 else "",
            "fiscal": cells[3] if len(cells) > 3 else "",
        }
    return rows


def fiscal_month_from_mapping(fiscal_text):
    """'7-6月' → 7 / '1-12月' → 1。読めなければ None"""
    if not fiscal_text:
        return None
    m = re.match(r"\s*(\d{1,2})\s*[-−ー〜~]\s*(\d{1,2})", str(fiscal_text))
    return int(m.group(1)) if m and 1 <= int(m.group(1)) <= 12 else None


def fiscal_month_from_api(fiscal_years, today):
    """companies/{id}.fiscal_years から期首月を取る。

    今日を含む会計年度 → 無ければ最新（start_date最大）の会計年度を採用。

    ⚠ M2改修（2026-07-29）: 期首月は **end_date.month + 1** から導出する。
      start_date.month は設立日始まりの期でズレる。
        例: 当期 2025-09-19〜2026-07-31（設立日 9/19・決算月 7月）の社
            start_date.month = 9 → 誤り（正しい期首月は 8）
            end_date.month + 1 = 8 → 正しい
      end_date が無い場合のみ start_date.month にフォールバックする。

    戻り値: (期首月 or None, 採用したFYのdict or None)
    ※ FYの選び方は checks.pick_fiscal_year に集約（run_check.py の実行毎再取得と共用）
    """
    picked, _ = K.pick_fiscal_year(fiscal_years, today)
    if not picked:
        return None, None
    try:
        if picked.get("end_date"):
            end_month = int(picked["end_date"][5:7])
            return (1 if end_month == 12 else end_month + 1), picked
        return int(picked["start_date"][5:7]), picked
    except (ValueError, IndexError, KeyError):
        return None, picked


def decide_active(cid, prev, inactive_ids):
    """active の決定。既存 config にある社は手設定を引継ぐ（2026-09-16 対応）。

    例: ユーザー指示で active=false にした社（INACTIVE_NAMES には無い）。
    INACTIVE_NAMES だけで判定すると再生成のたびに true に戻っていた。
    新規社（既存 config に無い）だけ INACTIVE_NAMES で判定する。
    """
    if prev and isinstance(prev.get("active"), bool):
        return prev["active"]
    return cid not in inactive_ids


def decide_name(api_name, prev_name):
    """name の決定。既存 config の手入力名を API 名で上書きしない（2026-09-23 対応）。

    例: API 名がほぼ同一の2社（個人事業と法人成り後の法人など）は取り違えるため、
    ユーザーが「（個人・事業所ID）」「（法人・事業所ID）」を手で足している。
    再生成で API 名に戻ると同名2社の区別が消える（active と同じ手設定消失の系統）。

    戻り値: (採用する name, 上書きを見送った API 名 or None)
      第2要素が返ったときは差分表示に出す（黙って握り潰さない）
    """
    prev_name = (prev_name or "").strip()
    api_name = (api_name or "").strip()
    if prev_name and api_name and prev_name != api_name:
        return prev_name, api_name
    return (api_name or prev_name), None


def config_diff(existing, companies):
    """既存 config → 新 config の差分行（監視対象・期・部門の変化を目視確認するため）"""
    lines = []
    new_ids = {c["company_id"] for c in companies}
    for c in companies:
        prev = existing.get(c["company_id"])
        tag = f"{c['company_id']} {str(c.get('name') or '')[:20]}"
        if not prev:
            lines.append(f"  [新規] {tag} active={c['active']}")
            continue
        for key in ("active", "fiscal_start_month", "current_fiscal_year", "has_sections", "name"):
            if prev.get(key) != c.get(key):
                lines.append(f"  [変更] {tag} {key}: {prev.get(key)!r} → {c.get(key)!r}")
    for cid, prev in existing.items():
        if cid not in new_ids:
            lines.append(f"  [消滅] {cid} {prev.get('name')}（APIの接続社に無い）")
    return lines


def main():
    ap = argparse.ArgumentParser(description="monitoring/config/companies.json を生成（GETのみ）")
    ap.add_argument("--dry", action="store_true", help="書き出さずに結果だけ表示")
    args = ap.parse_args()

    today = datetime.now().strftime("%Y-%m-%d")
    warnings = []
    req = 0

    mapping = parse_mapping(MAPPING_MD)
    print(f"[mapping] {MAPPING_MD.name} から {len(mapping)}社を読込")

    # 既存 config の手設定（thresholds・folder）は再生成で消さない。
    # 例: c8_skip_mj（MJ API権限なしの社）は API から復元できない手設定
    existing = {}
    if CONFIG_PATH.exists():
        try:
            for c in (json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("companies") or []):
                existing[c.get("company_id")] = c
            kept = [c["company_id"] for c in existing.values() if c.get("thresholds")]
            print(f"[既存config] {len(existing)}社を読込・thresholds手設定を引継ぐ社: {kept}")
        except Exception as e:
            warnings.append(f"既存 companies.json の読込に失敗（手設定を引継げない）: {type(e).__name__}: {e}")

    # 1) 接続全社を取得（/companies は company_id 不要。任意の社でクライアントを起こす）
    seed = next(iter(mapping)) if mapping else SEED_COMPANY_ID
    if not seed:
        print("✗ 接続全社の取得に使う事業所が無い（reference/company_mapping.md か"
              "ローカル設定 monitoring.seed_company_id が要る）", file=sys.stderr)
        sys.exit(2)
    client0 = FreeeClient(seed)
    res = client0.get("/api/1/companies")
    req += 1
    api_companies = res.get("companies", [])
    print(f"[API] GET /api/1/companies → len()={len(api_companies)}件")

    api_ids = {c["id"] for c in api_companies}
    map_ids = set(mapping)
    only_api = sorted(api_ids - map_ids)
    only_map = sorted(map_ids - api_ids)
    for cid in only_api:
        nm = next((c.get("display_name") or c.get("name") for c in api_companies if c["id"] == cid), "")
        warnings.append(f"mapping未記載（APIにのみ存在）: id={cid} name={nm!r}")
    for cid in only_map:
        warnings.append(f"APIに存在しない（mappingにのみ記載）: id={cid} name={mapping[cid]['name']!r}")

    # 2) 除外5社の名称マッチング（正規化して照合）
    norm_api = {}
    for c in api_companies:
        for key in (c.get("name"), c.get("display_name")):
            if key:
                norm_api.setdefault(normalize(key), c["id"])
    norm_map = {normalize(v["name"]): k for k, v in mapping.items()}

    inactive_ids = set()
    inactive_report = []
    for nm in INACTIVE_NAMES:
        k = normalize(nm)
        cid = norm_api.get(k) or norm_map.get(k)
        if cid is None:
            # 部分一致でも探す（表記ゆれ救済）
            cand = [v for kk, v in list(norm_api.items()) + list(norm_map.items())
                    if k and (k in kk or kk in k)]
            cid = cand[0] if cand else None
            if cid is not None:
                inactive_report.append((nm, cid, "部分一致"))
            else:
                inactive_report.append((nm, None, "未マッチ"))
                warnings.append(f"除外指定の名称が照合できず: {nm!r}（active:false を適用できていない）")
                continue
        else:
            inactive_report.append((nm, cid, "完全一致(正規化後)"))
        inactive_ids.add(cid)

    # 3) 社ごとに決算期・部門運用を取得
    companies = []
    name_kept = []       # 既存configの手入力名を優先した社（差分表示用）
    for c in sorted(api_companies, key=lambda x: x["id"]):
        cid = c["id"]
        name = (c.get("name") or "").strip() or (c.get("display_name") or "").strip()
        m = mapping.get(cid, {})
        prev = existing.get(cid, {})
        entry = {
            "company_id": cid,
            "name": name or m.get("name", ""),
            "folder": prev.get("folder") or "",           # 手設定を引継ぐ
            "fiscal_start_month": None,
            "has_sections": False,
            "active": decide_active(cid, prev, inactive_ids),   # 手設定を引継ぐ（新規社のみ名称判定）
            "thresholds": dict(prev.get("thresholds") or {}),  # 手設定を引継ぐ
        }

        try:
            time.sleep(SLEEP)
            detail = client0.__class__(cid).get(f"/api/1/companies/{cid}").get("company", {})
            req += 1
            fys = detail.get("fiscal_years") or []
            fsm, picked = fiscal_month_from_api(fys, today)
            if detail.get("name"):
                entry["name"] = detail["name"].strip() or entry["name"]
            if fsm:
                entry["fiscal_start_month"] = fsm
                entry["fiscal_source"] = "api:fiscal_years"
                entry["current_fiscal_year"] = {
                    "start_date": picked.get("start_date"), "end_date": picked.get("end_date")}
                if picked.get("end_date") and picked["end_date"] < today:
                    warnings.append(
                        f"id={cid} {entry['name']}: 今日を含む会計年度が未登録"
                        f"（最新FY {picked.get('start_date')}〜{picked.get('end_date')}）")
            else:
                fsm2 = fiscal_month_from_mapping(m.get("fiscal"))
                if fsm2:
                    entry["fiscal_start_month"] = fsm2
                    entry["fiscal_source"] = "mapping"
                    warnings.append(f"id={cid} {entry['name']}: APIに会計年度なし → mapping'{m.get('fiscal')}'を採用")
                else:
                    entry["fiscal_source"] = None
                    warnings.append(f"id={cid} {entry['name']}: 決算期が取得できず null（API・mapping双方に無し）")
        except Exception as e:
            warnings.append(f"id={cid} {entry['name']}: companies/{{id}} 取得失敗 {type(e).__name__}: {e}")

        try:
            time.sleep(SLEEP)
            sec = client0.__class__(cid).get("/api/1/sections").get("sections", [])
            req += 1
            entry["has_sections"] = len(sec) > 0
            entry["sections_count"] = len(sec)
        except Exception as e:
            warnings.append(f"id={cid} {entry['name']}: sections 取得失敗 {type(e).__name__}: {e}")

        # 名称は API 名でなく既存 config の手入力名を優先（同名2社の区別用手設定の保護）
        api_name = entry["name"]
        entry["name"], dropped = decide_name(api_name, prev.get("name"))
        if dropped:
            name_kept.append((cid, entry["name"], dropped))

        # mapping と名称が乖離していれば警告（横断表を信用しすぎない）
        # ※ 比較は API 名で行う（config の手入力名と mapping を比べても意味がない）
        if m and normalize(m.get("name")) != normalize(api_name):
            warnings.append(f"id={cid}: 名称乖離 API={api_name!r} / mapping={m.get('name')!r}")

        # 手設定と自動判定が衝突している箇所は黙って上書きせず警告に出す
        if cid in inactive_ids and entry["active"]:
            warnings.append(
                f"id={cid} {entry['name']}: INACTIVE_NAMES に該当するが既存 config の "
                f"active=true を引継いだ（除外したいなら config を直接 false にする）")
        if prev.get("has_sections") is False and entry["has_sections"]:
            warnings.append(
                f"id={cid} {entry['name']}: config の has_sections=false を "
                f"API実態（sections {entry.get('sections_count')}件）で true に上書きする。"
                f"部門付与率が実質0の社は M2 で意図的に false にしている"
                f"（C4が恒久redになる）＝書き出し前に付与率を確認")

        companies.append(entry)
        flag = "除外" if not entry["active"] else "対象"
        print(f"  [{flag}] {cid:>9} {entry['name'][:26]:<28} "
              f"期首月={entry['fiscal_start_month']} 部門={entry.get('sections_count')}")

    out = {"generated_at": datetime.now().isoformat(timespec="seconds"), "companies": companies}

    print("\n" + "=" * 62)
    print(f"接続全社: {len(companies)}社 / active: {sum(1 for c in companies if c['active'])}社 / "
          f"除外: {sum(1 for c in companies if not c['active'])}社")
    print(f"決算期null: {[c['company_id'] for c in companies if not c['fiscal_start_month']]}")
    print(f"\n除外5社のマッチ結果:")
    for nm, cid, how in inactive_report:
        print(f"  {nm!r:<28} → id={cid} ({how})")
    print(f"\nwarning {len(warnings)}件:")
    for w in warnings:
        print("  ⚠", w)
    print(f"\nAPIリクエスト数: {req}")

    diff = config_diff(existing, companies)
    print(f"\n既存configとの差分 {len(diff)}件:")
    for line in diff:
        print(line)

    if name_kept:
        print(f"\n既存configの手入力名を優先（API名で上書きしない） {len(name_kept)}件:")
        for cid, kept, api_nm in name_kept:
            print(f"  [名称引継] {cid} config={kept!r} ← API={api_nm!r}")

    if args.dry:
        print("\n--dry のため書き出しません")
        return

    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n書き出し: {CONFIG_PATH}")


if __name__ == "__main__":
    main()
