"""
freee API クライアント — freee-mcp のトークンを共有して直接APIを叩く

使い方:
    from freee_client import FreeeClient
    client = FreeeClient(company_id=1000001)
    deals = client.get("/api/1/deals", {"type": "expense", "limit": 10})
    client.create_deal(deal_body)  # API登録タグ自動付与

利用者ごとの値（事業所別のAPI登録タグID・監査ログの保存先など）はリポジトリに置かず、
ローカル設定ファイル（JSON・git 管理外）から読む。探す順と形は load_local_config() と
リポジトリ直下の local_config.example.json を参照。無くても動く（既定値で動く）。
"""

import functools
import json
import os
import re
import shlex
import sys
import time
import unicodedata
import urllib.request
import urllib.parse
import urllib.error
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

try:
    import fcntl  # Unix系(mac/linux)のみ。Windowsでは None にフォールバック
except ImportError:
    fcntl = None


CONFIG_DIR = Path.home() / ".config" / "freee-mcp"
TOKENS_PATH = CONFIG_DIR / "tokens.json"
CONFIG_PATH = CONFIG_DIR / "config.json"
TOKEN_REFRESH_LOCK = CONFIG_DIR / "tokens.refresh.lock"  # 並行リフレッシュ競合の防止用
BASE_URL = "https://api.freee.co.jp"
TOKEN_URL = "https://accounts.secure.freee.co.jp/public_api/token"

# ── ローカル設定（利用者ごとの値・git 管理外） ─────────────────────────
# 探す順: ① 環境変数 FREEE_LOCAL_CONFIG のパス → ② ~/.config/freee-mcp/local_config.json
# どちらも無ければ空の設定（既定値）で動く。認証の config.json / tokens.json とは別ファイル。
# 形はリポジトリ直下の local_config.example.json（"_comment" で始まるキーは説明で、読まない）。
LOCAL_CONFIG_ENV = "FREEE_LOCAL_CONFIG"
LOCAL_CONFIG_DEFAULT = CONFIG_DIR / "local_config.json"
REPO_ROOT = Path(__file__).resolve().parent.parent       # scripts/ の1つ上＝リポジトリ直下


def local_config_path():
    """使うローカル設定ファイルのパス（無ければ None）。環境変数の指定が最優先。
    環境変数で指したファイルが無いときは既定の場所に落ちず、警告して None（取り違え防止）。"""
    env = os.environ.get(LOCAL_CONFIG_ENV)
    if env:
        p = Path(env).expanduser()
        if p.is_file():
            return p
        sys.stderr.write(f"⚠ {LOCAL_CONFIG_ENV}={env} が見つかりません（ローカル設定なしで動きます）\n")
        return None
    return LOCAL_CONFIG_DEFAULT if LOCAL_CONFIG_DEFAULT.is_file() else None


def load_local_config() -> dict:
    """ローカル設定を dict で返す。無い・読めないときは {}（道具は既定値で動く）。"""
    p = local_config_path()
    if p is None:
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        sys.stderr.write(f"⚠ ローカル設定 {p} を読めません（設定なしで動きます）: {type(e).__name__}: {e}\n")
        return {}
    return data if isinstance(data, dict) else {}


def _int_keyed(d) -> dict:
    """JSON のキー（文字列）を int にした dict。'_' で始まるキー（説明）と数字でないキーは捨てる。"""
    out = {}
    for k, v in (d or {}).items():
        if str(k).startswith("_"):
            continue
        try:
            out[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


LOCAL_CONFIG = load_local_config()

# 各事業所のAPI登録タグID（事業所ID → タグID。ローカル設定の "api_tag_ids"）。
# 表に無い事業所は GET /api/1/tags で「API登録」を探す（FreeeClient.api_tag_id）。
API_TAG_IDS = _int_keyed(LOCAL_CONFIG.get("api_tag_ids"))

# 監査ログ: MCPフック(freee_audit_log.py)と同じjsonlに追記する。
# ローカル設定 "audit_log_dir" で場所を固定できる（作業コピーから動かしても同じ場所に書くため）。
# 無ければリポジトリ直下の logs/。
AUDIT_LOG_DIR = (Path(LOCAL_CONFIG["audit_log_dir"]).expanduser()
                 if LOCAL_CONFIG.get("audit_log_dir") else REPO_ROOT / "logs")

# selftest（疎通確認）で GET する事業所。ローカル設定 "selftest_company_id"。
SELFTEST_COMPANY_ID = LOCAL_CONFIG.get("selftest_company_id")
_AUDIT_SUMMARY_FIELDS = (
    "type", "issue_date", "due_date", "partner_id", "partner_code",
    "ref_number", "company_id", "deal_id", "tag_ids",
    "from_walletable_type", "from_walletable_id",
    "walletable_type", "walletable_id",
    "name", "code",
)


def _summarize_body(body):
    """MCPフックの summarize_body と互換のロジック"""
    if not isinstance(body, dict):
        return {"_raw_type": type(body).__name__}
    summary = {}
    for k in _AUDIT_SUMMARY_FIELDS:
        if k in body:
            summary[k] = body[k]
    if isinstance(body.get("details"), list):
        details = body["details"]
        total = 0
        for d in details:
            if isinstance(d, dict):
                amt = d.get("amount") or 0
                if isinstance(amt, (int, float)):
                    total += amt
        summary["details_count"] = len(details)
        summary["details_total"] = total
        summary["details_account_ids"] = [
            d.get("account_item_id") for d in details if isinstance(d, dict)
        ]
    if isinstance(body.get("payments"), list):
        payments = body["payments"]
        summary["payments_count"] = len(payments)
        summary["has_payments"] = len(payments) > 0
        if payments:
            summary["payment_walletable_types"] = [
                p.get("from_walletable_type") for p in payments if isinstance(p, dict)
            ]
    else:
        summary["has_payments"] = False
    if "amount" in body and "details" not in body:
        summary["amount"] = body["amount"]
    # 振替（transfers）の新形式 to_walletables[]（2026-10-27〜）。トップレベル amount が無いため
    # 件数と合計を残す（旧形式は上の amount で残る）
    if isinstance(body.get("to_walletables"), list):
        rows = [r for r in body["to_walletables"] if isinstance(r, dict)]
        summary["to_walletables_count"] = len(rows)
        summary["to_walletables_total"] = sum(
            r["amount"] for r in rows
            if isinstance(r.get("amount"), (int, float)) and not isinstance(r.get("amount"), bool))
    # 消込（POST /wallet_txns/{id}/reconcile・2026-10-27〜）。明細IDはパスに残る。
    # 取消（reset）の手掛かりになるよう、紐づけた deal と差額取引の行を残す
    if isinstance(body.get("deals"), list):
        rows = [r for r in body["deals"] if isinstance(r, dict)]
        summary["reconcile_deal_ids"] = [r.get("deal_id") for r in rows]
        summary["reconcile_deals_total"] = sum(
            r["amount"] for r in rows
            if isinstance(r.get("amount"), (int, float)) and not isinstance(r.get("amount"), bool))
    adj = body.get("adjustment_deal")
    if isinstance(adj, dict):
        lines = [r for r in (adj.get("deal_lines") or []) if isinstance(r, dict)]
        summary["adjustment"] = {
            "issue_date": adj.get("issue_date"), "partner_id": adj.get("partner_id"),
            "ref": adj.get("ref"), "lines_count": len(lines),
            "lines_total": sum(
                r["amount"] for r in lines
                if isinstance(r.get("amount"), (int, float))
                and not isinstance(r.get("amount"), bool)),
            "account_ids": [r.get("account_item_id") for r in lines],
        }
    # 明細から取引（POST /wallet_txns/{id}/create_deal・2026-10-27〜）。行はトップレベルの deal_lines
    if isinstance(body.get("deal_lines"), list):
        lines = [r for r in body["deal_lines"] if isinstance(r, dict)]
        summary["deal_lines_count"] = len(lines)
        summary["deal_lines_total"] = sum(
            r["amount"] for r in lines
            if isinstance(r.get("amount"), (int, float)) and not isinstance(r.get("amount"), bool))
        summary["deal_lines_account_ids"] = [r.get("account_item_id") for r in lines]
        if "ref" in body:
            summary["ref"] = body.get("ref")
    # 明細から振替（POST /wallet_txns/{id}/create_transfer・2026-11-24〜）。明細IDはパスに残る
    frm = body.get("transfer_from_line")
    if isinstance(frm, dict):
        summary["transfer_from"] = [frm.get("walletable_type"), frm.get("walletable_id")]
    if isinstance(body.get("transfer_to_lines"), list):
        rows = [r for r in body["transfer_to_lines"] if isinstance(r, dict)]
        summary["transfer_to"] = [[r.get("walletable_type"), r.get("walletable_id"), r.get("amount")]
                                  for r in rows]
    if isinstance(body.get("charge_lines"), list):
        rows = [r for r in body["charge_lines"] if isinstance(r, dict)]
        summary["charge_lines"] = [[r.get("line_type"), r.get("account_item_id"), r.get("amount")]
                                   for r in rows]
    # 自動登録ルールの一括適用（POST /user_matchers/apply・2026-10-27〜）
    if isinstance(body.get("wallet_txn_ids"), list):
        summary["wallet_txn_ids"] = list(body["wallet_txn_ids"])
    return summary


def _write_audit_log(record: dict):
    """監査ログ書き込み(失敗時もメイン処理は止めない)"""
    try:
        AUDIT_LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file = AUDIT_LOG_DIR / f"audit_{datetime.now().strftime('%Y-%m')}.jsonl"
        with log_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        sys.stderr.write(f"[freee_client audit] write failed: {e}\n")


# ── ロットID（一括実行の管理番号） ───────────────────────────────
# 形式: L{YYYYMMDD}-{nonce}   例: L20260729-3f9a1b2c
# 承認ゲートの nonce をそのまま流用する＝「承認1回」と「登録されたレコード群」が
# 1対1で紐づく。新しい採番機構は増やさない（仕様書 20260729）。
def _make_lot_id(nonce: str, today=None) -> str:
    """nonce からロットIDを組み立てる。today は差し替え可（テスト用）。"""
    d = today or datetime.now()
    return f"L{d.strftime('%Y%m%d')}-{nonce}"


# find_lot（ロット取消用の検索）の対象 kind。監査ログ bulk_lot 行の kind と同じ値
_FIND_LOT_KINDS = ("deal", "journal")

# 振替伝票（MJ）の同日連番（2026-11-12）。
# freee は振替伝票の「日付 × 伝票番号（ref_number）」を一意として扱い、同じ組み合わせの2本目を
# 400「日付 … と伝票番号 … の組み合わせが同じ伝票がすでに存在します。」で拒否する（deal の管理番号に
# この制約は無い）。ロットIDは18文字・ref_number の上限は20文字なので、同じ issue_date の2本目以降に
# 2文字の36進連番（01〜zz）を付ける: 1本目 L20261104-226f2bec / 2本目 L20261104-226f2bec01 …
# 同日 1本目＋1,295本＝1,296本まで。超えたら validate で ✗（ジョブを分ける）。
_LOT_SEQ_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_LOT_SEQ_MAX = len(_LOT_SEQ_DIGITS) ** 2 - 1   # 1295（＝連番 zz）


def _lot_seq_suffix(n: int) -> str:
    """同日 n 本目（0始まり）の連番。0 は空（1本目はロットIDそのまま）。1〜1295 → '01'〜'zz'。"""
    if n <= 0:
        return ""
    if n > _LOT_SEQ_MAX:
        raise ValueError(f"同日の連番は {_LOT_SEQ_MAX}（zz）まで: {n}")
    return _LOT_SEQ_DIGITS[n // 36] + _LOT_SEQ_DIGITS[n % 36]


def _lot_ref_matches(ref, lot_id: str) -> bool:
    """管理番号 ref がロット lot_id のもの（＝lot_id そのもの、または lot_id＋2文字の36進連番
    '01'〜'zz'）か。ロットIDは固定長18文字なので「先頭が lot_id・残りがちょうど連番2文字」で判定し、
    別ロット・手書きの番号を拾わない（'00' は採番しないので対象外）。"""
    r = str(ref or "")
    if r == lot_id:
        return True
    if len(r) != len(lot_id) + 2 or not r.startswith(lot_id):
        return False
    suf = r[len(lot_id):]
    return all(ch in _LOT_SEQ_DIGITS for ch in suf) and suf != "00"


# ── インボイス経過措置の税区分（控80/控70/控50/控30）─────────────────
# 免税事業者等（適格請求書発行事業者以外）からの課税仕入れの控除割合は「課税仕入れの日」で決まる。
# 境界日を直すときはこのタプルだけを書き換える（validate_before_post が参照する唯一の定数）。
#   (開始日, 終了日(当日を含む), 控除割合%)。期間外（開始前・終了後）は経過措置なし。
#   出典: 国税庁「インボイス制度に関するお知らせ 令和8年度税制改正特集」令和8年9月
#        （30% の終期 2031-09-30 も令和8年度改正で確定。2031-10-01 以後は控除不可）
_EXEMPT_RATE_PERIODS = (
    ("2023-10-01", "2026-09-30", 80),
    ("2026-10-01", "2028-09-30", 70),
    ("2028-10-01", "2030-09-30", 50),
    ("2030-10-01", "2031-09-30", 30),
)

# 税区分コード → (区分キー, 割合) の静的表（2026-10-27 GET /api/1/taxes/codes 実測の範囲規則から生成）。
# 番号はグローバル固定（全事業所同じ）。区分は 24 種
# （5%/8%/軽8%/10% × 課対仕入・非対仕入・共対仕入 × 仕入/仕入返還）で、並び順は全割合で共通:
#   183〜230: 控80 と 控50 の交互（奇数=80・偶数=50。183+2k が控80、184+2k が控50）
#   231〜254: 控70（231+k）  ／ 255〜278: 控30（255+k）
#   実測で確認済みの対応: 控80 189/205/187/203 → 控70 234/242/233/241（k=3/11/2/10）
#   ※ 控50・控30 の区分対応は範囲規則からの推定。load_context(["taxes"]) で税区分を
#     読み込んだ場合は API の name（*_exempt_NN）による対応で上書きされる（_set_exempt_taxes）。
_EXEMPT_CATEGORY_COUNT = 24


def _build_exempt_code_table():
    """静的表 (by_code, by_cat) を作る。by_code: {code: (区分キー, 割合)} / by_cat: {区分キー: {割合: code}}"""
    by_code, by_cat = {}, {}
    for k in range(_EXEMPT_CATEGORY_COUNT):
        sib = {80: 183 + 2 * k, 50: 184 + 2 * k, 70: 231 + k, 30: 255 + k}
        by_cat[k] = sib
        for rate, code in sib.items():
            by_code[code] = (k, rate)
    return by_code, by_cat


_EXEMPT_CODE_TABLE, _EXEMPT_CATEGORY_TABLE = _build_exempt_code_table()

# 税区分名から割合を読む: name「purchase_with_tax_10_exempt_80」/ name_ja「課対仕入（控80）10%」
_EXEMPT_NAME_RE = re.compile(r"_exempt_(\d{2})(?!\d)")
_EXEMPT_NAME_JA_RE = re.compile(r"控(\d{2})")


def _today_iso() -> str:
    """今日の日付 YYYY-MM-DD（user_matcher の経過措置判定用。テストで差し替える）。"""
    return datetime.now().strftime("%Y-%m-%d")


def _exempt_rate_for_date(d: str):
    """日付 YYYY-MM-DD の経過措置割合（期間外は None）。"""
    for start, end, rate in _EXEMPT_RATE_PERIODS:
        if start <= d <= end:
            return rate
    return None


# 自動登録ルールの一括適用（POST /api/1/user_matchers/apply）の上限。CLI（_exec_op）とクラスで共用する
#   （CLI はモジュール global の FreeeClient を参照し、テストでは Fake に差し替わるのでモジュール定数に置く）
_APPLY_MAX_IDS = 1000          # wallet_txn_ids の maxItems（OpenAPI）
_APPLY_MAX_WAIT = 600          # wait_seconds の上限（秒）


class _ReconcileFatal(Exception):
    """消込系 op（reconcile_wallet_txns / reset_wallet_txns / create_deal_from_wallet_txns /
    create_transfer_from_wallet_txns /
    apply_user_matchers / ignore_wallet_txns）の**全体停止**シグナル。
    プラン限定（not_available_plan_limited_app）・401/403・429・5xx・通信断など、
    続けても同じ失敗を繰り返すか状態が不明になるエラーで投げる（item 単位の ✗ とは別）。"""


class FreeeClient:
    def __init__(self, company_id: int):
        self.company_id = company_id
        self._load_config()
        self._load_tokens()

    def _load_config(self):
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        self._client_id = cfg["clientId"]
        self._client_secret = cfg["clientSecret"]

    def _load_tokens(self):
        with open(TOKENS_PATH) as f:
            self._tokens = json.load(f)

    def _is_expired(self) -> bool:
        return time.time() * 1000 >= self._tokens["expires_at"]

    def _refresh(self):
        """実際のトークン更新。invalid_grant(他プロセスが先に更新済→refresh_token無効化)
        の場合は tokens.json を再読込し、有効なら成功扱いにする(並行競合の吸収)。"""
        data = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": self._tokens["refresh_token"],
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
        try:
            # timeout 必須: launchd/cron の無人実行でソケットが無応答のまま
            # 永久ハングする（既定は無制限）のを防ぐ
            with urllib.request.urlopen(req, timeout=30) as resp:
                new = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode()
            if e.code in (400, 401) and "invalid_grant" in body:
                # 他プロセスが先に更新した可能性 → 再読込して有効ならそれを使う
                try:
                    self._load_tokens()
                except Exception:
                    pass
                if not self._is_expired():
                    print("トークン: 他プロセスの更新を検出し再読込（競合吸収）")
                    return
            raise
        self._tokens.update({
            "access_token": new["access_token"],
            "refresh_token": new.get("refresh_token", self._tokens["refresh_token"]),
            "expires_at": int(time.time() * 1000) + new["expires_in"] * 1000,
            "token_type": "bearer",
        })
        # アトミック書込み: 一時ファイルへ書いて fsync → os.replace で差し替える。
        # 直接 open(TOKENS_PATH,"w") だと (a) 並行プロセスが truncate 直後の
        # 空/途中JSONを読んで壊れる (b) 書込み中にSIGKILL/電源断で0バイトの
        # tokens.json が永続化し以後すべての実行が不能になる、の2つが起きる。
        tmp_path = TOKENS_PATH.with_suffix(".tmp")
        with open(tmp_path, "w") as f:
            json.dump(self._tokens, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, TOKENS_PATH)
        print("トークンをリフレッシュしました")

    def _refresh_locked(self):
        """並行プロセス間で安全にトークン更新する。
        - tokens.refresh.lock を排他ロック(非ブロッキング・最大5秒リトライ)
        - ロック取得後に tokens.json を再読込し、他プロセスが既に更新済なら何もしない
        - flock 不可環境(Windows等)やロック取得失敗時も _refresh の競合吸収で安全に倒れる
        """
        lock_f = None
        locked = False
        try:
            try:
                lock_f = open(TOKEN_REFRESH_LOCK, "w")
            except Exception:
                lock_f = None
            if lock_f is not None and fcntl is not None:
                for _ in range(50):  # 0.1s × 50 = 最大5秒待機
                    try:
                        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError:
                        time.sleep(0.1)
            # ロック取得後(または取得できなくても): 他プロセスが更新済か再確認
            try:
                self._load_tokens()
            except Exception:
                pass
            if not self._is_expired():
                return  # 他プロセスが更新してくれた
            self._refresh()
        finally:
            if lock_f is not None:
                try:
                    if locked and fcntl is not None:
                        fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_f.close()

    @property
    def _access_token(self) -> str:
        if self._is_expired():
            self._refresh_locked()
        return self._tokens["access_token"]

    # 実行時に解決した API登録タグID のキャッシュ (company_id -> id or None)。
    # プロセス内で会社ごと1回だけ GET する。
    _TAG_CACHE: dict = {}
    API_TAG_NAME = "API登録"
    # True のとき _inject_api_tag が API登録タグを足さない（既存 tag_ids はそのまま再送）。
    # CLI では job 直下 "no_api_tag": true のときだけ、既存の編集系 op（_NO_API_TAG_OPS）の実行中に立つ
    # （2026-11-12: 提出済みの元帳CSVと一致させたい備考だけの修正でも、メモタグ欄が変わってしまうため）
    no_api_tag = False

    @property
    def api_tag_id(self) -> int | None:
        """API登録タグIDを解決する。
        1. ハードコード辞書 API_TAG_IDS（高速・オーバーライド）
        2. メモリキャッシュ
        3. GET /api/1/tags から name=="API登録" を探す（会社が増えても改修不要）
        見つからなければ None（タグ未作成の会社）。"""
        if self.company_id in API_TAG_IDS:
            return API_TAG_IDS[self.company_id]
        if self.company_id in FreeeClient._TAG_CACHE:
            return FreeeClient._TAG_CACHE[self.company_id]
        tid = self._resolve_api_tag()
        FreeeClient._TAG_CACHE[self.company_id] = tid
        if tid is None:
            sys.stderr.write(
                f"⚠ company_id={self.company_id} に「{self.API_TAG_NAME}」タグが見つかりません。"
                f"freeeでタグを作成するかローカル設定の api_tag_ids に追加してください\n")
        return tid

    def _resolve_api_tag(self) -> int | None:
        """GET /api/1/tags をページングして name=="API登録" のIDを返す。"""
        offset = 0
        try:
            while True:
                tags = self.get("/api/1/tags", {"limit": 100, "offset": offset}).get("tags", [])
                for t in tags:
                    if (t.get("name") or "") == self.API_TAG_NAME:
                        return t.get("id")
                if len(tags) < 100:
                    return None
                offset += 100
                if offset > 1000:  # 安全弁
                    return None
        except Exception as e:
            sys.stderr.write(f"[api_tag_id] タグ解決失敗 company_id={self.company_id}: {e}\n")
            return None

    # ── HTTP メソッド ──

    def _request(self, method: str, path: str, query: dict = None, body: dict = None,
                 company_query: bool = True) -> dict:
        """HTTP の共通入口。

        company_query: 既定 True＝従来どおり URL のクエリに company_id を自動付与する
          （query が None/空なら `?company_id=` を足し、query があれば setdefault）。
          False のときは company_id を**クエリに一切足さない**（query があればそのまま送る）。
          消込系（POST /api/1/wallet_txns/{id}/reconcile・reset 等 2026-10-26 公開の7本）は
          company_id を **body だけ**で受け、クエリに付くと 400「[company_id] 定義されていない
          クエリパラメータです」になるため、それらの呼び出しだけ False にする
          （2026-10-26 公開の消込API の仕様）。
          パスを `?` で終えて自動付与を逃がす回避は使わない（意図が読めない）。

        HTTPError は従来どおり print して raise する。読み済みの本文は例外の
        `freee_body` 属性に載せる（HTTPError の本文は1回しか読めないため、呼び出し側で
        409/403 等を本文込みで分岐できるようにする。既存の挙動は不変）。
        """
        url = BASE_URL + path
        if query:
            # company_id を自動付与（company_query=False のときは付けない）
            if company_query:
                query.setdefault("company_id", self.company_id)
            url += "?" + urllib.parse.urlencode(query)
        elif company_query and "?" not in url:
            url += "?" + urllib.parse.urlencode({"company_id": self.company_id})

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        is_write = method.upper() in ("POST", "PUT", "DELETE", "PATCH")
        # ※ かつてここで全書込みに self._strip_none() を二重適用していたが、
        #    範囲が広すぎる(partners 等で null に意味があるエンドポイントへ将来流用
        #    したとき「明示クリア」が黙って省略に化けるリスク)ため撤去。
        #    deal の null reject 対策は method-level (patch_deals/edit_deal_details_bulk)
        #    で完結している。他のエンドポイントを書き始めるときは、その method 側で
        #    必要に応じて strip を入れること。
        data = json.dumps(body).encode() if body else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)

        try:
            # timeout 必須: launchd/cron の無人実行でのサイレントハング防止
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp_body = resp.read()
                result = json.loads(resp_body) if resp_body else {}
            if is_write:
                _write_audit_log({
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "tool": f"client_{method.lower()}",
                    "service": "accounting",
                    "path": path,
                    "query": query,
                    "body_summary": _summarize_body(body),
                    "success": True,
                    "session_id": os.environ.get("CLAUDE_SESSION_ID"),
                    "cwd": os.getcwd(),
                })
            return result
        except urllib.error.HTTPError as e:
            error_body = e.read().decode()
            # 本文は1回しか読めない → 呼び出し側の分岐用に例外へ載せておく（挙動は不変）
            e.freee_body = error_body
            print(f"API エラー {e.code}: {error_body}")
            if is_write:
                _write_audit_log({
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "tool": f"client_{method.lower()}",
                    "service": "accounting",
                    "path": path,
                    "query": query,
                    "body_summary": _summarize_body(body),
                    "success": False,
                    "error": f"HTTP {e.code}: {error_body[:500]}",
                    "session_id": os.environ.get("CLAUDE_SESSION_ID"),
                    "cwd": os.getcwd(),
                })
            raise

    def get(self, path: str, query: dict = None) -> dict:
        """単発GET（1ページだけ）。

        ⚠ 一覧系エンドポイントでは **返却件数が limit と同数なら続きがある**。
        全件が必要な調査（残高照合・未処理明細の洗い出し・「該当なし」判定）では
        必ず `get_all()` を使うこと。ここで len(rows)==limit を見て自動警告することは
        意図的にしていない（応答形が多様でリストの特定が不安定＝誤警告のリスクが高い。
        2026-09-23 判断。詳細は手順書（docs/cli.md）「対応範囲と限界」）。
        """
        return self._request("GET", path, query=query)

    def get_all(self, path: str, key: str, params: dict = None,
                limit: int = 100) -> list[dict]:
        """一覧GETを offset ページングで全件取得する汎用経路（素の一覧GET用の公式入口）。

        limit=100 truncation 罠の構造対策（2026-07-28「wallet_txns は
        limit=100 で truncate される」＝該当月に実在する wallet_txn を
        「見つからない」と2度誤判定した実害）。
        freee は limit を超える分をサイレントに落とすだけでエラーを返さないため、
        単発GETの結果で「0件＝該当なし」と判定すると必ずこの事故を踏む。

        引数:
          path   例 "/api/1/wallet_txns"
          key    レスポンスの一覧キー 例 "wallet_txns" / "deals" / "partners"
          params 絞込クエリ（company_id は _request が自動付与）。
                 `offset` を入れた場合は **開始位置** として使う。
                 `limit` は本引数と衝突するため ValueError で拒否する。
          limit  1ページの件数。**エンドポイントごとの最大値は OpenAPI で確認すること**
                 （wallet_txns/deals=100・manual_journals=500・partners/items/tags=3000）。
                 最大値を超える値を渡すと freee 側で丸められ、`len(page)==limit` が
                 永遠に成立せず1ページで打ち切られる（＝取りこぼす）。

        戻り値: 全ページを連結した list。`len(page) < limit` になったページで終了。
        安全弁: offset > 50000 で警告を出して打切り（無限ループ・暴走GET防止）。

        ⚠ limit/offset を持たないエンドポイント（account_items / walletables / sections /
          taxes/codes 等。OpenAPI の GET parameters で確認）には使わない。offset が無視されて
          同じ全件が返り続ける（2026-10-27 load_context で実害。素の get() を1回）。
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError(f"limit は 1以上の整数: {limit!r}")
        base = dict(params or {})
        if "limit" in base:
            raise ValueError("params の limit は不可。get_all(..., limit=N) 引数で指定する")
        offset = base.pop("offset", 0)
        rows = []
        while True:
            page = self.get(path, {**base, "limit": limit, "offset": offset}).get(key, [])
            if not isinstance(page, list):
                raise ValueError(
                    f"レスポンスの {key!r} が list ではない（key名を確認）: {type(page).__name__}")
            rows.extend(page)
            if len(page) < limit:
                break
            offset += limit
            if offset > 50000:
                print(f"⚠ get_all {path}: offset>50000 で打切り（{len(rows)}件取得済）。"
                      f"params で期間・口座を絞って再取得すること")
                break
        return rows

    def post(self, path: str, body: dict, query: dict = None,
             company_query: bool = True) -> dict:
        """POST。query は省略可（既定 None＝従来どおり _request が company_id だけ付与）。
        company_id を **query** で要求するエンドポイント（user_matchers 等）向けに、
        呼び出し側から明示できるようにした省略可能引数。既存呼び出しの挙動は不変。

        company_query=False: company_id をクエリに付けない（body だけで受ける消込系
        wallet_txns/{id}/reconcile・reset 等。クエリに付くと 400）。body に company_id を入れること。
        ※ 既定 True のときは _request に company_query を渡さない＝_request を差し替えた
          既存のテスト用スタブ（旧シグネチャ）がそのまま動く。"""
        if company_query:
            return self._request("POST", path, query=query, body=body)
        return self._request("POST", path, query=query, body=body, company_query=False)

    def put(self, path: str, body: dict, query: dict = None) -> dict:
        """PUT。query は省略可（post と同じ理由の省略可能引数。既存呼び出しの挙動は不変）。"""
        return self._request("PUT", path, query=query, body=body)

    def delete(self, path: str, query: dict = None) -> dict:
        return self._request("DELETE", path, query=query)

    # ── deal 操作（API登録タグ自動付与） ──

    def _inject_api_tag(self, details: list[dict]) -> list[dict]:
        """全detailsにAPI登録タグを自動付与（呼び出し元のdictは書き換えない）。

        戻り値は常に**新しいlist＋各要素の浅いコピー**。以前は引数のdictを
        その場で書き換えていたため、dry_run で確認表を作った時点で呼び出し元の
        job/items 側 dict にも tag_ids が混入し、「dry_runしただけなのに元データが
        変わる」「同じ items を再利用すると差分表示が狂う」原因になっていた。
        既存の呼び出しは全て戻り値を body["details"] に代入しているため影響なし。

        self.no_api_tag が True なら何も足さずコピーだけ返す（既存 tag_ids はそのまま＝タグは変わらない）。
        """
        details = [dict(d) if isinstance(d, dict) else d for d in details]
        if getattr(self, "no_api_tag", False):
            return details
        tag_id = self.api_tag_id
        if tag_id is None:
            print(f"⚠ company_id={self.company_id} のAPI登録タグIDが未登録です")
            print(f"  ローカル設定（local_config.json）の api_tag_ids に追加してください")
            return details
        for det in details:
            if not isinstance(det, dict):
                continue
            tags = det.get("tag_ids")
            # det.get(k, []) は キー欠落時のみ []。値が None ならNoneを返す → in/append でTypeError。
            # GET レスポンスの details に tag_ids: null が混入しても安全に動くよう明示防御。
            # list(...) でコピー: dict(d) は浅いコピーなので tag_ids のlist実体は
            # 呼び出し元と共有されたまま。append すると元listを汚すため必ず複製する。
            if not isinstance(tags, list):
                tags = []
            else:
                tags = list(tags)
            if tag_id not in tags:
                tags.append(tag_id)
            det["tag_ids"] = tags
        return details

    def create_deal(self, body: dict) -> dict:
        """POST /api/1/deals — API登録タグ自動付与・null再帰strip"""
        body.setdefault("company_id", self.company_id)
        if "details" in body:
            body["details"] = self._inject_api_tag(body["details"])
        # null再帰strip: OpenAPI上 nullable=True は partner_id/partner_code のみ。
        # description/item_id/section_id 等に null が混入すると freee が 400 を返す
        body = self._strip_none(body)
        result = self.post("/api/1/deals", body)
        deal = result.get("deal", {})
        # amount が None/欠落でも print で落とさない。POST 成功後の TypeError は
        # 「失敗に見える成功」を作り、再試行＝二重登録に直結するため必ず握る。
        print(f"  作成: deal_id={deal.get('id')} date={deal.get('issue_date')} "
              f"amt={(deal.get('amount') or 0):,}")
        return result

    def update_deal(self, deal_id: int, body: dict) -> dict:
        """PUT /api/1/deals/{id} — API登録タグ自動付与・null再帰strip"""
        body.setdefault("company_id", self.company_id)
        if "details" in body:
            body["details"] = self._inject_api_tag(body["details"])
        body = self._strip_none(body)
        result = self.put(f"/api/1/deals/{deal_id}", body)
        deal = result.get("deal", {})
        # 同上（PUT成功後の print クラッシュ → 再試行による二重更新を防ぐ）
        print(f"  更新: deal_id={deal.get('id')} date={deal.get('issue_date')} "
              f"amt={(deal.get('amount') or 0):,}")
        return result

    def get_deal(self, deal_id: int) -> dict:
        """GET /api/1/deals/{id} 単一取得。"""
        result = self.get(f"/api/1/deals/{deal_id}")
        return result.get("deal", {})

    # ── 既存deal の明細差し替え (GET→merge→PUT で安全) ──
    # 除去するフィールド (OpenAPI dealUpdateParams 準拠で確認済み):
    #   - id: URLパラメータなのでbodyに不要
    #   - company_id: update_deal() が setdefault で別途付与
    #   - txn_number/amount/due_amount/status: 派生・read-only
    #   - created_at/updated_at/deal_origins/renews/renew_target_*: レスポンス専用
    #   - payments: 既存決済の上書き禁止 (銀行同期破壊防止)
    # ※ type/issue_date/partner_id/ref_number は dealUpdateParams の有効プロパティ
    #    (type/issue_date は必須) → strip しない
    #   - partner_code: GET応答は partner_id と partner_code を両方返すが、PUT では
    #     「partner_id と partner_code はどちらか一方だけ」制約があり両方送ると400。
    #     partner_id を採用するため partner_code は strip する。(2026-05 実測で400実害)
    #   - receipts: GET応答専用のオブジェクト配列。PUT(dealUpdateParams)の正規プロパティは
    #     receipt_ids(integer配列)。receipts をそのまま送っても証憑は維持されないため
    #     strip し、receipt_ids として自動継承する(継承しないと証憑が外れる)。
    #   - deal_origin_name / accruals: GET応答専用(dealUpdateParams に無い)
    _DEAL_PUT_STRIP_FIELDS = (
        "id", "company_id", "txn_number", "amount", "due_amount", "status",
        "created_at", "updated_at",
        "deal_origins", "renews", "renew_target_id", "renew_target_ids",
        "payments", "partner_code",
        "receipts", "deal_origin_name", "accruals",
    )

    # OpenAPI dealUpdateParams.details[] の有効プロパティ (ホワイトリスト。
    # entry_side は無い＝貸借は amount の符号で表現する)
    _DEAL_DETAIL_PUT_ALLOWED = (
        "id", "tax_code", "account_item_id", "amount", "item_id", "section_id",
        "partner_id", "tag_ids", "segment_1_tag_id", "segment_2_tag_id",
        "segment_3_tag_id", "description", "vat",
    )

    # ── GET応答(entry_side+正値) → 符号付き金額 の復元 ──
    # GET /deals/{id} の details は entry_side + 正値、PUT(dealUpdateParams)は符号で貸借を表す。
    # 「GET側の単純合計」と「送信側の符号付き合計」を突き合わせると複合仕訳で必ず食い違い、
    # dry_run/verify に毎回⚠が出て**オオカミ少年化**する（2026-07 実測: 49件全件正常でも
    # 複合仕訳12件に⚠）。
    # → GET応答由来の側は必ずこの規則で符号を復元してから比較・表示する。
    @staticmethod
    def _signed_detail_amount(detail: dict, deal_type: str) -> int:
        """GET応答の detail 1行を符号付き金額に変換する純関数。
        expense×credit行 / income×debit行 が負値（_transform_details_inplace と同一規則）。"""
        amt = detail.get("amount") or 0
        neg = ((deal_type == "expense" and detail.get("entry_side") == "credit")
               or (deal_type == "income" and detail.get("entry_side") == "debit"))
        return -abs(amt) if neg else amt

    @staticmethod
    def _signed_details_total(details, deal_type: str) -> int:
        """GET応答の details 配列の符号付き合計（= deal.amount と一致するのが正常）。"""
        return sum(FreeeClient._signed_detail_amount(d, deal_type)
                   for d in (details or []) if isinstance(d, dict))

    # deal 明細の「ID とコード」の7組（2026-10-26 版スキーマで確認・2026-10-27）。
    #   - deal（GET 応答）.details[] は各 *_id に加えて *_code を返す（コード利用設定が無効なら null）
    #   - dealCreateParams.details[] は *_code を「ID の代わりに」受け付け、同時指定は不可
    #   - dealUpdateParams.details[] には *_code が**1つも無い**（PUT はIDでしか指定できない）
    # → GET→PUT では *_code を落とす（_deal_details_for_put）。キー名は MJ と同じ7組。
    _DEAL_ID_CODE_PAIRS = (
        ("partner_id", "partner_code"),
        ("account_item_id", "account_item_code"),
        ("item_id", "item_code"),
        ("section_id", "section_code"),
        ("segment_1_tag_id", "segment_1_tag_code"),
        ("segment_2_tag_id", "segment_2_tag_code"),
        ("segment_3_tag_id", "segment_3_tag_code"),
    )

    @staticmethod
    def _deal_details_for_put(details, deal_type: str, orig_details=None,
                              get_form: bool = True) -> tuple[list, list]:
        """deal の明細を PUT（dealUpdateParams.details[]）用に整える純関数 → (details, errors)。

        patch_deals / shift_issue_date（GET 応答の明細をそのまま PUT していた）と
        edit_deal_details_bulk（明細の id しか落としていなかった）の共通処理
        （2026-10-27 改修）。

        各行の処理:
          1. コードだけの指定（*_code があり対応する *_id が無い）→ errors。dealUpdateParams に
             *_code は無く、黙って落とすと「変えたつもりで変わらない PUT」になるため止める
          2. *_id があれば *_code を落とす（_resolve_id_code_exclusivity・_DEAL_ID_CODE_PAIRS）
          3. get_form=True かつ行に entry_side がある（＝GET 応答形式: entry_side＋正値）なら
             amount を符号付きに変換し（_signed_detail_amount と同一規則・-abs なので二重変換しない）、
             vat は _transform_details_inplace と同じ規則で送らない行を決める:
             (a) 負値に変換した行 (b) vat が 0/None の行 (c) orig_details の同じ id の行から
             tax_code が変わった行 → freee の自動計算に委ねる（0税率区分への vat 指定は400）
             get_form=False（利用者が符号付きで渡す edit_deal_details_bulk）は金額・vat に触らない
          4. ホワイトリスト _DEAL_DETAIL_PUT_ALLOWED で絞る（entry_side・*_code など GET 応答
             専用キーを落とす。id は残す＝落とすかどうかは呼び出し側の意味論）
        元の dict は書き換えない。dict でない要素は捨てる。
        """
        allowed = set(FreeeClient._DEAL_DETAIL_PUT_ALLOWED)
        orig_by_id = {o.get("id"): o for o in (orig_details or [])
                      if isinstance(o, dict) and o.get("id") is not None}
        out, errors = [], []
        for j, d in enumerate(details or []):
            if not isinstance(d, dict):
                continue
            for id_k, code_k in FreeeClient._DEAL_ID_CODE_PAIRS:
                if d.get(code_k) not in (None, "") and d.get(id_k) is None:
                    errors.append(
                        f"details[{j}] {code_k}={d.get(code_k)!r} だけの指定は取引の更新(PUT)では"
                        f"使えない（dealUpdateParams に *_code は無い）。{id_k} で指定する")
            d2 = FreeeClient._resolve_id_code_exclusivity(d, FreeeClient._DEAL_ID_CODE_PAIRS)
            d2 = dict(d2)
            if get_form and "entry_side" in d2:
                # 「反対側の行」の判定は _transform_details_inplace と同じ式（金額0の行も含めて一致させる）
                negative = ((deal_type == "expense" and d2.get("entry_side") == "credit")
                            or (deal_type == "income" and d2.get("entry_side") == "debit"))
                if "amount" in d2:
                    d2["amount"] = FreeeClient._signed_detail_amount(d2, deal_type)
                orig = orig_by_id.get(d2.get("id"))
                tax_changed = (orig is not None and "tax_code" in d2
                               and d2.get("tax_code") != orig.get("tax_code"))
                if negative or d2.get("vat") in (None, 0) or tax_changed:
                    d2.pop("vat", None)
            out.append({k: v for k, v in d2.items() if k in allowed})
        return out, errors

    @staticmethod
    def _strip_none(obj):
        """再帰的に None 値のキー/要素を取り除く(辞書のキー値・配列要素 両方)。

        freee は 2026-05-20 以降、PUT/POST body 内の null を 400 で拒否するように
        検証強化した(OpenAPI 上 nullable=True なのは receipt_ids 等ごく一部のみ)。
        GET で取得した既存 deal には due_date / partner_id / ref_number が null で、
        details 内の各明細にも item_id / section_id 等が null で含まれるため、
        body 全体に再帰適用する必要がある。

        例:
          {"due_date": None, "details": [{"item_id": None, "amount": 100}]}
          → {"details": [{"amount": 100}]}

        ※ 「null をセットして既存値をクリアする」用途は freee 側で受け付けないため、
           結果として「省略＝変更しない」挙動になる(top-levelのpartner_id等で注意)。
        ※ 元オブジェクトは破壊しない(新しい構造を返す)。
        """
        if isinstance(obj, dict):
            return {k: FreeeClient._strip_none(v) for k, v in obj.items() if v is not None}
        if isinstance(obj, list):
            return [FreeeClient._strip_none(x) for x in obj if x is not None]
        return obj

    def edit_deal_details_bulk(self, items: list, dry_run: bool = False,
                                validate: bool = True,
                                stop_on_error: bool = False,
                                keep_detail_ids: bool = False,
                                allow_exempt_mismatch: bool = False) -> list[dict]:
        """既存dealの明細を「総入替」で差し替える一括処理。
        各itemは {deal_id, details[, partner_id, issue_date, due_date, receipt_ids]}。

        PUT の罠（取引先の消失・明細の欠落・決済の上書き）を構造的に防ぐ:
          - GET で既存dealを取得し partner_id/issue_date等を継承
          - payments は send対象から除外(銀行同期破壊防止)
          - read-onlyフィールドを除去
          - details の各要素から 'id' を除去(stale detail-id混入防止)
          - 証憑(receipt_ids)を既存 receipts から自動継承
          - PUT後 GET で details_count/Σamount を verify

        keep_detail_ids: True のとき details[].id を保持し既存行を in-place 更新する
          (OpenAPI: id指定=既存行更新 / 無指定=新規追加 / details に含まれない既存行=削除)。
          呼び出し側が GET 結果由来の正しい id を渡す前提。既定 False は総入替セマンティクス。
        """
        results = []
        total = len(items)
        for i, item in enumerate(items, 1):
            if not isinstance(item, dict):
                results.append({"index": i, "success": False, "error": "item is not dict"})
                continue
            deal_id = item.get("deal_id")
            new_details = item.get("details")
            if not isinstance(deal_id, int):
                results.append({"index": i, "success": False, "error": "deal_id (int) 必須"})
                if stop_on_error:
                    break
                continue
            if not isinstance(new_details, list) or len(new_details) == 0:
                results.append({"index": i, "success": False,
                                 "error": "details (非空list) 必須"})
                if stop_on_error:
                    break
                continue

            # 1. GET 既存
            try:
                existing = self.get_deal(deal_id)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ GET失敗 deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": f"GET: {e}"})
                if stop_on_error:
                    break
                continue
            if not existing:
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": "deal not found"})
                if stop_on_error:
                    break
                continue

            # 2. 新body 構築 (既存値を継承)
            new_body = dict(existing)
            for k in self._DEAL_PUT_STRIP_FIELDS:
                new_body.pop(k, None)
            # itemレベルの明示上書き(issue_date/partner_id/due_date)を反映
            for k in ("partner_id", "issue_date", "due_date", "ref_number", "receipt_ids"):
                if k in item:
                    new_body[k] = item[k]
            # 証憑の自動継承: GET応答 receipts(objects) → PUT正規プロパティ receipt_ids(int配列)
            # (継承しないと証憑が外れる。item側で receipt_ids 明示があれば優先)
            if "receipt_ids" not in new_body and existing.get("receipts"):
                new_body["receipt_ids"] = [r["id"] for r in existing["receipts"]
                                           if isinstance(r, dict) and r.get("id")]
            # 明細の 'id': 既定は落として総入替 / keep_detail_ids=True なら保持して in-place 更新
            # *_id と *_code が両方ある行は ID を採用してコードを落とす（更新経路の従来どおりの挙動。
            # validate_before_post(kind="deal") の同時指定チェックは新規作成用＝ここで先に解消する。
            # entry_side は残す＝validate の貸借書き間違い検出が効く。残りの整形は 3b で行う）
            cleaned = [{kk: vv for kk, vv in
                        self._resolve_id_code_exclusivity(d, self._DEAL_ID_CODE_PAIRS).items()
                        if keep_detail_ids or kk != "id"}
                       for d in new_details if isinstance(d, dict)]
            new_body["details"] = self._inject_api_tag(cleaned)

            # null フィールドを再帰除去 (top-level + details内 item_id/section_id 等)
            # freee の null reject 対策・2026-05-20〜。詳細は _strip_none docstring。
            new_body = self._strip_none(new_body)

            # 3. バリデーション (typeは既存から継承済み・OpenAPI dealUpdateParams準拠)
            #    ref_number 20文字・due_date<issue_date・経過措置の割合は item 上書き後の値で判定
            if validate:
                errs = self.validate_before_post(
                    new_body, kind="deal", allow_exempt_mismatch=allow_exempt_mismatch)
                if errs:
                    print(f"  [{i}/{total}] ⚠ バリデーション失敗 deal_id={deal_id}: {'; '.join(errs)}")
                    results.append({"index": i, "deal_id": deal_id,
                                     "success": False, "errors": errs})
                    if stop_on_error:
                        break
                    continue

            # 3b. 明細を PUT 用に整える（2026-10-27〜・_deal_details_for_put）:
            #     *_id があれば *_code を落とし、entry_side・*_code など dealUpdateParams.details に
            #     無いキーをホワイトリストで落とす。コードだけの指定は error（PUT はIDでしか指定できない）。
            #     validate の後に行う＝validate は entry_side='credit'＋正値（貸借の書き間違い）を
            #     entry_side を見て止めるため、先に落とすと検出できなくなる。
            #     金額・vat は触らない（明細は利用者が符号付きで渡す約束・get_form=False＝二重変換しない）
            put_details, derrs = self._deal_details_for_put(
                new_body.get("details"), new_body.get("type"), get_form=False)
            if derrs:
                print(f"  [{i}/{total}] ⚠ 明細の指定不正 deal_id={deal_id}: {'; '.join(derrs)}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "errors": derrs})
                if stop_on_error:
                    break
                continue
            new_body["details"] = put_details

            # 4. 差分表示 (旧→新)
            # Σ は**両側とも符号付き**で比較・表示する（2026-07-31 改修）。
            #  - 旧値側: GET応答は entry_side+正値なので _signed_details_total で符号を復元
            #    （従来の単純合計は借方+貸方＝複合仕訳で「金額が倍/半減した」ように見えた）
            #  - 新値側: 送信 details はユーザー供給の符号付き（負値規約・validator強制）＝そのまま
            old_n = len(existing.get("details") or [])
            new_n = len(new_body["details"])
            old_sum = self._signed_details_total(existing.get("details"), existing.get("type"))
            new_sum = sum((d.get("amount") or 0) for d in new_body["details"])
            if dry_run:
                diff = "[不変]" if old_sum == new_sum else f"[差分 {new_sum - old_sum:+,}]"
                print(f"  [{i}/{total}] DRY-RUN deal_id={deal_id} "
                      f"details: {old_n}→{new_n}件, "
                      f"Σ(符号付き): {old_sum:,}→{new_sum:,} {diff}")
                results.append({"index": i, "deal_id": deal_id, "success": None,
                                 "dry_run": True,
                                 "old": {"details_count": old_n, "details_total": old_sum},
                                 "new": {"details_count": new_n, "details_total": new_sum}})
                continue

            # 5. PUT
            try:
                self.update_deal(deal_id, new_body)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ PUT失敗 deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": f"PUT: {e}"})
                if stop_on_error:
                    break
                continue

            # 6. PUT後 GET verify
            try:
                after = self.get_deal(deal_id)
                a_n = len(after.get("details") or [])
                # GET応答側も符号を復元してから比較（単純合計だと複合仕訳で毎回⚠＝誤検知）
                a_sum = self._signed_details_total(after.get("details"), after.get("type"))
                ok = (a_n == new_n) and (a_sum == new_sum)
                mark = "✓" if ok else "⚠"
                print(f"  [{i}/{total}] {mark} verify deal_id={deal_id} "
                      f"details={a_n}/{new_n} Σ(符号付き)={a_sum:,}/{new_sum:,}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": True, "verified": ok,
                                 "after": {"details_count": a_n, "details_total": a_sum}})
            except Exception as e:
                # PUT自体は成功している点を明示
                print(f"  [{i}/{total}] ⚠ verify失敗(PUT自体は完了) deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": True, "verified": None,
                                 "verify_error": str(e)})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        return results

    @staticmethod
    def _transform_details_inplace(existing: dict, changes: dict) -> dict:
        """GET応答の deal から PUT用 details(in-place・id保持) を構築する純関数。

        existing: GET /deals/{id} 応答の deal オブジェクト
        changes: {detail_id(int|str): {field: value, ...}} の差分指定
        返り値: {"details": [...], "errors": [...], "changed_ids": [...],
                 "signed_total": int}
        errors が非空なら details は使わないこと。

        変換規則:
          - details[].id 保持（in-place更新）。changes に無い行もそのまま全行含める
            (dealUpdateParams は全行必須＝含まれない行は削除されるため)
          - ホワイトリスト _DEAL_DETAIL_PUT_ALLOWED で GET専用キー(entry_side等)を除去
          - 符号変換: expense×credit行 / income×debit行 は amount を負値化
            (ある社の1期分 約6,000件で deal.amount==Σ符号付き が成立することを実測済み)
          - vat: changes で明示されない限り、(a)tax_code変更行 (b)符号変換(負値)行
            (c)既存vat が 0/None の行 は vat を送らず freee 自動計算に委ねる
            (0税率区分への vat 指定は400、tax_code変更後の旧vatは誤額のため)。
            無変更の正値行のみ vat をパススルー(手動端数調整の保護)
          - changes に amount が1行でも明示されない限り、変換後Σ==existing.amount を検証し
            不一致なら error(符号変換の前提が崩れたデータを検出)
        """
        allowed = set(FreeeClient._DEAL_DETAIL_PUT_ALLOWED)
        errors = []

        # 1. changes のキーを int 正規化 (JSON経由だと文字列キーになるため)
        norm = {}
        for k, v in (changes or {}).items():
            try:
                ik = int(k)
            except (TypeError, ValueError):
                errors.append(f"changes のキー {k!r} は detail_id(int) に変換できない")
                continue
            if not isinstance(v, dict):
                errors.append(f"detail_id={ik} の変更内容が dict でない: {v!r}")
                continue
            norm[ik] = v
        if errors:
            return {"details": [], "errors": errors, "changed_ids": [], "signed_total": 0}

        ex_details = [d for d in (existing.get("details") or []) if isinstance(d, dict)]
        ex_ids = {d.get("id") for d in ex_details}

        # 2. deal に存在しない detail_id を指定していないか
        for ik in norm:
            if ik not in ex_ids:
                errors.append(f"changes対象の detail_id={ik} が deal に存在しない")

        # 3. 変更フィールドが dealUpdateParams.details[] の範囲内か (id は変更不可)
        for ik, ch in norm.items():
            for k in ch:
                if k == "id" or k not in allowed:
                    errors.append(
                        f"detail_id={ik} の変更フィールド {k} は dealUpdateParams で未対応")

        # 4. 指定不正はこの時点で中断 (details は返さない)
        if errors:
            return {"details": [], "errors": errors, "changed_ids": [], "signed_total": 0}

        # 5. 全行を変換 (changes に無い行もそのまま含める＝含まれない行は削除されるため)
        deal_type = existing.get("type")
        details_out = []
        changed_ids = []
        for d in ex_details:
            base = {k: v for k, v in d.items() if k in allowed}
            ch = norm.get(d.get("id"), {})
            negative = ((deal_type == "expense" and d.get("entry_side") == "credit")
                        or (deal_type == "income" and d.get("entry_side") == "debit"))
            merged = {**base, **ch}
            # amount: changes 明示なら呼び出し側の値をそのまま(符号込みで渡す約束)
            if "amount" not in ch:
                amt = base.get("amount") or 0
                merged["amount"] = -abs(amt) if negative else amt
            # vat: 明示が無く、税区分変更 or 符号変換行 or 既存vatが0/None なら送らない
            if "vat" not in ch:
                tax_changed = ("tax_code" in ch and ch["tax_code"] != d.get("tax_code"))
                if tax_changed or negative or (d.get("vat") in (None, 0)):
                    merged.pop("vat", None)
            details_out.append(merged)
            if ch:
                changed_ids.append(d.get("id"))

        signed_total = sum((x.get("amount") or 0) for x in details_out)

        # 6. amount 無指定なら Σ検証 (符号変換の前提が崩れたデータを検出)
        if not any("amount" in ch for ch in norm.values()):
            ex_amt = existing.get("amount")
            if signed_total != ex_amt:
                ex_disp = f"{ex_amt:,}" if isinstance(ex_amt, (int, float)) else repr(ex_amt)
                errors.append(
                    f"符号変換後Σ({signed_total:,}) ≠ deal.amount({ex_disp})。"
                    f"データ不整合のため中断")

        return {"details": details_out, "errors": errors,
                "changed_ids": changed_ids, "signed_total": signed_total}

    def edit_deal_details_inplace_bulk(self, items: list, dry_run: bool = False,
                                       validate: bool = True,
                                       stop_on_error: bool = False,
                                       allow_exempt_mismatch: bool = False) -> list[dict]:
        """既存dealの明細を「差分指定」で in-place 編集する一括処理。
        各itemは {deal_id, changes: {detail_id: {field: value}}[, receipt_ids]}。

        用途: 税区分(tax_code)是正・部門(section_id)/品目(item_id)付替など
              「既存明細の一部フィールドだけ直す」ケース。

        総入替の edit_deal_details_bulk との違い:
          - details[].id を保持し既存行を in-place 更新する(行の作り直しをしない)
          - GET応答(entry_side+正値) → PUT(符号) の変換を内蔵する
          - 受け入れるのは明細全量ではなく「変えたいフィールドだけ」の差分指定

        PUT の罠の防ぎ方は edit_deal_details_bulk と同じ:
          - GET で既存を取得し issue_date/partner_id/type 等を継承
          - payments 除外(銀行同期破壊防止)・read-only除去・再帰null-strip
          - 証憑(receipt_ids)を既存 receipts から自動継承
          - PUT後 GET で 件数/Σ(符号付き)/変更フィールド/証憑件数 を verify
        """
        results = []
        total = len(items)
        for i, item in enumerate(items, 1):
            if not isinstance(item, dict):
                results.append({"index": i, "success": False, "error": "item is not dict"})
                continue
            deal_id = item.get("deal_id")
            changes = item.get("changes")
            if not isinstance(deal_id, int):
                results.append({"index": i, "success": False, "error": "deal_id (int) 必須"})
                if stop_on_error:
                    break
                continue
            if not isinstance(changes, dict) or len(changes) == 0:
                results.append({"index": i, "deal_id": deal_id, "success": False,
                                 "error": "changes (非空dict) 必須"})
                if stop_on_error:
                    break
                continue

            # 1. GET 既存
            try:
                existing = self.get_deal(deal_id)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ GET失敗 deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": f"GET: {e}"})
                if stop_on_error:
                    break
                continue
            if not existing:
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": "deal not found"})
                if stop_on_error:
                    break
                continue

            # 2. 差分→PUT用details 変換 (純関数)
            t = self._transform_details_inplace(existing, changes)
            if t["errors"]:
                print(f"  [{i}/{total}] ⚠ 変換失敗 deal_id={deal_id}: {'; '.join(t['errors'])}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "errors": t["errors"]})
                if stop_on_error:
                    break
                continue
            norm_changes = {int(k): v for k, v in changes.items()}

            # 3. 新body 構築 (既存値を継承)
            new_body = dict(existing)
            for k in self._DEAL_PUT_STRIP_FIELDS:
                new_body.pop(k, None)
            # 証憑の自動継承: GET応答 receipts(objects) → PUT正規プロパティ receipt_ids(int配列)
            if "receipt_ids" in item:
                new_body["receipt_ids"] = item["receipt_ids"]
            elif existing.get("receipts"):
                new_body["receipt_ids"] = [r["id"] for r in existing["receipts"]
                                           if isinstance(r, dict) and r.get("id")]
            new_body["details"] = self._inject_api_tag(t["details"])
            new_body = self._strip_none(new_body)

            # 4. バリデーション (符号変換後なので entry_side は無く income×debit 検知にも当たらない)
            if validate:
                errs = self.validate_before_post(
                    new_body, kind="deal", allow_exempt_mismatch=allow_exempt_mismatch)
                if errs:
                    print(f"  [{i}/{total}] ⚠ バリデーション失敗 deal_id={deal_id}: {'; '.join(errs)}")
                    results.append({"index": i, "deal_id": deal_id,
                                     "success": False, "errors": errs})
                    if stop_on_error:
                        break
                    continue

            n_receipts = len(new_body.get("receipt_ids") or [])
            ex_by_id = {d.get("id"): d for d in (existing.get("details") or [])
                        if isinstance(d, dict)}

            # 5. 差分表示
            if dry_run:
                print(f"  [{i}/{total}] DRY-RUN deal_id={deal_id} "
                      f"変更明細{len(t['changed_ids'])}行/{len(t['details'])}行 "
                      f"Σ(符号付き)={(existing.get('amount') or 0):,}→{t['signed_total']:,} "
                      f"証憑{n_receipts}件継承")
                for did in t["changed_ids"]:
                    old_d = ex_by_id.get(did, {})
                    for f, v in norm_changes.get(did, {}).items():
                        print(f"    detail_id={did} {f}: {old_d.get(f)!r}→{v!r}")
                results.append({"index": i, "deal_id": deal_id, "success": None,
                                 "dry_run": True,
                                 "changed_ids": t["changed_ids"],
                                 "old": {"amount": existing.get("amount")},
                                 "new": {"signed_total": t["signed_total"],
                                         "receipt_ids_count": n_receipts}})
                continue

            # 6. PUT
            try:
                self.update_deal(deal_id, new_body)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ PUT失敗 deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": f"PUT: {e}"})
                if stop_on_error:
                    break
                continue

            # 7. PUT後 GET verify (件数/Σ符号付き/変更フィールド/証憑件数)
            try:
                after = self.get_deal(deal_id)
                a_details = [d for d in (after.get("details") or []) if isinstance(d, dict)]
                a_type = after.get("type")

                def _signed(d, _t=a_type):
                    # 符号復元は _signed_detail_amount に一本化（edit_deal_details 系と同一規則）
                    return self._signed_detail_amount(d, _t)

                probs = []
                if len(a_details) != len(t["details"]):
                    probs.append(f"details件数 {len(a_details)}≠{len(t['details'])}")
                a_sum = sum(_signed(d) for d in a_details)
                if a_sum != t["signed_total"]:
                    probs.append(f"Σ(符号付き) {a_sum:,}≠{t['signed_total']:,}")
                exp_by_id = {d.get("id"): d for d in t["details"]}
                a_by_id = {d.get("id"): d for d in a_details}
                for did in t["changed_ids"]:
                    a_d = a_by_id.get(did)
                    if a_d is None:
                        probs.append(f"detail_id={did} が消失")
                        continue
                    e_d = exp_by_id.get(did, {})
                    for f in norm_changes.get(did, {}):
                        exp_v = e_d.get(f)
                        act_v = _signed(a_d) if f == "amount" else a_d.get(f)
                        if isinstance(exp_v, list) and isinstance(act_v, list):
                            same = sorted(exp_v) == sorted(act_v)
                        else:
                            same = (exp_v == act_v)
                        if not same:
                            probs.append(f"detail_id={did} {f}: 期待{exp_v!r}≠実際{act_v!r}")
                r_before = len(existing.get("receipts") or [])
                r_after = len(after.get("receipts") or [])
                if r_after != r_before:
                    probs.append(f"証憑 {r_before}件→{r_after}件 (脱落)")

                ok_v = not probs
                mark = "✓" if ok_v else "⚠"
                print(f"  [{i}/{total}] {mark} verify deal_id={deal_id} "
                      f"details={len(a_details)}/{len(t['details'])} "
                      f"Σ={a_sum:,}/{t['signed_total']:,} 証憑={r_after}/{r_before}")
                for p in probs:
                    print(f"      ⚠ {p}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": True, "verified": ok_v,
                                 "changed_ids": t["changed_ids"],
                                 "problems": probs})
            except Exception as e:
                # PUT自体は成功している点を明示
                print(f"  [{i}/{total}] ⚠ verify失敗(PUT自体は完了) deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": True, "verified": None,
                                 "verify_error": str(e)})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        return results

    # ── deal ヘッダ項目のみの部分更新 ──
    # PUT /api/1/deals/{id} は details が API仕様上「必須」で、ヘッダだけのPATCHは存在しない
    # （OpenAPI dealUpdateParams: required = company_id/issue_date/type/details）。
    # そのため「due_date だけ後付けしたい」だけでも呼び出し側が明細全量を再構築する必要があり、
    # GET(entry_side+正値) → PUT(符号) の変換を呼び出し側がそれぞれ自前実装する事故源になっていた
    # （2026-07-29 追加）。
    # このopは「既存明細を符号変換して丸ごと再送＝1行も変えない」ことをCLI側で吸収する。
    _DEAL_HEADER_UPDATABLE = ("due_date", "issue_date", "partner_id",
                              "ref_number", "receipt_ids")

    def bulk_update_deals(self, items: list, dry_run: bool = False,
                          validate: bool = True,
                          stop_on_error: bool = False,
                          allow_exempt_mismatch: bool = False) -> list[dict]:
        """既存dealの**ヘッダ項目だけ**を部分更新する一括処理（明細は1行も変えない）。
        各itemは {deal_id, [due_date][, issue_date][, partner_id][, ref_number][, receipt_ids]}。
        ヘッダ項目は1つ以上必須。`details` / `changes` は受け付けない
        （明細を触るなら edit_deal_details / edit_deal_details_inplace を使う）。

        **ヘッダ項目に明示 null を書いた item は dry_run 段階でエラー拒否**する
        （`{"deal_id": N, "due_date": null}` 等）。freee は null による値のクリアを
        受け付けず（`_strip_none` docstring 参照）、PUT body から落ちて
        「省略＝変更しない」になるため、通すと確認表だけが「クリアできる」風に
        表示され「確認表＝実際に書き込む内容」の担保が崩れる。クリアは Web UI で行う。
        （update_user_matchers 側は `set` の null を "無視" として扱う＝挙動は別。
          あちらは全量再送のマージ元なので null 除去が構造上必要）

        内部動作:
          - GET /deals/{id} → `_transform_details_inplace(existing, {})` で既存明細を
            符号変換・detail_id保持のまま**全行そのまま再送**（in-place・行の作り直しなし）
          - **不変条件**: 符号変換後Σ == 既存 deal.amount を必ず検証し、不一致ならその item を中断
            （明細を変えないopなので金額が動いたら必ずデータ異常）
          - read-only strip / 再帰null-strip / API登録タグ付与 / 証憑(receipt_ids)自動継承
            （item側で receipt_ids を明示すればそちらを優先）
          - PUT後 verify 4点: ①ヘッダ変更値の一致 ②details件数 ③Σ(符号付き) ④証憑件数
        """
        results = []
        total = len(items)
        allowed_hdr = set(self._DEAL_HEADER_UPDATABLE)
        for i, item in enumerate(items, 1):
            if not isinstance(item, dict):
                results.append({"index": i, "success": False, "error": "item is not dict"})
                continue
            deal_id = item.get("deal_id")
            if not isinstance(deal_id, int):
                results.append({"index": i, "success": False, "error": "deal_id (int) 必須"})
                if stop_on_error:
                    break
                continue

            # 0. 受付キーの検査（明細を触る指定は明確に案内して弾く）
            bad = [k for k in ("details", "changes") if k in item]
            if bad:
                msg = (f"bulk_update_deals は**ヘッダ項目のみ**の op です（{'/'.join(bad)} は不可）。"
                       f"明細を総入替するなら edit_deal_details、"
                       f"明細の一部フィールドを直すなら edit_deal_details_inplace を使うこと")
                print(f"  [{i}/{total}] ⚠ {msg} deal_id={deal_id}")
                results.append({"index": i, "deal_id": deal_id, "success": False, "error": msg})
                if stop_on_error:
                    break
                continue
            unknown = [k for k in item if k != "deal_id" and k not in allowed_hdr]
            if unknown:
                msg = (f"未対応のフィールド: {unknown}。"
                       f"受け付けるのは deal_id と {list(self._DEAL_HEADER_UPDATABLE)} のみ")
                print(f"  [{i}/{total}] ⚠ {msg} deal_id={deal_id}")
                results.append({"index": i, "deal_id": deal_id, "success": False, "error": msg})
                if stop_on_error:
                    break
                continue
            # 0b. 明示 null（クリア指定）は受け付けない。
            #     freee は null による値のクリアを受け付けず（_strip_none docstring 参照）、
            #     PUT body から落とされて「省略＝変更しない」になる。
            #     通すと dry_run の確認表だけが 'old→None' とクリアできるかのように
            #     表示され、「確認表＝実際に書き込む内容」の担保が崩れるため item ごと拒否する。
            null_keys = [k for k in self._DEAL_HEADER_UPDATABLE
                         if k in item and item[k] is None]
            if null_keys:
                msg = (f"{'/'.join(null_keys)}: null によるクリアはfreee API非対応"
                       f"（nullは無視され「省略＝変更しない」になる）。"
                       f"クリアが必要な場合はWeb UIで")
                print(f"  [{i}/{total}] ⚠ {msg} deal_id={deal_id}")
                results.append({"index": i, "deal_id": deal_id, "success": False,
                                "error": msg, "null_keys": null_keys})
                if stop_on_error:
                    break
                continue
            hdr = {k: item[k] for k in self._DEAL_HEADER_UPDATABLE if k in item}
            if not hdr:
                msg = (f"更新するヘッダ項目が無い。"
                       f"{list(self._DEAL_HEADER_UPDATABLE)} のいずれか1つ以上が必須")
                print(f"  [{i}/{total}] ⚠ {msg} deal_id={deal_id}")
                results.append({"index": i, "deal_id": deal_id, "success": False, "error": msg})
                if stop_on_error:
                    break
                continue

            # 1. GET 既存
            try:
                existing = self.get_deal(deal_id)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ GET失敗 deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": f"GET: {e}"})
                if stop_on_error:
                    break
                continue
            if not existing:
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": "deal not found"})
                if stop_on_error:
                    break
                continue

            # 2. 既存明細をそのまま符号変換して再送（changes 空＝1行も変えない）
            #    Σ検証（符号変換後Σ == deal.amount）が走り、不一致ならここで中断される
            t = self._transform_details_inplace(existing, {})
            if t["errors"]:
                print(f"  [{i}/{total}] ⚠ 明細の不変条件を満たさない deal_id={deal_id}: "
                      f"{'; '.join(t['errors'])}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "errors": t["errors"]})
                if stop_on_error:
                    break
                continue

            # 3. 新body 構築（既存値を継承 → ヘッダ項目を上書き）
            new_body = dict(existing)
            for k in self._DEAL_PUT_STRIP_FIELDS:
                new_body.pop(k, None)
            old_hdr = {k: existing.get(k) for k in hdr if k != "receipt_ids"}
            if "receipt_ids" in hdr:
                old_hdr["receipt_ids"] = [r["id"] for r in (existing.get("receipts") or [])
                                          if isinstance(r, dict) and r.get("id")]
            new_body.update(hdr)
            # 証憑の自動継承（item側の明示があれば上書き済みなのでここは触らない）
            if "receipt_ids" not in new_body and existing.get("receipts"):
                new_body["receipt_ids"] = [r["id"] for r in existing["receipts"]
                                           if isinstance(r, dict) and r.get("id")]
            new_body["details"] = self._inject_api_tag(t["details"])
            new_body = self._strip_none(new_body)

            # 4. バリデーション（符号変換後なので entry_side 起因の検知には当たらない）
            #    既存 deal とマージした後の組合せで判定する（既存 issue_date × 新 due_date、
            #    新 issue_date × 既存明細の経過措置コード、新 ref_number の文字数）
            if validate:
                errs = self.validate_before_post(
                    new_body, kind="deal", allow_exempt_mismatch=allow_exempt_mismatch)
                if errs:
                    print(f"  [{i}/{total}] ⚠ バリデーション失敗 deal_id={deal_id}: {'; '.join(errs)}")
                    results.append({"index": i, "deal_id": deal_id,
                                     "success": False, "errors": errs})
                    if stop_on_error:
                        break
                    continue

            n_receipts = len(new_body.get("receipt_ids") or [])
            chg_disp = ", ".join(f"{k}: {old_hdr.get(k)!r}→{v!r}" for k, v in hdr.items())

            # 5. 差分表示（ヘッダの old→new ／ Σは明細不変であることの提示）
            if dry_run:
                print(f"  [{i}/{total}] DRY-RUN deal_id={deal_id} "
                      f"変更: {{{chg_disp}}} "
                      f"Σ(符号付き)={t['signed_total']:,} [不変] "
                      f"証憑{n_receipts}件継承")
                results.append({"index": i, "deal_id": deal_id, "success": None,
                                 "dry_run": True,
                                 "old": {"header": old_hdr,
                                         "amount": existing.get("amount")},
                                 "new": {"header": hdr,
                                         "signed_total": t["signed_total"],
                                         "details_count": len(t["details"]),
                                         "receipt_ids_count": n_receipts}})
                continue

            # 6. PUT
            try:
                self.update_deal(deal_id, new_body)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ PUT失敗 deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": False, "error": f"PUT: {e}"})
                if stop_on_error:
                    break
                continue

            # 7. PUT後 GET verify（ヘッダ変更値 / details件数 / Σ(符号付き) / 証憑件数）
            try:
                after = self.get_deal(deal_id)
                a_details = [d for d in (after.get("details") or []) if isinstance(d, dict)]
                probs = []
                for k, v in hdr.items():
                    if k == "receipt_ids":
                        continue  # 証憑は件数で下記チェック
                    act_v = after.get(k)
                    if act_v != v:
                        probs.append(f"{k}: 期待{v!r}≠実際{act_v!r}")
                if len(a_details) != len(t["details"]):
                    probs.append(f"details件数 {len(a_details)}≠{len(t['details'])}")
                a_sum = self._signed_details_total(a_details, after.get("type"))
                if a_sum != t["signed_total"]:
                    probs.append(f"Σ(符号付き) {a_sum:,}≠{t['signed_total']:,}")
                r_after = len(after.get("receipts") or [])
                if r_after != n_receipts:
                    probs.append(f"証憑 {n_receipts}件→{r_after}件 (脱落)")

                ok_v = not probs
                mark = "✓" if ok_v else "⚠"
                print(f"  [{i}/{total}] {mark} verify deal_id={deal_id} "
                      f"変更: {{{chg_disp}}} "
                      f"details={len(a_details)}/{len(t['details'])} "
                      f"Σ(符号付き)={a_sum:,}/{t['signed_total']:,} "
                      f"証憑={r_after}/{n_receipts}")
                for p in probs:
                    print(f"      ⚠ {p}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": True, "verified": ok_v,
                                 "changed": hdr, "problems": probs})
            except Exception as e:
                print(f"  [{i}/{total}] ⚠ verify失敗(PUT自体は完了) deal_id={deal_id}: {e}")
                results.append({"index": i, "deal_id": deal_id,
                                 "success": True, "verified": None,
                                 "verify_error": str(e)})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        return results

    # ── manual_journal の明細編集 (GET→merge→PUT で安全) ──
    # OpenAPI manualJournalUpdateParams 準拠（2026-10-26 版で再確認）:
    #   required: company_id / issue_date / details   (deal と違い type は無い)
    #   有効プロパティ: company_id / issue_date / adjustment / ref_number / details / receipt_ids
    #     （ref_number＝管理番号は 2026-07-03 追加・maxLength 20。GET 応答では未設定=null）
    #   GET応答(manual_journal)固有の read-only: id / txn_number
    #   detail必須: amount / entry_side / tax_code（＋ account_item_id か account_item_code）
    #   detail は *_id と *_code の排他あり(両方送ると400。_MJ_ID_CODE_PAIRS 参照)
    _MJ_PUT_STRIP_FIELDS = ("id", "txn_number", "company_id")

    # GET応答のMJ details に含まれるが manualJournalUpdateParams.details[] に無い表示専用フィールド。
    # 2026-10-27 スキーマ（manual_journal.details[] − manualJournalUpdateParams.details[]）で
    # 全列挙を確認: セグメント名3つが漏れていた（セグメントを使う事業所で送ってしまう）
    _MJ_DETAIL_STRIP_FIELDS = ("partner_name", "partner_long_name",
                               "item_name", "section_name", "tag_names",
                               "segment_1_tag_name", "segment_2_tag_name",
                               "segment_3_tag_name")

    # MJ 明細の「ID とコードは同時に指定できない」ペア（manualJournalCreate/UpdateParams の
    # 各 *_id の description「*_codeと同時に指定できません」）。2026-06-03 から PUT でコード指定が
    # 可能になり、GET 応答にもコードが載るため、GET→PUT でそのまま送ると両方指定になる
    # （取引先は 2026-05 実測で400実害）。ID を採用しコードを落とす。
    _MJ_ID_CODE_PAIRS = (
        ("partner_id", "partner_code"),
        ("account_item_id", "account_item_code"),
        ("item_id", "item_code"),
        ("section_id", "section_code"),
        ("segment_1_tag_id", "segment_1_tag_code"),
        ("segment_2_tag_id", "segment_2_tag_code"),
        ("segment_3_tag_id", "segment_3_tag_code"),
    )

    @staticmethod
    def _clean_mj_details(details: list, keep_detail_ids: bool = False) -> list[dict]:
        """MJ details を PUT用に整形する純関数(表示専用フィールド除去・ID/コード排他解決)。

        keep_detail_ids: True のとき details[].id を保持し既存行を in-place 更新する
          (id指定=更新 / 無指定=新規追加 / details に含まれない既存行=削除)。
        """
        drop = set(FreeeClient._MJ_DETAIL_STRIP_FIELDS)
        cleaned = []
        for d in details or []:
            if not isinstance(d, dict):
                continue
            d2 = {kk: vv for kk, vv in d.items()
                  if kk not in drop and (keep_detail_ids or kk != "id")}
            d2 = FreeeClient._resolve_id_code_exclusivity(d2)
            cleaned.append(d2)
        return cleaned

    @staticmethod
    def _resolve_id_code_exclusivity(d: dict, pairs: tuple = None) -> dict:
        """*_id と *_code が両方あれば *_code を落とす（freee の排他制約）。
        pairs: 既定 _MJ_ID_CODE_PAIRS。deal 明細は _DEAL_ID_CODE_PAIRS（中身は同じ7組）。
        *_id が null（未設定）や欠落の行はコードをそのまま残す（コードだけの指定は正規の使い方）。
        元 dict は書き換えず、落とすものがあるときだけ新しい dict を返す。"""
        if not isinstance(d, dict):
            return d
        drop = {code for id_k, code in (pairs or FreeeClient._MJ_ID_CODE_PAIRS)
                if d.get(id_k) is not None and code in d}
        if drop:
            d = {k: v for k, v in d.items() if k not in drop}
        return d

    # 旧名（2026-05-23 の partner 専用版）。互換のため残す＝一般化版と同じ処理
    _resolve_partner_exclusivity = _resolve_id_code_exclusivity

    def get_manual_journal(self, mj_id: int) -> dict:
        """GET /api/1/manual_journals/{id} 単一取得。"""
        result = self.get(f"/api/1/manual_journals/{mj_id}")
        return result.get("manual_journal", {})

    def update_manual_journal(self, mj_id: int, body: dict) -> dict:
        """PUT /api/1/manual_journals/{id} — API登録タグ自動付与・null再帰strip"""
        body.setdefault("company_id", self.company_id)
        if "details" in body:
            body["details"] = self._inject_api_tag(body["details"])
        body = self._strip_none(body)
        result = self.put(f"/api/1/manual_journals/{mj_id}", body)
        mj = result.get("manual_journal", {})
        print(f"  更新: manual_journal_id={mj.get('id')} date={mj.get('issue_date')}")
        return result

    # item で上書きできる MJ のヘッダ項目（manualJournalUpdateParams のトップレベル）。
    # 上書き・dry_run の旧→新表示・本実行後 verify がすべてこのタプルを見る
    # （項目を増やすときはここだけ足す）。
    # ref_number（管理番号）は 2026-10-27 追加。GET 応答は未設定なら null（旧値表示は None）。
    # 20文字超は validate（kind=journal）が止める。
    _MJ_HEADER_UPDATABLE = ("issue_date", "adjustment", "receipt_ids", "ref_number")

    @staticmethod
    def _mj_receipt_ids(mj: dict) -> list:
        """MJ の証憑ID一覧。GET応答は receipt_ids（int配列・OpenAPI manual_journal）。
        念のため receipts（オブジェクト配列）形式にも対応する。"""
        ids = (mj or {}).get("receipt_ids")
        if isinstance(ids, list):
            return [x for x in ids if x is not None]
        return [r["id"] for r in ((mj or {}).get("receipts") or [])
                if isinstance(r, dict) and r.get("id")]

    def edit_manual_journal_details_bulk(self, items: list, dry_run: bool = False,
                                          validate: bool = True,
                                          stop_on_error: bool = False,
                                          keep_detail_ids: bool = False,
                                          allow_exempt_mismatch: bool = False) -> list[dict]:
        """既存 manual_journal の明細を「総入替」で差し替える一括処理。
        各itemは {manual_journal_id, details[, issue_date, adjustment, receipt_ids, ref_number]}。

        edit_deal_details_bulk の manual_journal 版。PUT の罠を構造的に防ぐ:
          - GET で既存を取得し issue_date/adjustment/receipt_ids/ref_number を継承
          - read-only(id/txn_number) を除去
          - details の各要素から stale 'id' を除去・ID/コード排他解決（*_id があれば *_code を
            落とす・_MJ_ID_CODE_PAIRS）・API登録タグ付与
          - details の表示専用フィールド(_MJ_DETAIL_STRIP_FIELDS)を除去
          - 再帰 null-strip
          - dry_run は item で上書きするヘッダ（_MJ_HEADER_UPDATABLE）の旧→新を
            `変更: {issue_date: '2026-07-31'→'2026-08-31'}` の形で表示（bulk_update_deals と同形式）
          - PUT後 GET で details_count と 借貸バランス(Σdebit/Σcredit)、
            およびヘッダ変更値の一致を verify

        keep_detail_ids: True のとき details[].id を保持し既存行を in-place 更新する
          (OpenAPI: id指定=既存行更新 / 無指定=新規追加 / details に含まれない既存行=削除)。
          呼び出し側が GET 結果由来の正しい id を渡す前提。既定 False は総入替セマンティクス。
        """
        results = []
        total = len(items)
        for i, item in enumerate(items, 1):
            if not isinstance(item, dict):
                results.append({"index": i, "success": False, "error": "item is not dict"})
                continue
            mj_id = item.get("manual_journal_id")
            new_details = item.get("details")
            if not isinstance(mj_id, int):
                results.append({"index": i, "success": False,
                                 "error": "manual_journal_id (int) 必須"})
                if stop_on_error:
                    break
                continue
            if not isinstance(new_details, list) or len(new_details) == 0:
                results.append({"index": i, "success": False,
                                 "error": "details (非空list) 必須"})
                if stop_on_error:
                    break
                continue

            # 1. GET 既存
            try:
                existing = self.get_manual_journal(mj_id)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ GET失敗 mj_id={mj_id}: {e}")
                results.append({"index": i, "manual_journal_id": mj_id,
                                 "success": False, "error": f"GET: {e}"})
                if stop_on_error:
                    break
                continue
            if not existing:
                results.append({"index": i, "manual_journal_id": mj_id,
                                 "success": False, "error": "manual_journal not found"})
                if stop_on_error:
                    break
                continue

            # 2. 新body 構築
            new_body = dict(existing)
            for k in self._MJ_PUT_STRIP_FIELDS:
                new_body.pop(k, None)
            # ヘッダの上書き。null は _strip_none で落ちて「省略＝変更しない」になるため、
            # 確認表（変更: …）と verify の対象からも外し、無視したことだけ表示する
            # （'旧→None' とクリアできるかのような表示をしない＝確認表＝実際の書込み内容）
            hdr = {k: item[k] for k in self._MJ_HEADER_UPDATABLE
                   if k in item and item[k] is not None}
            hdr_null = [k for k in self._MJ_HEADER_UPDATABLE
                        if k in item and item[k] is None]
            old_hdr = {k: (self._mj_receipt_ids(existing) if k == "receipt_ids"
                           else existing.get(k)) for k in hdr}
            new_body.update(hdr)
            cleaned = self._clean_mj_details(new_details, keep_detail_ids=keep_detail_ids)
            new_body["details"] = self._inject_api_tag(cleaned)
            new_body = self._strip_none(new_body)

            # 3. バリデーション (journal: debit/credit両側・tax_code・借貸一致)
            if validate:
                errs = self.validate_before_post(
                    new_body, kind="journal", allow_exempt_mismatch=allow_exempt_mismatch)
                if errs:
                    print(f"  [{i}/{total}] ⚠ バリデーション失敗 mj_id={mj_id}: {'; '.join(errs)}")
                    results.append({"index": i, "manual_journal_id": mj_id,
                                     "success": False, "errors": errs})
                    if stop_on_error:
                        break
                    continue

            # 4. 差分表示
            def _bal(details):
                deb = sum((x.get("amount") or 0) for x in details if x.get("entry_side") == "debit")
                cre = sum((x.get("amount") or 0) for x in details if x.get("entry_side") == "credit")
                return deb, cre
            old_deb, old_cre = _bal(existing.get("details") or [])
            new_deb, new_cre = _bal(new_body["details"])
            chg_disp = ", ".join(f"{k}: {old_hdr.get(k)!r}→{v!r}" for k, v in hdr.items())
            hdr_part = f" 変更: {{{chg_disp}}}" if hdr else ""
            null_note = (f" （{'/'.join(hdr_null)} の null 指定は無視＝変更しない）"
                         if hdr_null else "")
            if dry_run:
                print(f"  [{i}/{total}] DRY-RUN mj_id={mj_id}{hdr_part} "
                      f"details {len(existing.get('details') or [])}→{len(new_body['details'])}件, "
                      f"借{old_deb:,}/貸{old_cre:,} → 借{new_deb:,}/貸{new_cre:,}{null_note}")
                results.append({"index": i, "manual_journal_id": mj_id, "success": None,
                                 "dry_run": True,
                                 "old": {"header": old_hdr},
                                 "new": {"debit": new_deb, "credit": new_cre,
                                         "header": hdr}})
                continue

            # 5. PUT
            try:
                self.update_manual_journal(mj_id, new_body)
            except Exception as e:
                print(f"  [{i}/{total}] ✗ PUT失敗 mj_id={mj_id}: {e}")
                results.append({"index": i, "manual_journal_id": mj_id,
                                 "success": False, "error": f"PUT: {e}"})
                if stop_on_error:
                    break
                continue

            # 6. PUT後 GET verify (件数 + 借貸バランス + ヘッダ変更値の一致)
            try:
                after = self.get_manual_journal(mj_id)
                a_details = after.get("details") or []
                a_deb, a_cre = _bal(a_details)
                probs = []
                for k, v in hdr.items():
                    if k == "receipt_ids":
                        act_v = self._mj_receipt_ids(after)
                        same = sorted(map(str, act_v)) == sorted(map(str, v or []))
                    elif k == "ref_number":
                        # 未設定は GET で null。"" を送ってクリアした場合も一致とみなす
                        act_v = after.get(k)
                        same = (act_v or "") == (v or "")
                    else:
                        act_v = after.get(k)
                        same = (act_v == v)
                    if not same:
                        probs.append(f"{k}: 期待{v!r}≠実際{act_v!r}")
                ok_v = (len(a_details) == len(new_body["details"])
                        and a_deb == new_deb and a_cre == new_cre and not probs)
                mark = "✓" if ok_v else "⚠"
                print(f"  [{i}/{total}] {mark} verify mj_id={mj_id}{hdr_part} "
                      f"details={len(a_details)}/{len(new_body['details'])} "
                      f"借{a_deb:,}/貸{a_cre:,}")
                for pmsg in probs:
                    print(f"      ⚠ {pmsg}")
                results.append({"index": i, "manual_journal_id": mj_id,
                                 "success": True, "verified": ok_v,
                                 "changed": hdr, "problems": probs})
            except Exception as e:
                print(f"  [{i}/{total}] ⚠ verify失敗(PUT自体は完了) mj_id={mj_id}: {e}")
                results.append({"index": i, "manual_journal_id": mj_id,
                                 "success": True, "verified": None,
                                 "verify_error": str(e)})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        return results

    def get_deals(self, **kwargs) -> list[dict]:
        """GET /api/1/deals のページネーション対応版"""
        all_deals = []
        limit = kwargs.pop("limit", 100)
        # offset も pop してローカル初期値に採用する。pop しないと kwargs に残り
        # params の {**kwargs} 展開で毎回同じ offset に上書きされ、同じページを
        # 取り続けて無限ループする（呼び出し側 offset は「開始位置」として機能）。
        offset = kwargs.pop("offset", 0)
        while True:
            params = {"limit": limit, "offset": offset, **kwargs}
            result = self.get("/api/1/deals", params)
            deals = result.get("deals", [])
            all_deals.extend(deals)
            if len(deals) < limit:
                break
            offset += limit
        return all_deals

    # GET /api/1/manual_journals の正クエリパラメータ集合（OpenAPI確認済 2026-07-21・
    # 2026-10-27 に 2026-10-26 版で ref_number＝管理番号の**前方一致**絞込を追加）。
    # freee は未知のクエリパラメータをサイレント無視して全件返す型罠があるため、
    # このタプルで事前に弾く（クエリの名前・型を誤ると黙って全件返る罠への対策）。
    _MJ_QUERY_PARAMS = (
        "company_id", "start_issue_date", "end_issue_date", "entry_side",
        "account_item_id", "min_amount", "max_amount", "partner_id",
        "partner_code", "item_id", "section_id",
        "segment_1_tag_id", "segment_2_tag_id", "segment_3_tag_id",
        "comment_status", "comment_important", "adjustment", "txn_number",
        "ref_number",
        "offset", "limit",
    )

    def get_manual_journals(self, **kwargs) -> list[dict]:
        """GET /api/1/manual_journals のページネーション対応版（get_deals 相当）。

        パラメータ名ガード付き: freee は未知クエリパラメータをサイレント無視して
        全件返すため、_MJ_QUERY_PARAMS 以外の kwargs は ValueError で事前拒否する。
        期間指定は start_issue_date / end_issue_date が正。start_date / end_date は無効。
        （2026-07-21 実測: 期間指定に start_date を渡しても効かず全件返却された）

        limit は **1ページの件数**（戻り値は常に全件）。既定 100（2026-10-27 に 500 から変更）:
        OpenAPI の maximum は 500 だが、limit=500 で一部がサイレント欠落した実害がある
        （2026-07 実測で12件。docs/api_tips.md「manual_journals も limit=100 を守る」）。
        ページングは get_all に一本化（offset は開始位置・len(page)<limit で終了・暴走止めあり）。
        """
        unknown = [k for k in kwargs if k not in self._MJ_QUERY_PARAMS]
        if unknown:
            raise ValueError(
                f"未知のクエリパラメータ {unknown} は無効。特に start_date は無効、"
                f"start_issue_date を使う（freee APIは未知パラメータをサイレント無視して"
                f"全件返すため事前拒否）。有効: {', '.join(self._MJ_QUERY_PARAMS)}")
        limit = kwargs.pop("limit", 100)
        # 最大値超えは freee 側で 500 に丸められ len(page)==limit が成立せず1ページで
        # 打ち切られる（＝取りこぼす）ため事前に拒否する（get_all docstring 参照）
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 500:
            raise ValueError(f"manual_journals の limit は最大500（OpenAPI）: {limit}")
        # offset は get_all が params から pop して開始位置に使う（残すと同一ページ無限ループ）
        return self.get_all("/api/1/manual_journals", "manual_journals",
                            params=kwargs, limit=limit)

    # ════════ Tier 2: バリデーション/予防 ════════

    # 管理番号(ref_number)の上限。dealUpdateParams/dealCreateParams のスキーマに maxLength の
    # 記載は無いが、freee は21文字以上を400「管理番号は20文字以内で入力してください」で拒否する
    # （2026-09 実測。MJ の ref_number はスキーマ上 maxLength 20）。
    _REF_NUMBER_MAX_LEN = 20

    def _ref_number_len_errors(self, body: dict, keys: tuple) -> list[str]:
        """管理番号の文字数検証（deal・journal 共通）。NFC で数え、全角も1文字。
        keys は検査するキー（deal は job で ref と書く運用もあるため ("ref_number", "ref")）。"""
        out = []
        for rk in keys:
            rv = body.get(rk)
            if rv is None:
                continue
            n = len(unicodedata.normalize("NFC", str(rv)))
            if n > self._REF_NUMBER_MAX_LEN:
                out.append(
                    f"{rk}（管理番号）が {n}文字: {str(rv)!r}。freee は"
                    f"{self._REF_NUMBER_MAX_LEN}文字以内（全角も1文字）で、超えると本実行で400"
                    f"「管理番号は20文字以内で入力してください」。説明は備考(description)へ")
        return out

    # ── 振替（transfers）の振替先 ──
    _WALLETABLE_TYPES = ("bank_account", "credit_card", "wallet")
    # 旧形式（単一振替先）の項目。to_walletables と同時に指定できない（transferParams）
    _TRANSFER_LEGACY_TO_FIELDS = ("amount", "to_walletable_id", "to_walletable_type",
                                  "description")
    # transferParams.to_walletables[] の有効キー（2026-10-26 版）。行の口座は type / id で、
    # walletable_type / walletable_id ではない（送っても無視されて400の元になる）
    _TRANSFER_ROW_KEYS = ("type", "id", "amount", "description", "partner_id", "section_id",
                          "item_id", "tag_ids", "segment_1_tag_id", "segment_2_tag_id",
                          "segment_3_tag_id")
    _TRANSFER_ROWS_MAX = 50  # transferParams.to_walletables maxItems

    def _transfer_rows_errors(self, body: dict) -> list[str]:
        """振替の新形式 to_walletables[] の検証（validate_before_post kind=transfer から呼ぶ）。
        旧項目との同時指定・行数(1〜50)・各行の必須(type/id/amount)・amount 正の整数・
        未知キー・同一口座の重複・振替元と同じ口座・同期口座ガード（各行の type）。"""
        errors = []
        both = [k for k in self._TRANSFER_LEGACY_TO_FIELDS if k in body]
        if both:
            errors.append(
                f"to_walletables と旧形式の {both} は同時に指定できない（freee の仕様）。"
                f"金額・備考は to_walletables の各行（amount / description）に書く")
        rows = body.get("to_walletables")
        if not isinstance(rows, list) or not rows:
            errors.append("to_walletables は1行以上のリストが必要")
            return errors
        if len(rows) > self._TRANSFER_ROWS_MAX:
            errors.append(f"to_walletables が {len(rows)}行（freee の上限は"
                          f"{self._TRANSFER_ROWS_MAX}行。ジョブを分ける）")
        seen = {}
        frm = (body.get("from_walletable_type"), body.get("from_walletable_id"))
        sync_ok = bool(body.get("allow_sync_walletable"))
        for j, r in enumerate(rows):
            tag = f"to_walletables[{j}]"
            if not isinstance(r, dict):
                errors.append(f"{tag} が dict でない: {r!r}")
                continue
            unknown = [k for k in r if k not in self._TRANSFER_ROW_KEYS]
            if unknown:
                hint = ("。口座は type / id で指定する（walletable_type / walletable_id ではない）"
                        if {"walletable_type", "walletable_id"} & set(unknown) else "")
                errors.append(f"{tag} に未知のキー {unknown}{hint}。"
                              f"有効: {list(self._TRANSFER_ROW_KEYS)}")
            t, wid, amt = r.get("type"), r.get("id"), r.get("amount")
            if t in (None, ""):
                errors.append(f"{tag}.type が必要")
            elif t not in self._WALLETABLE_TYPES:
                errors.append(f"{tag}.type={t} 不正 (bank_account/credit_card/wallet)")
            if not isinstance(wid, int) or isinstance(wid, bool) or wid < 1:
                errors.append(f"{tag}.id（振替先の口座ID）は正の整数が必要: {wid!r}")
            if not isinstance(amt, int) or isinstance(amt, bool) or amt <= 0:
                errors.append(f"{tag}.amount は正の整数が必要: {amt!r}")
            if t and wid is not None:
                if (t, wid) in seen:
                    errors.append(f"{tag} の振替先 {t}:{wid} が to_walletables[{seen[(t, wid)]}] と"
                                  f"重複（同じ口座は1行にまとめる）")
                else:
                    seen[(t, wid)] = j
                if frm[1] is not None and (t, wid) == frm:
                    errors.append(f"{tag} が振替元と同一口座 {t}:{wid}（資金移動になりません）")
            if not sync_ok and t in ("bank_account", "credit_card"):
                errors.append(
                    f"{tag}.type={t}: 同期口座が絡む資金移動のAPI先行は禁止"
                    f"(銀行明細が孤児化)。明細側から登録し口座間移動用を経由すること。"
                    f"非同期口座と確認済みなら allow_sync_walletable: true を付与")
        return errors

    # ── インボイス経過措置（控80/控70/控50/控30）の税区分チェック ──
    # 割合の期間は module 定数 _EXEMPT_RATE_PERIODS、コード表は _EXEMPT_CODE_TABLE（静的）。
    # load_context(["taxes"]) 実行後は API の name（*_exempt_NN）由来の表で上書きする。
    # validate の中で API を新たに叩くことはしない（オフラインで判定できること）。

    def _set_exempt_taxes(self, rows: list) -> int:
        """GET /api/1/taxes/codes の行（code/name/name_ja）から経過措置コード表を作り、
        静的表の上書きに使う。戻り値は経過措置コードとして認識した件数。

        API に載っているコードは API の name が正（経過措置でない name なら経過措置扱いしない）。
        API に載っていないコードは静的表で判定する（将来番号が増えても name から追従する）。"""
        by_code, by_cat, names, known = {}, {}, {}, set()
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            try:
                code = int(r.get("code"))
            except (TypeError, ValueError):
                continue
            known.add(code)
            name = str(r.get("name") or "")
            m = _EXEMPT_NAME_RE.search(name)
            if not m:
                continue
            rate = int(m.group(1))
            base = "n:" + _EXEMPT_NAME_RE.sub("", name)   # 区分キー（割合部分を除いた name）
            by_code[code] = (base, rate)
            by_cat.setdefault(base, {})[rate] = code
            if r.get("name_ja"):
                names[code] = r["name_ja"]
        self._exempt_override = {"by_code": by_code, "by_cat": by_cat,
                                 "names": names, "known": known}
        return len(by_code)

    def _exempt_info(self, code):
        """税区分コード → (割合, {割合: 同じ区分のコード})。経過措置コードでなければ None。"""
        if isinstance(code, bool):
            return None
        try:
            code = int(code)
        except (TypeError, ValueError):
            return None
        ov = getattr(self, "_exempt_override", None)
        if ov and code in ov["known"]:
            hit = ov["by_code"].get(code)
            if not hit:
                return None  # API の name で経過措置でないと確認できたコード
            base, rate = hit
            return rate, dict(ov["by_cat"].get(base) or {})
        hit = _EXEMPT_CODE_TABLE.get(code)
        if not hit:
            return None
        k, rate = hit
        return rate, dict(_EXEMPT_CATEGORY_TABLE[k])

    def _exempt_label(self, code) -> str:
        """表示用: 税区分名が分かっていれば「189「課対仕入（控80）10%」」、無ければコードだけ。"""
        ov = getattr(self, "_exempt_override", None)
        try:
            nm = (ov or {}).get("names", {}).get(int(code))
        except (TypeError, ValueError):
            nm = None
        return f"{code}「{nm}」" if nm else f"{code}"

    @staticmethod
    def _exempt_out_of_period(d: str) -> str:
        """経過措置の期間外の日付の説明（開始前／終了後）。"""
        first, last = _EXEMPT_RATE_PERIODS[0][0], _EXEMPT_RATE_PERIODS[-1][1]
        if d < first:
            return (f"経過措置の開始（{first}）前。経過措置の税区分は使えない"
                    f"（インボイス制度前の仕入れは通常の税区分）")
        return (f"経過措置は終了（{last} まで）。経過措置の税区分は使えない"
                f"（免税事業者等からの仕入れは控除不可）")

    def _exempt_mismatch_errors(self, body: dict, kind: str) -> list[str]:
        """経過措置コードの割合が日付の期間と合わない明細/ルールの説明リスト（opt-in 案内は含まない）。

        deal/journal: 各明細の tax_code を body.issue_date の期間の割合と突合
        user_matcher: 日付を持たないので **今日** の割合と突合（tax_name「控NN」/ tax_code）。
                      active=false のルールは発火しない＝税額に影響しないので対象外
                      （控80ルールの無効化を止めない）。
        """
        out = []
        if kind in ("deal", "journal"):
            d = str(body.get("issue_date") or "")
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                return out  # 日付不正は別のエラーで出る
            want = _exempt_rate_for_date(d)
            for j, det in enumerate(body.get("details") or []):
                if not isinstance(det, dict):
                    continue
                code = det.get("tax_code")
                info = self._exempt_info(code)
                if not info:
                    continue
                rate, sib = info
                if rate == want:
                    continue
                head = f"details[{j}]: tax_code {self._exempt_label(code)}（控{rate}）"
                if want is None:
                    out.append(f"{head} — issue_date {d}: {self._exempt_out_of_period(d)}")
                    continue
                fix = sib.get(want)
                fix_s = (f"対応コード {self._exempt_label(fix)}（同じ区分の控{want}）を使う"
                         if fix else
                         f"同じ区分の控{want}のコードを使う（対応コード不明。"
                         f"load_context(['taxes']) で確認）")
                out.append(f"details[{j}]: issue_date {d} の経過措置は控{want}。"
                           f"tax_code {self._exempt_label(code)}（控{rate}）→ {fix_s}")
            return out
        if kind == "user_matcher":
            if body.get("active") is False:
                return out
            today = _today_iso()
            want = _exempt_rate_for_date(today)
            basis = "自動登録ルールは日付を持たないため本日基準で判定"
            tn = body.get("tax_name")
            if tn:
                tn_s = str(tn)
                m = _EXEMPT_NAME_JA_RE.search(tn_s)
                rx = _EXEMPT_NAME_JA_RE
                if not m:
                    m = _EXEMPT_NAME_RE.search(tn_s)
                    rx = _EXEMPT_NAME_RE
                if m:
                    rate = int(m.group(1))
                    if want is None:
                        out.append(f"tax_name={tn_s!r}（控{rate}）— 本日 {today}: "
                                   f"{self._exempt_out_of_period(today)}（{basis}）")
                    elif rate != want:
                        fixed = rx.sub(lambda mm: mm.group(0).replace(mm.group(1), str(want)),
                                       tn_s, count=1)
                        out.append(f"tax_name={tn_s!r} は経過措置の控{rate}。本日 {today} の"
                                   f"割合は控{want} → {fixed!r} に差し替える（{basis}）")
            tc = body.get("tax_code")
            info = self._exempt_info(tc) if tc is not None else None
            if info:
                rate, sib = info
                if want is None:
                    out.append(f"tax_code {self._exempt_label(tc)}（控{rate}）— 本日 {today}: "
                               f"{self._exempt_out_of_period(today)}（{basis}）")
                elif rate != want:
                    fix = sib.get(want)
                    out.append(f"tax_code {self._exempt_label(tc)}（控{rate}）は本日 {today} の"
                               f"割合 控{want} と不一致 → "
                               + (f"対応コード {self._exempt_label(fix)}" if fix
                                  else f"同じ区分の控{want}") + f" を使う（{basis}）")
        return out

    def validate_before_post(self, body: dict, kind: str = "deal",
                             allow_bank_payments: bool = False,
                             allow_exempt_mismatch: bool = False) -> list[str]:
        """POST/PUT前のバリデーション。エラーリストを返す(空ならOK)。
        過去ログで頻発した5パターンを事前検出:
          - issue_date フォーマット
          - item_id=0/null
          - entry_side=credit (無視されるので警告)
          - bank_account×payments(二重計上)
          - tax_code 両側必須(journal)
        ＋「dry_run は通るが本実行で400」型の事前検出（2026-10-27 追加）:
          - deal の管理番号 ref_number（job で ref と書いた場合も）が20文字超
            （journal の ref_number も同じ上限。MJ は 2026-07-03 に管理番号が追加された）
          - deal の決済期日 due_date が発生日 issue_date より前
        ＋振替（transfer）の新形式 to_walletables[]（2026-10-27 追加・_transfer_rows_errors）:
          - 旧形式（amount/to_walletable_*/description）との同時指定・行数1〜50・各行の
            type/id/amount・同一口座重複・同期口座ガード（各行の type にも適用）
        ＋インボイス経過措置の税区分（控80/控70/控50/控30）と日付の期間の突合（2026-10-27 追加）:
          - deal/journal: 明細の tax_code の割合 ≠ issue_date の期間の割合 → error（対応コード提示）
          - user_matcher: tax_name「控NN」/tax_code の割合 ≠ **今日** の割合 → error（active=false は対象外）

        allow_exempt_mismatch: True のとき経過措置の割合不一致を error にせず赤字表示だけにする
          （opt-in。計上日と課税仕入日が違う正当な例外用。job直下の同名キーから渡る）。

        allow_bank_payments: True のとき bank_account×payments を error にしない（opt-in）。
          既定 False＝ブロック維持。銀行明細取込のある口座に payments 付きで POST すると
          既存の status=1(消込待ち)明細が孤児として残り、自動経理ルールが後日それを再登録して
          本当の二重計上になる。**対象口座の status=1 明細を先に消してから**でなければ許可しない
          （2026-07-29 追加）。
        """
        errors = []
        if kind == "deal":
            if "issue_date" not in body:
                errors.append("issue_date が必要")
            elif not re.match(r"^\d{4}-\d{2}-\d{2}$", str(body["issue_date"])):
                errors.append(f"issue_date フォーマット不正: {body['issue_date']}")
            if "type" not in body:
                errors.append("type が必要 (income/expense)")
            # 管理番号の文字数（freee は20文字超を400。全角も1文字＝Python の len と同じ数え方）。
            # job で ref と書く運用もあるため両方見る（ロットID付与後の値で判定される＝
            # _bulk_create は _apply_lot_id の後に validate を呼ぶ）
            errors.extend(self._ref_number_len_errors(body, ("ref_number", "ref")))
            # 決済期日 < 発生日 は freee が400で拒否する（スキーマに記載なし・サーバ側検証。
            # 2026-09 実測）。先払い（出金日＜発生日）では due_date を付けない
            dd, idt = body.get("due_date"), body.get("issue_date")
            if (dd and idt
                    and re.match(r"^\d{4}-\d{2}-\d{2}$", str(dd))
                    and re.match(r"^\d{4}-\d{2}-\d{2}$", str(idt))
                    and str(dd) < str(idt)):
                errors.append(
                    f"決済期日 {dd} が発生日 {idt} より前（freee は400で拒否）。"
                    f"先払い（出金日が発生日より前）なら due_date を外す")
            # *_id と *_code の同時指定は freee が400で拒否する（dealCreateParams の partner_id と
            # details[] の7組「*_codeと同時に指定することはできません」・2026-10-26 版で確認）。
            # 新規作成（bulk_create_deals）は利用者の指定をそのまま送る＝どちらを使うつもりか分からない
            # ので自動で落とさず dry_run で止める（journal と同じ流儀・2026-10-27 バッチEの残り）。
            # 更新経路（PUT）は validate の前に ID を採用してコードを落としている
            # （_DEAL_PUT_STRIP_FIELDS の partner_code・edit_deal_details_bulk の
            #   _resolve_id_code_exclusivity・_transform_details_inplace）ので、ここには当たらない
            if body.get("partner_id") is not None and body.get("partner_code") is not None:
                errors.append("partner_id と partner_code の同時指定は不可（freee は400）。"
                              "どちらか一方だけにする（通常は partner_id）")
            for j, d in enumerate(body.get("details", []) or []):
                if isinstance(d, dict):
                    for id_k, code_k in self._DEAL_ID_CODE_PAIRS:
                        if d.get(id_k) is not None and d.get(code_k) is not None:
                            errors.append(
                                f"details[{j}] {id_k} と {code_k} の同時指定は不可"
                                f"（freee は400）。どちらか一方だけにする（通常は {id_k}）")
            for j, d in enumerate(body.get("details", []) or []):
                iid = d.get("item_id")
                if iid is not None and (iid == 0 or iid == "0" or (isinstance(iid, int) and iid < 1)):
                    errors.append(f"details[{j}].item_id={iid} は不正(省略してください)")
                # entry_side='credit'+正値の無視バグは expense deal 固有。
                # income deal は売上を貸方(credit)+正値で計上するのが正規なので誤検出しない。
                # (2026-05 実測で income 4件が誤ブロックされた実害)
                if (body.get("type") == "expense"
                        and d.get("entry_side") == "credit"
                        and isinstance(d.get("amount"), (int, float)) and d["amount"] > 0):
                    errors.append(
                        f"details[{j}] expense deal で entry_side='credit' は無視されます。"
                        f"POSTでは entry_side を使わず、貸借は amount の符号で表す"
                        f"（借方=正・貸方=負）→ この行は amount を負値にする（給与等の貸方計上）")
                # 鏡像バグ: income deal では entry_side='debit'+正値が無視され credit 扱いになる
                # (2026-06 実測)
                if (body.get("type") == "income"
                        and d.get("entry_side") == "debit"
                        and isinstance(d.get("amount"), (int, float)) and d["amount"] > 0):
                    errors.append(
                        f"details[{j}] income deal で entry_side='debit' は無視されます。"
                        f"POSTでは entry_side を使わず、貸借は amount の符号で表す"
                        f"（借方=正・貸方=負）→ この行は amount を負値にする（源泉税差引等の借方計上）")
            for p in body.get("payments", []) or []:
                if p.get("from_walletable_type") == "bank_account" and not allow_bank_payments:
                    errors.append("bank_account口座にpayments登録は二重計上の危険(payments省略を推奨)"
                                  "。消込待ち明細を削除済みで意図的に登録する場合のみ "
                                  "job直下に allow_bank_payments: true を付与")
        elif kind == "journal":
            if "issue_date" not in body:
                errors.append("issue_date が必要")
            # MJ の管理番号（2026-07-03 追加・スキーマ maxLength 20）。deal と同じ数え方
            # （ロットID付与後・edit_manual_journal_details は既存とマージした後の値で判定）
            errors.extend(self._ref_number_len_errors(body, ("ref_number",)))
            details = body.get("details", []) or []
            sides = [d.get("entry_side") for d in details]
            if "debit" not in sides or "credit" not in sides:
                errors.append("debit と credit の両方が必要(journal)")
            for j, d in enumerate(details):
                if "tax_code" not in d:
                    errors.append(f"details[{j}].tax_code が必要(両側に必須)")
                # *_id と *_code の同時指定は freee が400で拒否する（manualJournalCreate/
                # UpdateParams の各 *_id「*_codeと同時に指定できません」）。更新経路
                # （edit_manual_journal_details）は _clean_mj_details が ID を採用してコードを
                # 落とすが、新規作成（bulk_create_journals）は利用者の指定をそのまま送るため、
                # どちらを使うつもりか分からない＝自動で落とさず dry_run で止める（2026-10-27）
                if isinstance(d, dict):
                    for id_k, code_k in self._MJ_ID_CODE_PAIRS:
                        if d.get(id_k) is not None and d.get(code_k) is not None:
                            errors.append(
                                f"details[{j}] {id_k} と {code_k} の同時指定は不可"
                                f"（freee は400）。どちらか一方だけにする（通常は {id_k}）")
            # 借貸バランス: Σdebit == Σcredit (manual_journal の必須不変条件)
            deb = sum((d.get("amount") or 0) for d in details if d.get("entry_side") == "debit")
            cre = sum((d.get("amount") or 0) for d in details if d.get("entry_side") == "credit")
            if deb != cre:
                errors.append(f"借方合計({deb:,})と貸方合計({cre:,})が不一致。manual_journalは貸借一致必須")
        elif kind == "wallet_txn":
            if "date" not in body:
                errors.append("date が必要")
            if "walletable_id" not in body:
                errors.append("walletable_id が必要")
            if "walletable_type" not in body:
                errors.append("walletable_type が必要")
            if "amount" not in body:
                errors.append("amount が必要")
        elif kind == "transfer":
            # OpenAPI transferParams（2026-10-26 版で再確認）:
            #   required = company_id/date/from_walletable_id/from_walletable_type のみ。
            #   振替先は 2 形式:
            #     新: to_walletables[]（1〜50行・各行 required = type/id/amount ＋任意 description 等）
            #     旧: amount/to_walletable_type/to_walletable_id/description（2026-07-17・07-27 に
            #         deprecated「将来廃止予定」。当面そのまま通す）
            #   旧項目と to_walletables の同時指定は不可（スキーマの各 description）。
            d = body.get("date")
            if not d:
                errors.append("date が必要")
            elif not re.match(r"^\d{4}-\d{2}-\d{2}$", str(d)):
                errors.append(f"date フォーマット不正: {d}")
            new_style = "to_walletables" in body
            for k in ("from_walletable_type", "from_walletable_id"):
                if body.get(k) in (None, ""):
                    errors.append(f"{k} が必要")
            if new_style:
                errors.extend(self._transfer_rows_errors(body))
            else:
                amt = body.get("amount")
                if not isinstance(amt, int) or isinstance(amt, bool) or amt <= 0:
                    errors.append(f"amount は正の整数が必要: {amt!r}")
                for k in ("to_walletable_type", "to_walletable_id"):
                    if body.get(k) in (None, ""):
                        errors.append(f"{k} が必要")
            for k in (("from_walletable_type",) if new_style
                      else ("from_walletable_type", "to_walletable_type")):
                v = body.get(k)
                if v and v not in self._WALLETABLE_TYPES:
                    errors.append(f"{k}={v} 不正 (bank_account/credit_card/wallet)")
            # 同期口座(銀行/カード)が絡む資金移動のAPI先行は明細孤児化事故になる
            # (2026-07 実害。docs/api_tips.md「資金移動(transfers)は…」参照)。
            # 正: 明細側からWeb UI/自動ルールで登録し「口座間移動用」walletableを経由。
            # 非同期の銀行/カード口座と確認済みの場合のみ allow_sync_walletable: true で解除
            # (制御フィールドはPOST前に自動除去される)。新形式は各行の type にも同じ判定
            # （_transfer_rows_errors 側）
            if not body.get("allow_sync_walletable"):
                for k in (("from_walletable_type",) if new_style
                          else ("from_walletable_type", "to_walletable_type")):
                    if body.get(k) in ("bank_account", "credit_card"):
                        errors.append(
                            f"{k}={body.get(k)}: 同期口座が絡む資金移動のAPI先行は禁止"
                            f"(銀行明細が孤児化)。明細側から登録し口座間移動用を経由すること。"
                            f"非同期口座と確認済みなら allow_sync_walletable: true を付与")
            if (not new_style and body.get("from_walletable_id") is not None
                    and (body.get("from_walletable_type"), body.get("from_walletable_id"))
                    == (body.get("to_walletable_type"), body.get("to_walletable_id"))):
                errors.append("from と to が同一口座（資金移動になりません）")
        elif kind == "user_matcher":
            # OpenAPI userMatcher POST/PUT requestBody（確認済 2026-07-31）:
            #   required = act/active/condition/description/entry_side_str/priority
            #   company_id は body に無い（query専用）
            for k in self._UM_REQUIRED_FIELDS:
                if body.get(k) is None:
                    errors.append(f"{k} が必要（必須6項目: "
                                  f"{'/'.join(self._UM_REQUIRED_FIELDS)}）")
            block = self._um_act_block_reason(body.get("act"))
            if block:
                errors.append(block)
            cond = body.get("condition")
            if cond is not None and cond not in (0, 1, 2, 3, 4):
                errors.append(f"condition={cond} は不正"
                              f"（0=部分/1=前方/2=後方/3=完全/4=指定なし。原則0）")
            es = body.get("entry_side_str")
            if es is not None and es not in ("income", "expense"):
                errors.append(f"entry_side_str={es!r} は不正 (income/expense)")
            if "active" in body and not isinstance(body.get("active"), bool):
                errors.append(f"active={body.get('active')!r} は bool が必要")
            pri = body.get("priority")
            if pri is not None and (not isinstance(pri, int) or isinstance(pri, bool)):
                errors.append(f"priority={pri!r} は整数が必要")
            qis = body.get("qualified_invoice_setting")
            if qis is not None and qis not in ("non_qualified", "qualified",
                                               "depends_on_partner"):
                errors.append(f"qualified_invoice_setting={qis!r} は不正"
                              f"(non_qualified/qualified/depends_on_partner)")
            if qis == "depends_on_partner" and not body.get("partner_name"):
                errors.append("qualified_invoice_setting=depends_on_partner は "
                              "partner_name の指定が必須（OpenAPI）")
            if body.get("act") in (0, 1):
                for k in ("tax_name", "account_item_name"):
                    if not body.get(k):
                        errors.append(f"{k} は act=0,1（取引を推測/登録）では必須")
            if "company_id" in body:
                errors.append("company_id は body でなく **query** パラメータ"
                              "（OpenAPI正・bodyには存在しない）。bodyから外すこと")
            unknown = [k for k in body if k not in self._UM_BODY_ALLOWED
                       and k != "company_id"]
            if unknown:
                errors.append(
                    f"未知のフィールド: {unknown}。user_matchers は**名前ベース**で、"
                    f"account_item_id / tag_ids / walletable_id 等のIDフィールドや "
                    f"keyword は存在しない（送っても無視される）。"
                    f"有効: {list(self._UM_BODY_ALLOWED)}")
        # インボイス経過措置の割合（税額直結）。opt-in 時は error にせず赤字で表示だけする
        if kind in ("deal", "journal", "user_matcher"):
            ex = self._exempt_mismatch_errors(body, kind)
            if ex and allow_exempt_mismatch:
                for m in ex:
                    print("        " + self._um_red(
                        f"⚠ 経過措置の割合不一致を allow_exempt_mismatch で許容: {m}"))
            elif ex:
                why = ("9月以前の明細だけに当てる等の正当な例外" if kind == "user_matcher"
                       else "計上日と課税仕入日が違う正当な例外")
                errors.extend(
                    f"{m}（{why}に限り job直下に allow_exempt_mismatch: true）" for m in ex)
        return errors

    def detect_duplicates(self, key_fields=("issue_date", "partner_id", "amount"),
                          deals: list = None, **get_kwargs) -> list[dict]:
        """既存dealsで(date,partner_id,amount)が同一のレコードを返す。
        deals=Noneなら自動取得。"""
        if deals is None:
            deals = self.get_deals(**get_kwargs)
        bucket = defaultdict(list)
        for d in deals:
            key = tuple(d.get(k) for k in key_fields)
            bucket[key].append(d)
        dups = []
        for key, group in bucket.items():
            if len(group) > 1:
                dups.append({
                    "key": dict(zip(key_fields, key)),
                    "count": len(group),
                    "deal_ids": [d.get("id") for d in group],
                    "ref_numbers": [d.get("ref_number") for d in group],
                })
        return dups

    # ════════ Tier 1: 一括処理テンプレ ════════

    # ロットID付与の対象 kind（どちらも ref_number に載る）。wallet_txn / transfer は付与先
    # フィールドが無いため対象外（OpenAPI に ref_number 相当なし。仕様書 20260729「影響範囲」）。
    _LOT_KINDS = ("deal", "journal")

    @staticmethod
    def _apply_lot_id(body: dict, kind: str, lot_id: str, seq: int = 0) -> dict:
        """ロットID(管理番号)を body に付与する。

        - seq: journal の同日 seq 本目（0始まり）。1以上なら末尾に2文字の36進連番を付ける
          （_lot_seq_suffix。freee は振替伝票の日付×伝票番号を一意とするため。deal は常に 0）

        - deal / journal とも `ref_number` に設定。**既に値が入っている item は上書きしない**
          （ユーザー指定の管理番号を優先。OpenAPI dealCreateParams / manualJournalCreateParams
          で確認済。MJ の ref_number は 2026-07-03 追加・maxLength 20。ロットIDは18文字）
        - 旧仕様（〜2026-10-26）の MJ は ref_number が無いと誤認していたため
          `details[].description` の末尾に ` [lot_id]` を追記していた。**この追記は廃止**。
          過去ロットの取消は find_lot が備考の `[lot_id]` にフォールバックして拾う。

        ※ 呼び出し側は `_strip_none` 後の複製に対して適用すること。
           `_strip_none` は新しい構造を返すので、ここでの破壊的変更が
           呼び出し元 items の dict に波及しない（dry_run→本実行の二重付与防止）。
        """
        if kind in ("deal", "journal"):
            # 空文字・空白のみ・キー欠落は「未指定」とみなして付与する
            if not str(body.get("ref_number") or "").strip():
                body["ref_number"] = lot_id + (_lot_seq_suffix(seq) if kind == "journal" else "")
            return body
        return body

    @staticmethod
    def _num(v) -> int | float:
        """数値以外（None・文字列・bool）を 0 に落とす。確認表の集計を落とさないための防御。
        bool は int のサブクラスなので明示除外（True が 1 円として混ざるのを防ぐ）。"""
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return 0
        return v

    @staticmethod
    def _lot_amount(body: dict, kind: str) -> int:
        """ロットサマリ用の金額。journal は借方合計（貸借の二重計上を避ける）。"""
        details = body.get("details") or []
        if kind == "journal":
            return sum((d.get("amount") or 0) for d in details
                       if isinstance(d, dict) and d.get("entry_side") == "debit")
        amt = body.get("amount")
        if isinstance(amt, (int, float)) and not isinstance(amt, bool):
            return amt
        return sum((d.get("amount") or 0) for d in details if isinstance(d, dict))

    def _mj_ref_exists_errors(self, issue_date: str, ref: str, cache: dict) -> list[str]:
        """freee に同じ発生日・同じ管理番号の振替伝票が既にあるか（手書き ref 用・GETのみ）。
        GET /api/1/manual_journals?start_issue_date=end_issue_date=その日&ref_number=<ref>
        （ref_number は前方一致の絞込＝2026-10-26 版スキーマ）→ 完全一致だけ採る。
        取得失敗は ✗ にせず警告を印字して素通し（本実行で400なら既存の停止で止まる）。"""
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", issue_date or ""):
            return []    # 日付不正は validate_before_post が別に ✗ にする
        key = (issue_date, ref)
        if key not in cache:
            try:
                rows = self.get_manual_journals(start_issue_date=issue_date,
                                                end_issue_date=issue_date, ref_number=ref)
                cache[key] = [m.get("id") for m in rows if isinstance(m, dict)
                              and unicodedata.normalize("NFC", str(m.get("ref_number") or "")) == ref]
            except Exception as e:
                print(f"        ⚠ 既存振替伝票の管理番号確認に失敗（未確認のまま）: {e}")
                cache[key] = []
        hit = cache[key]
        if not hit:
            return []
        return [f"freee に issue_date {issue_date} × 管理番号 {ref} の振替伝票が既にある"
                f"（id={hit}）。本実行で400になるため ref_number を変える"]

    def _bulk_create(self, items: list, path: str, kind: str, response_key: str,
                     dry_run: bool = False, validate: bool = True,
                     stop_on_error: bool = False,
                     lot_id: str = None, job_path: str = None,
                     allow_bank_payments: bool = False,
                     allow_exempt_mismatch: bool = False) -> list[dict]:
        """bulk_create_* の共通実装

        lot_id:   この一括実行を識別する管理番号（L{YYYYMMDD}-{nonce}）。
                  deal・journal とも ref_number に付与する（既存値は上書きしない）。
                  journal は同じ issue_date の2本目以降に2文字の36進連番を付ける（日付×伝票番号が一意のため）。
        journal は同一ジョブ内の issue_date × ref_number（付与後）の重複を ✗、手書き ref は dry_run で
        freee 側の同日・同番号の既存伝票を GET して ✗（_mj_ref_exists_errors。2026-11-12）。
        job_path: 監査ログのロット行に残すジョブJSONのパス（CLI経由のとき）。
        allow_bank_payments: deal のみ有効。bank_account×payments のブロックを opt-in 解除する。
        allow_exempt_mismatch: deal/journal のみ有効。インボイス経過措置の割合不一致
                  （issue_date の期間と tax_code の控NN が違う）を error にせず表示だけにする。
        """
        results = []
        total = len(items)
        # ロットID適用可否。対象外 kind では採番されていても何もしない（誤解を招く表示もしない）
        lot_applicable = bool(lot_id) and kind in self._LOT_KINDS
        if lot_applicable:
            print(f"  ロットID: {lot_id}")
        # opt-in 解除時は確認表の冒頭に赤字警告（既定ブロックを外した事実を必ず目に入れる）
        if allow_bank_payments and kind == "deal":
            print(self._um_red(
                "  ⚠ bank_account payments を明示許可（opt-in）: "
                "対象口座の消込待ち明細(status=1)が残っていないことを事前確認すること"
                "（残存があると孤児化＝二重計上リスク）"))
        if allow_exempt_mismatch and kind in ("deal", "journal"):
            print(self._um_red(
                "  ⚠ 経過措置の割合不一致を明示許可（allow_exempt_mismatch）: "
                "計上日と課税仕入日が違う正当な例外であることを各行で確認すること（税額直結）"))
        lot_created_ids = []   # 本実行で作成できたIDのみ（ロット監査行の正本）
        lot_total_amount = 0
        # journal の同日連番（issue_date → その日にロットIDを付けた本数）と、
        # 同一ジョブ内の issue_date × ref_number（付与後の値）の初出 index（2026-11-12）
        lot_seq_by_date = defaultdict(int)
        mj_ref_seen = {}
        mj_ref_exist_cache = {}
        for i, body in enumerate(items, 1):
            body = dict(body)  # copy
            body.setdefault("company_id", self.company_id)
            if "details" in body:
                body["details"] = self._inject_api_tag(list(body["details"]))
            # null再帰strip (description=null や item_id=null 等で 400 になる対策)
            body = self._strip_none(body)
            pre_errs = []
            hand_ref = (kind == "journal" and bool(str(body.get("ref_number") or "").strip()))
            # ロットID付与は strip 後（strip が返す複製に対して行うので呼び出し元を汚さない）
            if lot_applicable:
                seq = 0
                if kind == "journal" and not hand_ref:
                    d_key = str(body.get("issue_date") or "")
                    seq = lot_seq_by_date[d_key]
                    lot_seq_by_date[d_key] += 1
                if seq > _LOT_SEQ_MAX:
                    pre_errs.append(
                        f"同じ issue_date {body.get('issue_date')} の振替伝票が {seq + 1}本目"
                        f"（ロットIDの同日連番は {_LOT_SEQ_MAX + 1}本まで）。ジョブを分けること")
                else:
                    body = self._apply_lot_id(body, kind, lot_id, seq=seq)
            if kind == "journal":
                ref_v = unicodedata.normalize("NFC", str(body.get("ref_number") or "").strip())
                if ref_v:
                    k_ref = (str(body.get("issue_date") or ""), ref_v)
                    if k_ref in mj_ref_seen:
                        pre_errs.append(
                            f"同一ジョブ内で issue_date {k_ref[0]} × 管理番号 {ref_v} が"
                            f" [{mj_ref_seen[k_ref]}] と重複（freee は振替伝票の日付×伝票番号を"
                            f"一意とし、本実行の2本目が400）")
                    else:
                        mj_ref_seen[k_ref] = i
                    # 手書き ref だけ freee 側の既存伝票と衝突しないか GET で見る（dry_run のみ。
                    # ロットIDは実行ごとに変わるので通常衝突しない＝GET を増やさない）
                    if hand_ref and dry_run and validate:
                        pre_errs.extend(self._mj_ref_exists_errors(
                            k_ref[0], ref_v, mj_ref_exist_cache))
            if pre_errs and not validate:
                # validate=False でも本実行で必ず400になるものは送らない
                print(f"  [{i}/{total}] ⚠ バリデーション失敗: {'; '.join(pre_errs)}")
                results.append({"index": i, "success": False, "errors": pre_errs})
                if stop_on_error:
                    break
                continue
            if validate:
                errs = pre_errs + self.validate_before_post(
                    body, kind=kind,
                    allow_bank_payments=(allow_bank_payments and kind == "deal"),
                    allow_exempt_mismatch=(allow_exempt_mismatch
                                           and kind in ("deal", "journal")))
                if errs:
                    print(f"  [{i}/{total}] ⚠ バリデーション失敗: {'; '.join(errs)}")
                    results.append({"index": i, "success": False, "errors": errs})
                    if stop_on_error:
                        break
                    continue
            # 制御フィールド(validate用・APIに存在しない)をPOST前に除去
            body.pop("allow_sync_walletable", None)
            if dry_run:
                tw_rows = ([r for r in body["to_walletables"] if isinstance(r, dict)]
                           if kind == "transfer" and isinstance(body.get("to_walletables"), list)
                           else None)
                if tw_rows is not None:
                    # 振替の新形式はトップレベル amount が無い＝各行の合計を出す
                    amt = sum(self._num(r.get("amount")) for r in tw_rows)
                else:
                    amt = body.get("amount") or sum(
                        (d.get("amount") or 0) for d in body.get("details", [])
                    )
                date = body.get("issue_date") or body.get("date") or "?"
                extra = ""
                if kind == "transfer":
                    frm = f"{body.get('from_walletable_type')}:{body.get('from_walletable_id')}"
                    if tw_rows is not None:
                        # 新形式（to_walletables[]）: 振替先を全行列挙 `from → [to1=amt1, to2=amt2]`
                        tos = ", ".join(f"{r.get('type')}:{r.get('id')}="
                                        f"{self._num(r.get('amount')):,}" for r in tw_rows)
                        extra = f" {frm} → [{tos}]"
                    else:
                        extra = (f" {frm}"
                                 f" → {body.get('to_walletable_type')}:{body.get('to_walletable_id')}")
                # deal は1行目の末尾に type を明示（income/expense で2行目の貸借の読み方が変わるため）。
                # 先頭の「DRY-RUN deal <date> amount=<n>」は従来どおりの並びを崩さない
                # ＝呼び出し側の dry_run パーサ（正規表現 `DRY-RUN deal (\d{4}-\d{2}-\d{2}) amount=([\d,]+)`）互換
                if kind == "deal":
                    extra += f" type={body.get('type') or '?'}"
                if kind == "journal" and str(body.get("ref_number") or "").strip():
                    # 付与後の管理番号（同日2本目以降はロットID＋連番）。日付×番号の一意が確認できる
                    extra += f" ref_number={body.get('ref_number')}"
                print(f"  [{i}/{total}] DRY-RUN {kind} {date} amount={amt:,}{extra}")
                # deal は貸借構成を2行目に出す（2026-08-25 追加）。
                # deal の POST は entry_side を使わず **amount の符号** で貸借を表すため、
                # amount=差引 だけでは「貸方行がちゃんと入っているか」が確認表に出ない。
                # 実害: 2026-08 に、正しく登録された deal を検証スクリプトの
                # バグで「全行 debit」と誤読し 4回削除した。dry_run に貸借合計が出ていれば
                # 「予定どおり貸方の行がある」と即座に確認でき、削除は起きなかった。
                # 符号の読み方は deal type に対する「通常側／反対側」（_signed_detail_amount と同じ規則）:
                #   expense: 正値＝借方（費用側）/ 負値＝貸方  → 「借方 X / 貸方 Y」
                #   income : 正値＝貸方（収益側）/ 負値＝借方  → 「貸方（収益側） X / 借方 Y」
                # 旧表示は type に関係なく正値合計を「借方」と出していたため、収入dealが
                # 「収益が借方＝逆仕訳」に見えた（2026-09-29 修正）。
                if kind == "deal":
                    dets = [d for d in (body.get("details") or []) if isinstance(d, dict)]
                    pos = sum(a for a in (self._num(d.get("amount")) for d in dets) if a > 0)
                    neg = -sum(a for a in (self._num(d.get("amount")) for d in dets) if a < 0)
                    if body.get("type") == "income":
                        print(f"        貸方（収益側） {pos:,} / 借方 {neg:,} / 差引 {pos - neg:,}"
                              f" （{len(dets)}明細）")
                    else:
                        print(f"        借方 {pos:,} / 貸方 {neg:,} / 差引 {pos - neg:,}"
                              f" （{len(dets)}明細）")
                results.append({"index": i, "success": None, "dry_run": True})
                continue
            try:
                resp = self.post(path, body)
                obj = resp.get(response_key, {}) if response_key else resp
                obj_id = obj.get("id") if isinstance(obj, dict) else None
                date = obj.get("issue_date") or obj.get("date") if isinstance(obj, dict) else "?"
                print(f"  [{i}/{total}] ✓ id={obj_id} {date}")
                results.append({"index": i, "success": True, "id": obj_id, "response": obj})
                if lot_applicable:
                    lot_created_ids.append(obj_id)
                    resp_amt = obj.get("amount") if isinstance(obj, dict) else None
                    lot_total_amount += (resp_amt if isinstance(resp_amt, int)
                                         else self._lot_amount(body, kind))
            except Exception as e:
                print(f"  [{i}/{total}] ✗ {e}")
                results.append({"index": i, "success": False, "error": str(e)})
                if stop_on_error:
                    break
        # サマリー
        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        # ロットサマリを監査ログへ「ロット単位で1行だけ」追記する（明細ごとには出さない）。
        # これが ロットID → 登録済みID の正本。MJのように client_filter で拾えない
        # 対象でも、この ids から確実に取消できる（仕様書 20260729 修正案3）。
        if lot_applicable and not dry_run and lot_created_ids:
            _write_audit_log({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "source": "freee_client",
                "event": "bulk_lot",
                "lot_id": lot_id,
                "kind": kind,
                "company_id": self.company_id,
                "count": len(lot_created_ids),
                "ids": lot_created_ids,
                "total_amount": lot_total_amount,
                "job": job_path,
                "session_id": os.environ.get("CLAUDE_SESSION_ID"),
            })
            print(f"  → ロット記録: {lot_id} / {len(lot_created_ids)}件 を監査ログへ追記")
        return results

    def bulk_create_deals(self, items: list, dry_run: bool = False,
                          validate: bool = True, stop_on_error: bool = False,
                          lot_id: str = None, job_path: str = None,
                          allow_bank_payments: bool = False,
                          allow_exempt_mismatch: bool = False) -> list[dict]:
        """deals 一括登録。各itemにcompany_idとAPI登録タグを自動付与。
        lot_id を渡すと ref_number(管理番号) に付与する（既存値は上書きしない）。
        allow_bank_payments=True で bank_account×payments のブロックを opt-in 解除
        （既定は従来どおりブロック。解除時は確認表冒頭に赤字警告を出す）。
        allow_exempt_mismatch=True で経過措置の割合不一致を error にせず表示だけにする。"""
        return self._bulk_create(items, "/api/1/deals", "deal", "deal",
                                 dry_run=dry_run, validate=validate, stop_on_error=stop_on_error,
                                 lot_id=lot_id, job_path=job_path,
                                 allow_bank_payments=allow_bank_payments,
                                 allow_exempt_mismatch=allow_exempt_mismatch)

    def bulk_create_journals(self, items: list, dry_run: bool = False,
                             validate: bool = True, stop_on_error: bool = False,
                             lot_id: str = None, job_path: str = None,
                             allow_exempt_mismatch: bool = False) -> list[dict]:
        """manual_journals 一括登録。
        items は manualJournalCreateParams そのまま（ref_number＝管理番号も可・20文字以内）。
        lot_id を渡すと ref_number(管理番号) に付与する（既存値は上書きしない。2026-10-27〜。
        それまでは details[].description の末尾に ` [lot_id]` を追記していた）。
        allow_exempt_mismatch=True で経過措置の割合不一致を error にせず表示だけにする。"""
        return self._bulk_create(items, "/api/1/manual_journals", "journal", "manual_journal",
                                 dry_run=dry_run, validate=validate, stop_on_error=stop_on_error,
                                 lot_id=lot_id, job_path=job_path,
                                 allow_exempt_mismatch=allow_exempt_mismatch)

    def bulk_create_wallet_txns(self, items: list, dry_run: bool = False,
                                validate: bool = True, stop_on_error: bool = False,
                                lot_id: str = None, job_path: str = None) -> list[dict]:
        """wallet_txns 一括登録 (口座明細)。lot_id は付与先が無いため無視される。"""
        return self._bulk_create(items, "/api/1/wallet_txns", "wallet_txn", "wallet_txn",
                                 dry_run=dry_run, validate=validate, stop_on_error=stop_on_error,
                                 lot_id=lot_id, job_path=job_path)

    def bulk_create_transfers(self, items: list, dry_run: bool = False,
                              validate: bool = True, stop_on_error: bool = False,
                              lot_id: str = None, job_path: str = None) -> list[dict]:
        """transfers（口座間資金移動）一括登録。
        振替先は新形式 `to_walletables: [{type, id, amount[, description]}]`（1〜50行）が正。
        旧形式（amount / to_walletable_type / to_walletable_id / description）は deprecated だが
        当面そのまま通す。両方の同時指定は validate が error（transferParams・2026-10-27〜）。
        details が無いため API登録タグは付与しない（_inject_api_tag は自動スキップ）。
        同じ理由で lot_id も付与先が無く無視される。"""
        return self._bulk_create(items, "/api/1/transfers", "transfer", "transfer",
                                 dry_run=dry_run, validate=validate, stop_on_error=stop_on_error,
                                 lot_id=lot_id, job_path=job_path)

    # ── マスタ(品目/取引先/メモタグ/部門)の一括新規作成 ──
    # kind → (POSTパス, 201レスポンスの単数キー, GET一覧の複数キー)。
    # OpenAPI確認済(2026-07-21): 4種とも required=[company_id, name]・201は単数キー・一覧は複数キー。
    _MASTER_KIND_MAP = {
        "items":    ("/api/1/items",    "item",    "items"),
        "partners": ("/api/1/partners", "partner", "partners"),
        "tags":     ("/api/1/tags",     "tag",     "tags"),
        "sections": ("/api/1/sections", "section", "sections"),
    }

    # 更新 op の対象 kind と項目。fields=ジョブで指定できる任意項目→最大長、
    # carry=PUT で省略すると null に更新される項目（＝ジョブに指定が無ければ既存値を付け直す）
    # OpenAPI 確認済(2026-11-16): PUT /items/{id}・/tags/{id}・/sections/{id} は required=[company_id, name]・
    #   name は30文字以内で事業所内重複不可（同名は400）・200 は単数キー。
    #   items の shortcut1/shortcut2/code、tags の shortcut1/shortcut2、sections の shortcut1/shortcut2/code は
    #   省略すると null に更新される。sections の long_name・parent_id は省略で現在値を維持（＝carry 不要）。
    # partners は入れない: partnerUpdateParams は「PATCH 相当」としつつ country_code /
    #   transfer_fee_handling_side に「指定しない場合は JP / payer になります」とあり、省略時に既存値が
    #   既定値へ戻るのかが実測なしでは確定できない（取引先の振込設定を黙って書き換える恐れ）→ 未対応。
    _MASTER_UPDATE_SPEC = {
        "items":    {"name_max": 30, "fields": {"shortcut1": 20, "shortcut2": 20, "code": 20},
                     "carry": ("shortcut1", "shortcut2", "code")},
        "tags":     {"name_max": 30, "fields": {"shortcut1": 20, "shortcut2": 20},
                     "carry": ("shortcut1", "shortcut2")},
        "sections": {"name_max": 30, "fields": {"shortcut1": 20, "shortcut2": 20, "code": 20,
                                                "long_name": 255},
                     "carry": ("shortcut1", "shortcut2", "code")},
    }
    _MASTER_CODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")

    def _fetch_all_masters(self, kind: str, path: str, list_key: str) -> list[dict]:
        """マスタ一覧を全件取得。
        sections は limit/offset 非対応(OpenAPI)なので単発GET、
        items/partners/tags は limit=3000・offset でページング(いずれも max=3000)。"""
        if kind == "sections":
            return self.get(path).get(list_key, [])
        all_rows = []
        offset = 0
        limit = 3000
        while True:
            rows = self.get(path, {"limit": limit, "offset": offset}).get(list_key, [])
            all_rows.extend(rows)
            if len(rows) < limit:
                break
            offset += limit
        return all_rows

    # 類似名（包含関係）チェックの対象 kind。
    # partners/items は人名・品目名の表記ゆれが多く「花太郎 / 山田花太郎」型の重複が起きる。
    # tags/sections は短い共通語（「本店」「4月」等）が多く包含が日常的に起きるため対象外
    # （誤検知過多で警告が無視される＝アラート疲れを避ける。2026-09-23 裁定）。
    _SIMILAR_CHECK_KINDS = ("partners", "items")
    # 1文字の name は何にでも包含されるため比較対象から除外する最小長
    _SIMILAR_MIN_LEN = 2

    @classmethod
    def _similar_master_candidates(cls, name: str, existing_rows: list) -> list[tuple]:
        """NFC正規化後の包含関係（新規 ⊂ 既存 / 既存 ⊂ 新規）にある既存マスタを返す。

        完全一致は対象外（従来どおり skip_existing が扱う）。
        戻り値: [(id, name), ...]（発見順）
        """
        if len(name) < cls._SIMILAR_MIN_LEN:
            return []
        out = []
        for nm, mid in existing_rows:
            if nm == name or len(nm) < cls._SIMILAR_MIN_LEN:
                continue
            if name in nm or nm in name:
                out.append((mid, nm))
        return out

    def bulk_create_masters(self, kind: str, items: list, dry_run: bool = False,
                            stop_on_error: bool = False, skip_existing: bool = True,
                            force_create: bool = False) -> list[dict]:
        """マスタ(items/partners/tags/sections)を一括新規作成する。

        - items: dict のリスト(name 必須)。文字列を渡したら {"name": 文字列} に正規化。
        - name は unicodedata.normalize("NFC", ...) で正規化してからPOST。
          （NFD混入で見た目同じ重複マスタが自動作成された実害。
            ある社の部門で3ヶ月連続誤計上）
        - skip_existing=True: 実行前に対象マスタ一覧をGET(全件)し、NFC正規化した
          既存name集合と照合。同名が既存ならPOSTせずスキップする。
          （新規作成の前に既存マスタで同義語を確かめる。取引先の重複は集計の誤判定の温床になる）
        - 類似名（包含関係）ガード: partners/items では、完全一致でなくても
          **NFC正規化後に新規name ⊂ 既存name / 既存name ⊂ 新規name** の既存マスタが
          あれば **1件も作成せずエラー停止**し、既存候補(id・name)を提示する。
          （実害 2026-08: 既存取引先「花太郎」があるのに「山田花太郎」を
            新規作成し、付け替え・削除の二度手間。skip_existing は完全一致のみで素通り）
          force_create=True で解除（job直下 "force_create": true。ペイロード指紋に含まれるため
          dry_run 後の後付け解除は指紋不一致で拒否される）。
        """
        if kind not in self._MASTER_KIND_MAP:
            raise ValueError(f"未知の kind: {kind!r}（対応: {sorted(self._MASTER_KIND_MAP)}）")
        if not isinstance(items, list) or not items:
            raise ValueError("items (非空list) が必須")
        path, resp_key, list_key = self._MASTER_KIND_MAP[kind]

        # dict/文字列を正規化。name は NFC 正規化してからPOSTする。
        norm_items = []
        for it in items:
            if isinstance(it, str):
                it = {"name": it}
            elif isinstance(it, dict):
                it = dict(it)  # copy
            else:
                raise ValueError(f"items要素は dict か str: {it!r}")
            name = it.get("name")
            if not name or not str(name).strip():
                raise ValueError("各itemに name (非空) が必須")
            it["name"] = unicodedata.normalize("NFC", str(name))
            norm_items.append(it)

        # 既存マスタ一覧を取得し NFC正規化 name → id の辞書を作る(重複チェック用)
        # existing_rows は類似名(包含関係)チェック用。同名が複数ある場合も全行残す
        # （existing 辞書は後勝ちで1件に潰れるため、候補提示には使えない）。
        existing = {}
        existing_rows = []
        try:
            for m in self._fetch_all_masters(kind, path, list_key):
                nm = m.get("name")
                if nm:
                    nm = unicodedata.normalize("NFC", str(nm))
                    existing[nm] = m.get("id")
                    existing_rows.append((nm, m.get("id")))
        except Exception as e:
            print(f"⚠ 既存{kind}一覧の取得に失敗（重複チェックをスキップ）: {e}")

        results = []
        total = len(norm_items)

        # ── 類似名(包含関係)ガード: 1件でも当たったら**何も作らずエラー停止** ──
        # 「先頭だけ止めて残りは作る」だと中途半端なマスタが残るため、POSTループに
        # 入る前に全件を先検査して全候補を提示する（dry_run でも同じく止める＝
        # 確認表の段階で気づける）。
        sim_blocks = []
        if (kind in self._SIMILAR_CHECK_KINDS and not force_create and existing_rows):
            for i, it in enumerate(norm_items, 1):
                name = it["name"]
                if skip_existing and existing.get(name) is not None:
                    continue  # 完全一致は従来どおり skip（エラーではない）
                cands = self._similar_master_candidates(name, existing_rows)
                if cands:
                    sim_blocks.append((i, name, cands))
        if sim_blocks:
            print(self._um_red(
                f"  ⚠ 類似名の既存{kind}あり — {len(sim_blocks)}件。"
                f"作成を中止しました（1件も登録していません）"))
            for i, name, cands in sim_blocks:
                print(f"  [{i}/{total}] ✗ name={name} は既存と包含関係にあります")
                for cid, cname in cands[:5]:
                    print(f"        既存候補: id={cid} name={cname}")
                if len(cands) > 5:
                    print(f"        … 他 {len(cands) - 5}件（計{len(cands)}件）")
                results.append({
                    "index": i, "success": False, "name": name,
                    "error": f"類似名の既存{kind}あり（包含関係）: "
                             + ", ".join(f"id={c[0]}/{c[1]}" for c in cands[:5]),
                    "similar": [{"id": c[0], "name": c[1]} for c in cands],
                })
            print("  → 既存マスタを使う（作成不要）か、名称を見直すこと。")
            print('    意図的に別マスタとして作る場合のみ job直下に "force_create": true '
                  '（指紋が変わるため再dry_runが必要）')
            print(f"  → 結果: ✓0 ✗{len(results)} skip=0 dry-run=0")
            return results

        for i, it in enumerate(norm_items, 1):
            name = it["name"]
            exists_id = existing.get(name)
            # 既存かつ skip_existing のときは dry_run/本実行を問わずスキップで一貫させる
            # （スキップ対象は「実行しない」ので dry_run でも同じ「スキップ(既存)」表示）。
            if exists_id is not None and skip_existing:
                print(f"  [{i}/{total}] スキップ(既存) name={name} id={exists_id}")
                results.append({"index": i, "success": None, "skipped": True,
                                "existing_id": exists_id, "name": name})
                continue
            if dry_run:
                state = "新規" if exists_id is None else f"既存id={exists_id}・skip_existing=False で作成予定"
                print(f"  [{i}/{total}] DRY-RUN POST {kind} name={name} （{state}）")
                results.append({"index": i, "success": None, "dry_run": True,
                                "name": name, "existing_id": exists_id})
                continue
            body = dict(it)
            body.setdefault("company_id", self.company_id)
            body = self._strip_none(body)
            try:
                resp = self.post(path, body)
                obj = resp.get(resp_key, {}) if resp_key else resp
                obj_id = obj.get("id") if isinstance(obj, dict) else None
                print(f"  [{i}/{total}] ✓ id={obj_id} name={name}")
                results.append({"index": i, "success": True, "id": obj_id,
                                "name": name, "response": obj})
            except Exception as e:
                print(f"  [{i}/{total}] ✗ {e}")
                results.append({"index": i, "success": False, "name": name, "error": str(e)})
                if stop_on_error:
                    break
        # サマリー
        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        sk = sum(1 for r in results if r.get("skipped"))
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} skip={sk} dry-run={dr}")
        return results

    def bulk_update_masters(self, kind: str, items: list, dry_run: bool = False,
                            stop_on_error: bool = False, lot_id: str = None,
                            job_path: str = None) -> list[dict]:
        """既存マスタ（items/tags/sections）の名称・ショートカット等を一括更新する（PUT /api/1/<kind>/{id}）。

        items: [{"id": 正の整数, "name"?: 新名, "old_name"?: 照合用の現在名, <kind の fields>?}, ...]
          name か fields のどちらか1つ以上が必須。未知キーは ✗（綴り違い・`_old_name` を黙って無視しない）。
        フェーズA（dry_run・本実行とも先に全件。書込みなし）:
          既存一覧を全件GET（同名チェック用。失敗したら中止）→ 各 item を単体GETして現在値と照合。
          指定した値が全部いまの値と同じ → スキップ（再実行に冪等）。old_name が現在名と違う → ✗（ID取り違え）。
          同名（ジョブ内・既存の別id）→ ✗。PUT で省略すると null になる項目（carry）は既存値を付け直す。
          name の変更有無は正規化前の現在名と比べる（現在名 NFD → 同じ表記の NFC は「変更あり」＝NFD の是正に使える）。
          コードを使わない設定の事業所（GET に code キーが無い）で code を指定 → ✗。
        本実行はフェーズAに ✗ が1件でもあれば1件も PUT しない。PUT は1件ずつ・送信後にレスポンスで照合
          （照合で ✗ にした分も書き換わってはいるので undo_job と監査ログには載せる）。
        エラー: 401/403/429/5xx・通信断は全体停止（リトライしない）。400/404/409 は次へ（stop_on_error に従う）。
        記録: `<job>.result.json` に旧値・新値と取消用 undo_job、監査ログに bulk_lot 行（lot_id が None でも書く）。
        """
        if kind not in self._MASTER_UPDATE_SPEC:
            if kind == "partners":
                raise ValueError("kind=partners は未対応（PUT の省略時挙動が未実測: country_code / "
                                 "transfer_fee_handling_side が既定値 JP / payer に戻る恐れ）")
            raise ValueError(f"未知の kind: {kind!r}（対応: {sorted(self._MASTER_UPDATE_SPEC)}）")
        if not isinstance(items, list) or not items:
            raise ValueError("items (非空list) が必須")
        spec = self._MASTER_UPDATE_SPEC[kind]
        fields = spec["fields"]
        carry = spec["carry"]
        name_max = spec["name_max"]
        path, resp_key, list_key = self._MASTER_KIND_MAP[kind]
        total = len(items)
        mode = "DRY-RUN" if dry_run else "予定"
        nfc = lambda s: unicodedata.normalize("NFC", s)  # noqa: E731
        print(f"[bulk_update_masters {kind}] {total}件 / company_id={self.company_id} / dry_run={dry_run}")
        print(f"  ※ ジョブに指定の無い {'/'.join(carry)} は PUT で省略すると null になるため、"
              f"既存値（null 以外）を付け直して送る")

        # ── フェーズA-1: 既存一覧（同名チェック用）。create と違い失敗したら素通りさせない ──
        try:
            existing_rows = self._fetch_all_masters(kind, path, list_key)
        except Exception as e:
            print(f"  ✗ 既存{kind}一覧の取得に失敗（同名チェックができないため中止）: {e}")
            return [{"index": 0, "success": False,
                     "error": f"既存{kind}一覧の取得に失敗（同名チェックができないため中止）: {e}"}]
        existing_by_name = defaultdict(list)  # NFC name → [id, ...]
        for m in existing_rows or []:
            nm = m.get("name") if isinstance(m, dict) else None
            if nm:
                existing_by_name[nfc(str(nm))].append(m.get("id"))

        allowed = ("id", "name", "old_name") + tuple(fields)
        id_cnt = defaultdict(int)
        for it in items:
            if isinstance(it, dict) and self._is_pos_int(it.get("id")):
                id_cnt[it["id"]] += 1

        # ── フェーズA-2: 1件ずつの検査（入力 → 単体GET → 変更の有無・old_name）──
        # errs[i] = 理由 / states[i] = 検査を通った item の状態 / skips[i] = 変更なし
        errs, states, skips = {}, {}, {}
        fatal_i = None
        for i, it in enumerate(items, 1):
            if not isinstance(it, dict):
                errs[i] = (None, f"item が dict でない: {it!r}")
                continue
            _id = it.get("id")
            unknown = [k for k in it if k not in allowed]
            if unknown:
                msg = f"未知キー {unknown}（有効: {list(allowed)}）"
                if "_old_name" in unknown:
                    msg += " — 照合に使うなら `old_name`（アンダースコア無し）に改名"
                errs[i] = (_id, msg)
                continue
            if not self._is_pos_int(_id):
                errs[i] = (_id, f"id が正の整数でない: {_id!r}")
                continue
            if id_cnt[_id] > 1:
                errs[i] = (_id, f"id={_id} がジョブ内で重複")
                continue
            given = {f: it[f] for f in fields if f in it}
            if "name" not in it and not given:
                errs[i] = (_id, f"変更内容なし（name か {'/'.join(fields)} のどれかを指定）")
                continue
            new_name = None
            if "name" in it:
                nm = it["name"]
                if not isinstance(nm, str) or not nm.strip():
                    errs[i] = (_id, f"name は非空の文字列: {nm!r}")
                    continue
                if nm != nm.strip():
                    errs[i] = (_id, f"name の前後に空白がある: {nm!r}")
                    continue
                new_name = nfc(nm)
                if len(new_name) > name_max:
                    errs[i] = (_id, f"name が{name_max}文字超（{len(new_name)}文字）: {new_name}")
                    continue
            bad = None
            for f, v in given.items():
                if not isinstance(v, str) or v == "":
                    bad = f"{f} は非空の文字列（null・空文字で未設定に戻す操作は未対応）: {v!r}"
                elif len(v) > fields[f]:
                    bad = f"{f} が{fields[f]}文字超（{len(v)}文字）: {v}"
                elif f == "code" and not self._MASTER_CODE_RE.match(v):
                    bad = f"code は半角英数字・ハイフン・アンダースコアのみ: {v!r}"
                if bad:
                    break
            if bad:
                errs[i] = (_id, bad)
                continue
            old_name = it.get("old_name")
            if "old_name" in it and (not isinstance(old_name, str) or not old_name.strip()):
                errs[i] = (_id, f"old_name は非空の文字列: {old_name!r}")
                continue
            # 現在値の取得（単数キー）。404 はその item だけ ✗、全体停止級はループを抜ける
            try:
                cur = (self.get(f"{path}/{_id}", {"company_id": self.company_id}) or {}).get(resp_key)
            except Exception as e:
                code, ebody = self._http_error_info(e)
                fatal = self._wt_fatal_reason(code, ebody)
                if fatal:
                    errs[i] = (_id, f"GET {path}/{_id}: {fatal}")
                    fatal_i = i
                    break
                if code == 404:
                    errs[i] = (_id, f"id={_id} の{kind}が存在しない（HTTP 404）")
                else:
                    errs[i] = (_id, f"GET {path}/{_id}: HTTP {code}: {(ebody or '')[:200]}")
                continue
            if not isinstance(cur, dict):
                errs[i] = (_id, f"GET {path}/{_id} の応答に {resp_key} が無い")
                continue
            if cur.get("company_id") is not None and cur.get("company_id") != self.company_id:
                errs[i] = (_id, f"別事業所の{kind}（company_id={cur.get('company_id')}）")
                continue
            if "code" in given and "code" not in cur:
                # OpenAPI: コードを使う設定が無効の事業所は GET に code キー自体が返らず、PUT の code も
                # 無視される。送ってから「保存されていない」と気づくより dry_run で止める
                errs[i] = (_id, f"code を指定しているが、この事業所は{kind}のコードを使う設定になっていない"
                                f"（GET の応答に code キーが無い＝指定しても保存されない）")
                continue
            cur_name = str(cur.get("name") or "")
            # name は正規化前の現在名と比べる＝現在名が NFD で新名が同じ表記の NFC なら「変更あり」
            # （NFD 混入の是正に使える）。old_name の照合と同名判定は NFC 同士
            name_changes = new_name is not None and new_name != cur_name
            field_changes = {f: (cur.get(f), v) for f, v in given.items() if cur.get(f) != v}
            if not name_changes and not field_changes:
                skips[i] = (_id, cur_name)
                continue
            if (kind == "tags" and name_changes and nfc(cur_name) == self.API_TAG_NAME):
                errs[i] = (_id, f"「{self.API_TAG_NAME}」タグは名前で解決しているため改名不可")
                continue
            if old_name is not None and nfc(cur_name) != nfc(old_name):
                errs[i] = (_id, f"旧名が一致しない: freee上の現在名={cur_name} / ジョブの old_name={old_name}"
                                f" ＝ID取り違えの疑い")
                continue
            states[i] = {"id": _id, "cur": cur, "cur_name": cur_name, "new_name": new_name,
                         "name_changes": name_changes, "given": given,
                         "field_changes": field_changes}

        # ── フェーズA-3: 同名チェック（name が変わる item だけ）──
        # 包含関係（類似名）チェックはしない: 既存マスタの改名であって重複マスタを新設しない
        # （create の類似名ガードは「同じ相手を二重に作る」事故の防止。改名で包含が生じても実害が無く、
        #   「定期1234567-03 → 定期1234567-03（名義）」のような正当な改名が全部引っかかる）。
        renamed_ids = {s["id"] for s in states.values() if s["name_changes"]}
        by_new = defaultdict(list)
        for i, s in states.items():
            if s["name_changes"]:
                by_new[s["new_name"]].append(i)
        for i in sorted(states):
            s = states[i]
            if not s["name_changes"]:
                continue
            others = [j for j in by_new[s["new_name"]] if j != i and states[j]["id"] != s["id"]]
            if others:
                errs[i] = (s["id"], f"ジョブ内で同名: {s['new_name']}（[{', '.join(map(str, others))}] と重複）")
                continue
            hit = [x for x in existing_by_name.get(s["new_name"], []) if x != s["id"]]
            if hit:
                msg = f"同名の既存{kind}あり id={', '.join(map(str, hit))}（name={s['new_name']}）"
                if any(x in renamed_ids for x in hit):
                    msg += " — 相手もこのジョブで改名対象: 改名の玉突きは未対応＝ジョブを2本に分けて順に実行"
                errs[i] = (s["id"], msg)
        for i in errs:
            states.pop(i, None)

        # PUT body を組む（carry は ジョブ指定 > 現在値（非 None のときだけ）。None は送らない）
        for i, s in states.items():
            cur = s["cur"]
            body = {"company_id": self.company_id,
                    "name": s["new_name"] if s["new_name"] is not None else s["cur_name"]}
            carried = {}
            for f in carry:
                if f in s["given"]:
                    body[f] = s["given"][f]
                elif cur.get(f) is not None:
                    body[f] = cur.get(f)
                    carried[f] = cur.get(f)
            for f in fields:
                if f not in carry and f in s["given"]:
                    body[f] = s["given"][f]
            s["body"] = body
            s["carried"] = carried

        # ── 確認表（index 順に ✗ / スキップ / 予定 を出す）──
        results = []
        last_i = fatal_i if fatal_i is not None else total
        for i in range(1, last_i + 1):
            if i in errs:
                _id, msg = errs[i]
                fatal = i == fatal_i
                print(f"  [{i}/{total}] ✗ id={_id}: " + ("全体停止: " if fatal else "") + msg)
                rec = {"index": i, "id": _id, "success": False, "error": msg}
                if fatal:
                    rec["fatal"] = True
                results.append(rec)
            elif i in skips:
                _id, cur_name = skips[i]
                print(f"  [{i}/{total}] スキップ(変更なし) id={_id} name={cur_name}")
                results.append({"index": i, "id": _id, "success": None, "skipped": True,
                                "name": cur_name})
            elif i in states:
                s = states[i]
                nm_txt = (f"{s['cur_name']} → {s['body']['name']}" if s["name_changes"]
                          else f"{s['cur_name']}（変更なし）")
                if s["name_changes"] and nfc(s["cur_name"]) == s["body"]["name"]:
                    nm_txt += "（見た目は同じ・NFD → NFC の正規化）"
                print(f"  [{i}/{total}] {mode} PUT {kind} id={s['id']}  name: {nm_txt}")
                if s["field_changes"]:
                    print("          変更: " + " ".join(f"{f} {a!r} → {b!r}"
                                                      for f, (a, b) in s["field_changes"].items()))
                if s["carried"]:
                    print("          引継ぎ: " + " ".join(f"{f}={v!r}" for f, v in s["carried"].items()))
        if fatal_i is not None:
            print(f"  ✗ 全体停止のため [{fatal_i + 1}/{total}] 以降は検査していません")

        def _summary(res):
            ok = sum(1 for r in res if r.get("success") is True)
            ng = sum(1 for r in res if r.get("success") is False)
            sk = sum(1 for r in res if r.get("skipped"))
            dr = sum(1 for r in res if r.get("dry_run"))
            print(f"  → 結果: ✓{ok} ✗{ng} skip={sk} dry-run={dr}")

        if dry_run:
            for i in sorted(states):
                s = states[i]
                results.append({"index": i, "id": s["id"], "success": None, "dry_run": True,
                                "name_before": s["cur_name"], "name_after": s["body"]["name"],
                                "changes": {f: {"before": a, "after": b}
                                            for f, (a, b) in s["field_changes"].items()}})
            results.sort(key=lambda r: r["index"])
            _summary(results)
            return results
        if errs:
            print(f"  ✗ 事前検査で ✗ が {len(errs)}件 — 1件も更新していません"
                  f"（dry_run 後に freee 側が変わった可能性。再 dry_run して確認）")
            _summary(results)
            return results

        # ── フェーズB: 本実行（1件ずつ PUT）──
        run = {"run_id": datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex(),
               "op": "bulk_update_masters", "kind": kind, "lot_id": lot_id,
               "ts": datetime.now().isoformat(timespec="seconds"), "items": []}

        def _record(rec: dict):
            run["items"].append({**rec, "ts": datetime.now().isoformat(timespec="seconds")})
            _save_result_run(job_path, "bulk_update_masters", self.company_id, run)

        keys = ("name",) + tuple(fields)
        # done = PUT が 200 で返った分（freee 側が書き換わった分）: (id, before, after, 照合OKか)。
        # 送信後の照合で ✗ にした分も書き換わってはいるので、取消（undo_job）と監査ログには載せる
        done = []
        order = sorted(states)
        stopped_at = None  # 途中で止めた位置（order の添字）
        for n, i in enumerate(order):
            s = states[i]
            _id, body = s["id"], s["body"]
            before = {k: s["cur"].get(k) for k in keys}
            try:
                resp = self.put(f"{path}/{_id}", body)
            except Exception as e:
                code, ebody = self._http_error_info(e)
                fatal = self._wt_fatal_reason(code, ebody)
                if fatal:
                    print(f"  [{i}/{total}] ✗ id={_id} 全体停止（リトライしない）: {fatal}")
                    results.append({"index": i, "id": _id, "success": False, "error": fatal,
                                    "fatal": True, "http_status": code})
                    _record({"index": i, "id": _id, "success": False, "posted": True,
                             "error": fatal, "http_status": code, "before": before})
                    stopped_at = n
                    break
                msg = f"HTTP {code}: {(ebody or '')[:500]}"
                print(f"  [{i}/{total}] ✗ id={_id} {msg}")
                results.append({"index": i, "id": _id, "success": False, "error": msg,
                                "http_status": code})
                _record({"index": i, "id": _id, "success": False, "posted": True,
                         "error": msg, "http_status": code, "before": before})
                if stop_on_error:
                    stopped_at = n
                    break
                continue
            obj = (resp or {}).get(resp_key) if isinstance(resp, dict) else None
            obj = obj if isinstance(obj, dict) else {}
            after = {k: obj.get(k) for k in keys}
            diffs = []
            if nfc(str(obj.get("name") or "")) != nfc(body["name"]):
                diffs.append(f"name={obj.get('name')!r}（送信 {body['name']!r}）")
            for f in body:
                if f in ("company_id", "name"):
                    continue
                if obj.get(f) != body[f]:
                    diffs.append(f"{f}={obj.get(f)!r}（送信 {body[f]!r}）")
            if diffs:
                msg = "送信後の値が想定と違う: " + " / ".join(diffs)
                print(f"  [{i}/{total}] ✗ id={_id} {msg}")
                results.append({"index": i, "id": _id, "success": False, "posted": True,
                                "error": msg, "response": obj})
                _record({"index": i, "id": _id, "success": False, "posted": True, "error": msg,
                         "before": before, "after": after})
                done.append((_id, before, after, False))
                if stop_on_error:
                    stopped_at = n
                    break
                continue
            print(f"  [{i}/{total}] ✓ id={_id} {s['cur_name']} → {obj.get('name')}")
            results.append({"index": i, "id": _id, "success": True, "name_before": s["cur_name"],
                            "name_after": obj.get("name"), "response": obj})
            _record({"index": i, "id": _id, "success": True, "before": before, "after": after})
            done.append((_id, before, after, True))
        if stopped_at is not None and stopped_at + 1 < len(order):
            print(f"  ✗ 途中で停止 — 残り {len(order) - stopped_at - 1}件は PUT していません")
        results.sort(key=lambda r: r["index"])

        if done:
            undo_items, undo_manual = [], []
            for _id, before, after, _verified in done:
                u = {"id": _id}
                if nfc(str(before.get("name") or "")) != nfc(str(after.get("name") or "")):
                    u["name"] = before.get("name")
                    u["old_name"] = after.get("name")
                for f in fields:
                    b, a = before.get(f), after.get(f)
                    if b == a:
                        continue
                    if b is not None:
                        u[f] = b
                    else:
                        # 空だった項目に値を入れた分は、この op では空に戻せない（null 指定は未対応）
                        undo_manual.append({"id": _id, "field": f, "after": a})
                if len(u) > 1:
                    undo_items.append(u)
            # op で戻せる変更が1つも無い（空だった項目に値を入れただけ）なら undo_job は None
            # （items が空のジョブは通らないので、空リストのジョブを残さない）
            run["undo_job"] = ({"op": "bulk_update_masters", "kind": kind,
                                "company_id": self.company_id,
                                "note": f"取消: {lot_id or run['run_id']}", "items": undo_items}
                               if undo_items else None)
            if undo_manual:
                run["undo_manual"] = undo_manual
            _save_result_run(job_path, "bulk_update_masters", self.company_id, run)
            # 旧値を残すため lot_id が None でも書く（マスタにはロットIDを載せる欄が無い）
            unverified = [d[0] for d in done if not d[3]]
            lot_rec = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "source": "freee_client",
                "event": "bulk_lot",
                "op": "bulk_update_masters",
                "lot_id": lot_id,
                "kind": kind,
                "company_id": self.company_id,
                "count": len(done),
                "ids": [d[0] for d in done],
                "changes": [{"id": d[0], "before": d[1], "after": d[2]} for d in done],
                "job": job_path,
                "session_id": os.environ.get("CLAUDE_SESSION_ID"),
            }
            if unverified:
                # PUT は 200 だが送信後の値が想定と違った分（結果は ✗）。書き換わってはいるので ids に含める
                lot_rec["unverified_ids"] = unverified
            _write_audit_log(lot_rec)
            print(f"  → ロット記録: {lot_id} / {len(done)}件 を監査ログへ追記（旧値つき）")
        _summary(results)
        if done:
            if job_path:
                print(f"  → 結果を保存: {_result_path(job_path)}")
            if run.get("undo_job"):
                print("  取消: result.json の最新 run の undo_job をジョブにして bulk_update_masters で実行"
                      + ("（undo_manual の項目は Web UI で空に戻す）" if run.get("undo_manual") else ""))
            else:
                print("  取消: op で戻せる変更なし（undo_manual の項目を Web UI で空に戻す）")
        return results

    # ════════ Tier 0+: 一括削除（MCP個別deleteの230秒タイムアウト直列詰まり対策） ════════

    def _bulk_delete(self, ids: list, path_template: str, label: str,
                     dry_run: bool = False, stop_on_error: bool = False,
                     verify_get: bool = True) -> list[dict]:
        """汎用 一括削除。CLI直列で各リクエストを順次叩く（並列はrace対策で見送り）。
        verify_get=True なら削除前に GET で存在確認 → 不在ならskip（誤入力対策）。"""
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids (非空list of int) が必須")
        company_id = self.company_id
        print(f"[bulk_delete {label}] {len(ids)}件 / company_id={company_id} / dry_run={dry_run}")
        results = []
        for i, _id in enumerate(ids, 1):
            try:
                _id_int = int(_id)
            except Exception:
                print(f"  [{i}/{len(ids)}] ✗ id 非整数: {_id!r}")
                results.append({"id": _id, "success": False, "error": "not int"})
                if stop_on_error: break
                continue
            path = path_template.format(id=_id_int)
            if dry_run:
                exists = None
                if verify_get:
                    try:
                        self.get(path, query={"company_id": company_id})
                        exists = True
                    except Exception as e:
                        exists = False
                        print(f"  [{i}/{len(ids)}] DRY-RUN {label}_id={_id_int} → 不在(GET失敗): {str(e)[:60]}")
                print(f"  [{i}/{len(ids)}] DRY-RUN DELETE {path} {'(存在確認OK)' if exists else ''}")
                results.append({"id": _id_int, "success": None, "dry_run": True, "exists": exists})
                continue
            try:
                self.delete(path, query={"company_id": company_id})
                print(f"  [{i}/{len(ids)}] ✓ DELETE {path}")
                results.append({"id": _id_int, "success": True})
            except Exception as e:
                print(f"  [{i}/{len(ids)}] ✗ DELETE {path}: {e}")
                results.append({"id": _id_int, "success": False, "error": str(e)})
                if stop_on_error: break
        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        return results

    def bulk_delete_deals(self, ids: list, dry_run: bool = False,
                          stop_on_error: bool = False, verify_get: bool = True) -> list[dict]:
        """deals 一括削除。MCP個別api_deleteが230秒タイムアウトで詰まる問題への代替。
        実測(2026-05)では deal 8件削除に27分かかったケースあり。
        本methodは直列だがHTTP直叩きでMCP transportを介さないため正常な応答速度で完了する。"""
        return self._bulk_delete(ids, "/api/1/deals/{id}", "deal",
                                 dry_run=dry_run, stop_on_error=stop_on_error, verify_get=verify_get)

    def bulk_delete_manual_journals(self, ids: list, dry_run: bool = False,
                                    stop_on_error: bool = False, verify_get: bool = True) -> list[dict]:
        """manual_journals 一括削除。"""
        return self._bulk_delete(ids, "/api/1/manual_journals/{id}", "manual_journal",
                                 dry_run=dry_run, stop_on_error=stop_on_error, verify_get=verify_get)

    def bulk_delete_wallet_txns(self, ids: list, dry_run: bool = False,
                                stop_on_error: bool = False, verify_get: bool = True) -> list[dict]:
        """wallet_txns 一括削除。"""
        return self._bulk_delete(ids, "/api/1/wallet_txns/{id}", "wallet_txn",
                                 dry_run=dry_run, stop_on_error=stop_on_error, verify_get=verify_get)

    def bulk_delete_transfers(self, ids: list, dry_run: bool = False,
                              stop_on_error: bool = False, verify_get: bool = True) -> list[dict]:
        """transfers（資金移動）一括削除。GET /api/1/transfers/{id} で存在verify可（OpenAPI確認済）。"""
        return self._bulk_delete(ids, "/api/1/transfers/{id}", "transfer",
                                 dry_run=dry_run, stop_on_error=stop_on_error, verify_get=verify_get)

    # ── ロット単位の取消のための検索（読取り専用・GETのみ・2026-10-27 追加） ──
    _FIND_LOT_KINDS = _FIND_LOT_KINDS  # module 定数（_exec_op も同じものを見る）

    def find_lot(self, lot_id: str, kind: str,
                 start_issue_date: str = None, end_issue_date: str = None) -> list[dict]:
        """ロットID（管理番号）で登録済みレコードを探す（**GETのみ・書込みゼロ**）。
        見つかった ids を bulk_delete_manual_journals / bulk_delete_deals の job に渡して取り消す。

        - journal: ① GET /manual_journals?ref_number=<lot_id>（管理番号の**前方一致**絞込・
                   2026-10-26 版スキーマ）→ 管理番号が lot_id そのもの、または lot_id＋2文字の36進連番
                   （同日2本目以降・2026-11-12〜。_lot_ref_matches）のものだけ採用
                   ② 0件なら**旧方式**にフォールバック: 〜2026-10-26 のロットは管理番号でなく
                   details[].description 末尾の `[lot_id]` に載っていたため、一覧（期間指定が
                   あればその範囲）を走査して備考で拾う＝過去ロットの取消互換
        - deal:    GET /deals に管理番号の絞込は無い（2026-10-26 版）→ 一覧（期間指定があれば
                   その範囲）を取って ref_number の完全一致で絞る

        start_issue_date / end_issue_date: 任意。ロットIDの日付は**登録日**で発生日ではないため
          既定は全期間。件数が多い事業所は発生日の範囲で絞ると GET が減る。
        一覧は limit=100 で取る（docs/api_tips.md「manual_journals も limit=100 を守る」）。

        ⚠ 正本は監査ログ logs/audit_YYYY-MM.jsonl の event=bulk_lot 行の ids。
          item 側で管理番号を指定していたレコードにはロットIDが載らず、検索では拾えない。
          件数（count）が監査ログと合うかを必ず照合すること。
        """
        if not isinstance(lot_id, str) or not lot_id.strip():
            raise ValueError(f"lot_id（例 L20261027-abcd1234）が必要: {lot_id!r}")
        if kind not in self._FIND_LOT_KINDS:
            raise ValueError(f"kind は {'/'.join(self._FIND_LOT_KINDS)}: {kind!r}")
        lot_id = lot_id.strip()
        period = {}
        for k, v in (("start_issue_date", start_issue_date), ("end_issue_date", end_issue_date)):
            if v is None:
                continue
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(v)):
                raise ValueError(f"{k} は YYYY-MM-DD: {v!r}")
            period[k] = str(v)

        def _exact(rec):
            return str(rec.get("ref_number") or "") == lot_id

        if kind == "journal":
            # MJ は同日2本目以降が「ロットID＋2文字の連番」（2026-11-12〜）。前方一致で引いた中から
            # ロットIDそのもの／ロットID＋連番2文字だけを採る（_lot_ref_matches・別ロットは拾わない）
            hits = [m for m in self.get_manual_journals(ref_number=lot_id, limit=100, **period)
                    if isinstance(m, dict) and _lot_ref_matches(m.get("ref_number"), lot_id)]
            method = "ref_number"
            if not hits:
                mark = f"[{lot_id}]"
                hits = [m for m in self.get_manual_journals(limit=100, **period)
                        if isinstance(m, dict)
                        and any(isinstance(d, dict) and mark in str(d.get("description") or "")
                                for d in (m.get("details") or []))]
                method = "description" if hits else "none"
            delete_op = "bulk_delete_manual_journals"
        else:
            hits = [d for d in self.get_deals(**period) if isinstance(d, dict) and _exact(d)]
            method = "ref_number" if hits else "none"
            delete_op = "bulk_delete_deals"

        ids = [h.get("id") for h in hits]
        label = {"ref_number": ("管理番号(ref_number)がロットID（同日2本目以降は＋連番2文字）"
                                if kind == "journal" else "管理番号(ref_number)の完全一致"),
                 "description": "旧方式＝備考末尾の [ロットID]（〜2026-10-26 のMJロット）",
                 "none": "該当なし"}[method]
        scope = (f" 発生日 {period.get('start_issue_date', '…')}〜{period.get('end_issue_date', '…')}"
                 if period else " 全期間")
        print(f"  ロットID {lot_id} / kind={kind} /{scope}")
        if kind == "journal" and method != "ref_number":
            print("  管理番号(ref_number)の前方一致 → ロットID（＋連番）0件 → 旧方式（備考）で走査")
        print(f"  検索: {label} → {len(ids)}件")
        for h in hits[:50]:
            if kind == "journal":
                amt = sum((d.get("amount") or 0) for d in (h.get("details") or [])
                          if isinstance(d, dict) and d.get("entry_side") == "debit")
                print(f"    id={h.get('id')} {h.get('issue_date')} 借方計 {amt:,}")
            else:
                print(f"    id={h.get('id')} {h.get('issue_date')} {h.get('type')} "
                      f"amount={self._num(h.get('amount')):,}")
        if len(hits) > 50:
            print(f"    …ほか {len(hits) - 50}件")
        if ids:
            print("  取消 job 例: " + json.dumps(
                {"op": delete_op, "company_id": self.company_id, "ids": ids},
                ensure_ascii=False))
        print("  ※ 正本は監査ログ（event=bulk_lot）の ids。件数が合うか照合すること"
              "（item で管理番号を指定した分はロットIDが載らず検索に出ない）")
        return [{"index": 0, "op": "find_lot", "success": True, "kind": kind,
                 "lot_id": lot_id, "method": method, "count": len(ids), "ids": ids}]

    # ════════ 消込（口座明細 × 未決済取引）reconcile / reset — 2026-10-27 追加 ════════
    #
    # 2026-10-26 に公開された消込API（reconcile 等7本）への対応
    # 方針: ①拡張は表示のみ・消込は CLI（dry_run → 承認 → --confirm）
    #   ②差額の科目は既存の同種仕訳を踏襲（ジョブ側＝pairs_to_reconcile_job.py が決める）
    #   ③フェーズ1は1対1・差額なしから。ただし op 自体は adjustment_deal も受けて検証する
    #
    # OpenAPI 一次確認済（reference/openapi/v2020_06_15/open-api-3/api-schema.json・2026-10-26 版）:
    #   POST /api/1/wallet_txns/{id}/reconcile（operationId reconcile_wallet_txn）
    #     body（additionalProperties=false）: company_id（必須）・deals[]（必須・1件以上。
    #       walletTxnReconcileDeal = deal_id・amount（正の整数））・adjustment_deal（任意。
    #       walletTxnReconcileAdjustmentDeal = issue_date（明細日以前・省略で明細日）・ref（管理番号・
    #       maxLength 20）・partner_id・deal_lines[]（必須・1行以上。amount は0以外の符号付き整数＝
    #       明細の入出金区分と符号で貸借が決まる・account_item_id 必須・tax_code ほか））
    #     200: {wallet_txn_id, deal_ids, new_deal_id（adjustment なしは null）}
    #     制約: sum(deals.amount) + sum(adjustment_deal.deal_lines.amount) == 明細金額
    #     同一パラメータの再送は冪等。明細が別取引で消込済み／取引が別明細で決済済みは 409
    #   POST /api/1/wallet_txns/{id}/reset（reset_wallet_txn）body: company_id のみ
    #     無視・消込済み → 未消込。既に未消込なら無変化で200。仕訳が承認済み・非同期処理中は400
    #   ※ 2本とも parameters は path の id だけ＝company_id をクエリに付けると400
    #     → post(..., company_query=False) で送り、company_id は body に入れる
    #   GET /api/1/wallet_txns/{id} の status: 1=消込待ち 2=消込済み 3=無視 4=消込中 6=対象外
    #   プラン限定アプリ: スキーマ上は **401** の code="not_available_plan_limited_app"
    #     （freee の告知・実測では 403）。番号に関係なく本文にこの code があれば全体停止する。
    # 本番実測（2026-10 1件）: 応答 {wallet_txn_id, deal_ids,
    #   new_deal_id: null}／明細 status 1→2／deal unsettled→settled・残0／決済行は日付＝明細日・
    #   口座＝明細の口座／明細は増えない（payments 付き deal 作成と違い二重明細にならない）。
    # 未実測: adjustment_deal 付き・複数 deal・出金明細・wallet 口座・reset 後の決済行と差額取引。
    _WT_STATUS_LABELS = {1: "消込待ち", 2: "消込済み", 3: "無視",
                         4: "消込中（一部だけ取引登録済み）", 6: "対象外"}
    _RECONCILE_ITEM_KEYS = ("wallet_txn_id", "deals", "adjustment_deal")
    _RECONCILE_DEAL_KEYS = ("deal_id", "amount")
    _ADJ_KEYS = ("issue_date", "ref", "partner_id", "deal_lines")
    _ADJ_LINE_KEYS = ("amount", "vat", "tag_ids", "segment_1_tag_id", "segment_2_tag_id",
                      "segment_3_tag_id", "item_id", "description", "tax_code",
                      "tax_entry_method", "section_id", "account_item_id", "partner_id")
    _PLAN_LIMITED_CODE = "not_available_plan_limited_app"
    _PLAN_LIMITED_MSG = ("この事業所は消込API（プラン限定アプリ）を使えない"
                         "（法人アドバンス／エンタープライズ・個人プレミアムのみ）。"
                         "消込は Web UI で行うこと（消込アシストの表示を見ながら手作業）")
    _SIDE_JA = {"income": "入金", "expense": "出金"}

    @staticmethod
    def _is_pos_int(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 1

    @staticmethod
    def _http_error_info(e) -> tuple:
        """例外 → (HTTPステータス or None, 本文)。_request が載せた freee_body を優先し、
        無ければ（スタブ等が直接作った HTTPError）本文を読む。HTTPError 以外は (None, 説明)。"""
        if isinstance(e, urllib.error.HTTPError):
            body = getattr(e, "freee_body", None)
            if body is None:
                try:
                    raw = e.read()
                    body = raw.decode() if isinstance(raw, bytes) else str(raw or "")
                except Exception:
                    body = ""
            return e.code, body
        return None, f"{type(e).__name__}: {e}"

    @classmethod
    def _wt_fatal_reason(cls, code, body) -> str | None:
        """全体停止にすべきエラーなら理由を返す（item 単位で次へ進めてよいなら None）。
        プラン限定・401/403（認証・権限・利用制限）・429・5xx・通信断は、続けても同じ失敗を
        繰り返すか、送信できたか不明になる → 自動リトライもせず止める（重複登録を防ぐため、エラー時は
        即停止して報告する）。400/404/409 は item 固有なので次へ（stop_on_error に従う）。"""
        if cls._PLAN_LIMITED_CODE in (body or ""):
            return f"HTTP {code} {cls._PLAN_LIMITED_CODE} — {cls._PLAN_LIMITED_MSG}"
        if code is None:
            return f"通信エラー（{body}）— 送信できたか不明"
        if code in (401, 403):
            return f"HTTP {code}（認証・権限・利用制限）: {(body or '')[:300]}"
        if code == 429 or code >= 500:
            return f"HTTP {code}: {(body or '')[:300]}"
        return None

    def _wt_get_one(self, path: str, key: str) -> tuple:
        """単体GET → (obj, None)。404/400 等は (None, 理由)。全体停止級は _ReconcileFatal。"""
        try:
            obj = (self.get(path) or {}).get(key)
        except Exception as e:
            code, body = self._http_error_info(e)
            fatal = self._wt_fatal_reason(code, body)
            if fatal:
                raise _ReconcileFatal(f"GET {path}: {fatal}")
            return None, f"HTTP {code}: {(body or '')[:200]}"
        if not isinstance(obj, dict):
            return None, f"応答に {key} が無い"
        return obj, None

    def _wt_try_get(self, path: str, key: str) -> tuple:
        """送信後の検証用GET。失敗しても止めない（POST は済んでいる）→ (obj, エラー文 or None)。"""
        try:
            obj = (self.get(path) or {}).get(key)
        except Exception as e:
            code, body = self._http_error_info(e)
            return None, f"HTTP {code}: {(body or '')[:150]}"
        return (obj, None) if isinstance(obj, dict) else (None, f"応答に {key} が無い")

    def _wt_context(self, need_taxes: bool) -> dict:
        """表示・実在確認用のマスタ先読み（口座名・取引先名・科目名・税区分）。
        取れなかったものは空のまま＝名前を出さずIDで表示し、実在確認もしない。

        load_context は使わない（実装当時）: account_items / walletables / taxes/codes は OpenAPI 上
        limit/offset を持たず（無視されて全件が返る）、load_context の offset ループが
        「100件以上なら同じ全件を取り直す」を安全弁（offset>5000）まで繰り返していた
        （2026-10 実測: account_items 196件 → 51回GET・9,996件に重複）。
        ※ load_context 側も同日にリソース表（_LOAD_CONTEXT_MAP）でページング有無を持つよう
          修正済み。ここは partners を limit=3000 で取る都合もあり直接 GET のまま。
        ここでは各1回だけ GET する（partners だけ offset ページング・limit 最大3000）。"""
        ctx = {}

        def _load(need, fn):
            try:
                rows = [r for r in fn() if isinstance(r, dict)]
            except Exception as e:
                print(f"  ⚠ {need} の先読みに失敗（IDで表示・実在確認なし）: {e}")
                rows = []
            ctx[need] = rows
            ctx[f"{need}_by_id"] = {r.get("id"): r for r in rows if r.get("id")}
            print(f"  [マスタ] {need}: {len(rows)}件")
            return rows

        _load("walletables", lambda: self.get("/api/1/walletables").get("walletables") or [])
        _load("partners", lambda: self.get_all("/api/1/partners", "partners", limit=3000))
        _load("account_items", lambda: self.get("/api/1/account_items").get("account_items") or [])
        ctx["_wallet_by_key"] = {(w.get("type"), w.get("id")): w for w in ctx["walletables"]}
        ctx["_tax_by_code"], ctx["_company_tax_by_code"] = {}, {}
        if need_taxes:
            taxes = _load("taxes", lambda: self.get("/api/1/taxes/codes").get("taxes") or [])
            if taxes:
                # 経過措置コード表を API の name で上書き（load_context(["taxes"]) と同じ効果）
                self._set_exempt_taxes(taxes)
            # 実在確認の母集合は事業所別（taxes/codes には 20 不課税 等が無い・2026-11-12）
            comp = _load("company_taxes", lambda: self.get(
                f"/api/1/taxes/companies/{self.company_id}").get("taxes") or [])
            self._set_tax_index(ctx, taxes, comp)
        return ctx

    @staticmethod
    def _tax_rows_by_code(rows) -> dict:
        """税区分の行 → {int code: 行}（code が数値でない行は捨てる）。"""
        out = {}
        for t in rows or []:
            try:
                out[int(t.get("code"))] = t
            except (TypeError, ValueError, AttributeError):
                continue
        return out

    def _set_tax_index(self, ctx: dict, code_rows, company_rows):
        """ctx に税区分の索引を入れる（_wt_context / _cd_context 共通・2026-11-12）。
          _company_tax_by_code: GET /taxes/companies/{company_id}（事業所別・available 付き）＝**実在確認の母集合**
          _tax_by_code       : 表示名用。共通マスタ taxes/codes に事業所別を上書きした和集合
        taxes/codes（廃止予定）は「API利用上の非推奨税区分（課税・非課税・不課税・輸出等・未選択・課税8%）は
        返りません」（OpenAPI の description）＝ 20 不課税 が無く、正しい指定を ✗ にしていた。
        事業所別が取れなかったときは実在確認をしない（他のマスタと同じ「取得失敗＝IDで表示」方針。
        共通マスタで代用すると 20 を誤って ✗ にする）。経過措置の静的表（控80/70/50/30）は従来どおり
        taxes/codes の name で上書きする（_set_exempt_taxes・判定は変えない）。"""
        comp = self._tax_rows_by_code(company_rows)
        by_code = self._tax_rows_by_code(code_rows)
        by_code.update(comp)
        ctx["_company_tax_by_code"] = comp
        ctx["_tax_by_code"] = by_code

    @staticmethod
    def _tax_code_check(ctx: dict, tc, label: str) -> tuple[list, list]:
        """tax_code の実在確認 → (errors, warnings)。母集合は事業所別の税区分一覧。
        available=False は**警告どまり**: OpenAPI の description は「事業所の設定（税区分の使用設定
        および税率別の表示設定）を反映…false の税区分は freee会計の画面上の税区分の選択肢に
        表示されません」＝画面の選択肢の設定で、API で使えないとは書かれていない
        （2026-11 実測: ある事業所で 229件中 201件が false）。"""
        comp = ctx.get("_company_tax_by_code") or {}
        if not comp:
            return [], []
        try:
            key = int(tc)
        except (TypeError, ValueError):
            key = tc
        row = comp.get(key)
        if row is None:
            return [f"{label}={tc} が税区分一覧に無い（この事業所の taxes/companies）"], []
        if row.get("available") is False:
            return [], [f"{label}={tc}「{row.get('name_ja')}」はこの事業所では使用しない設定"
                        f"（available=false＝画面の選択肢に出ない税区分）。意図した税区分か確認"]
        return [], []

    @staticmethod
    def _wt_name(ctx: dict, need: str, _id) -> str | None:
        it = (ctx.get(f"{need}_by_id") or {}).get(_id)
        return it.get("name") if isinstance(it, dict) else None

    @staticmethod
    def _wt_wallet_label(ctx: dict, wtype, wid) -> str:
        w = (ctx.get("_wallet_by_key") or {}).get((wtype, wid))
        nm = w.get("name") if isinstance(w, dict) else None
        return f"{wtype}:{wid}" + (f"（{nm}）" if nm else "")

    @staticmethod
    def _wt_signed(a) -> str:
        """差額行の金額表示（符号付き。負は − で目立たせる）。"""
        if isinstance(a, int) and not isinstance(a, bool):
            return f"−{abs(a):,}" if a < 0 else f"+{a:,}"
        return repr(a)

    def _wt_txn_head(self, txn: dict, ctx: dict) -> str:
        side = self._SIDE_JA.get(txn.get("entry_side"), str(txn.get("entry_side")))
        return (f"{txn.get('date')} {side} {self._num(txn.get('amount')):,} "
                f"{self._wt_wallet_label(ctx, txn.get('walletable_type'), txn.get('walletable_id'))}"
                f" 「{txn.get('description') or ''}」")

    def _adjustment_static_errors(self, adj) -> list[str]:
        """adjustment_deal の形の検査（GET 不要の分）。"""
        if not isinstance(adj, dict):
            return [f"adjustment_deal が dict でない: {adj!r}"]
        errs = []
        uk = [k for k in adj if k not in self._ADJ_KEYS]
        if uk:
            errs.append(f"adjustment_deal の未知のキー {uk}（有効: {list(self._ADJ_KEYS)}）")
        idt = adj.get("issue_date")
        if idt is not None and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(idt)):
            errs.append(f"adjustment_deal.issue_date は YYYY-MM-DD: {idt!r}")
        if not self._is_pos_int(adj.get("partner_id")):
            errs.append("adjustment_deal.partner_id が必須（取引先は原則必ず設定する＝この道具の決まり）: "
                        f"{adj.get('partner_id')!r}")
        lines = adj.get("deal_lines")
        if not isinstance(lines, list) or not lines:
            errs.append("adjustment_deal.deal_lines（1行以上）が必須")
            return errs
        for j, ln in enumerate(lines):
            errs.extend(self._wt_line_errors(ln, f"adjustment_deal.deal_lines[{j}]"))
        return errs

    # walletTxnDealLine（reconcile の adjustment_deal・create_deal 共通の行スキーマ）に無い *_code。
    # dealCreateParams.details[] と違い**IDでしか指定できない**（additionalProperties=false）。
    _WT_LINE_CODE_KEYS = ("account_item_code", "item_code", "section_code", "partner_code",
                          "segment_1_tag_code", "segment_2_tag_code", "segment_3_tag_code")

    def _wt_line_errors(self, ln, h: str) -> list[str]:
        """明細から作る取引の内訳行（walletTxnDealLine）1行の形の検査（GET 不要の分）。
        reconcile の adjustment_deal.deal_lines と create_deal の deal_lines で共用する。"""
        if not isinstance(ln, dict):
            return [f"{h} が dict でない: {ln!r}"]
        errs = []
        codes = [k for k in ln if k in self._WT_LINE_CODE_KEYS]
        if codes:
            errs.append(f"{h} の {codes} は使えない（明細から作る取引の行 walletTxnDealLine に *_code は"
                        f"無い＝IDでしか指定できない）→ {[c[:-5] + '_id' for c in codes]} で指定する")
        uk = [k for k in ln if k not in self._ADJ_LINE_KEYS and k not in self._WT_LINE_CODE_KEYS]
        if uk:
            errs.append(f"{h} の未知のキー {uk}（有効: {list(self._ADJ_LINE_KEYS)}）")
        if not self._is_pos_int(ln.get("account_item_id")):
            errs.append(f"{h}.account_item_id が必須: {ln.get('account_item_id')!r}")
        tc = ln.get("tax_code")
        if not (isinstance(tc, int) and not isinstance(tc, bool) and tc >= 0):
            errs.append(f"{h}.tax_code が必須（既存の同種仕訳に合わせる。省略すると科目の既定"
                        f"税区分になり推測になる）: {tc!r}")
        a = ln.get("amount")
        if not (isinstance(a, int) and not isinstance(a, bool)) or a == 0:
            errs.append(f"{h}.amount は0以外の符号付き整数: {a!r}")
        iid = ln.get("item_id")
        if iid is not None and not self._is_pos_int(iid):
            errs.append(f"{h}.item_id={iid!r} は不正（省略すること）")
        for k in ("section_id", "partner_id", "segment_1_tag_id", "segment_2_tag_id",
                  "segment_3_tag_id"):
            v = ln.get(k)
            if v is not None and not self._is_pos_int(v):
                errs.append(f"{h}.{k}={v!r} は正の整数（使わないなら省略）")
        tags = ln.get("tag_ids")
        if tags is not None and not (isinstance(tags, list)
                                     and all(self._is_pos_int(t) for t in tags)):
            errs.append(f"{h}.tag_ids は整数のリスト: {tags!r}")
        vat = ln.get("vat")
        if vat is not None and not (isinstance(vat, int) and not isinstance(vat, bool)):
            errs.append(f"{h}.vat は整数（省略すると amount と tax_code から自動計算）: {vat!r}")
        tem = ln.get("tax_entry_method")
        if tem is not None and tem not in ("in", "out"):
            errs.append(f"{h}.tax_entry_method は in/out（amount はどちらでも税込）: {tem!r}")
        desc = ln.get("description")
        if desc is not None and (not isinstance(desc, str) or len(desc) > 1024):
            errs.append(f"{h}.description は1024文字以内の文字列")
        return errs

    def _reconcile_static_errors(self, it) -> list[str]:
        """1 item の形の検査（GET 不要の分）。"""
        if not isinstance(it, dict):
            return [f"item が dict でない: {it!r}"]
        errs = []
        uk = [k for k in it if k not in self._RECONCILE_ITEM_KEYS]
        if uk:
            errs.append(f"未知のキー {uk}（有効: {list(self._RECONCILE_ITEM_KEYS)}）")
        if not self._is_pos_int(it.get("wallet_txn_id")):
            errs.append(f"wallet_txn_id は正の整数: {it.get('wallet_txn_id')!r}")
        deals = it.get("deals")
        if not isinstance(deals, list) or not deals:
            errs.append("deals（1件以上の [{deal_id, amount}]）が必須")
        else:
            seen = set()
            for j, d in enumerate(deals):
                if not isinstance(d, dict):
                    errs.append(f"deals[{j}] が dict でない: {d!r}")
                    continue
                uk = [k for k in d if k not in self._RECONCILE_DEAL_KEYS]
                if uk:
                    errs.append(f"deals[{j}] の未知のキー {uk}（有効: deal_id / amount）")
                did = d.get("deal_id")
                if not self._is_pos_int(did):
                    errs.append(f"deals[{j}].deal_id は正の整数: {did!r}")
                elif did in seen:
                    errs.append(f"deals[{j}].deal_id={did} が同じ明細の中で重複")
                else:
                    seen.add(did)
                if not self._is_pos_int(d.get("amount")):
                    errs.append(f"deals[{j}].amount は正の整数（決済金額）: {d.get('amount')!r}")
        if "adjustment_deal" in it:
            errs.extend(self._adjustment_static_errors(it.get("adjustment_deal")))
        return errs

    def _reconcile_dup_errors(self, items: list) -> dict:
        """ジョブ内の重複（同じ明細・同じ deal が複数 item に出る）→ {item番号(0始まり): [理由]}。
        どちらが正しいか分からないので**関係する全 item** を ✗ にする。"""
        txn_at, deal_at = defaultdict(list), defaultdict(list)
        for k, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            if self._is_pos_int(it.get("wallet_txn_id")):
                txn_at[it["wallet_txn_id"]].append(k)
            for d in (it.get("deals") if isinstance(it.get("deals"), list) else []):
                if isinstance(d, dict) and self._is_pos_int(d.get("deal_id")):
                    deal_at[d["deal_id"]].append(k)
        out = defaultdict(list)
        for t, ks in txn_at.items():
            if len(ks) > 1:
                for k in ks:
                    out[k].append(f"明細 {t} がジョブ内で重複（items {[x + 1 for x in ks]}）")
        for did, ks in deal_at.items():
            uniq = sorted(set(ks))
            if len(uniq) > 1:
                for k in uniq:
                    out[k].append(f"deal {did} がジョブ内の複数の明細に重複"
                                  f"（items {[x + 1 for x in uniq]}）")
        return out

    def _reconcile_check(self, it: dict, ctx: dict, lot_id: str = None,
                         allow_exempt_mismatch: bool = False) -> tuple:
        """1 item を GET で検証し、送信 body を組み立てる → (errors, info)。
        dry_run と本実行（送る直前の再検証）の両方で使う＝確認表と同じ判定で送る。"""
        errs, warns = [], []
        tid = it["wallet_txn_id"]
        info = {"wallet_txn_id": tid, "txn": None, "deals": [], "adjustment": None,
                "adj_date_filled": False, "body": None, "warns": warns, "sum": None}
        txn, gerr = self._wt_get_one(f"/api/1/wallet_txns/{tid}", "wallet_txn")
        if gerr:
            errs.append(f"明細 {tid} を取得できない（{gerr}）")
        else:
            info["txn"] = txn
            st = txn.get("status")
            if st != 1:
                errs.append(f"明細の status={st}（{self._WT_STATUS_LABELS.get(st, '不明')}）"
                            f"— 消込待ち(1) ではないので消込できない")
        side = (txn or {}).get("entry_side")
        t_amt = (txn or {}).get("amount")
        t_date = (txn or {}).get("date")
        for d in it["deals"]:
            row = {"deal_id": d["deal_id"], "amount": d["amount"], "deal": None}
            info["deals"].append(row)
            deal, gerr = self._wt_get_one(f"/api/1/deals/{d['deal_id']}", "deal")
            if gerr:
                errs.append(f"deal {d['deal_id']} を取得できない（{gerr}）")
                continue
            row["deal"] = deal
            if deal.get("status") != "unsettled":
                errs.append(f"deal {d['deal_id']} は status={deal.get('status')}（未決済でない）")
            due = deal.get("due_amount")
            if not isinstance(due, int) or isinstance(due, bool) or due < d["amount"]:
                due_s = f"{due:,}" if isinstance(due, int) else repr(due)
                errs.append(f"deal {d['deal_id']} の残額 {due_s} < 消込額 {d['amount']:,}")
            if side in self._SIDE_JA and deal.get("type") != side:
                errs.append(f"向きが不一致: 明細は{self._SIDE_JA[side]}、deal {d['deal_id']} は "
                            f"type={deal.get('type')}（入金↔income／出金↔expense）")
            # 発生日 > 明細日（＝決済日）は消込APIが400「発生日は決済日以降に設定できません」
            # （2026-11 実測）。adjustment_deal の日付検証と同じ向き（明細日より後で ✗）
            d_date = deal.get("issue_date")
            if t_date and d_date and str(d_date) > str(t_date):
                errs.append(f"deal {d['deal_id']} 発生日 {d_date} が明細日 {t_date} より後（消込APIは400）"
                            f"→ bulk_update_deals で発生日を明細日以前へ直してから")
        s_adj = 0
        adj = it.get("adjustment_deal")
        if adj is not None:
            prep = json.loads(json.dumps(adj))  # 呼び出し元（job の items）を汚さない
            if not prep.get("issue_date") and t_date:
                prep["issue_date"] = t_date      # 省略時は明細日（API の既定と同じ値を明示して送る）
                info["adj_date_filled"] = True
            if lot_id and not str(prep.get("ref") or "").strip():
                prep["ref"] = lot_id             # deal の _apply_lot_id と同じ規則（指定済みは上書きしない）
            prep["deal_lines"] = self._inject_api_tag(prep["deal_lines"])
            info["adjustment"] = prep
            s_adj = sum(ln["amount"] for ln in prep["deal_lines"])
            if t_date and prep.get("issue_date") and str(prep["issue_date"]) > str(t_date):
                errs.append(f"adjustment_deal.issue_date {prep['issue_date']} が明細日 {t_date} より後"
                            f"（明細日以前が API の条件）")
            errs.extend(f"adjustment_deal.{m}"
                        for m in self._ref_number_len_errors(prep, ("ref",)))
            pid = prep.get("partner_id")
            if ctx.get("partners") and pid not in (ctx.get("partners_by_id") or {}):
                errs.append(f"adjustment_deal.partner_id={pid} がこの事業所の取引先に無い")
            for j, ln in enumerate(prep["deal_lines"]):
                aid, tc = ln.get("account_item_id"), ln.get("tax_code")
                if ctx.get("account_items") and aid not in (ctx.get("account_items_by_id") or {}):
                    errs.append(f"adjustment_deal.deal_lines[{j}].account_item_id={aid} が"
                                f"この事業所の勘定科目に無い")
                te, tw = self._tax_code_check(ctx, tc, f"adjustment_deal.deal_lines[{j}].tax_code")
                errs.extend(te)
                warns.extend(tw)
            # インボイス経過措置（控80/控70/…）× issue_date。deal と同じ判定を流用する
            ex = [m.replace("details[", "adjustment_deal.deal_lines[")
                  for m in self._exempt_mismatch_errors(
                      {"issue_date": prep.get("issue_date"), "details": prep["deal_lines"]},
                      "deal")]
            if ex and allow_exempt_mismatch:
                warns.extend(f"⚠ 経過措置の割合不一致を allow_exempt_mismatch で許容: {m}"
                             for m in ex)
            elif ex:
                errs.extend(f"{m}（計上日と課税仕入日が違う正当な例外に限り job直下に "
                            f"allow_exempt_mismatch: true）" for m in ex)
        s_deals = sum(d["amount"] for d in it["deals"])
        info["sum"] = (s_deals, s_adj, t_amt)
        if isinstance(t_amt, int) and s_deals + s_adj != t_amt:
            errs.append(f"合計が明細金額と不一致: deals {s_deals:,}"
                        + (f" + 差額 {self._wt_signed(s_adj)}" if adj is not None else "")
                        + f" = {s_deals + s_adj:,} ≠ 明細 {t_amt:,}"
                        f"（あと {t_amt - s_deals - s_adj:+,}。差額は adjustment_deal で埋める）")
        body = {"company_id": self.company_id,
                "deals": [{"deal_id": d["deal_id"], "amount": d["amount"]} for d in it["deals"]]}
        if info["adjustment"] is not None:
            body["adjustment_deal"] = info["adjustment"]
        info["body"] = body
        return errs, info

    def _reconcile_print(self, i: int, total: int, info: dict, ctx: dict, mode: str):
        """確認表1件分（明細 → 紐づける deal → 差額取引 → 合計式）。"""
        txn = info["txn"]
        head = f"  [{i}/{total}] {mode} reconcile wallet_txn={info['wallet_txn_id']}"
        if txn:
            head += " " + self._wt_txn_head(txn, ctx)
        print(head)
        for row in info["deals"]:
            dl = row["deal"]
            if not dl:
                print(f"        ← deal {row['deal_id']} 消込 {row['amount']:,}（取得できず）")
                continue
            accs = []
            for det in dl.get("details") or []:
                if not isinstance(det, dict):
                    continue
                nm = (self._wt_name(ctx, "account_items", det.get("account_item_id"))
                      or f"科目{det.get('account_item_id')}")
                if nm not in accs:
                    accs.append(nm)
            pid = dl.get("partner_id")
            pname = (self._wt_name(ctx, "partners", pid) or f"partner {pid}") if pid else "取引先なし"
            due = dl.get("due_amount")
            print(f"        ← deal {row['deal_id']} {dl.get('type')} {'・'.join(accs) or '?'}"
                  f" 消込 {row['amount']:,}（取引 {self._num(dl.get('amount')):,}・"
                  f"残 {self._num(due):,}）{pname} 期日 {dl.get('due_date') or '—'}")
        adj = info["adjustment"]
        if adj is not None:
            pid = adj.get("partner_id")
            pnm = self._wt_name(ctx, "partners", pid)
            parts = []
            for ln in adj.get("deal_lines") or []:
                acc = (self._wt_name(ctx, "account_items", ln.get("account_item_id"))
                       or f"科目{ln.get('account_item_id')}")
                tc = ln.get("tax_code")
                tnm = ((ctx.get("_tax_by_code") or {}).get(tc) or {}).get("name_ja")
                s = f"{acc} {self._wt_signed(ln.get('amount'))} tax{tc}" + (f"「{tnm}」" if tnm else "")
                if ln.get("description"):
                    s += f"（{ln['description']}）"
                parts.append(s)
            tag_id = self.api_tag_id
            marks = []
            if tag_id is not None and all(tag_id in (ln.get("tag_ids") or [])
                                          for ln in adj.get("deal_lines") or []):
                marks.append("API登録")
            if adj.get("ref"):
                marks.append(f"ref={adj['ref']}")
            date_s = f"{adj.get('issue_date')}" + ("（明細日）" if info["adj_date_filled"] else "")
            print(f"        ← adjustment {date_s} partner {pid}" + (f"（{pnm}）" if pnm else "")
                  + f": {' / '.join(parts)}" + (f" [{'・'.join(marks)}]" if marks else ""))
        if info.get("sum"):
            s_deals, s_adj, t_amt = info["sum"]
            if isinstance(t_amt, int):
                ok = s_deals + s_adj == t_amt
                print(f"        合計 deals {s_deals:,}"
                      + (f" + 差額 {self._wt_signed(s_adj)}" if adj is not None else "")
                      + f" = {s_deals + s_adj:,} {'＝' if ok else '≠'} 明細 {t_amt:,}"
                      f" {'✓' if ok else '✗'}")
        for w in info["warns"]:
            print("        " + self._um_red(w))

    def _reconcile_verify(self, info: dict, resp: dict, ctx: dict) -> tuple:
        """送信後GETで検証 → (verified, 表示行, new_deal 要約 or None)。
        明細 status=2・各 deal の残額が消込額だけ減る（全額なら settled）・決済行（日付＝明細日・
        口座＝明細の口座）・new_deal_id の中身。GET が失敗しても止めない（POST は済んでいる）。"""
        ok, notes, new_info = True, [], None
        txn = info["txn"] or {}
        tid = info["wallet_txn_id"]
        t2, err = self._wt_try_get(f"/api/1/wallet_txns/{tid}", "wallet_txn")
        if err:
            ok = False
            notes.append(f"✗ 明細の再GET失敗（{err}）")
        elif t2.get("status") == 2:
            notes.append("✓ 明細 status 1→2（消込済み）")
        else:
            ok = False
            notes.append(f"✗ 明細 status={t2.get('status')}（期待 2=消込済み）")
        sent = sorted(r["deal_id"] for r in info["deals"])
        got = resp.get("deal_ids") if isinstance(resp, dict) else None
        if isinstance(got, list) and sorted(int(x) for x in got if str(x).isdigit()) != sent:
            ok = False
            notes.append(f"✗ 応答の deal_ids {got} が送信 {sent} と違う")
        w_label = self._wt_wallet_label(ctx, txn.get("walletable_type"), txn.get("walletable_id"))
        for row in info["deals"]:
            did, amt, before = row["deal_id"], row["amount"], row["deal"] or {}
            d2, err = self._wt_try_get(f"/api/1/deals/{did}", "deal")
            if err:
                ok = False
                notes.append(f"✗ deal {did} の再GET失敗（{err}）")
                continue
            b_due, a_due = before.get("due_amount"), d2.get("due_amount")
            exp = b_due - amt if isinstance(b_due, int) else None
            due_ok = isinstance(a_due, int) and a_due == exp
            st_ok = d2.get("status") == "settled" if exp == 0 else True
            pays = [p for p in d2.get("payments") or []
                    if isinstance(p, dict) and p.get("date") == txn.get("date")
                    and p.get("from_walletable_type") == txn.get("walletable_type")
                    and p.get("from_walletable_id") == txn.get("walletable_id")]
            psum = sum(self._num(p.get("amount")) for p in pays)
            pay_ok = psum >= amt
            good = due_ok and st_ok and pay_ok
            ok = ok and good
            notes.append(
                f"{'✓' if good else '✗'} deal {did} 残 {self._num(b_due):,}→{self._num(a_due):,}"
                f"（期待 {self._num(exp):,}）status {before.get('status')}→{d2.get('status')}"
                f" 決済行 {txn.get('date')} {w_label} {psum:,}"
                + ("" if pay_ok else f"（消込額 {amt:,} の決済行が無い／足りない）"))
        new_id = resp.get("new_deal_id") if isinstance(resp, dict) else None
        if info["adjustment"] is not None and not new_id:
            ok = False
            notes.append("✗ adjustment_deal を送ったのに new_deal_id が空")
        if new_id:
            nd, err = self._wt_try_get(f"/api/1/deals/{new_id}", "deal")
            if err:
                ok = False
                notes.append(f"✗ 差額取引 {new_id} の GET 失敗（{err}）")
            else:
                lines = " / ".join(
                    f"{self._wt_name(ctx, 'account_items', det.get('account_item_id')) or det.get('account_item_id')}"
                    f" {det.get('entry_side')} {self._num(det.get('amount')):,} tax{det.get('tax_code')}"
                    for det in nd.get("details") or [] if isinstance(det, dict))
                notes.append(f"  差額取引 new_deal_id={new_id} {nd.get('type')} {nd.get('issue_date')}"
                             f" amount={self._num(nd.get('amount')):,} status={nd.get('status')}"
                             f" ref={nd.get('ref_number')}: {lines}")
                new_info = {"id": new_id, "type": nd.get("type"), "issue_date": nd.get("issue_date"),
                            "amount": nd.get("amount"), "status": nd.get("status"),
                            "ref_number": nd.get("ref_number")}
        return ok, notes, new_info

    def reconcile_wallet_txns(self, items: list, dry_run: bool = False,
                              stop_on_error: bool = False, lot_id: str = None,
                              job_path: str = None,
                              allow_exempt_mismatch: bool = False) -> list[dict]:
        """口座明細と既存の未決済取引を消し込む（POST /api/1/wallet_txns/{id}/reconcile）。

        items: [{"wallet_txn_id": 明細ID, "deals": [{"deal_id": 取引ID, "amount": 決済金額}],
                 "adjustment_deal": {任意・差額取引: issue_date?, ref?, partner_id,
                                     deal_lines: [{account_item_id, tax_code, amount(符号付き), …}]}}]

        dry_run（既定の確認表）: すべて GET で検証する。
          - 明細: status == 1（消込待ち）。金額・日付・入出金・口座・摘要を表示
          - 各 deal: status == "unsettled"・due_amount >= amount・向き一致（入金↔income／出金↔expense）・
            発生日 issue_date <= 明細日（後だと消込APIが400「発生日は決済日以降に設定できません」・
            1明細×複数deal は deal ごとに判定・2026-11-16 追加）
          - 合計式: sum(deals.amount) + sum(adjustment_deal.deal_lines.amount) == 明細金額
          - adjustment_deal: issue_date 省略時は明細日・明細日以前・partner_id 必須・各行
            account_item_id／tax_code／amount（0不可）必須・実在確認・「API登録」タグ自動付与・
            ref が無ければロットID（20文字以内）・インボイス経過措置の割合チェック
          - ジョブ内で同じ明細・同じ deal が重複したら関係する全 item を ✗
        本実行: 送る直前に**同じ検証をやり直す**（pairs.json は日次で古い＝status=1 の再確認を含む）
          → POST（クエリなし・body に company_id）→ 送信後GETで検証して結果表。
          409（既に消込済み／別明細で決済済み）はリトライせず ✗ で次へ（stop_on_error に従う）。
          400/404 は本文を出して次へ（同）。プラン限定（not_available_plan_limited_app）・
          401/403・429・5xx・通信断は**全体停止**。
          結果は `<job>.result.json` に追記保存（取消＝reset_wallet_txns の手掛かり）。
        lot_id: 差額取引の管理番号 ref に入れる（指定済みは上書きしない）。差額取引を作ったら
          監査ログに bulk_lot 行（kind=deal）を残す＝find_lot（kind=deal）で引ける。
        """
        if not isinstance(items, list) or not items:
            raise ValueError("items (非空list) が必須")
        total = len(items)
        mode = "DRY-RUN" if dry_run else "実行"
        print(f"[reconcile_wallet_txns] {total}件 / company_id={self.company_id} / dry_run={dry_run}")
        norm = [self._strip_none(it) if isinstance(it, dict) else it for it in items]
        static = {k: self._reconcile_static_errors(it) for k, it in enumerate(norm)}
        for k, errs in self._reconcile_dup_errors(norm).items():
            static[k].extend(errs)
        has_adj = any(isinstance(it, dict) and it.get("adjustment_deal") is not None for it in norm)
        lot_used = bool(lot_id) and has_adj
        if lot_used:
            print(f"  ロットID: {lot_id}（差額取引 adjustment_deal の管理番号 ref。指定済みは上書きしない）")
        if allow_exempt_mismatch and has_adj:
            print(self._um_red(
                "  ⚠ 経過措置の割合不一致を明示許可（allow_exempt_mismatch）: "
                "計上日と課税仕入日が違う正当な例外であることを各行で確認すること（税額直結）"))
        ctx = self._wt_context(need_taxes=has_adj)
        results = []
        run = {"run_id": datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex(),
               "op": "reconcile_wallet_txns", "ts": datetime.now().isoformat(timespec="seconds"),
               "lot_id": lot_id if lot_used else None, "items": []}

        def _record(rec: dict):
            # 本実行だけ保存（dry_run は書かない）。1件ごとに書く＝途中で落ちても済んだ分が残る
            if dry_run:
                return
            run["items"].append({**rec, "ts": datetime.now().isoformat(timespec="seconds")})
            _save_result_run(job_path, "reconcile_wallet_txns", self.company_id, run)

        for i, it in enumerate(norm, 1):
            tid = it.get("wallet_txn_id") if isinstance(it, dict) else None
            if static[i - 1]:
                print(f"  [{i}/{total}] ✗ {mode} reconcile wallet_txn={tid}: ジョブの形が不正")
                for m in static[i - 1]:
                    print(f"        ✗ {m}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "errors": static[i - 1]})
                if stop_on_error:
                    break
                continue
            try:
                errs, info = self._reconcile_check(
                    it, ctx, lot_id=lot_id if lot_used else None,
                    allow_exempt_mismatch=allow_exempt_mismatch)
            except _ReconcileFatal as e:
                print(f"  [{i}/{total}] ✗ 全体停止: {e}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "error": str(e), "fatal": True})
                _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": False,
                         "error": str(e)})
                break
            self._reconcile_print(i, total, info, ctx, mode)
            deal_ids = [r["deal_id"] for r in info["deals"]]
            amounts = [r["amount"] for r in info["deals"]]
            if errs:
                for m in errs:
                    print(f"        ✗ {m}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False, "errors": errs})
                _record({"index": i, "wallet_txn_id": tid, "deal_ids": deal_ids, "success": False,
                         "posted": False, "error": "; ".join(errs)})
                if stop_on_error:
                    break
                continue
            if dry_run:
                results.append({"index": i, "wallet_txn_id": tid, "success": None, "dry_run": True,
                                "deal_ids": deal_ids, "body": info["body"]})
                continue
            # ── 本実行 ──
            path = f"/api/1/wallet_txns/{tid}/reconcile"
            try:
                resp = self.post(path, info["body"], company_query=False)
            except Exception as e:
                code, ebody = self._http_error_info(e)
                fatal = self._wt_fatal_reason(code, ebody)
                if fatal:
                    print(f"        ✗ 全体停止（リトライしない）: {fatal}")
                    t_now, _ = self._wt_try_get(f"/api/1/wallet_txns/{tid}", "wallet_txn")
                    if t_now:
                        print(f"        現在の明細 status={t_now.get('status')}"
                              f"（{self._WT_STATUS_LABELS.get(t_now.get('status'), '不明')}）"
                              f"— dry_run をやり直して現状を確認すること")
                    results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                    "error": fatal, "fatal": True, "http_status": code})
                    _record({"index": i, "wallet_txn_id": tid, "deal_ids": deal_ids,
                             "success": False, "posted": True, "error": fatal,
                             "http_status": code})
                    break
                if code == 409:
                    msg = ("409 既に消込済み（明細が別取引で消込済み／取引が別明細で決済済み）。"
                           "リトライしない")
                else:
                    msg = f"HTTP {code}"
                print(f"        ✗ {msg}: {(ebody or '')[:500]}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code})
                _record({"index": i, "wallet_txn_id": tid, "deal_ids": deal_ids, "success": False,
                         "posted": True, "error": f"{msg}: {(ebody or '')[:500]}",
                         "http_status": code})
                if stop_on_error:
                    break
                continue
            verified, notes, new_info = self._reconcile_verify(info, resp, ctx)
            new_id = resp.get("new_deal_id") if isinstance(resp, dict) else None
            print(f"        → ✓ 消込 deal_ids={resp.get('deal_ids') if isinstance(resp, dict) else '?'}"
                  f" new_deal_id={new_id}")
            for n in notes:
                print("          " + n)
            if not verified:
                print("          " + self._um_red("⚠ 送信後の検証が合わない — Web UI と GET で現状を確認"))
            results.append({"index": i, "wallet_txn_id": tid, "success": True, "verified": verified,
                            "deal_ids": deal_ids, "new_deal_id": new_id, "response": resp,
                            "new_deal": new_info})
            _record({"index": i, "wallet_txn_id": tid, "deal_ids": deal_ids, "amounts": amounts,
                     "new_deal_id": new_id, "success": True, "posted": True,
                     "verified": verified})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        vng = sum(1 for r in results if r.get("success") is True and r.get("verified") is False)
        if not dry_run and results:
            print("  ── 結果表 ──")
            for r in results:
                if r.get("success") is True:
                    print(f"  [{r['index']}/{total}] ✓ wallet_txn={r['wallet_txn_id']}"
                          f" deals={r.get('deal_ids')} new_deal_id={r.get('new_deal_id') or '—'}"
                          f" 検証{'OK' if r.get('verified') else 'NG'}")
                else:
                    why = r.get("error") or "; ".join(r.get("errors") or [])
                    print(f"  [{r['index']}/{total}] ✗ wallet_txn={r.get('wallet_txn_id')} {why[:160]}")
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}" + (f" 検証NG={vng}" if vng else ""))
        done_ids = [r["wallet_txn_id"] for r in results if r.get("success") is True]
        if not dry_run and done_ids:
            if job_path:
                print(f"  → 結果を保存: {_result_path(job_path)}")
            print("  取消 job 例（reset は決済行を消して未決済に戻す＝実測済み。差額取引（adjustment_deal の deal）が残るかは未実測）: " + json.dumps(
                {"op": "reset_wallet_txns", "company_id": self.company_id, "ids": done_ids,
                 **({"result_json": str(_result_path(job_path))} if job_path else {})},
                ensure_ascii=False))
        new_ids = [r["new_deal_id"] for r in results if r.get("success") is True and r.get("new_deal_id")]
        if lot_used and not dry_run and new_ids:
            _write_audit_log({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "source": "freee_client",
                "event": "bulk_lot",
                "lot_id": lot_id,
                "kind": "deal",
                "company_id": self.company_id,
                "count": len(new_ids),
                "ids": new_ids,
                "total_amount": sum(self._num((r.get("new_deal") or {}).get("amount"))
                                    for r in results if r.get("new_deal_id")),
                "job": job_path,
                "note": "reconcile_wallet_txns の差額取引（adjustment_deal）",
                "session_id": os.environ.get("CLAUDE_SESSION_ID"),
            })
            print(f"  → ロット記録: {lot_id} / 差額取引 {len(new_ids)}件 を監査ログへ追記")
        return results

    def _wt_load_related(self, result_json: str, job_path: str = None) -> dict:
        """reconcile の <job>.result.json → {明細ID: {deal_ids, new_deal_id, ts}}（後の run が優先）。"""
        if not result_json:
            return {}
        p = Path(result_json)
        if not p.is_absolute() and job_path and (Path(job_path).parent / p).exists():
            p = Path(job_path).parent / p
        if not p.exists():
            print(self._um_red(f"  ⚠ result_json が見つからない: {result_json}（関連取引は表示しない）"))
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            print(self._um_red(f"  ⚠ result_json を読めない: {p}（{e}）"))
            return {}
        rel = {}
        for run in (data.get("runs") or []) if isinstance(data, dict) else []:
            if not isinstance(run, dict) or run.get("op") != "reconcile_wallet_txns":
                continue
            for r in run.get("items") or []:
                if (isinstance(r, dict) and r.get("success") is True
                        and self._is_pos_int(r.get("wallet_txn_id"))):
                    rel[r["wallet_txn_id"]] = {"deal_ids": list(r.get("deal_ids") or []),
                                               "new_deal_id": r.get("new_deal_id"),
                                               "ts": r.get("ts")}
        print(f"  関連取引の記録: {p}（消込済み {len(rel)}明細）")
        return rel

    def _wt_related_snapshot(self, rel: dict, txn: dict) -> list[dict]:
        """関連 deal（消込で紐づけた deal・差額取引）の現状。404 は exists=False。"""
        out = []
        if not rel:
            return out
        targets = [(d, "消込で紐づけ") for d in rel.get("deal_ids") or []]
        if rel.get("new_deal_id"):
            targets.append((rel["new_deal_id"], "差額取引 new_deal_id"))
        for did, role in targets:
            d, err = self._wt_try_get(f"/api/1/deals/{did}", "deal")
            if err:
                out.append({"deal_id": did, "role": role, "exists": False, "error": err})
                continue
            pays = [p for p in d.get("payments") or [] if isinstance(p, dict)]
            on_txn = sum(self._num(p.get("amount")) for p in pays
                         if p.get("date") == txn.get("date")
                         and p.get("from_walletable_type") == txn.get("walletable_type")
                         and p.get("from_walletable_id") == txn.get("walletable_id"))
            out.append({"deal_id": did, "role": role, "exists": True, "status": d.get("status"),
                        "due_amount": d.get("due_amount"), "amount": d.get("amount"),
                        "payments": len(pays), "paid_on_txn": on_txn})
        return out

    @classmethod
    def _wt_snap_str(cls, s: dict) -> str:
        if not s.get("exists"):
            return f"存在しない／取得できない（{s.get('error')}）"
        return (f"status {s.get('status')}・残 {cls._num(s.get('due_amount')):,}"
                f"・決済行 {s.get('payments')}件（明細日・同口座 {s.get('paid_on_txn'):,}）")

    def reset_wallet_txns(self, ids: list, dry_run: bool = False, stop_on_error: bool = False,
                          job_path: str = None, result_json: str = None) -> list[dict]:
        """消込済み／無視の口座明細を未消込に戻す（POST /api/1/wallet_txns/{id}/reset）＝消込の取消。

        dry_run: 各明細を GET。status 2（消込済み）/3（無視）なら対象、1 は「既に未消込」で skip、
          4（消込中）・6（対象外）ほかは ✗（reset の対象外。Web UI で確認）。
        本実行: 送る直前に再GET → POST（クエリなし・body に company_id）→ 送信後GET で status == 1。
        result_json: reconcile の `<job>.result.json`。指定すると関連取引（紐づけた deal・差額取引）の
          status・残額・決済行を reset 前後で並べる。
          ⚠ reset で deal の決済行が消えるか／adjustment_deal の差額取引が残るかは**未実測**
          （result_json を渡すと reset 前後の状態を並べて確かめられる）。
        エラー: プラン限定・401/403・429・5xx・通信断は全体停止。400（仕訳が承認済み・非同期処理中）
          ・404・409 は本文を出して次へ（stop_on_error に従う）。結果は `<job>.result.json` に保存。
        """
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids (非空list of int) が必須")
        total = len(ids)
        mode = "DRY-RUN" if dry_run else "実行"
        print(f"[reset_wallet_txns] {total}件 / company_id={self.company_id} / dry_run={dry_run}")
        print("  ⚠ reset で deal の決済行・差額取引（adjustment_deal）がどうなるかは未実測。"
              "関連取引は result_json 指定時に reset 前後で並べる")
        related = self._wt_load_related(result_json, job_path)
        ctx = self._wt_context(need_taxes=False)
        cnt = defaultdict(int)
        for _id in ids:
            cnt[_id] += 1
        results = []
        run = {"run_id": datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex(),
               "op": "reset_wallet_txns", "ts": datetime.now().isoformat(timespec="seconds"),
               "result_json": result_json, "items": []}

        def _record(rec: dict):
            if dry_run:
                return
            run["items"].append({**rec, "ts": datetime.now().isoformat(timespec="seconds")})
            _save_result_run(job_path, "reset_wallet_txns", self.company_id, run)

        for i, _id in enumerate(ids, 1):
            if not self._is_pos_int(_id):
                print(f"  [{i}/{total}] ✗ 明細ID が正の整数でない: {_id!r}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": "not int"})
                if stop_on_error:
                    break
                continue
            if cnt[_id] > 1:
                print(f"  [{i}/{total}] ✗ 明細 {_id} が ids 内で重複")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": "ids 内で重複"})
                if stop_on_error:
                    break
                continue
            try:
                txn, gerr = self._wt_get_one(f"/api/1/wallet_txns/{_id}", "wallet_txn")
            except _ReconcileFatal as e:
                print(f"  [{i}/{total}] ✗ 全体停止: {e}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": str(e), "fatal": True})
                break
            if gerr:
                print(f"  [{i}/{total}] ✗ {mode} reset wallet_txn={_id}: 取得できない（{gerr}）")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": gerr})
                if stop_on_error:
                    break
                continue
            st = txn.get("status")
            head = (f"  [{i}/{total}] {mode} reset wallet_txn={_id} {self._wt_txn_head(txn, ctx)}"
                    f" status {st}（{self._WT_STATUS_LABELS.get(st, '不明')}）")
            if st == 1:
                print(head + " → 既に未消込（skip）")
                results.append({"index": i, "wallet_txn_id": _id, "success": None, "skipped": True})
                continue
            if st not in (2, 3):
                print(head)
                msg = "reset の対象は 2=消込済み／3=無視 だけ（4=消込中・6=対象外 は Web UI で確認）"
                print(f"        ✗ {msg}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": msg})
                if stop_on_error:
                    break
                continue
            print(head + " → 1（消込待ち）に戻す")
            rel = related.get(_id)
            before = self._wt_related_snapshot(rel, txn)
            for s in before:
                print(f"        関連 deal {s['deal_id']}（{s['role']}）: {self._wt_snap_str(s)}")
            if result_json and not rel:
                print("        関連取引: result_json にこの明細の消込記録なし")
            if dry_run:
                results.append({"index": i, "wallet_txn_id": _id, "success": None, "dry_run": True,
                                "status_before": st, "related_before": before})
                continue
            try:
                self.post(f"/api/1/wallet_txns/{_id}/reset", {"company_id": self.company_id},
                          company_query=False)
            except Exception as e:
                code, ebody = self._http_error_info(e)
                fatal = self._wt_fatal_reason(code, ebody)
                if fatal:
                    print(f"        ✗ 全体停止（リトライしない）: {fatal}")
                    results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                    "error": fatal, "fatal": True, "http_status": code})
                    _record({"index": i, "wallet_txn_id": _id, "success": False, "posted": True,
                             "error": fatal, "http_status": code, "status_before": st})
                    break
                msg = (f"HTTP {code}" + ("（仕訳が承認済み・非同期処理中は400）" if code == 400 else ""))
                print(f"        ✗ {msg}: {(ebody or '')[:500]}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code})
                _record({"index": i, "wallet_txn_id": _id, "success": False, "posted": True,
                         "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code,
                         "status_before": st})
                if stop_on_error:
                    break
                continue
            t2, err = self._wt_try_get(f"/api/1/wallet_txns/{_id}", "wallet_txn")
            st2 = (t2 or {}).get("status")
            verified = st2 == 1
            print(f"        → ✓ reset 送信 / 明細 status {st}→{st2 if not err else '?'}"
                  f" {'✓' if verified else '✗（期待 1=消込待ち）'}" + (f" 再GET失敗 {err}" if err else ""))
            after = self._wt_related_snapshot(rel, txn)
            for b, a in zip(before, after):
                print(f"        関連 deal {a['deal_id']}（{a['role']}）")
                print(f"          reset前: {self._wt_snap_str(b)}")
                print(f"          reset後: {self._wt_snap_str(a)}")
            results.append({"index": i, "wallet_txn_id": _id, "success": True, "verified": verified,
                            "status_before": st, "status_after": st2,
                            "related_before": before, "related_after": after})
            _record({"index": i, "wallet_txn_id": _id, "success": True, "posted": True,
                     "verified": verified, "status_before": st, "status_after": st2,
                     "related_before": before, "related_after": after})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        sk = sum(1 for r in results if r.get("skipped"))
        dr = sum(1 for r in results if r.get("dry_run"))
        vng = sum(1 for r in results if r.get("success") is True and r.get("verified") is False)
        print(f"  → 結果: ✓{ok} ✗{ng} skip={sk} dry-run={dr}" + (f" 検証NG={vng}" if vng else ""))
        if not dry_run and ok and job_path:
            print(f"  → 結果を保存: {_result_path(job_path)}"
                  f"（reset 前後の関連取引の記録）")
        return results

    # ════════ 消込API フェーズ2: 明細から取引 / ルール一括適用 / 無視 — 2026-10-27 追加 ════════
    #
    # 流儀は reconcile / reset と同じ
    #   （dry_run は全部 GET で検証・本実行は直前に再検証・送信後 GET で verify・result.json・
    #    プラン限定/401/403/429/5xx/通信断は全体停止・自動リトライなし）
    # OpenAPI 一次確認済（reference/openapi/v2020_06_15/open-api-3/api-schema.json・2026-10-26 版）:
    #   POST /api/1/wallet_txns/{id}/create_deal（operationId create_wallet_txn_deal）
    #     body（additionalProperties=false）: company_id（必須）・issue_date（明細日以前・省略で明細日）・
    #       ref（管理番号・maxLength 20）・partner_id・deal_lines[]（必須・1行以上）
    #     deal_lines[] = walletTxnDealLine（reconcile の adjustment_deal.deal_lines と同じ行スキーマ）:
    #       amount（0以外の符号付き。明細の入出金区分と符号で貸借が決まる）・account_item_id（必須）・
    #       tax_code（API は省略可＝科目の既定。CLI は推測禁止で必須）ほか。**`*_code` は無い**
    #       （dealCreateParams.details と違い ID でしか指定できない）
    #     200: {deal_ids: [...]}（配列）。エラー応答は 400/401/403/404/500（409 の記載は無い）
    #     制約: sum(deal_lines.amount) == 明細金額
    #   POST /api/1/wallet_txns/{id}/ignore（ignore_wallet_txn）body: company_id のみ・200 は本文なし
    #     既に「無視」は冪等に200。「消込済み」は不可（先に reset で未消込へ）
    #   POST /api/1/user_matchers/apply（apply_user_matchers）body: company_id・wallet_txn_ids[]（1〜1000）
    #     parameters 無し＝company_id をクエリに付けない（company_query=False）。**非同期**（応答の時点では
    #     適用は終わっていない）。事業所に無い明細IDが1件でも混ざると 400（全体）。未消込以外はスキップ
    #   GET /api/1/user_matchers の active は enum active/inactive/all（"true" は無い）
    # 未実測: create_deal の deal_ids が複数になるケース・
    #   create_deal で作った取引が reset 後に残るか・apply の完了までの時間・ignore の 4/6 明細
    _CD_ITEM_KEYS = ("wallet_txn_id", "issue_date", "ref", "partner_id", "deal_lines",
                     "allow_no_partner")
    # 内訳行の符号 → 貸借（明細の入出金区分と符号で決まる。reconcile 実測: 入金明細 +→貸方・−→借方）
    _CD_SIDE_DC = {("income", True): "貸方", ("income", False): "借方",
                   ("expense", True): "借方", ("expense", False): "貸方"}
    _APPLY_MAX_IDS = _APPLY_MAX_IDS
    _APPLY_POLL_INTERVAL = 3       # apply 送信後の再GET間隔（秒）
    _APPLY_MAX_WAIT = _APPLY_MAX_WAIT

    def _wt_sleep(self, sec: float):
        """apply の待機（テストで差し替える）。"""
        time.sleep(sec)

    def _wt_wallet_context(self) -> dict:
        """口座名だけの先読み（apply / ignore の表示用）。失敗しても止めない（IDで表示）。"""
        try:
            rows = [w for w in (self.get("/api/1/walletables").get("walletables") or [])
                    if isinstance(w, dict)]
        except Exception as e:
            print(f"  ⚠ walletables の先読みに失敗（IDで表示）: {e}")
            rows = []
        print(f"  [マスタ] walletables: {len(rows)}件")
        return {"walletables": rows,
                "_wallet_by_key": {(w.get("type"), w.get("id")): w for w in rows}}

    @classmethod
    def _wt_dup_txn_errors(cls, items: list) -> dict:
        """ジョブ内で同じ明細が複数 item に出る → {item番号(0始まり): [理由]}（関係する全 item を ✗）。"""
        at = defaultdict(list)
        for k, it in enumerate(items):
            if isinstance(it, dict) and cls._is_pos_int(it.get("wallet_txn_id")):
                at[it["wallet_txn_id"]].append(k)
        out = defaultdict(list)
        for t, ks in at.items():
            if len(ks) > 1:
                for k in ks:
                    out[k].append(f"明細 {t} がジョブ内で重複（items {[x + 1 for x in ks]}）")
        return out

    def _cd_context(self, items: list) -> dict:
        """create_deal の表示・実在確認用マスタ。load_context（2026-10-27 にページングを修正済み）で
        口座・取引先・科目・税区分を、行で使うときだけ部門・品目を読む。取得に失敗したもの（空）は
        実在確認をしない＝IDで表示（_wt_context と同じ方針）。taxes を読むと経過措置コード表も更新される。"""
        lines = [ln for it in items if isinstance(it, dict)
                 for ln in (it.get("deal_lines") or []) if isinstance(ln, dict)]
        needs = ["walletables", "partners", "account_items", "taxes", "company_taxes"]
        if any(ln.get("section_id") is not None for ln in lines):
            needs.append("sections")
        if any(ln.get("item_id") is not None for ln in lines):
            needs.append("items")
        ctx = self.load_context(needs)
        for need in needs:
            ctx.setdefault(need, [])
            ctx.setdefault(f"{need}_by_id", {})   # 取得失敗時は load_context が _by_id を作らない
        ctx["_wallet_by_key"] = {(w.get("type"), w.get("id")): w
                                 for w in ctx["walletables"] if isinstance(w, dict)}
        # 実在確認は事業所別 company_taxes・表示名は taxes/codes との和集合（_set_tax_index）
        self._set_tax_index(ctx, ctx["taxes"], ctx["company_taxes"])
        return ctx

    def _cd_unsettled(self, side: str):
        """同じ向きの未決済 deal を残額で引く辞書 {due_amount: [deal, …]}（二重計上の警告用）。
        GET /api/1/deals?status=unsettled&type=side を全件（get_all・1 op 実行で向きごとに1回）。
        取得できなければ None（警告を出せない旨を表示）。全体停止級のエラーは _ReconcileFatal。"""
        cache = self.__dict__.setdefault("_cd_unsettled_cache", {})
        if side in cache:
            return cache[side]
        try:
            rows = self.get_all("/api/1/deals", "deals", {"status": "unsettled", "type": side})
        except Exception as e:
            code, body = self._http_error_info(e)
            fatal = self._wt_fatal_reason(code, body)
            if fatal:
                raise _ReconcileFatal(f"GET /api/1/deals: {fatal}")
            print(f"  ⚠ 未決済 deal（{side}）を取得できない（同額チェックなし）: HTTP {code}")
            cache[side] = None
            return None
        idx = defaultdict(list)
        for d in rows:
            if isinstance(d, dict):
                idx[d.get("due_amount")].append(d)
        print(f"  [未決済 deal] {side}: {len(rows)}件（同額の取引が既にないかの確認用）")
        cache[side] = idx
        return idx

    def _cd_static_errors(self, it) -> list[str]:
        """create_deal の 1 item の形の検査（GET 不要の分）。"""
        if not isinstance(it, dict):
            return [f"item が dict でない: {it!r}"]
        errs = []
        if "partner_code" in it:
            errs.append("partner_code は使えない（create_deal の body に *_code は無い）→ partner_id で指定する")
        uk = [k for k in it if k not in self._CD_ITEM_KEYS and k != "partner_code"]
        if uk:
            errs.append(f"未知のキー {uk}（有効: {list(self._CD_ITEM_KEYS)}）")
        if not self._is_pos_int(it.get("wallet_txn_id")):
            errs.append(f"wallet_txn_id は正の整数: {it.get('wallet_txn_id')!r}")
        idt = it.get("issue_date")
        if idt is not None and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(idt)):
            errs.append(f"issue_date は YYYY-MM-DD（省略で明細日）: {idt!r}")
        ref = it.get("ref")
        if ref is not None and not isinstance(ref, str):
            errs.append(f"ref（管理番号）は文字列: {ref!r}")
        anp = it.get("allow_no_partner", False)
        if not isinstance(anp, bool):
            errs.append(f"allow_no_partner は true/false: {anp!r}")
        pid = it.get("partner_id")
        if pid is not None and not self._is_pos_int(pid):
            errs.append(f"partner_id は正の整数: {pid!r}")
        lines = it.get("deal_lines")
        if not isinstance(lines, list) or not lines:
            errs.append("deal_lines（1行以上の [{account_item_id, tax_code, amount, …}]）が必須")
            lines = []
        for j, ln in enumerate(lines):
            errs.extend(self._wt_line_errors(ln, f"deal_lines[{j}]"))
        if pid is None:
            if anp is not True:
                errs.append("partner_id が必須（取引先は原則必ず設定する＝この道具の決まり）。どうしても特定できない"
                            "ときだけ allow_no_partner: true ＋ 各行の description に理由を書く")
            else:
                for j, ln in enumerate(lines):
                    if (isinstance(ln, dict) and ln.get("partner_id") is None
                            and not str(ln.get("description") or "").strip()):
                        errs.append(f"deal_lines[{j}].description に取引先を設定しない理由を書く"
                                    f"（allow_no_partner: true の条件）")
        elif anp is True:
            errs.append("allow_no_partner: true は partner_id を省略するときだけ（両方あると意図が読めない）")
        return errs

    def _cd_check(self, it: dict, ctx: dict, lot_id: str = None,
                  allow_exempt_mismatch: bool = False) -> tuple:
        """create_deal の 1 item を GET で検証し、送信 body を組み立てる → (errors, info)。
        dry_run と本実行（送る直前の再検証）の両方で使う＝確認表と同じ判定で送る。"""
        errs, warns = [], []
        tid = it["wallet_txn_id"]
        info = {"wallet_txn_id": tid, "txn": None, "body": None, "warns": warns,
                "date_filled": False, "sum": None}
        txn, gerr = self._wt_get_one(f"/api/1/wallet_txns/{tid}", "wallet_txn")
        if gerr:
            errs.append(f"明細 {tid} を取得できない（{gerr}）")
        else:
            info["txn"] = txn
            st = txn.get("status")
            if st != 1:
                errs.append(f"明細の status={st}（{self._WT_STATUS_LABELS.get(st, '不明')}）"
                            f"— 消込待ち(1) ではないので取引を作れない")
        side = (txn or {}).get("entry_side")
        t_amt = (txn or {}).get("amount")
        t_date = (txn or {}).get("date")
        prep = json.loads(json.dumps({k: it[k] for k in ("issue_date", "ref", "partner_id", "deal_lines")
                                      if k in it}))   # 呼び出し元（job の items）を汚さない
        if not prep.get("issue_date") and t_date:
            prep["issue_date"] = t_date          # 省略時は明細日（API の既定と同じ値を明示して送る）
            info["date_filled"] = True
        if lot_id and not str(prep.get("ref") or "").strip():
            prep["ref"] = lot_id                 # deal の _apply_lot_id と同じ規則（指定済みは上書きしない）
        prep["deal_lines"] = self._inject_api_tag(prep["deal_lines"])
        if t_date and prep.get("issue_date") and str(prep["issue_date"]) > str(t_date):
            errs.append(f"issue_date {prep['issue_date']} が明細日 {t_date} より後（明細日以前が API の条件）")
        errs.extend(self._ref_number_len_errors(prep, ("ref",)))
        pid = prep.get("partner_id")
        if pid is not None and ctx.get("partners") and pid not in ctx["partners_by_id"]:
            errs.append(f"partner_id={pid} がこの事業所の取引先に無い")
        for j, ln in enumerate(prep["deal_lines"]):
            h = f"deal_lines[{j}]"
            aid, tc = ln.get("account_item_id"), ln.get("tax_code")
            if ctx.get("account_items") and aid not in ctx["account_items_by_id"]:
                errs.append(f"{h}.account_item_id={aid} がこの事業所の勘定科目に無い")
            te, tw = self._tax_code_check(ctx, tc, f"{h}.tax_code")
            errs.extend(te)
            warns.extend(tw)
            for k, need, label in (("section_id", "sections", "部門"), ("item_id", "items", "品目"),
                                   ("partner_id", "partners", "取引先")):
                v = ln.get(k)
                if v is not None and ctx.get(need) and v not in ctx.get(f"{need}_by_id", {}):
                    errs.append(f"{h}.{k}={v} がこの事業所の{label}に無い")
            if ln.get("partner_id") is not None:
                warns.append(f"⚠ {h}.partner_id: 行ごとの取引先は「内訳行ごとの取引先個別指定」が"
                             f"有効な事業所だけ（無効なら400）")
        # インボイス経過措置（控80/控70/…）× issue_date。deal と同じ判定を流用する
        ex = [m.replace("details[", "deal_lines[")
              for m in self._exempt_mismatch_errors(
                  {"issue_date": prep.get("issue_date"), "details": prep["deal_lines"]}, "deal")]
        if ex and allow_exempt_mismatch:
            warns.extend(f"⚠ 経過措置の割合不一致を allow_exempt_mismatch で許容: {m}" for m in ex)
        elif ex:
            errs.extend(f"{m}（計上日と課税仕入日が違う正当な例外に限り job直下に "
                        f"allow_exempt_mismatch: true）" for m in ex)
        s = sum(ln["amount"] for ln in prep["deal_lines"])
        info["sum"] = (s, t_amt)
        if isinstance(t_amt, int) and s != t_amt:
            errs.append(f"deal_lines の合計 {s:,} ≠ 明細金額 {t_amt:,}（あと {t_amt - s:+,}。"
                        f"明細と同じ向きの行は正・差し引く行は負の符号付き）")
        if pid is None:
            warns.append("⚠ 取引先なし（allow_no_partner）— 理由は各行の description")
        if self.api_tag_id is None:
            warns.append("⚠ この事業所に「API登録」タグが無い → 作る取引にタグが付かない"
                         "（本実行の前に freee でタグを作るか POST /api/1/tags。この道具の決まり）")
        # 二重計上の手掛かり: 同じ向き・同額の未決済 deal が既にあれば、それを消し込むのが筋
        if side in self._SIDE_JA and isinstance(t_amt, int) and not isinstance(t_amt, bool):
            idx = self._cd_unsettled(side)
            if idx is None:
                warns.append("⚠ 未決済 deal を取得できず、同額の取引が既にないかは未確認")
            else:
                cands = idx.get(t_amt) or []
                if cands:
                    shown = "、".join(
                        f"deal {d.get('id')}（"
                        f"{self._wt_name(ctx, 'partners', d.get('partner_id')) or d.get('partner_id') or '取引先なし'}"
                        f"・発生 {d.get('issue_date')}・期日 {d.get('due_date') or '—'}）"
                        for d in cands[:3]) + (f" ほか{len(cands) - 3}件" if len(cands) > 3 else "")
                    warns.append(f"⚠ 同じ向き・同額（{t_amt:,}）の未決済 deal が {len(cands)}件: {shown}"
                                 f" → 既存取引の入金/支払なら reconcile_wallet_txns で消込"
                                 f"（create_deal で作ると二重計上）")
        info["body"] = {"company_id": self.company_id, **prep}
        return errs, info

    def _cd_print(self, i: int, total: int, info: dict, ctx: dict, mode: str):
        """確認表1件分（明細 → 作る取引のヘッダ → 内訳行 → 合計式 → 警告）。"""
        txn = info["txn"]
        head = f"  [{i}/{total}] {mode} create_deal wallet_txn={info['wallet_txn_id']}"
        if txn:
            head += " " + self._wt_txn_head(txn, ctx)
        print(head)
        body = info["body"] or {}
        side = (txn or {}).get("entry_side")
        pid = body.get("partner_id")
        pnm = self._wt_name(ctx, "partners", pid) if pid else None
        date_s = f"{body.get('issue_date')}" + ("（明細日）" if info["date_filled"] else "")
        print(f"        → 新しい取引 {side if side in self._SIDE_JA else '?'} 発生日 {date_s} "
              + (f"partner {pid}" + (f"（{pnm}）" if pnm else "") if pid else "取引先なし")
              + (f" ref={body['ref']}" if body.get("ref") else "")
              + " 決済＝この明細（明細日・明細の口座）")
        tag_id = self.api_tag_id
        for j, ln in enumerate(body.get("deal_lines") or []):
            a = ln.get("amount")
            acc = (self._wt_name(ctx, "account_items", ln.get("account_item_id"))
                   or f"科目{ln.get('account_item_id')}")
            tc = ln.get("tax_code")
            tnm = ((ctx.get("_tax_by_code") or {}).get(tc) or {}).get("name_ja")
            dc = self._CD_SIDE_DC.get((side, isinstance(a, int) and a > 0))
            s = (f"          行{j + 1} {acc} {self._wt_signed(a)}" + (f"（{dc}）" if dc else "")
                 + f" tax{tc}" + (f"「{tnm}」" if tnm else ""))
            if ln.get("vat") is not None:
                s += f" vat {self._num(ln.get('vat')):,}"
            for k, need, label in (("section_id", "sections", "部門"), ("item_id", "items", "品目"),
                                   ("partner_id", "partners", "取引先")):
                if ln.get(k) is not None:
                    s += f" {label} {self._wt_name(ctx, need, ln[k]) or ln[k]}"
            if ln.get("description"):
                s += f"（{ln['description']}）"
            if tag_id is not None and tag_id in (ln.get("tag_ids") or []):
                s += " [API登録]"
            print(s)
        if info.get("sum"):
            s_lines, t_amt = info["sum"]
            if isinstance(t_amt, int):
                ok = s_lines == t_amt
                print(f"        合計 deal_lines {s_lines:,} {'＝' if ok else '≠'} 明細 {t_amt:,}"
                      f" {'✓' if ok else '✗'}")
        for w in info["warns"]:
            print("        " + self._um_red(w))

    def _cd_verify(self, info: dict, resp, ctx: dict) -> tuple:
        """送信後GETで検証 → (verified, 表示行, 作った取引の要約 list)。
        明細 status=2・応答 deal_ids の各取引（type＝明細の向き・発生日・取引先・ref・settled・残0・
        決済行＝明細日×明細の口座×取引額）・内訳行（科目・税区分・符号付き金額）が送信どおり・
        API登録タグ・取引額の合計＝明細金額。GET が失敗しても止めない（POST は済んでいる）。"""
        ok, notes, made = True, [], []
        txn = info["txn"] or {}
        tid = info["wallet_txn_id"]
        body = info["body"] or {}
        t2, err = self._wt_try_get(f"/api/1/wallet_txns/{tid}", "wallet_txn")
        if err:
            ok = False
            notes.append(f"✗ 明細の再GET失敗（{err}）")
        elif t2.get("status") == 2:
            notes.append("✓ 明細 status 1→2（消込済み）")
        else:
            ok = False
            notes.append(f"✗ 明細 status={t2.get('status')}（期待 2=消込済み）")
        raw = resp.get("deal_ids") if isinstance(resp, dict) else None
        ids = [int(x) for x in raw if str(x).isdigit()] if isinstance(raw, list) else []
        if not ids:
            notes.append(f"✗ 応答に deal_ids が無い: {resp!r}")
            return False, notes, made
        if len(ids) > 1:
            notes.append(f"  応答の deal_ids が {len(ids)}件（未実測のケース）: {ids}")
        side = txn.get("entry_side")
        w_label = self._wt_wallet_label(ctx, txn.get("walletable_type"), txn.get("walletable_id"))
        tag_id = self.api_tag_id
        got, net, no_tag = [], 0, 0
        for did in ids:
            d, err = self._wt_try_get(f"/api/1/deals/{did}", "deal")
            if err:
                ok = False
                notes.append(f"✗ deal {did} の GET 失敗（{err}）")
                continue
            typ, amt = d.get("type"), self._num(d.get("amount"))
            sign = 1 if typ == side else -1
            net += sign * amt
            for det in d.get("details") or []:
                if not isinstance(det, dict):
                    continue
                got.append((det.get("account_item_id"), det.get("tax_code"),
                            sign * self._signed_detail_amount(det, typ)))
                if tag_id is not None and tag_id not in (det.get("tag_ids") or []):
                    no_tag += 1
            pays = [p for p in d.get("payments") or []
                    if isinstance(p, dict) and p.get("date") == txn.get("date")
                    and p.get("from_walletable_type") == txn.get("walletable_type")
                    and p.get("from_walletable_id") == txn.get("walletable_id")]
            psum = sum(self._num(p.get("amount")) for p in pays)
            why = []
            if len(ids) == 1 and typ != side:
                why.append(f"type が明細の向き（{side}）と違う")
            if d.get("issue_date") != body.get("issue_date"):
                why.append(f"発生日が送信 {body.get('issue_date')} と違う")
            if body.get("partner_id") is not None and d.get("partner_id") != body.get("partner_id"):
                why.append(f"取引先が送信 {body.get('partner_id')} と違う")
            if body.get("ref") and d.get("ref_number") != body.get("ref"):
                why.append(f"管理番号が送信 {body.get('ref')} と違う")
            if d.get("status") != "settled" or self._num(d.get("due_amount")) != 0:
                why.append("決済済み（settled・残0）になっていない")
            if psum != amt:
                why.append(f"明細日×明細の口座の決済行 {psum:,} ≠ 取引額 {amt:,}")
            ok = ok and not why
            notes.append(f"{'✓' if not why else '✗'} deal {did} {typ} {d.get('issue_date')} {amt:,}"
                         f" status {d.get('status')}・残 {self._num(d.get('due_amount')):,}"
                         f" partner {d.get('partner_id')} ref={d.get('ref_number')}"
                         f" 決済行 {txn.get('date')} {w_label} {psum:,}"
                         + (f" — {'／'.join(why)}" if why else ""))
            made.append({"id": did, "type": typ, "issue_date": d.get("issue_date"),
                         "amount": d.get("amount"), "status": d.get("status"),
                         "ref_number": d.get("ref_number")})
        sent = sorted(((ln.get("account_item_id"), ln.get("tax_code"), ln.get("amount"))
                       for ln in body.get("deal_lines") or []), key=repr)
        got = sorted(got, key=repr)
        if got == sent:
            notes.append(f"✓ 内訳行 {len(got)}行（科目・税区分・符号付き金額）が送信どおり")
        else:
            ok = False
            notes.append(f"✗ 内訳行が送信と違う: 送信 {sent} / 登録 {got}")
        if no_tag:
            ok = False
            notes.append(f"✗ API登録タグが付いていない行が {no_tag}行")
        t_amt = txn.get("amount")
        if isinstance(t_amt, int) and net != t_amt:
            ok = False
            notes.append(f"✗ 作った取引の合計 {net:,} ≠ 明細金額 {t_amt:,}")
        return ok, notes, made

    def create_deal_from_wallet_txns(self, items: list, dry_run: bool = False,
                                     stop_on_error: bool = False, lot_id: str = None,
                                     job_path: str = None,
                                     allow_exempt_mismatch: bool = False) -> list[dict]:
        """消込待ちの口座明細から取引を作って消し込む（POST /api/1/wallet_txns/{id}/create_deal）。

        items: [{"wallet_txn_id": 明細ID, "issue_date"?: 省略で明細日, "ref"?: 省略でロットID,
                 "partner_id": 取引先ID（必須）,
                 "deal_lines": [{account_item_id, tax_code, amount(符号付き), description?, section_id?,
                                 item_id?, tag_ids?, segment_N_tag_id?, vat?, tax_entry_method?,
                                 partner_id?(内訳行ごとの取引先個別指定の事業所だけ)}],
                 "allow_no_partner"?: false}]
          deal_lines[].amount は**符号付き**（明細と同じ向きの行は正・差し引く行は負。入金明細なら
          正＝貸方（収入）・負＝借方（手数料差引など））。合計＝明細金額（API の制約）。
          partner_id は必須（この道具の決まり）。どうしても特定できない明細だけ allow_no_partner: true ＋
          各行の description に理由（行に partner_id がある行は理由不要）。

        dry_run（既定の確認表）: すべて GET で検証する。
          - 明細: status == 1（2/3/4/6 は ✗）。日付・入出金・金額・口座・摘要を表示
          - 合計式 sum(deal_lines.amount) == 明細金額・issue_date <= 明細日（省略時は明細日を入れる）
          - 各行 account_item_id／tax_code（推測禁止で必須）／amount（0不可）・*_code は ✗（API に無い）・
            科目・取引先・税区分（・部門・品目）の実在確認（load_context）・「API登録」タグ自動付与
          - ref が無ければロットID（20文字以内）・インボイス経過措置の割合（allow_exempt_mismatch）
          - 同じ向き・同額の未決済 deal が既にあれば赤字警告（既存取引なら reconcile が筋＝二重計上の防止）
          - ジョブ内で同じ明細が重複したら関係する全 item を ✗
        本実行: 送る直前に同じ検証をやり直す → POST（クエリなし・body に company_id）→ 応答 deal_ids →
          送信後GET（明細 status=2・各取引の type/日付/取引先/ref/settled/決済行/内訳行/タグ）で検証して結果表。
          400/404/409 は本文を出して次へ（stop_on_error に従う）。プラン限定・401/403・429・5xx・通信断は
          **全体停止**（自動リトライなし）。結果は `<job>.result.json` に追記保存。
        lot_id: 作った取引の管理番号 ref に入れる（指定済みは上書きしない）。作った取引は監査ログに
          bulk_lot 行（kind=deal）＝find_lot（kind=deal）で引ける。
        取消: reset_wallet_txns で明細を未消込へ戻す。作った取引が reset 後に残るかは**未実測**
          （残るなら bulk_delete_deals で消す。結果表に取消 job 例を出す）。
        """
        if not isinstance(items, list) or not items:
            raise ValueError("items (非空list) が必須")
        total = len(items)
        mode = "DRY-RUN" if dry_run else "実行"
        print(f"[create_deal_from_wallet_txns] {total}件 / company_id={self.company_id} / dry_run={dry_run}")
        norm = [self._strip_none(it) if isinstance(it, dict) else it for it in items]
        static = {k: self._cd_static_errors(it) for k, it in enumerate(norm)}
        for k, errs in self._wt_dup_txn_errors(norm).items():
            static[k].extend(errs)
        if lot_id:
            print(f"  ロットID: {lot_id}（作る取引の管理番号 ref。指定済みは上書きしない）")
        if allow_exempt_mismatch:
            print(self._um_red(
                "  ⚠ 経過措置の割合不一致を明示許可（allow_exempt_mismatch）: "
                "計上日と課税仕入日が違う正当な例外であることを各行で確認すること（税額直結）"))
        ctx = self._cd_context(norm)
        self._cd_unsettled_cache = {}     # 未決済 deal の一覧は 1 op 実行ごとに取り直す
        results = []
        run = {"run_id": datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex(),
               "op": "create_deal_from_wallet_txns",
               "ts": datetime.now().isoformat(timespec="seconds"), "lot_id": lot_id, "items": []}

        def _record(rec: dict):
            if dry_run:
                return
            run["items"].append({**rec, "ts": datetime.now().isoformat(timespec="seconds")})
            _save_result_run(job_path, "create_deal_from_wallet_txns", self.company_id, run)

        for i, it in enumerate(norm, 1):
            tid = it.get("wallet_txn_id") if isinstance(it, dict) else None
            if static[i - 1]:
                print(f"  [{i}/{total}] ✗ {mode} create_deal wallet_txn={tid}: ジョブの形が不正")
                for m in static[i - 1]:
                    print(f"        ✗ {m}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "errors": static[i - 1]})
                if stop_on_error:
                    break
                continue
            try:
                errs, info = self._cd_check(it, ctx, lot_id=lot_id,
                                            allow_exempt_mismatch=allow_exempt_mismatch)
            except _ReconcileFatal as e:
                print(f"  [{i}/{total}] ✗ 全体停止: {e}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "error": str(e), "fatal": True})
                _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": False,
                         "error": str(e)})
                break
            self._cd_print(i, total, info, ctx, mode)
            if errs:
                for m in errs:
                    print(f"        ✗ {m}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False, "errors": errs})
                _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": False,
                         "error": "; ".join(errs)})
                if stop_on_error:
                    break
                continue
            if dry_run:
                results.append({"index": i, "wallet_txn_id": tid, "success": None, "dry_run": True,
                                "body": info["body"], "warns": list(info["warns"])})
                continue
            # ── 本実行 ──
            try:
                resp = self.post(f"/api/1/wallet_txns/{tid}/create_deal", info["body"],
                                 company_query=False)
            except Exception as e:
                code, ebody = self._http_error_info(e)
                fatal = self._wt_fatal_reason(code, ebody)
                if fatal:
                    print(f"        ✗ 全体停止（リトライしない）: {fatal}")
                    t_now, _ = self._wt_try_get(f"/api/1/wallet_txns/{tid}", "wallet_txn")
                    if t_now:
                        print(f"        現在の明細 status={t_now.get('status')}"
                              f"（{self._WT_STATUS_LABELS.get(t_now.get('status'), '不明')}）"
                              f"— dry_run をやり直して現状を確認すること（2 なら取引が作られている）")
                    results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                    "error": fatal, "fatal": True, "http_status": code})
                    _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": True,
                             "error": fatal, "http_status": code})
                    break
                msg = (f"HTTP {code}" + ("（既に消込済み等の競合）。リトライしない" if code == 409 else ""))
                print(f"        ✗ {msg}: {(ebody or '')[:500]}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code})
                _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": True,
                         "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code})
                if stop_on_error:
                    break
                continue
            verified, notes, made = self._cd_verify(info, resp, ctx)
            deal_ids = [m["id"] for m in made] or (
                [int(x) for x in resp.get("deal_ids") or [] if str(x).isdigit()]
                if isinstance(resp, dict) else [])
            print(f"        → ✓ 取引登録 deal_ids={resp.get('deal_ids') if isinstance(resp, dict) else '?'}")
            for n in notes:
                print("          " + n)
            if not verified:
                print("          " + self._um_red("⚠ 送信後の検証が合わない — Web UI と GET で現状を確認"))
            body = info["body"]
            results.append({"index": i, "wallet_txn_id": tid, "success": True, "verified": verified,
                            "deal_ids": deal_ids, "response": resp, "deals": made})
            _record({"index": i, "wallet_txn_id": tid, "deal_ids": deal_ids,
                     "issue_date": body.get("issue_date"), "partner_id": body.get("partner_id"),
                     "amount": (info["txn"] or {}).get("amount"), "ref": body.get("ref"),
                     "success": True, "posted": True, "verified": verified})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        vng = sum(1 for r in results if r.get("success") is True and r.get("verified") is False)
        nw = sum(1 for r in results if r.get("warns"))
        if not dry_run and results:
            print("  ── 結果表 ──")
            for r in results:
                if r.get("success") is True:
                    print(f"  [{r['index']}/{total}] ✓ wallet_txn={r['wallet_txn_id']}"
                          f" deal_ids={r.get('deal_ids')} 検証{'OK' if r.get('verified') else 'NG'}")
                else:
                    why = r.get("error") or "; ".join(r.get("errors") or [])
                    print(f"  [{r['index']}/{total}] ✗ wallet_txn={r.get('wallet_txn_id')} {why[:160]}")
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}" + (f" 警告あり={nw}" if nw else "")
              + (f" 検証NG={vng}" if vng else ""))
        done = [r for r in results if r.get("success") is True]
        if not dry_run and done:
            if job_path:
                print(f"  → 結果を保存: {_result_path(job_path)}")
            new_ids = [d for r in done for d in r.get("deal_ids") or []]
            print("  取消 job 例（作った取引が reset 後に残るかは未実測）: ① " + json.dumps(
                {"op": "reset_wallet_txns", "company_id": self.company_id,
                 "ids": [r["wallet_txn_id"] for r in done]}, ensure_ascii=False))
            print("    ② reset 後に取引が残っていれば: " + json.dumps(
                {"op": "bulk_delete_deals", "company_id": self.company_id, "ids": new_ids},
                ensure_ascii=False))
            if lot_id and new_ids:
                _write_audit_log({
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "source": "freee_client",
                    "event": "bulk_lot",
                    "lot_id": lot_id,
                    "kind": "deal",
                    "company_id": self.company_id,
                    "count": len(new_ids),
                    "ids": new_ids,
                    "total_amount": sum(self._num(d.get("amount"))
                                        for r in done for d in r.get("deals") or []),
                    "job": job_path,
                    "note": "create_deal_from_wallet_txns（明細から作った取引）",
                    "session_id": os.environ.get("CLAUDE_SESSION_ID"),
                })
                print(f"  → ロット記録: {lot_id} / 取引 {len(new_ids)}件 を監査ログへ追記")
        return results

    # ════════ 明細から振替 create_transfer — 2026-11-24 追加 ════════
    #
    # 用途: 口座明細から振替（口座間の資金移動）を作り、その明細を処理済みにする
    #   流儀は create_deal_from_wallet_txns と同じ（dry_run は GET で検証・本実行は直前に再検証・
    #   送信後 GET で verify・result.json・プラン限定/401/403/429/5xx/通信断は全体停止・自動リトライなし）
    # OpenAPI 一次確認済（reference/openapi/v2020_06_15/open-api-3/api-schema.json・2026-10-26 版）:
    #   POST /api/1/wallet_txns/{id}/create_transfer（operationId create_wallet_txn_transfer）
    #     parameters は path の id だけ＝company_id をクエリに付けない（company_query=False）
    #     body（additionalProperties=false）: company_id（必須）・transfer_from_line（必須）・
    #       transfer_to_lines[]（必須・1行以上・同一口座の重複不可）・charge_lines[]（任意）
    #     transfer_from_line = walletTxnTransferFromLine: walletable_type・walletable_id（必須）・
    #       walletable_tags?（item_id/section_id/partner_id/tag_ids/segment_N_tag_id）。**金額・摘要は無い**
    #     transfer_to_lines[] = walletTxnTransferToLine: walletable_type・walletable_id・amount（正の整数）
    #       （必須）・description?（1024字）・walletable_tags?
    #     charge_lines[] = walletTxnTransferChargeLine: account_item_id・amount（正の整数）・
    #       line_type（paid/received）（必須）・tax_code?・vat?（税込経理の事業所では不可）・description?・
    #       item_id/section_id/partner_id/tag_ids/segment_N_tag_id?
    #     **日付の項目は無い**（振替日＝明細日。実測済 2026-11 2件。送信後 GET でも確かめる）
    #     制約（description）: 振替元の出金額 = sum(transfer_to_lines.amount) + sum(paid) − sum(received)。
    #       出金明細なら振替元＝明細の口座で、振替元の出金額 == 明細金額。
    #       入金明細なら transfer_to_lines に明細の口座を含め、その行の amount == 明細金額。
    #     200: {wallet_txn_id, transfer_ids: [...]}。エラー応答 400/401/403/404/409/500
    #   GET /api/1/transfers/{id} → {transfer: {date, from_walletable_type/id, from_tag_ids,
    #     to_walletables[{type, id, amount, description, tag_ids, …}], amount（支払手数料込み）,
    #     description（各行の備考を「, 」で結合・将来廃止予定）, …}}＝行の摘要は to_walletables[].description
    # 実測済 2026-11（2件）: 振替日＝明細日・transfer_ids は各1件・
    #   明細 status 1→2・口座/金額は送信どおり。**walletable_tags.tag_ids を送っても振替にメモタグは保存されない**
    #   （GET の to_walletables[].tag_ids が []）→ API登録の目印はタグでなく transfer_to_lines 各行の
    #   description 末尾「（API登録）」（docs/api_tips.md「transfers はメモタグが付かない」と同じ運用）。
    #   ユーザーがジョブに書いた walletable_tags はそのまま送る（自動付与はしない）
    # 未実測: charge_lines の計上先・手数料行の tag_ids が保存されるか・
    #   相手口座が同期口座のとき相手側の明細がどうなるか・reset 後に振替が残るか
    _CT_ITEM_KEYS = ("wallet_txn_id", "transfer_from_line", "transfer_to_lines", "charge_lines")
    _CT_FROM_KEYS = ("walletable_type", "walletable_id", "walletable_tags")
    _CT_TO_KEYS = ("walletable_type", "walletable_id", "amount", "description", "walletable_tags")
    _CT_TAG_KEYS = ("item_id", "section_id", "partner_id", "tag_ids",
                    "segment_1_tag_id", "segment_2_tag_id", "segment_3_tag_id")
    _CT_CHARGE_KEYS = ("account_item_id", "amount", "line_type", "tax_code", "vat", "description",
                       "item_id", "section_id", "partner_id", "tag_ids",
                       "segment_1_tag_id", "segment_2_tag_id", "segment_3_tag_id")
    _CT_LINE_TYPES = {"paid": "支払", "received": "受取"}
    _CT_DESC_MAX = 1024
    _CT_API_MARK = "（API登録）"   # 振替先の摘要末尾の目印（振替にメモタグは保存されない・2026-11-24 実測）
    # 綴り違いのよくある形（bulk_create_transfers の書き方）→ 案内
    _CT_KEY_HINTS = {"type": "walletable_type", "id": "walletable_id",
                     "from_walletable_type": "transfer_from_line.walletable_type",
                     "from_walletable_id": "transfer_from_line.walletable_id",
                     "to_walletables": "transfer_to_lines", "date": "（振替日は明細日・指定不可）",
                     "issue_date": "（振替日は明細日・指定不可）"}

    def _ct_hint(self, keys) -> str:
        hs = [f"{k}→{self._CT_KEY_HINTS[k]}" for k in keys if k in self._CT_KEY_HINTS]
        return f"。{'・'.join(hs)}" if hs else ""

    def _ct_tags_errors(self, tags, h: str) -> list[str]:
        """walletable_tags（振替元・振替先の仕訳行のタグ）の形の検査。"""
        if tags is None:
            return []
        if not isinstance(tags, dict):
            return [f"{h}.walletable_tags が dict でない: {tags!r}"]
        errs = []
        uk = [k for k in tags if k not in self._CT_TAG_KEYS]
        if uk:
            errs.append(f"{h}.walletable_tags の未知のキー {uk}（有効: {list(self._CT_TAG_KEYS)}。"
                        f"*_code は使えない＝ID で指定）")
        for k in self._CT_TAG_KEYS:
            v = tags.get(k)
            if k == "tag_ids":
                if v is not None and (not isinstance(v, list)
                                      or not all(self._is_pos_int(x) for x in v)):
                    errs.append(f"{h}.walletable_tags.tag_ids は正の整数のリスト: {v!r}")
            elif v is not None and not self._is_pos_int(v):
                errs.append(f"{h}.walletable_tags.{k} は正の整数: {v!r}")
        return errs

    def _ct_static_errors(self, it) -> list[str]:
        """create_transfer の 1 item の形の検査（GET 不要の分）。"""
        if not isinstance(it, dict):
            return [f"item が dict でない: {it!r}"]
        errs = []
        uk = [k for k in it if k not in self._CT_ITEM_KEYS]
        if uk:
            errs.append(f"未知のキー {uk}（有効: {list(self._CT_ITEM_KEYS)}）{self._ct_hint(uk)}")
        if not self._is_pos_int(it.get("wallet_txn_id")):
            errs.append(f"wallet_txn_id は正の整数: {it.get('wallet_txn_id')!r}")
        types = self._WALLETABLE_TYPES
        frm = it.get("transfer_from_line")
        f_key = None
        if not isinstance(frm, dict):
            errs.append("transfer_from_line（{walletable_type, walletable_id}）が必須")
        else:
            uk = [k for k in frm if k not in self._CT_FROM_KEYS]
            if uk:
                extra = ("。振替元に amount は無い（振替先の合計＋手数料で決まる）"
                         if "amount" in uk else "")
                errs.append(f"transfer_from_line の未知のキー {uk}（有効: {list(self._CT_FROM_KEYS)}）"
                            f"{self._ct_hint(uk)}{extra}")
            if frm.get("walletable_type") not in types:
                errs.append(f"transfer_from_line.walletable_type は {'/'.join(types)}: "
                            f"{frm.get('walletable_type')!r}")
            if not self._is_pos_int(frm.get("walletable_id")):
                errs.append(f"transfer_from_line.walletable_id は正の整数: {frm.get('walletable_id')!r}")
            errs.extend(self._ct_tags_errors(frm.get("walletable_tags"), "transfer_from_line"))
            f_key = (frm.get("walletable_type"), frm.get("walletable_id"))
        tos = it.get("transfer_to_lines")
        if not isinstance(tos, list) or not tos:
            errs.append("transfer_to_lines（1行以上の [{walletable_type, walletable_id, amount, "
                        "description?}]）が必須")
            tos = []
        seen = {}
        for j, t in enumerate(tos):
            h = f"transfer_to_lines[{j}]"
            if not isinstance(t, dict):
                errs.append(f"{h} が dict でない: {t!r}")
                continue
            uk = [k for k in t if k not in self._CT_TO_KEYS]
            if uk:
                errs.append(f"{h} の未知のキー {uk}（有効: {list(self._CT_TO_KEYS)}）{self._ct_hint(uk)}")
            if t.get("walletable_type") not in types:
                errs.append(f"{h}.walletable_type は {'/'.join(types)}: {t.get('walletable_type')!r}")
            if not self._is_pos_int(t.get("walletable_id")):
                errs.append(f"{h}.walletable_id は正の整数: {t.get('walletable_id')!r}")
            if not self._is_pos_int(t.get("amount")):
                errs.append(f"{h}.amount は正の整数: {t.get('amount')!r}")
            d = t.get("description")
            if d is not None and (not isinstance(d, str) or len(d) > self._CT_DESC_MAX):
                errs.append(f"{h}.description は{self._CT_DESC_MAX}文字以内の文字列: {d!r}"[:200])
            errs.extend(self._ct_tags_errors(t.get("walletable_tags"), h))
            key = (t.get("walletable_type"), t.get("walletable_id"))
            if key in seen:
                errs.append(f"{h} の振替先 {key[0]}:{key[1]} が transfer_to_lines[{seen[key]}] と重複"
                            f"（同一口座は1行にまとめる＝API の条件）")
            else:
                seen[key] = j
            if f_key is not None and key == f_key:
                errs.append(f"{h} が振替元と同一口座 {key[0]}:{key[1]}（資金移動になりません）")
        chs = it.get("charge_lines")
        if chs is not None and not isinstance(chs, list):
            errs.append(f"charge_lines はリスト（省略で手数料なし）: {chs!r}")
            chs = []
        for j, c in enumerate(chs or []):
            h = f"charge_lines[{j}]"
            if not isinstance(c, dict):
                errs.append(f"{h} が dict でない: {c!r}")
                continue
            uk = [k for k in c if k not in self._CT_CHARGE_KEYS]
            if uk:
                errs.append(f"{h} の未知のキー {uk}（有効: {list(self._CT_CHARGE_KEYS)}。"
                            f"*_code は使えない＝ID で指定）")
            if not self._is_pos_int(c.get("account_item_id")):
                errs.append(f"{h}.account_item_id が必須（正の整数）: {c.get('account_item_id')!r}")
            if not self._is_pos_int(c.get("amount")):
                errs.append(f"{h}.amount は正の整数（paid/received の向きは line_type）: "
                            f"{c.get('amount')!r}")
            if c.get("line_type") not in self._CT_LINE_TYPES:
                errs.append(f"{h}.line_type は paid（支払手数料等）/ received（受取利息等）: "
                            f"{c.get('line_type')!r}")
            tc = c.get("tax_code")
            if tc is None:
                errs.append(f"{h}.tax_code が必須（API は省略可だが推測させない＝この道具の決まり）")
            elif not isinstance(tc, int) or isinstance(tc, bool):
                errs.append(f"{h}.tax_code は整数: {tc!r}")
            v = c.get("vat")
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
                errs.append(f"{h}.vat は0以上の整数（税込経理の事業所では指定不可）: {v!r}")
            d = c.get("description")
            if d is not None and (not isinstance(d, str) or len(d) > self._CT_DESC_MAX):
                errs.append(f"{h}.description は{self._CT_DESC_MAX}文字以内の文字列"[:200])
            for k in ("item_id", "section_id", "partner_id", "segment_1_tag_id",
                      "segment_2_tag_id", "segment_3_tag_id"):
                if c.get(k) is not None and not self._is_pos_int(c.get(k)):
                    errs.append(f"{h}.{k} は正の整数: {c.get(k)!r}")
            ti = c.get("tag_ids")
            if ti is not None and (not isinstance(ti, list) or not all(self._is_pos_int(x) for x in ti)):
                errs.append(f"{h}.tag_ids は正の整数のリスト: {ti!r}")
        return errs

    def _ct_context(self, items: list) -> dict:
        """create_transfer の表示・実在確認用マスタ。口座は必ず、手数料行があれば科目・税区分、
        タグ（取引先・部門・品目）を使うときだけそのマスタを読む（_cd_context と同じ方針）。"""
        tag_sets, charges = [], []
        for it in items:
            if not isinstance(it, dict):
                continue
            frm = it.get("transfer_from_line")
            if isinstance(frm, dict) and isinstance(frm.get("walletable_tags"), dict):
                tag_sets.append(frm["walletable_tags"])
            for t in it.get("transfer_to_lines") or []:
                if isinstance(t, dict) and isinstance(t.get("walletable_tags"), dict):
                    tag_sets.append(t["walletable_tags"])
            for c in it.get("charge_lines") or []:
                if isinstance(c, dict):
                    charges.append(c)
                    tag_sets.append(c)
        needs = ["walletables"]
        if charges:
            needs += ["account_items", "taxes", "company_taxes"]
        for k, need in (("partner_id", "partners"), ("section_id", "sections"), ("item_id", "items")):
            if any(s.get(k) is not None for s in tag_sets):
                needs.append(need)
        ctx = self.load_context(needs)
        for need in needs:
            ctx.setdefault(need, [])
            ctx.setdefault(f"{need}_by_id", {})
        ctx["_wallet_by_key"] = {(w.get("type"), w.get("id")): w
                                 for w in ctx["walletables"] if isinstance(w, dict)}
        if charges:
            self._set_tax_index(ctx, ctx["taxes"], ctx["company_taxes"])
        return ctx

    def _ct_same_day_transfers(self, date: str):
        """同じ日の振替一覧（二重登録の警告用）。GET /api/1/transfers?start_date=end_date=明細日 を全件。
        1 op 実行で日付ごとに1回。取れなければ None。全体停止級は _ReconcileFatal。"""
        cache = self.__dict__.setdefault("_ct_transfer_cache", {})
        if date in cache:
            return cache[date]
        try:
            rows = self.get_all("/api/1/transfers", "transfers",
                                {"start_date": date, "end_date": date})
        except Exception as e:
            code, body = self._http_error_info(e)
            fatal = self._wt_fatal_reason(code, body)
            if fatal:
                raise _ReconcileFatal(f"GET /api/1/transfers: {fatal}")
            print(f"  ⚠ {date} の振替一覧を取得できない（同日同額チェックなし）: HTTP {code}")
            cache[date] = None
            return None
        cache[date] = [r for r in rows if isinstance(r, dict)]
        return cache[date]

    @classmethod
    def _ct_mark_desc(cls, desc) -> str:
        """振替先の摘要の末尾に「（API登録）」を付ける（既に末尾にあれば付けない・省略時は目印だけ）。
        振替にはメモタグが保存されない（2026-11-24 実測）ため、手動登録と区別する目印を摘要に置く。"""
        d = desc if isinstance(desc, str) else ""
        if d.rstrip().endswith(cls._CT_API_MARK):
            return d
        return d + cls._CT_API_MARK

    def _ct_check(self, it: dict, ctx: dict) -> tuple:
        """create_transfer の 1 item を GET で検証し、送信 body を組み立てる → (errors, info)。
        dry_run と本実行（送る直前の再検証）の両方で使う＝確認表と同じ判定で送る。"""
        errs, warns = [], []
        tid = it["wallet_txn_id"]
        info = {"wallet_txn_id": tid, "txn": None, "body": None, "warns": warns, "calc": None}
        txn, gerr = self._wt_get_one(f"/api/1/wallet_txns/{tid}", "wallet_txn")
        if gerr:
            errs.append(f"明細 {tid} を取得できない（{gerr}）")
        else:
            info["txn"] = txn
            st = txn.get("status")
            if st != 1:
                errs.append(f"明細の status={st}（{self._WT_STATUS_LABELS.get(st, '不明')}）"
                            f"— 消込待ち(1) ではないので振替を作れない")
        side = (txn or {}).get("entry_side")
        t_amt = (txn or {}).get("amount")
        t_date = (txn or {}).get("date")
        t_key = ((txn.get("walletable_type"), txn.get("walletable_id")) if txn else None)
        prep = json.loads(json.dumps({k: it[k] for k in ("transfer_from_line", "transfer_to_lines",
                                                         "charge_lines") if k in it}))
        frm, tos = prep["transfer_from_line"], prep["transfer_to_lines"]
        chs = prep.get("charge_lines") or []
        f_key = (frm["walletable_type"], frm["walletable_id"])
        to_keys = [(t["walletable_type"], t["walletable_id"]) for t in tos]
        s_to = sum(t["amount"] for t in tos)
        s_paid = sum(c["amount"] for c in chs if c["line_type"] == "paid")
        s_recv = sum(c["amount"] for c in chs if c["line_type"] == "received")
        from_amt = s_to + s_paid - s_recv
        info["calc"] = {"s_to": s_to, "paid": s_paid, "received": s_recv, "from_amt": from_amt,
                        "t_amt": t_amt, "t_key": t_key, "side": side,
                        "txn_line_amt": (tos[to_keys.index(t_key)]["amount"]
                                         if t_key in to_keys else None)}
        lab = lambda k: self._wt_wallet_label(ctx, k[0], k[1])   # noqa: E731
        # 口座の実在（type と id の組で walletables に有るか）
        wk = ctx.get("_wallet_by_key") or {}
        if ctx.get("walletables"):
            for h, key in ([("振替元 transfer_from_line", f_key)]
                           + [(f"振替先 transfer_to_lines[{j}]", k) for j, k in enumerate(to_keys)]):
                if key not in wk:
                    errs.append(f"{h} の口座 {key[0]}:{key[1]} がこの事業所の口座に無い"
                                f"（walletables の type と id の組で確認）")
        # 向きと金額（OpenAPI description の制約どおり）
        if txn and side in self._SIDE_JA and isinstance(t_amt, int) and not isinstance(t_amt, bool):
            if side == "expense":
                if f_key != t_key:
                    errs.append(f"向きが不一致: 出金明細なら振替元＝明細の口座 {lab(t_key)}"
                                f"（指定の振替元は {lab(f_key)}）")
                elif from_amt != t_amt:
                    errs.append(f"金額が不一致: 振替元の出金 {from_amt:,}（振替先 {s_to:,}"
                                + (f" + 支払 {s_paid:,}" if s_paid else "")
                                + (f" − 受取 {s_recv:,}" if s_recv else "")
                                + f"）≠ 明細 {t_amt:,}（あと {t_amt - from_amt:+,}）")
            else:
                if f_key == t_key:
                    errs.append(f"振替元が明細の口座と同一 {lab(t_key)} — 入金明細なら明細の口座は"
                                f"振替先（transfer_to_lines）に置く")
                elif t_key not in to_keys:
                    errs.append(f"向きが不一致: 入金明細なら振替先に明細の口座 {lab(t_key)} を含める"
                                f"（指定の振替先は {'、'.join(lab(k) for k in to_keys)}）")
                else:
                    a = info["calc"]["txn_line_amt"]
                    if a != t_amt:
                        errs.append(f"金額が不一致: 振替先のうち明細の口座の行 {a:,} ≠ 明細 {t_amt:,}"
                                    f"（あと {t_amt - a:+,}）")
        if from_amt <= 0:
            errs.append(f"振替元の出金額 {from_amt:,}（振替先 {s_to:,} + 支払 {s_paid:,} − 受取 "
                        f"{s_recv:,}）が正にならない")
        # 相手口座が同期口座（銀行・カード）なら赤字警告（相手側の明細の扱いは未実測）
        for k in [f_key] + to_keys:
            if t_key and k != t_key and k[0] in ("bank_account", "credit_card"):
                warns.append(f"⚠ 相手口座 {lab(k)} は {k[0]} — 相手側にも明細が来る口座なら、"
                             f"その明細と二重にならないか確認（相手側の明細の扱いは未実測）")
        # 手数料行の実在
        for j, c in enumerate(chs):
            h = f"charge_lines[{j}]"
            aid = c.get("account_item_id")
            if ctx.get("account_items") and aid not in ctx["account_items_by_id"]:
                errs.append(f"{h}.account_item_id={aid} がこの事業所の勘定科目に無い")
            te, tw = self._tax_code_check(ctx, c.get("tax_code"), f"{h}.tax_code")
            errs.extend(te)
            warns.extend(tw)
        # タグの取引先・部門・品目の実在（読んだマスタだけ）
        tag_rows = ([("transfer_from_line.walletable_tags", frm.get("walletable_tags") or {})]
                    + [(f"transfer_to_lines[{j}].walletable_tags", t.get("walletable_tags") or {})
                       for j, t in enumerate(tos)]
                    + [(f"charge_lines[{j}]", c) for j, c in enumerate(chs)])
        for h, row in tag_rows:
            for k, need, label in (("section_id", "sections", "部門"), ("item_id", "items", "品目"),
                                   ("partner_id", "partners", "取引先")):
                v = row.get(k)
                if v is not None and ctx.get(need) and v not in ctx.get(f"{need}_by_id", {}):
                    errs.append(f"{h}.{k}={v} がこの事業所の{label}に無い")
        # API登録の目印: 振替にメモタグは保存されない（2026-11-24 実測）→ 振替先の各行の摘要末尾に
        # 「（API登録）」。振替元・振替先の walletable_tags はジョブに書いたまま送る（自動付与しない）
        for j, t in enumerate(tos):
            t["description"] = self._ct_mark_desc(t.get("description"))
            if len(t["description"]) > self._CT_DESC_MAX:
                errs.append(f"transfer_to_lines[{j}].description が末尾の{self._CT_API_MARK}込みで "
                            f"{len(t['description'])}文字（上限 {self._CT_DESC_MAX}）→ 摘要を短くする")
        # 手数料行は従来どおり tag_ids に API登録タグ（保存されるかは未実測＝送信後検証の条件にはしない）
        if chs:
            if self.api_tag_id is None:
                warns.append("⚠ この事業所に「API登録」タグが無い → 手数料行にタグが付かない"
                             "（本実行の前に freee でタグを作るか POST /api/1/tags）")
            else:
                prep["charge_lines"] = chs = self._inject_api_tag(chs)
        # 二重登録の手掛かり: 同じ日・明細の口座が絡む・同額の振替が既にあれば赤字警告
        if t_date and t_key and isinstance(t_amt, int):
            rows = self._ct_same_day_transfers(t_date)
            if rows is None:
                warns.append("⚠ 同日の振替一覧を取得できず、同額の振替が既にないかは未確認")
            else:
                hits = []
                for r in rows:
                    tw_rows = [x for x in r.get("to_walletables") or [] if isinstance(x, dict)]
                    keys = {(r.get("from_walletable_type"), r.get("from_walletable_id"))} | {
                        (x.get("type"), x.get("id")) for x in tw_rows}
                    amts = {self._num(x.get("amount")) for x in tw_rows} | {self._num(r.get("amount"))}
                    if t_key in keys and t_amt in amts:
                        hits.append(r.get("id"))
                if hits:
                    warns.append(f"⚠ 同じ日（{t_date}）・明細の口座が絡む・同額（{t_amt:,}）の振替が既に "
                                 f"{len(hits)}件: {hits[:5]} → 二重登録でないか確認（既存の振替が"
                                 f"この明細の分なら Web UI で明細と紐づけ）")
        body = {"company_id": self.company_id, "transfer_from_line": frm, "transfer_to_lines": tos}
        if chs:
            body["charge_lines"] = chs
        info["body"] = body
        return errs, info

    def _ct_print(self, i: int, total: int, info: dict, ctx: dict, mode: str):
        """確認表1件分（明細 → 振替を1行（日付・明細の口座・相手口座・金額・手数料・摘要）→ 手数料行 →
        金額の式 → 警告）。明細の口座には ★ を付ける。"""
        txn = info["txn"]
        head = f"  [{i}/{total}] {mode} create_transfer wallet_txn={info['wallet_txn_id']}"
        if txn:
            head += " " + self._wt_txn_head(txn, ctx)
        print(head)
        body = info["body"] or {}
        c = info["calc"] or {}
        t_key = c.get("t_key")

        def lab(k):
            return self._wt_wallet_label(ctx, k[0], k[1]) + ("★" if k == t_key else "")
        frm = body.get("transfer_from_line") or {}
        tos = body.get("transfer_to_lines") or []
        chs = body.get("charge_lines") or []
        to_s = "、".join(f"{lab((t.get('walletable_type'), t.get('walletable_id')))} "
                         f"{self._num(t.get('amount')):,}" for t in tos)
        fee = ("手数料 " + "・".join(f"{self._CT_LINE_TYPES.get(x.get('line_type'), '?')} "
                                    f"{self._num(x.get('amount')):,}" for x in chs)) if chs else "手数料 なし"
        # 摘要は送る形のまま（末尾の「（API登録）」＝API で作った目印。振替にメモタグは保存されない）
        descs = [t.get("description") for t in tos if t.get("description")]
        print(f"        → 振替 {(txn or {}).get('date') or '?'}（明細日） "
              f"{lab((frm.get('walletable_type'), frm.get('walletable_id')))} → {to_s}"
              f" 金額 {self._num(c.get('s_to')):,} {fee} 摘要「{' / '.join(descs)}」")
        for j, x in enumerate(chs):
            acc = (self._wt_name(ctx, "account_items", x.get("account_item_id"))
                   or f"科目{x.get('account_item_id')}")
            tc = x.get("tax_code")
            tnm = ((ctx.get("_tax_by_code") or {}).get(tc) or {}).get("name_ja")
            s = (f"          手数料{j + 1} {self._CT_LINE_TYPES.get(x.get('line_type'), '?')} {acc} "
                 f"{self._num(x.get('amount')):,} tax{tc}" + (f"「{tnm}」" if tnm else ""))
            if x.get("vat") is not None:
                s += f" vat {self._num(x.get('vat')):,}"
            if x.get("description"):
                s += f"（{x['description']}）"
            print(s)
        t_amt = c.get("t_amt")
        if isinstance(t_amt, int) and c.get("side") in self._SIDE_JA:
            fa = c["from_amt"]
            calc = (f"振替先 {c['s_to']:,}" + (f" + 支払 {c['paid']:,}" if c["paid"] else "")
                    + (f" − 受取 {c['received']:,}" if c["received"] else ""))
            if c["side"] == "expense":
                ok = fa == t_amt
                print(f"        振替元の出金 {fa:,}（{calc}）{'＝' if ok else '≠'} 明細 {t_amt:,}"
                      f" {'✓' if ok else '✗'}")
            else:
                a = c.get("txn_line_amt")
                ok = a == t_amt
                print(f"        明細の口座の行 {a if a is None else format(a, ',')} "
                      f"{'＝' if ok else '≠'} 明細 {t_amt:,} {'✓' if ok else '✗'}"
                      f"（振替元の出金 {fa:,}＝{calc}）")
        for w in info["warns"]:
            print("        " + self._um_red(w))

    def _ct_verify(self, info: dict, resp, ctx: dict) -> tuple:
        """送信後GETで検証 → (verified, 表示行, 作った振替の要約 list)。
        明細 status=2・応答 transfer_ids の各振替（振替日＝明細日・振替元＝送信・振替先の口座と金額・
        摘要（末尾の「（API登録）」込み）が送信どおり）。メモタグは振替に保存されない（2026-11-24 実測）
        ので見ない。GET が失敗しても止めない（POST は済んでいる）。"""
        ok, notes, made = True, [], []
        txn = info["txn"] or {}
        tid = info["wallet_txn_id"]
        body = info["body"] or {}
        t2, err = self._wt_try_get(f"/api/1/wallet_txns/{tid}", "wallet_txn")
        if err:
            ok = False
            notes.append(f"✗ 明細の再GET失敗（{err}）")
        elif t2.get("status") == 2:
            notes.append("✓ 明細 status 1→2（消込済み）")
        else:
            ok = False
            notes.append(f"✗ 明細 status={t2.get('status')}（期待 2=消込済み）")
        raw = resp.get("transfer_ids") if isinstance(resp, dict) else None
        ids = [int(x) for x in raw if str(x).isdigit()] if isinstance(raw, list) else []
        if not ids:
            notes.append(f"✗ 応答に transfer_ids が無い: {resp!r}")
            return False, notes, made
        if len(ids) > 1:
            notes.append(f"  応答の transfer_ids が {len(ids)}件（未実測のケース）: {ids}")
        frm = body.get("transfer_from_line") or {}
        sent_from = (frm.get("walletable_type"), frm.get("walletable_id"))
        sent_to = sorted(((t.get("walletable_type"), t.get("walletable_id"), t.get("amount"))
                          for t in body.get("transfer_to_lines") or []), key=repr)
        # 摘要（「（API登録）」の目印込み）は行ごとに GET の to_walletables[].description で照合する
        # （トップレベル description は各行を「, 」で結合した値・将来廃止予定＝見ない）。
        # メモタグは振替に保存されない（2026-11-24 実測）＝検証の条件にしない
        sent_desc = sorted(((t.get("walletable_type"), t.get("walletable_id"), t.get("description") or "")
                            for t in body.get("transfer_to_lines") or []), key=repr)
        got_to, got_desc = [], []
        for xid in ids:
            tr, err = self._wt_try_get(f"/api/1/transfers/{xid}", "transfer")
            if err:
                ok = False
                notes.append(f"✗ transfer {xid} の GET 失敗（{err}）")
                continue
            rows = [r for r in tr.get("to_walletables") or [] if isinstance(r, dict)]
            if not rows and tr.get("to_walletable_type"):
                rows = [{"type": tr.get("to_walletable_type"), "id": tr.get("to_walletable_id"),
                         "amount": tr.get("amount"), "description": tr.get("description")}]
            got_to.extend((r.get("type"), r.get("id"), self._num(r.get("amount"))) for r in rows)
            got_desc.extend((r.get("type"), r.get("id"), r.get("description") or "") for r in rows)
            f =(tr.get("from_walletable_type"), tr.get("from_walletable_id"))
            why = []
            if tr.get("date") != txn.get("date"):
                why.append(f"振替日 {tr.get('date')} が明細日 {txn.get('date')} と違う")
            if len(ids) == 1 and f != sent_from:
                why.append(f"振替元が送信 {sent_from[0]}:{sent_from[1]} と違う")
            ok = ok and not why
            to_s = "、".join(f"{self._wt_wallet_label(ctx, r.get('type'), r.get('id'))} "
                             f"{self._num(r.get('amount')):,}" for r in rows)
            notes.append(f"{'✓' if not why else '✗'} transfer {xid} {tr.get('date')} "
                         f"{self._wt_wallet_label(ctx, f[0], f[1])} → {to_s}"
                         f"（amount {self._num(tr.get('amount')):,}）"
                         + (f" — {'／'.join(why)}" if why else ""))
            made.append({"id": xid, "date": tr.get("date"),
                         "from": {"type": f[0], "id": f[1]},
                         "to_walletables": [{"type": r.get("type"), "id": r.get("id"),
                                             "amount": r.get("amount")} for r in rows],
                         "amount": tr.get("amount")})
        if made:
            got = sorted(got_to, key=repr)
            if got == sent_to:
                notes.append(f"✓ 振替先 {len(got)}行（口座・金額）が送信どおり")
            else:
                ok = False
                notes.append(f"✗ 振替先が送信と違う: 送信 {sent_to} / 登録 {got}")
            gd = sorted(got_desc, key=repr)
            if gd == sent_desc:
                notes.append(f"✓ 振替先の摘要 {len(gd)}行が送信どおり（末尾の{self._CT_API_MARK}込み）")
            else:
                ok = False
                notes.append(f"✗ 振替先の摘要が送信と違う: 送信 {sent_desc} / 登録 {gd}")
        if body.get("charge_lines"):
            notes.append("  手数料行（charge_lines）の計上先・tag_ids が保存されるかは未実測 — "
                         "Web UI で確認すること")
        return ok, notes, made

    def create_transfer_from_wallet_txns(self, items: list, dry_run: bool = False,
                                         stop_on_error: bool = False,
                                         job_path: str = None) -> list[dict]:
        """消込待ちの口座明細から口座振替を作って消し込む（POST /api/1/wallet_txns/{id}/create_transfer）。

        items: [{"wallet_txn_id": 明細ID,
                 "transfer_from_line": {walletable_type, walletable_id, walletable_tags?},
                 "transfer_to_lines": [{walletable_type, walletable_id, amount, description?,
                                        walletable_tags?}],
                 "charge_lines"?: [{account_item_id, amount, line_type(paid/received), tax_code,
                                    vat?, description?, item_id?, section_id?, partner_id?, tag_ids?}]}]
          形は API の body のまま（walletable_tags = {item_id, section_id, partner_id, tag_ids,
          segment_N_tag_id}）。振替日の項目は無い（明細日）。charge_lines の tax_code は CLI では必須
          （推測禁止）。
          出金明細: transfer_from_line＝明細の口座・振替先＝相手口座。
            振替元の出金 = sum(振替先.amount) + sum(paid) − sum(received) == 明細金額
          入金明細: transfer_to_lines に明細の口座の行（amount == 明細金額）・振替元＝相手口座。

        dry_run（既定の確認表）: すべて GET で検証する。
          - 明細: status == 1（2/3/4/6 は ✗）。日付・入出金・金額・口座・摘要を表示
          - 向き（出金→振替元＝明細の口座／入金→振替先に明細の口座）と上の金額式
          - 口座の実在（walletables の type と id の組）・振替元と振替先の同一口座・振替先の重複は ✗
          - 手数料行の科目・税区分（・タグの取引先/部門/品目）の実在
          - API登録の目印: 振替先の各行の description 末尾に「（API登録）」を自動で付ける（既にあれば
            付けない・省略時は目印だけ・付けて1024字を超えたら ✗）。振替にメモタグは保存されない
            （2026-11-24 実測）ので振替元・振替先の walletable_tags にはタグを足さない（ジョブに書いた分は
            そのまま送る）。手数料行の tag_ids には API登録タグを足す（保存されるかは未実測）
          - 相手口座が bank_account / credit_card なら赤字警告（相手側の明細の扱いは未実測）
          - 同じ日・明細の口座が絡む・同額の振替が既にあれば赤字警告（二重登録の防止）
          - ジョブ内で同じ明細が重複したら関係する全 item を ✗
        本実行: 送る直前に同じ検証をやり直す → POST（クエリなし・body に company_id）→ 応答 transfer_ids →
          送信後GET（明細 status=2・各振替の振替日/振替元/振替先の口座・金額・摘要）で検証して結果表。
          400/404/409 は本文を出して次へ（stop_on_error に従う）。プラン限定・401/403・429・5xx・通信断は
          **全体停止**（自動リトライなし）。結果は `<job>.result.json` に追記保存。
        ロットID: 振替には管理番号が無い＝付けない（bulk_create_transfers と同じ）。作った振替の ID は
          result.json と監査ログ（event=created_ids・kind=transfer）に残す。
        取消: ① reset_wallet_txns で明細を未消込へ戻す ② 振替が残っていれば bulk_delete_transfers
          （reset 後に振替が残るかは**未実測**。結果表に取消 job 例を出す）。
        """
        if not isinstance(items, list) or not items:
            raise ValueError("items (非空list) が必須")
        total = len(items)
        mode = "DRY-RUN" if dry_run else "実行"
        print(f"[create_transfer_from_wallet_txns] {total}件 / company_id={self.company_id}"
              f" / dry_run={dry_run}")
        norm = [self._strip_none(it) if isinstance(it, dict) else it for it in items]
        static = {k: self._ct_static_errors(it) for k, it in enumerate(norm)}
        for k, errs in self._wt_dup_txn_errors(norm).items():
            static[k].extend(errs)
        ctx = self._ct_context(norm)
        self._ct_transfer_cache = {}       # 同日の振替一覧は 1 op 実行ごとに取り直す
        results = []
        run = {"run_id": datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex(),
               "op": "create_transfer_from_wallet_txns",
               "ts": datetime.now().isoformat(timespec="seconds"), "lot_id": None, "items": []}

        def _record(rec: dict):
            if dry_run:
                return
            run["items"].append({**rec, "ts": datetime.now().isoformat(timespec="seconds")})
            _save_result_run(job_path, "create_transfer_from_wallet_txns", self.company_id, run)

        for i, it in enumerate(norm, 1):
            tid = it.get("wallet_txn_id") if isinstance(it, dict) else None
            if static[i - 1]:
                print(f"  [{i}/{total}] ✗ {mode} create_transfer wallet_txn={tid}: ジョブの形が不正")
                for m in static[i - 1]:
                    print(f"        ✗ {m}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "errors": static[i - 1]})
                if stop_on_error:
                    break
                continue
            try:
                errs, info = self._ct_check(it, ctx)
            except _ReconcileFatal as e:
                print(f"  [{i}/{total}] ✗ 全体停止: {e}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "error": str(e), "fatal": True})
                _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": False,
                         "error": str(e)})
                break
            self._ct_print(i, total, info, ctx, mode)
            if errs:
                for m in errs:
                    print(f"        ✗ {m}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False, "errors": errs})
                _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": False,
                         "error": "; ".join(errs)})
                if stop_on_error:
                    break
                continue
            if dry_run:
                results.append({"index": i, "wallet_txn_id": tid, "success": None, "dry_run": True,
                                "body": info["body"], "warns": list(info["warns"])})
                continue
            # ── 本実行 ──
            try:
                resp = self.post(f"/api/1/wallet_txns/{tid}/create_transfer", info["body"],
                                 company_query=False)
            except Exception as e:
                code, ebody = self._http_error_info(e)
                fatal = self._wt_fatal_reason(code, ebody)
                if fatal:
                    print(f"        ✗ 全体停止（リトライしない）: {fatal}")
                    t_now, _ = self._wt_try_get(f"/api/1/wallet_txns/{tid}", "wallet_txn")
                    if t_now:
                        print(f"        現在の明細 status={t_now.get('status')}"
                              f"（{self._WT_STATUS_LABELS.get(t_now.get('status'), '不明')}）"
                              f"— dry_run をやり直して現状を確認すること（2 なら振替が作られている）")
                    results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                    "error": fatal, "fatal": True, "http_status": code})
                    _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": True,
                             "error": fatal, "http_status": code})
                    break
                msg = (f"HTTP {code}" + ("（既に消込済み等の競合）。リトライしない" if code == 409 else ""))
                print(f"        ✗ {msg}: {(ebody or '')[:500]}")
                results.append({"index": i, "wallet_txn_id": tid, "success": False,
                                "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code})
                _record({"index": i, "wallet_txn_id": tid, "success": False, "posted": True,
                         "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code})
                if stop_on_error:
                    break
                continue
            verified, notes, made = self._ct_verify(info, resp, ctx)
            transfer_ids = [m["id"] for m in made] or (
                [int(x) for x in resp.get("transfer_ids") or [] if str(x).isdigit()]
                if isinstance(resp, dict) else [])
            print(f"        → ✓ 振替登録 transfer_ids="
                  f"{resp.get('transfer_ids') if isinstance(resp, dict) else '?'}")
            for n in notes:
                print("          " + n)
            if not verified:
                print("          " + self._um_red("⚠ 送信後の検証が合わない — Web UI と GET で現状を確認"))
            body = info["body"]
            results.append({"index": i, "wallet_txn_id": tid, "success": True, "verified": verified,
                            "transfer_ids": transfer_ids, "response": resp, "transfers": made})
            _record({"index": i, "wallet_txn_id": tid, "transfer_ids": transfer_ids,
                     "date": (info["txn"] or {}).get("date"),
                     "amount": (info["txn"] or {}).get("amount"),
                     "transfer_from_line": body.get("transfer_from_line"),
                     "transfer_to_lines": body.get("transfer_to_lines"),
                     "charge_lines": body.get("charge_lines"),
                     "success": True, "posted": True, "verified": verified})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        vng = sum(1 for r in results if r.get("success") is True and r.get("verified") is False)
        nw = sum(1 for r in results if r.get("warns"))
        if not dry_run and results:
            print("  ── 結果表 ──")
            for r in results:
                if r.get("success") is True:
                    print(f"  [{r['index']}/{total}] ✓ wallet_txn={r['wallet_txn_id']}"
                          f" transfer_ids={r.get('transfer_ids')} 検証{'OK' if r.get('verified') else 'NG'}")
                else:
                    why = r.get("error") or "; ".join(r.get("errors") or [])
                    print(f"  [{r['index']}/{total}] ✗ wallet_txn={r.get('wallet_txn_id')} {why[:160]}")
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}" + (f" 警告あり={nw}" if nw else "")
              + (f" 検証NG={vng}" if vng else ""))
        done = [r for r in results if r.get("success") is True]
        if not dry_run and done:
            if job_path:
                print(f"  → 結果を保存: {_result_path(job_path)}")
            new_ids = [x for r in done for x in r.get("transfer_ids") or []]
            print("  取消 job 例（reset 後に振替が残るかは未実測）: ① " + json.dumps(
                {"op": "reset_wallet_txns", "company_id": self.company_id,
                 "ids": [r["wallet_txn_id"] for r in done]}, ensure_ascii=False))
            print("    ② reset 後に振替が残っていれば: " + json.dumps(
                {"op": "bulk_delete_transfers", "company_id": self.company_id, "ids": new_ids},
                ensure_ascii=False))
            if new_ids:
                # 振替には管理番号が無い（ロットを載せる先が無い）→ 作った ID を監査ログに1行残す
                _write_audit_log({
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "source": "freee_client",
                    "event": "created_ids",
                    "op": "create_transfer_from_wallet_txns",
                    "kind": "transfer",
                    "company_id": self.company_id,
                    "count": len(new_ids),
                    "ids": new_ids,
                    "wallet_txn_ids": [r["wallet_txn_id"] for r in done],
                    "job": job_path,
                    "session_id": os.environ.get("CLAUDE_SESSION_ID"),
                })
                print(f"  → 作った振替 {len(new_ids)}件の ID を監査ログへ追記（event=created_ids）")
        return results

    def apply_user_matchers(self, ids: list, dry_run: bool = False, wait_seconds: int = 60,
                            job_path: str = None) -> list[dict]:
        """指定した消込待ちの明細に、未適用の自動登録ルールを一括適用する（POST /api/1/user_matchers/apply）。

        ids: 明細ID（wallet_txn_ids・1〜1000件）。**1回の POST で全件を送る**（item ごとの POST ではない）。
        dry_run: 各明細を GET（status=1 以外は ✗＝API はスキップするが、意図しない指定を止める。404＝この
          事業所に無い明細は ✗＝API は1件でも混ざると全体が400）。有効な自動登録ルール数（act 別）を表示し、
          消込型（act=7）があれば赤字で警告。ジョブ内の重複・非整数も ✗。
        本実行: 送る直前に同じ検証をやり直し、✗ が1件でもあれば**送らない**（確認表と違う集合を送らない）→
          POST（クエリなし・body に company_id と wallet_txn_ids）→ **非同期**なので
          _APPLY_POLL_INTERVAL（3）秒間隔で変化していない明細を再GETし、wait_seconds（既定60・0〜600）まで
          status の変化（1→2 等）を待つ。全件変化したら打ち切る。
          結果表: 2=ルールで消込/登録済み・1のまま（該当ルールなし／推測型ルール／処理中）・3/4/6 を明細ごとに。
          1のままの件数を警告し、最後に「消込型ルール（act=7）は古い deal に当たりうる → detect_tsukizure」を案内。
          `<job>.result.json` に送信前後の status を保存。
        エラー: プラン限定・401/403・429・5xx・通信断は全体停止、400 は本文を表示（いずれも1回の POST
          なので全件が失敗扱い）。エラー時も各明細の現在の status を1回だけ表示する。
        """
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids (非空list of 明細ID) が必須")
        if len(ids) > self._APPLY_MAX_IDS:
            raise ValueError(f"ids は {self._APPLY_MAX_IDS}件まで（API の maxItems）: {len(ids)}件")
        if (not isinstance(wait_seconds, int) or isinstance(wait_seconds, bool)
                or not 0 <= wait_seconds <= self._APPLY_MAX_WAIT):
            raise ValueError(f"wait_seconds は 0〜{self._APPLY_MAX_WAIT} の整数: {wait_seconds!r}")
        total = len(ids)
        mode = "DRY-RUN" if dry_run else "実行"
        itv = self._APPLY_POLL_INTERVAL
        print(f"[apply_user_matchers] {total}件 / company_id={self.company_id} / dry_run={dry_run}")
        print(f"  非同期: 送信後 {itv}秒間隔で最大 {wait_seconds}秒、変化していない明細を再GETして"
              f" status の変化を待つ（wait_seconds）")
        ctx = self._wt_wallet_context()
        act7 = None
        try:
            rules = [r for r in self.get_user_matchers(active="active") if isinstance(r, dict)]
        except Exception as e:
            code, ebody = self._http_error_info(e)
            fatal = self._wt_fatal_reason(code, ebody)
            if fatal:
                print(f"  ✗ 全体停止（自動登録ルール一覧の GET）: {fatal}")
                return [{"index": 0, "success": False, "error": fatal, "fatal": True}]
            print(f"  ⚠ 自動登録ルールの一覧を取得できない（HTTP {code}）— 件数は表示しない")
        else:
            by_act = defaultdict(int)
            for r in rules:
                by_act[r.get("act")] += 1
            parts = [f"act={a}「{self._UM_ACT_LABELS.get(a, '?')}」{n}"
                     for a, n in sorted(by_act.items(), key=lambda kv: repr(kv[0]))]
            print(f"  [自動登録ルール] 有効 {len(rules)}件" + (f"（{' / '.join(parts)}）" if parts else ""))
            act7 = by_act.get(7, 0)
            if act7:
                print(self._um_red(
                    f"  ⚠ 消込型ルール（act=7「未決済取引の消込を登録」）が {act7}件 — 金額が近い順に"
                    f"古い未決済 deal に当たりうる。適用後に detect_tsukizure を流すこと"))
        cnt = defaultdict(int)
        for _id in ids:
            cnt[_id if self._is_pos_int(_id) else repr(_id)] += 1
        results, targets, fatal_hit = [], [], False
        for i, _id in enumerate(ids, 1):
            if not self._is_pos_int(_id):
                print(f"  [{i}/{total}] ✗ 明細ID が正の整数でない: {_id!r}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": "not int"})
                continue
            if cnt[_id] > 1:
                print(f"  [{i}/{total}] ✗ 明細 {_id} が ids 内で重複")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": "ids 内で重複"})
                continue
            try:
                txn, gerr = self._wt_get_one(f"/api/1/wallet_txns/{_id}", "wallet_txn")
            except _ReconcileFatal as e:
                print(f"  [{i}/{total}] ✗ 全体停止: {e}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": str(e), "fatal": True})
                fatal_hit = True
                break
            if gerr:
                msg = (f"取得できない（{gerr}）— この事業所に無い明細IDが1件でも混ざると apply は全体が400")
                print(f"  [{i}/{total}] ✗ {mode} apply wallet_txn={_id}: {msg}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": msg})
                continue
            st = txn.get("status")
            head = (f"  [{i}/{total}] {mode} apply wallet_txn={_id} {self._wt_txn_head(txn, ctx)}"
                    f" status {st}（{self._WT_STATUS_LABELS.get(st, '不明')}）")
            if st != 1:
                print(head)
                msg = ("apply の対象は 1=消込待ち だけ（API は黙ってスキップするが、意図しない指定なので"
                       "ジョブから外す）")
                print(f"        ✗ {msg}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": msg,
                                "status_before": st})
                continue
            print(head + " → ルール適用の対象")
            targets.append((i, _id, txn))
        n_bad = sum(1 for r in results if r.get("success") is False)
        if fatal_hit:
            for i, _id, txn in targets:
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": "送信しない（全体停止）", "status_before": 1})
            results.sort(key=lambda r: r.get("index", 0))
            print(f"  → 結果: 全体停止（{mode}・送信なし）")
            return results
        if dry_run:
            for i, _id, txn in targets:
                results.append({"index": i, "wallet_txn_id": _id, "success": None, "dry_run": True,
                                "status_before": 1})
            results.sort(key=lambda r: r.get("index", 0))
            print(f"  → 結果: 対象 {len(targets)}件（1回の POST でまとめて送る） ✗{n_bad}"
                  f" dry-run={len(targets)}")
            return results
        run = {"run_id": datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex(),
               "op": "apply_user_matchers", "ts": datetime.now().isoformat(timespec="seconds"),
               "wait_seconds": wait_seconds, "items": []}
        if n_bad:
            print(self._um_red(f"  ✗ 送る直前の検証で ✗ が {n_bad}件 → **送信しない**（apply は全明細を1回の"
                               f"POSTで送る＝確認表と違う集合を送らない）。dry_run をやり直すこと"))
            for i, _id, txn in targets:
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": "送信中止（他の明細の検証NG）", "status_before": 1})
            results.sort(key=lambda r: r.get("index", 0))
            return results
        send_ids = [t[1] for t in targets]
        try:
            resp = self.post("/api/1/user_matchers/apply",
                             {"company_id": self.company_id, "wallet_txn_ids": send_ids},
                             company_query=False)
        except Exception as e:
            code, ebody = self._http_error_info(e)
            fatal = self._wt_fatal_reason(code, ebody)
            msg = fatal or (f"HTTP {code}" + ("（事業所に無い明細IDが混ざると全体が400）" if code == 400 else "")
                            + f": {(ebody or '')[:500]}")
            print(f"        ✗ {'全体停止（リトライしない）: ' if fatal else ''}{msg}")
            print("        現在の明細 status（1回だけ GET）:")
            for i, _id, txn in targets:
                t_now, err = self._wt_try_get(f"/api/1/wallet_txns/{_id}", "wallet_txn")
                st_now = (t_now or {}).get("status")
                print(f"          wallet_txn={_id} status={st_now if not err else '?'}"
                      + (f"（{self._WT_STATUS_LABELS.get(st_now, '不明')}）" if not err else f" {err}"))
                rec = {"index": i, "wallet_txn_id": _id, "success": False, "error": msg,
                       "http_status": code, "status_before": 1, "status_after": st_now}
                if fatal:
                    rec["fatal"] = True
                results.append(rec)
                run["items"].append({**rec, "posted": True,
                                     "ts": datetime.now().isoformat(timespec="seconds")})
            _save_result_run(job_path, "apply_user_matchers", self.company_id, run)
            return results
        print(f"  → 送信 200（非同期。応答 {resp!r}）— ここから status の変化を待つ")
        after = {t[1]: t[2] for t in targets}
        pending = set(send_ids)
        max_polls = -(-wait_seconds // itv)
        polls = 0

        def _poll(id_set):
            for _id in sorted(id_set):
                t, err = self._wt_try_get(f"/api/1/wallet_txns/{_id}", "wallet_txn")
                if t:
                    after[_id] = t
                    if t.get("status") != 1:
                        pending.discard(_id)

        if max_polls == 0:
            _poll(set(send_ids))       # 待たずに1回だけ見る
        while pending and polls < max_polls:
            self._wt_sleep(itv)
            polls += 1
            _poll(set(pending))
        changed = len(send_ids) - len(pending)
        print(f"  → 待機 {polls * itv}秒（再GET {polls}回）: 変化 {changed}/{len(send_ids)}件"
              + ("（全件変化したので打切り）" if not pending else ""))
        labels = {2: "2=ルールで消込/登録済み", 1: "1のまま（該当ルールなし／推測型ルール／処理中）",
                  3: "3=無視（無視ルール）", 4: "4=消込中（一部だけ取引登録）", 6: "6=対象外"}
        print("  ── 結果表 ──")
        tally = defaultdict(int)
        for i, _id, txn in targets:
            t = after.get(_id) or {}
            st2 = t.get("status")
            tally[st2] += 1
            print(f"  [{i}/{total}] wallet_txn={_id} {self._wt_txn_head(txn, ctx)} status 1→{st2}"
                  f" {labels.get(st2, '不明')}" + (" rule_matched" if t.get("rule_matched") else ""))
            rec = {"index": i, "wallet_txn_id": _id, "success": True, "status_before": 1,
                   "status_after": st2, "changed": st2 != 1, "rule_matched": t.get("rule_matched")}
            results.append(rec)
            run["items"].append({**rec, "posted": True,
                                 "ts": datetime.now().isoformat(timespec="seconds")})
        run["waited_seconds"] = polls * itv
        _save_result_run(job_path, "apply_user_matchers", self.company_id, run)
        results.sort(key=lambda r: r.get("index", 0))
        print("  → 結果: " + " / ".join(f"{labels.get(s, f'status={s}')} {n}件"
                                       for s, n in sorted(tally.items(), key=lambda kv: repr(kv[0]))))
        if tally.get(1):
            print(self._um_red(
                f"  ⚠ 1のまま {tally[1]}件: 該当ルールなし・推測型ルール（act=0 等は status を変えない）・"
                f"まだ処理中のいずれか。時間をおいて GET するか Web UI で確認"))
        if job_path:
            print(f"  → 結果を保存: {_result_path(job_path)}")
        print(self._um_red(
            "  ⚠ 消込型ルール（act=7）は「金額が近い順」で古い未決済 deal に当たりうる（実害あり）"
            + (f"・この事業所の有効な act=7 は {act7}件" if act7 is not None else "")
            + " → 月ズレ検出を流す: " + json.dumps(
                {"op": "detect_tsukizure", "company_id": self.company_id, "months_back": 3},
                ensure_ascii=False)))
        return results

    def ignore_wallet_txns(self, ids: list, dry_run: bool = False, stop_on_error: bool = False,
                           job_path: str = None) -> list[dict]:
        """消込待ちの口座明細を「無視」にする（POST /api/1/wallet_txns/{id}/ignore）。

        dry_run: 各明細を GET。status 1（消込待ち）→ 対象／3（無視）→「既に無視」で skip／
          2（消込済み）→ ✗（API で無視できない。先に reset_wallet_txns）／4（消込中）・6（対象外）ほか → ✗。
          ids の重複・非整数も ✗。
        本実行: 送る直前に再GET → POST（クエリなし・body に company_id）→ 送信後GET で status == 3。
        エラー: プラン限定・401/403・429・5xx・通信断は全体停止。400/404/409 は本文を出して次へ
          （stop_on_error に従う）。結果は `<job>.result.json` に保存。取消は reset_wallet_txns（3→1）。
        """
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids (非空list of 明細ID) が必須")
        total = len(ids)
        mode = "DRY-RUN" if dry_run else "実行"
        print(f"[ignore_wallet_txns] {total}件 / company_id={self.company_id} / dry_run={dry_run}")
        ctx = self._wt_wallet_context()
        cnt = defaultdict(int)
        for _id in ids:
            cnt[_id if self._is_pos_int(_id) else repr(_id)] += 1
        results = []
        run = {"run_id": datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex(),
               "op": "ignore_wallet_txns", "ts": datetime.now().isoformat(timespec="seconds"),
               "items": []}

        def _record(rec: dict):
            if dry_run:
                return
            run["items"].append({**rec, "ts": datetime.now().isoformat(timespec="seconds")})
            _save_result_run(job_path, "ignore_wallet_txns", self.company_id, run)

        for i, _id in enumerate(ids, 1):
            if not self._is_pos_int(_id):
                print(f"  [{i}/{total}] ✗ 明細ID が正の整数でない: {_id!r}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": "not int"})
                if stop_on_error:
                    break
                continue
            if cnt[_id] > 1:
                print(f"  [{i}/{total}] ✗ 明細 {_id} が ids 内で重複")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": "ids 内で重複"})
                if stop_on_error:
                    break
                continue
            try:
                txn, gerr = self._wt_get_one(f"/api/1/wallet_txns/{_id}", "wallet_txn")
            except _ReconcileFatal as e:
                print(f"  [{i}/{total}] ✗ 全体停止: {e}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": str(e), "fatal": True})
                break
            if gerr:
                print(f"  [{i}/{total}] ✗ {mode} ignore wallet_txn={_id}: 取得できない（{gerr}）")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": gerr})
                if stop_on_error:
                    break
                continue
            st = txn.get("status")
            head = (f"  [{i}/{total}] {mode} ignore wallet_txn={_id} {self._wt_txn_head(txn, ctx)}"
                    f" status {st}（{self._WT_STATUS_LABELS.get(st, '不明')}）")
            if st == 3:
                print(head + " → 既に無視（skip）")
                results.append({"index": i, "wallet_txn_id": _id, "success": None, "skipped": True})
                continue
            if st != 1:
                print(head)
                msg = ("消込済み(2)は無視にできない（API 不可）。先に reset_wallet_txns で未消込に戻す"
                       if st == 2 else "ignore の対象は 1=消込待ち だけ（4=消込中・6=対象外 は Web UI で確認）")
                print(f"        ✗ {msg}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False, "error": msg})
                if stop_on_error:
                    break
                continue
            print(head + " → 3（無視）にする")
            if dry_run:
                results.append({"index": i, "wallet_txn_id": _id, "success": None, "dry_run": True,
                                "status_before": st})
                continue
            try:
                self.post(f"/api/1/wallet_txns/{_id}/ignore", {"company_id": self.company_id},
                          company_query=False)
            except Exception as e:
                code, ebody = self._http_error_info(e)
                fatal = self._wt_fatal_reason(code, ebody)
                if fatal:
                    print(f"        ✗ 全体停止（リトライしない）: {fatal}")
                    results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                    "error": fatal, "fatal": True, "http_status": code})
                    _record({"index": i, "wallet_txn_id": _id, "success": False, "posted": True,
                             "error": fatal, "http_status": code, "status_before": st})
                    break
                msg = f"HTTP {code}"
                print(f"        ✗ {msg}: {(ebody or '')[:500]}")
                results.append({"index": i, "wallet_txn_id": _id, "success": False,
                                "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code})
                _record({"index": i, "wallet_txn_id": _id, "success": False, "posted": True,
                         "error": f"{msg}: {(ebody or '')[:500]}", "http_status": code,
                         "status_before": st})
                if stop_on_error:
                    break
                continue
            t2, err = self._wt_try_get(f"/api/1/wallet_txns/{_id}", "wallet_txn")
            st2 = (t2 or {}).get("status")
            verified = st2 == 3
            print(f"        → ✓ ignore 送信 / 明細 status {st}→{st2 if not err else '?'}"
                  f" {'✓' if verified else '✗（期待 3=無視）'}" + (f" 再GET失敗 {err}" if err else ""))
            results.append({"index": i, "wallet_txn_id": _id, "success": True, "verified": verified,
                            "status_before": st, "status_after": st2})
            _record({"index": i, "wallet_txn_id": _id, "success": True, "posted": True,
                     "verified": verified, "status_before": st, "status_after": st2})

        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        sk = sum(1 for r in results if r.get("skipped"))
        dr = sum(1 for r in results if r.get("dry_run"))
        vng = sum(1 for r in results if r.get("success") is True and r.get("verified") is False)
        print(f"  → 結果: ✓{ok} ✗{ng} skip={sk} dry-run={dr}" + (f" 検証NG={vng}" if vng else ""))
        done_ids = [r["wallet_txn_id"] for r in results if r.get("success") is True]
        if not dry_run and done_ids:
            if job_path:
                print(f"  → 結果を保存: {_result_path(job_path)}")
            print("  取消 job 例（無視 → 未消込）: " + json.dumps(
                {"op": "reset_wallet_txns", "company_id": self.company_id, "ids": done_ids},
                ensure_ascii=False))
        return results

    # ════════ user_matchers（自動登録ルール）CRUD ════════
    #
    # OpenAPI 一次確認済 2026-07-31 (reference/openapi/.../api-schema.json):
    #   GET/POST        /api/1/user_matchers       … company_id は **query**(required=true)
    #   GET/PUT/DELETE  /api/1/user_matchers/{id}  … company_id は **query**(required=true)
    #   - requestBody に company_id プロパティは**存在しない**（body に入れない）。
    #     旧 auto_rules_guide.md の「company_id は body」は誤記 → 2026-07-31 修正済。
    #     _request() が query に company_id を自動付与するが、ここでは call 側でも明示する。
    #   - index のレスポンスキーは **"data"**（user_matchers ではない）。limit最大100・offsetページング。
    #   - index の active 既定は "active"(有効のみ) → 棚卸し・存在判定は active="all" が必須。
    #   - body の必須6項目: act / active / condition / description / entry_side_str / priority
    #   - フィールドは**すべて名前ベース**。account_item_id / tag_ids 等のIDフィールドは存在しない。
    #     未登録名を指定すると「サイレントに新規マスタを作成」される（OpenAPI 明記）ため事前照合する。
    #     停止する(error): account_item_name / partner_name / item_name / section_name
    #       … 誤ると金額が別科目・別取引先に載る＝実害が出るので投入前に止める。
    #     警告のみ(warning): default_tag_names / walletable
    #       … メモタグは金額を誤った経路に乗せないので許容し、確認表で視認して判断する。
    #         walletable は表記ゆれだとルールが発火しないだけなので同様に警告止まり。
    #     （_um_check_names の実装が正。errors/warnings の切り分けはそちらと一致させること）
    #   - act=5,6,7,8,9 は API 非対応: show(GET)/create/update すべて400。
    #     DELETE も 400 実測（2026-07）＝ Web UI 専用。
    #     ただし index(一覧GET) には act=5〜9 も返る → 存在判定は index で行う。
    _UM_PATH = "/api/1/user_matchers"
    _UM_REQUIRED_FIELDS = ("act", "active", "condition", "description",
                           "entry_side_str", "priority")
    _UM_ACT_SUPPORTED = (0, 1, 2, 3, 4, 10, 11, 12)
    _UM_ACT_UNSUPPORTED = (5, 6, 7, 8, 9)
    _UM_ACT_LABELS = {
        0: "取引を推測", 1: "取引を登録", 2: "振替を推測", 3: "振替を登録",
        4: "無視する取引を登録",
        5: "取引テンプレートを推測", 6: "未決済取引の消込を推測", 7: "未決済取引の消込を登録",
        8: "一括振込ファイル消込を推測", 9: "一括振込ファイル消込を登録",
        10: "無視する取引を推測", 11: "プライベート取引を推測", 12: "プライベート取引を登録",
    }
    _UM_CONDITION_LABELS = {0: "部分一致", 1: "前方一致", 2: "後方一致",
                            3: "完全一致", 4: "指定なし"}
    # POST/PUT requestBody の有効プロパティ（OpenAPI 準拠・表示順もこの順）
    _UM_BODY_ALLOWED = (
        "act", "active", "condition", "description", "entry_side_str", "priority",
        "tax_name", "walletable", "card_label", "card_label_id", "transfer_walletable",
        "min_amount", "max_amount", "deal_description",
        "qualified_invoice_setting", "suggest_tax_from_walletable_invoice",
        "account_item_name", "partner_name", "item_name", "section_name",
        "division_tag_1_name", "division_tag_2_name", "division_tag_3_name",
        "default_tag_names",
    )
    # 名前ベースフィールド → load_context のリソース名（未登録名はエラーで停止する対象）
    _UM_NAME_FIELD_MAP = {
        "account_item_name": "account_items",
        "partner_name": "partners",
        "item_name": "items",
        "section_name": "sections",
    }

    @staticmethod
    def _nfc(v):
        """NFC正規化（macOSのNFD濁点分離で「見た目同じなのに不一致」になるのを防ぐ）。"""
        return unicodedata.normalize("NFC", str(v)) if v is not None else None

    @staticmethod
    def _um_red(text: str) -> str:
        """確認表の赤字警告。tty のときだけ ANSI 赤（ログ・パイプでは素のまま）。"""
        try:
            if sys.stdout.isatty():
                return f"\033[31m{text}\033[0m"
        except Exception:
            pass
        return text

    @staticmethod
    def _um_disp(key: str, val):
        """確認表用の値表示（act/condition はラベル付き）。"""
        if key == "act":
            return f"{val}({FreeeClient._UM_ACT_LABELS.get(val, '?')})"
        if key == "condition":
            return f"{val}({FreeeClient._UM_CONDITION_LABELS.get(val, '?')})"
        return repr(val) if isinstance(val, str) else str(val)

    @staticmethod
    def _um_act_block_reason(act) -> str | None:
        """act がAPI非対応なら理由文字列、対応なら None（純関数・オフラインテスト対象）。"""
        if act in FreeeClient._UM_ACT_UNSUPPORTED:
            label = FreeeClient._UM_ACT_LABELS.get(act, "?")
            return (f"act={act}({label}) は freee API 非対応"
                    f"（show/create/update は400・DELETEも400実測 2026-07-29）。"
                    f"作り直すなら Web UI で削除→POST だが、act=5〜9 は POST の enum 外＝"
                    f"**Web UI 専用**。CLIでは扱えない")
        if act is not None and act not in FreeeClient._UM_ACT_SUPPORTED:
            return f"act={act} は不正（対応: {list(FreeeClient._UM_ACT_SUPPORTED)}）"
        return None

    @staticmethod
    def _um_index_by_id(index: list) -> dict:
        """index(list) → {id(int): row}（純関数）。"""
        out = {}
        for r in index or []:
            if not isinstance(r, dict):
                continue
            rid = r.get("id")
            try:
                out[int(rid)] = r
            except (TypeError, ValueError):
                continue
        return out

    @staticmethod
    def _um_dup_descriptions(description, index: list, exclude_id=None) -> list[dict]:
        """description が既存ルールと重複しているものを返す（NFC比較・純関数）。
        freee は同一マッチ条件のルールがあると POST/PUT を400
        「既にマッチするルールが存在します」で拒否する（2026-07-21 実測）。"""
        if not description:
            return []
        key = FreeeClient._nfc(description)
        hits = []
        for r in index or []:
            if not isinstance(r, dict):
                continue
            if exclude_id is not None and str(r.get("id")) == str(exclude_id):
                continue
            if FreeeClient._nfc(r.get("description")) == key:
                hits.append(r)
        return hits

    @staticmethod
    def _um_dup_key(it) -> tuple | None:
        """同一ジョブ内重複の判定キー（NFC）: (description, entry_side_str, walletable)。
        description が無ければ None（判定しない）。2026-11-12 実測: description が同じでも
        entry_side（入金/出金）違いは別ルールとして作成できる（実測: act=3「カード」入金・出金の
        2本が両方作成でき実害なし）→ 3つ全部が同じときだけ重複とみなす。walletable 未指定は '' で比較。"""
        if not isinstance(it, dict) or not it.get("description"):
            return None
        return (FreeeClient._nfc(it.get("description")),
                it.get("entry_side_str"),
                FreeeClient._nfc(it.get("walletable") or ""))

    @staticmethod
    def _um_dup_item_indexes(items: list) -> dict:
        """**同一ジョブ内**で description・entry_side_str・walletable（口座）が全部同じ item の
        index を返す（NFC比較・純関数・1-based）。戻り値 {_um_dup_key: [index, ...]}（2件以上のみ）。

        既存ルールとの重複は `_um_dup_descriptions`（index 突合）が見るが、index は loop 前に
        1回取得するだけなので items 同士の重複は素通りし、freee が2件目を400
        「既にマッチするルールが存在します」で弾いて**半端に走って停止**する。
        これを dry_run の確認表で予告するための警告用（エラーにはしない。
        description が同じでも条件違いで許容される可能性を否定できないため）。"""
        seen = {}
        for i, it in enumerate(items or [], 1):
            key = FreeeClient._um_dup_key(it)
            if key is None:
                continue
            seen.setdefault(key, []).append(i)
        return {k: v for k, v in seen.items() if len(v) > 1}

    @staticmethod
    def _um_tax_usage(tax_name, index: list) -> int:
        """既存ルールで同じ tax_name を使っている件数（NFC比較・純関数）。
        0件＝新税区分名か表記ゆれの疑い → 確認表で赤字警告（エラーにはしない）。"""
        if not tax_name:
            return 0
        key = FreeeClient._nfc(tax_name)
        return sum(1 for r in (index or [])
                   if isinstance(r, dict) and FreeeClient._nfc(r.get("tax_name")) == key)

    @staticmethod
    def _um_check_names(body: dict, name_sets: dict) -> tuple[list, list]:
        """名前ベースフィールドの存在照合（NFC）。(errors, warnings) を返す純関数。

        errors  : account_item_name / partner_name / item_name / section_name の未登録名
                  （サイレント新規マスタ作成・400 の原因なので投入前に停止する）
        warnings: walletable / default_tag_names の未登録名、および
                  マスタ0件で照合できなかったリソース
        """
        errors, warns = [], []
        for field, res in FreeeClient._UM_NAME_FIELD_MAP.items():
            v = body.get(field)
            if not v:
                continue
            names = name_sets.get(res)
            if not names:
                warns.append(f"{field}: {res} マスタが0件/取得失敗のため名前照合をスキップ")
                continue
            if FreeeClient._nfc(v) not in names:
                errors.append(
                    f"{field}={v!r} は {res} に未登録"
                    f"（未登録名はサイレントに新規作成される/400になる）。"
                    f"GETした正確な表記をコピペすること")
        wal = body.get("walletable")
        if wal:
            names = name_sets.get("walletables")
            if not names:
                warns.append("walletable: walletables マスタが0件/取得失敗のため照合スキップ")
            elif FreeeClient._nfc(wal) not in names:
                warns.append(f"walletable={wal!r} が口座一覧に見当たらない"
                             f"（口座名の表記ゆれだとルールが発火しない）")
        tags = body.get("default_tag_names")
        if tags:
            names = name_sets.get("tags")
            if not names:
                warns.append("default_tag_names: tags マスタが0件/取得失敗のため照合スキップ")
            else:
                for t in tags:
                    if FreeeClient._nfc(t) not in names:
                        warns.append(f"default_tag_names の {t!r} は未登録"
                                     f"（メモタグが新規作成される）")
        return errors, warns

    @staticmethod
    def _um_merge_set(current: dict, changes: dict) -> tuple[dict, dict, list]:
        """PUT用bodyを「現行全量 + set のマージ」で組み立てる純関数。

        戻り値: (body, diff, notes)
          body  : POST/PUT有効プロパティのみ・null除去済み（部分送信によるNULL化を避ける）
          diff  : {key: (旧値, 新値)} 変更キーのみ
          notes : set に null を渡した等の注意（null クリアはfreee側で不可＝無視する）

        ※ 未知キーは敢えて body に残す（validate_before_post が「未知のフィールド」で弾く）。
        """
        body = {k: v for k, v in (current or {}).items()
                if k in FreeeClient._UM_BODY_ALLOWED}
        before = dict(body)
        diff, notes = {}, []
        for k, v in (changes or {}).items():
            if v is None:
                notes.append(f"set.{k}=null は無視（PUTでのnullクリアは非対応）")
                continue
            if k not in FreeeClient._UM_BODY_ALLOWED:
                body[k] = v  # validator に弾かせる（黙って捨てない）
                diff[k] = (before.get(k), v)
                continue
            if before.get(k) != v:
                diff[k] = (before.get(k), v)
            body[k] = v
        body = FreeeClient._strip_none(body)
        return body, diff, notes

    def get_user_matchers(self, active: str = "all", **filters) -> list[dict]:
        """GET /api/1/user_matchers を全件ページング取得（レスポンスキーは "data"）。

        active 既定は API 側が "active"(有効のみ)。棚卸し・存在判定では
        無効ルールも見えないと誤判定するため、本メソッドの既定は "all"。
        filters: walletable / description / act / entry_side_str / created_by 等（OpenAPI準拠）
        """
        # filters に offset/limit が混入するとページング値を毎周上書きして重複取得になる
        # （過去のレビューで見つかった不具合と同型）→ 初期値として取り込み以降はローカルで前進させる
        limit = filters.pop("limit", 100)
        rows, offset = [], filters.pop("offset", 0)
        while True:
            # company_id は query 必須（OpenAPI）。_request も付与するが call側で明示する
            q = {"company_id": self.company_id, "limit": limit, "offset": offset}
            if active:
                q["active"] = active
            q.update({k: v for k, v in filters.items() if v is not None})
            chunk = self.get(self._UM_PATH, q).get("data", [])
            rows.extend(chunk)
            if len(chunk) < limit:
                break
            offset += limit
            if offset > 20000:  # 安全弁
                print("  ⚠ user_matchers が20000件を超えた。ページングを打ち切り")
                break
        return rows

    def _um_index(self, refresh: bool = False) -> list[dict]:
        """user_matchers 一覧のプロセス内キャッシュ（1 op 実行中に何度も引かない）。"""
        cached = getattr(self, "_um_index_cache", None)
        if cached is not None and not refresh:
            return cached
        rows = self.get_user_matchers(active="all")
        self._um_index_cache = rows
        return rows

    def _um_load_name_sets(self, bodies: list) -> dict:
        """items が使っている名前フィールドに対応するマスタだけを load_context で取得し、
        {リソース名: NFC正規化済み name の集合} を返す（存在照合用）。"""
        needs = set()
        for b in bodies:
            src = b.get("set") if isinstance(b, dict) and isinstance(b.get("set"), dict) else b
            if not isinstance(src, dict):
                continue
            for f, res in self._UM_NAME_FIELD_MAP.items():
                if src.get(f):
                    needs.add(res)
            if src.get("walletable"):
                needs.add("walletables")
            if src.get("default_tag_names"):
                needs.add("tags")
        if not needs:
            return {}
        ctx = self.load_context(sorted(needs))
        out = {}
        for res in needs:
            rows = ctx.get(res) or []
            names = {self._nfc(r.get("name")) for r in rows
                     if isinstance(r, dict) and r.get("name")}
            if names:
                out[res] = names
        return out

    def _um_print_warnings(self, warns: list, indent: str = "        "):
        for w in warns:
            print(f"{indent}{self._um_red('⚠ ' + w)}")

    def bulk_create_user_matchers(self, items: list, dry_run: bool = False,
                                  validate: bool = True,
                                  stop_on_error: bool = False,
                                  allow_exempt_mismatch: bool = False) -> list[dict]:
        """自動登録ルールを一括新規作成（POST /api/1/user_matchers）。

        - company_id は **query** に載せる（body には入れない。body に別法人IDが
          書かれていたらエラーで停止＝別法人サイレント登録の防止）
        - act=5〜9 は API 非対応 → dry_run 段階でブロック
        - 名前ベースフィールドは NFC で既存マスタと突合し、未登録名はエラーで停止
        - dry_run は全フィールド表 ＋ description重複警告（**既存ルール／同一ジョブ内の両方**）
          ＋ tax_name の使用実績
        """
        if not isinstance(items, list) or not items:
            raise ValueError("items (非空list) が必須")
        total = len(items)
        print(f"[bulk_create user_matcher] {total}件 / company_id={self.company_id} "
              f"/ dry_run={dry_run}")
        index = []
        try:
            index = self._um_index()
            print(f"  既存ルール index: {len(index)}件（active=all）")
        except Exception as e:
            print(f"  ⚠ 既存ルール一覧の取得に失敗（description重複・税区分実績の確認をスキップ）: {e}")
        name_sets = self._um_load_name_sets(items)
        # 同一ジョブ内の description 重複（index は loop 前の1回取得なので index 突合では拾えない）
        job_dups = self._um_dup_item_indexes(items)

        results = []
        for i, raw in enumerate(items, 1):
            head = f"  [{i}/{total}]"
            if not isinstance(raw, dict):
                print(f"{head} ✗ item は dict が必要: {raw!r}")
                results.append({"index": i, "success": False, "error": "item is not dict"})
                if stop_on_error:
                    break
                continue
            body = dict(raw)
            # company_id は query 専用。body 混入は落とす（別法人IDならエラー）
            if "company_id" in body:
                bid = body.pop("company_id")
                if bid != self.company_id:
                    msg = (f"body.company_id={bid} が実行対象 company_id={self.company_id} と不一致"
                           f"（別法人事故防止のため停止）")
                    print(f"{head} ✗ {msg}")
                    results.append({"index": i, "success": False, "error": msg})
                    if stop_on_error:
                        break
                    continue
                print(f"{head} note: body の company_id は query 専用のため除去（OpenAPI準拠）")
            body = self._strip_none(body)

            errs = []
            if validate:
                # 経過措置（控NN）はルールが日付を持たないので本日の割合で判定される
                errs = self.validate_before_post(
                    body, kind="user_matcher", allow_exempt_mismatch=allow_exempt_mismatch)
            name_errs, name_warns = self._um_check_names(body, name_sets)
            errs = list(errs) + name_errs
            if errs:
                print(f"{head} ⚠ バリデーション失敗: {'; '.join(errs)}")
                results.append({"index": i, "success": False, "errors": errs})
                if stop_on_error:
                    break
                continue

            dups = self._um_dup_descriptions(body.get("description"), index)
            tax_used = self._um_tax_usage(body.get("tax_name"), index)
            job_dup_idx = [n for n in job_dups.get(self._um_dup_key(body), []) if n != i]
            if dry_run:
                print(f"{head} DRY-RUN POST user_matcher description={body.get('description')!r}")
                for k in self._UM_BODY_ALLOWED:
                    if k in body:
                        extra = ""
                        if k == "tax_name":
                            extra = (f"   … 既存ルールでの使用実績 {tax_used}件"
                                     if tax_used else "")
                        print(f"        {k:<36}= {self._um_disp(k, body[k])}{extra}")
                if body.get("tax_name") and tax_used == 0:
                    print("        " + self._um_red(
                        f"⚠ tax_name={body['tax_name']!r} は既存ルールでの使用実績0件。"
                        f"新税区分名か表記ゆれの可能性（要確認・処理は継続）"))
                if dups:
                    print("        " + self._um_red(
                        f"⚠ description重複: 既存 id={[d.get('id') for d in dups]} と同一。"
                        f"freeeが400「既にマッチするルールが存在します」で拒否する可能性"))
                if job_dup_idx:
                    print("        " + self._um_red(
                        f"⚠ description重複(同一ジョブ内): item {job_dup_idx} と同一。"
                        f"freeeが2件目以降を400「既にマッチするルールが存在します」で"
                        f"拒否する可能性（途中で停止する）"))
                self._um_print_warnings(name_warns)
                results.append({"index": i, "success": None, "dry_run": True,
                                "description": body.get("description"),
                                "dup_ids": [d.get("id") for d in dups],
                                "dup_job_indexes": job_dup_idx,
                                "tax_usage": tax_used, "warnings": name_warns})
                continue

            self._um_print_warnings(name_warns)
            try:
                resp = self.post(self._UM_PATH, body,
                                 query={"company_id": self.company_id})
            except Exception as e:
                # 400 は自動リトライしない（重複作成防止）
                print(f"{head} ✗ POST失敗: {e}")
                results.append({"index": i, "success": False, "error": f"POST: {e}"})
                if stop_on_error:
                    break
                continue
            new_id = resp.get("id") if isinstance(resp, dict) else None
            mism = self._um_compare(body, resp if isinstance(resp, dict) else {})
            mark = "✓" if not mism else "⚠"
            print(f"{head} {mark} id={new_id} description={body.get('description')!r}"
                  + (f" / 送信値と応答の相違: {'; '.join(mism)}" if mism else ""))
            results.append({"index": i, "success": True, "id": new_id,
                            "verified": not mism, "mismatch": mism, "response": resp})
        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        return results

    @staticmethod
    def _um_compare(sent: dict, after: dict) -> list[str]:
        """送信body と 応答/再GET を突合し、相違キーの説明リストを返す（純関数）。
        default_tag_names は順序非依存で比較する。"""
        mism = []
        for k, v in (sent or {}).items():
            av = (after or {}).get(k)
            if k == "default_tag_names":
                if sorted(map(str, v or [])) != sorted(map(str, av or [])):
                    mism.append(f"{k}: 送={v!r} 実={av!r}")
                continue
            if av != v:
                mism.append(f"{k}: 送={v!r} 実={av!r}")
        return mism

    def update_user_matchers(self, items: list, dry_run: bool = False,
                             validate: bool = True,
                             stop_on_error: bool = False,
                             allow_exempt_mismatch: bool = False) -> list[dict]:
        """自動登録ルールの部分更新（items = [{"id": N, "set": {変更フィールドのみ}}]）。

        手順（PUTの部分送信で他フィールドがNULL化する事故を構造的に防ぐ）:
          1. index(一覧GET・1回) で対象の act を確認 → act=5〜9 ならブロック
          2. GET /user_matchers/{id} で現行全フィールドを取得
          3. set をマージ（null は無視）→ 有効プロパティのみ・null除去して**全量再送**
          4. dry_run は「変更前→変更後」の差分表（変更キーのみ）
          5. 本実行は PUT → 直後に GET で全フィールド照合
             （変更キー＝新値／非変更キー＝旧値のまま を検証）
        """
        if not isinstance(items, list) or not items:
            raise ValueError("items (非空list) が必須")
        total = len(items)
        print(f"[update user_matcher] {total}件 / company_id={self.company_id} "
              f"/ dry_run={dry_run}")
        index, by_id = [], {}
        try:
            index = self._um_index()
            by_id = self._um_index_by_id(index)
            print(f"  既存ルール index: {len(index)}件（active=all）")
        except Exception as e:
            print(f"  ⚠ 既存ルール一覧の取得に失敗（act事前判定・重複/実績の確認をスキップ）: {e}")
        name_sets = self._um_load_name_sets(items)

        results = []
        for i, item in enumerate(items, 1):
            head = f"  [{i}/{total}]"
            if not isinstance(item, dict):
                print(f"{head} ✗ item は dict が必要: {item!r}")
                results.append({"index": i, "success": False, "error": "item is not dict"})
                if stop_on_error:
                    break
                continue
            mid, changes = item.get("id"), item.get("set")
            try:
                mid = int(mid)
            except (TypeError, ValueError):
                print(f"{head} ✗ id (int) が必須: {item.get('id')!r}")
                results.append({"index": i, "success": False, "error": "id (int) 必須"})
                if stop_on_error:
                    break
                continue
            if not isinstance(changes, dict) or not changes:
                print(f"{head} ✗ set (非空dict) が必須 id={mid}")
                results.append({"index": i, "id": mid, "success": False,
                                "error": "set (非空dict) 必須"})
                if stop_on_error:
                    break
                continue

            # 1. index から act を先に見る（act=5〜9 は show(GET)自体が400になるため）
            idx_row = by_id.get(mid)
            if by_id and idx_row is None:
                msg = "対象IDが既存ルール一覧(active=all)に存在しない"
                print(f"{head} ✗ id={mid}: {msg}")
                results.append({"index": i, "id": mid, "success": False, "error": msg})
                if stop_on_error:
                    break
                continue
            block = self._um_act_block_reason((idx_row or {}).get("act"))
            if block:
                print(f"{head} ✗ id={mid}: {block}")
                results.append({"index": i, "id": mid, "success": False, "error": block})
                if stop_on_error:
                    break
                continue

            # 2. 現行を GET（PUTは全量再送するのでshowが正）
            try:
                current = self.get(f"{self._UM_PATH}/{mid}",
                                   query={"company_id": self.company_id})
            except Exception as e:
                print(f"{head} ✗ GET失敗 id={mid}: {e}")
                results.append({"index": i, "id": mid, "success": False,
                                "error": f"GET: {e}"})
                if stop_on_error:
                    break
                continue
            if not isinstance(current, dict) or not current.get("id"):
                msg = "GET応答が不正（user_matcher が取得できない）"
                print(f"{head} ✗ id={mid}: {msg}")
                results.append({"index": i, "id": mid, "success": False, "error": msg})
                if stop_on_error:
                    break
                continue

            # 3. マージ
            body, diff, notes = self._um_merge_set(current, changes)
            for n in notes:
                print(f"        {self._um_red('⚠ ' + n)}")
            errs = []
            if validate:
                # 経過措置（控NN）はマージ後の全量で判定（set で触らない既存 tax_name も対象。
                # 控80 のまま有効なルールは10月以後の明細を誤った割合で登録するため）。
                # active=false にするだけの更新は対象外（_exempt_mismatch_errors）
                errs = self.validate_before_post(
                    body, kind="user_matcher", allow_exempt_mismatch=allow_exempt_mismatch)
            # 名前照合は **set で変更した名前フィールドだけ** を対象にする。
            # 非変更の名前は freee の GET 応答そのままの再送＝新規マスタ作成は起きないため、
            # ここを全量で見ると「マスタ未取得で照合スキップ」の空警告が毎回出て邪魔になる。
            name_errs, name_warns = self._um_check_names(
                {k: v for k, v in body.items() if k in changes}, name_sets)
            errs = list(errs) + name_errs
            if errs:
                print(f"{head} ⚠ バリデーション失敗 id={mid}: {'; '.join(errs)}")
                results.append({"index": i, "id": mid, "success": False, "errors": errs})
                if stop_on_error:
                    break
                continue
            if not diff:
                print(f"{head} スキップ(変更なし) id={mid} "
                      f"description={current.get('description')!r}")
                results.append({"index": i, "id": mid, "success": None, "skipped": True,
                                "reason": "変更なし"})
                continue

            tax_used = (self._um_tax_usage(body.get("tax_name"), index)
                        if "tax_name" in diff else None)
            dups = (self._um_dup_descriptions(body.get("description"), index, exclude_id=mid)
                    if "description" in diff else [])

            # 4. 差分表（変更キーのみ）
            print(f"{head} {'DRY-RUN ' if dry_run else ''}PUT user_matcher id={mid} "
                  f"description={current.get('description')!r} "
                  f"act={self._um_disp('act', current.get('act'))}")
            for k, (old, new) in diff.items():
                extra = ""
                if k == "tax_name" and tax_used is not None:
                    extra = f"   … 新値の既存使用実績 {tax_used}件"
                print(f"        {k:<28}: {self._um_disp(k, old)} → "
                      f"{self._um_disp(k, new)}{extra}")
            print(f"        （他 {max(len(body) - len(diff), 0)} フィールドは現行値のまま全量再送）")
            if tax_used == 0:
                print("        " + self._um_red(
                    f"⚠ tax_name={body.get('tax_name')!r} は既存ルールでの使用実績0件。"
                    f"新税区分名か表記ゆれの可能性（要確認・処理は継続）"))
            if dups:
                print("        " + self._um_red(
                    f"⚠ description重複: 既存 id={[d.get('id') for d in dups]} と同一。"
                    f"freeeが400「既にマッチするルールが存在します」で拒否する可能性"))
            self._um_print_warnings(name_warns)

            if dry_run:
                results.append({"index": i, "id": mid, "success": None, "dry_run": True,
                                "diff": {k: {"old": o, "new": n} for k, (o, n) in diff.items()},
                                "dup_ids": [d.get("id") for d in dups],
                                "tax_usage": tax_used, "warnings": name_warns})
                continue

            # 5. PUT → 再GETで全フィールド照合
            try:
                self.put(f"{self._UM_PATH}/{mid}", body,
                         query={"company_id": self.company_id})
            except Exception as e:
                print(f"{head} ✗ PUT失敗 id={mid}: {e}")
                results.append({"index": i, "id": mid, "success": False,
                                "error": f"PUT: {e}"})
                if stop_on_error:
                    break
                continue
            try:
                after = self.get(f"{self._UM_PATH}/{mid}",
                                 query={"company_id": self.company_id})
                mism = self._um_compare(body, after)
                # 非変更キーが動いていないことも確認（旧値のままか）
                for k, v in current.items():
                    if k in self._UM_BODY_ALLOWED and k not in diff and v is not None:
                        if k == "default_tag_names":
                            if sorted(map(str, v or [])) != sorted(map(str, after.get(k) or [])):
                                mism.append(f"[非変更]{k}: 旧={v!r} → {after.get(k)!r}")
                        elif after.get(k) != v:
                            mism.append(f"[非変更]{k}: 旧={v!r} → {after.get(k)!r}")
                mark = "✓" if not mism else "⚠"
                print(f"{head} {mark} verify id={mid}"
                      + (f" 相違: {'; '.join(mism)}" if mism else " 全フィールド一致"))
                results.append({"index": i, "id": mid, "success": True,
                                "verified": not mism, "mismatch": mism,
                                "diff": {k: {"old": o, "new": n} for k, (o, n) in diff.items()}})
            except Exception as e:
                print(f"{head} ⚠ verify失敗(PUT自体は完了) id={mid}: {e}")
                results.append({"index": i, "id": mid, "success": True,
                                "verified": None, "verify_error": str(e)})
        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        sk = sum(1 for r in results if r.get("skipped"))
        print(f"  → 結果: ✓{ok} ✗{ng} skip={sk} dry-run={dr}")
        return results

    def bulk_delete_user_matchers(self, ids: list, dry_run: bool = False,
                                  stop_on_error: bool = False,
                                  verify_get: bool = True) -> list[dict]:
        """自動登録ルールの一括削除（DELETE /api/1/user_matchers/{id}）。

        **既存4本の bulk_delete_* とは違い `_bulk_delete` を使わない**。
        act=5〜9 のルールは個別GET(show)が400を返すため、_bulk_delete の
        verify_get（per-id GET）では「不在」と誤判定してスキップしてしまう。
        → index(一覧GET・act=5〜9も返る)を**1回だけ**取得し、id の membership で存在判定する。
        既存4opの挙動には手を入れていない。
        """
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids (非空list of int) が必須")
        n = len(ids)
        print(f"[bulk_delete user_matcher] {n}件 / company_id={self.company_id} "
              f"/ dry_run={dry_run}")
        by_id, index_ok = {}, False
        if verify_get:
            try:
                idx = self._um_index()
                by_id = self._um_index_by_id(idx)
                index_ok = True
                print(f"  既存ルール index: {len(idx)}件（active=all・存在判定に使用。"
                      f"per-id GET は act=5〜9 で400になるため使わない）")
            except Exception as e:
                print(f"  ⚠ index取得に失敗 → 存在verifyをスキップ: {e}")
        results, deleted = [], []
        for i, _id in enumerate(ids, 1):
            head = f"  [{i}/{n}]"
            try:
                _id_int = int(_id)
            except (TypeError, ValueError):
                print(f"{head} ✗ id 非整数: {_id!r}")
                results.append({"id": _id, "success": False, "error": "not int"})
                if stop_on_error:
                    break
                continue
            row = by_id.get(_id_int)
            if index_ok and row is None:
                print(f"{head} スキップ(不在) user_matcher_id={_id_int}")
                results.append({"id": _id_int, "success": None, "skipped": True,
                                "exists": False})
                continue
            act = (row or {}).get("act")
            info = (f"id={_id_int} description={(row or {}).get('description')!r} "
                    f"act={self._um_disp('act', act)} "
                    f"tax_name={(row or {}).get('tax_name')!r} "
                    f"発火実績={(row or {}).get('corrected_wallet_txn_count')}件")
            unsupported = act in self._UM_ACT_UNSUPPORTED
            if dry_run:
                print(f"{head} DRY-RUN DELETE {info}")
                if unsupported:
                    print("        " + self._um_red(
                        f"⚠ act={act}({self._UM_ACT_LABELS.get(act)}) は API 非対応。"
                        f"DELETE も400実測（2026-07）→ Web UI で削除すること"))
                results.append({"id": _id_int, "success": None, "dry_run": True,
                                "exists": row is not None, "act": act,
                                "description": (row or {}).get("description"),
                                "tax_name": (row or {}).get("tax_name"),
                                "api_unsupported_act": bool(unsupported)})
                continue
            if unsupported:
                print("        " + self._um_red(
                    f"⚠ act={act} は API 非対応。400が返る想定（Web UI で削除）"))
            try:
                self.delete(f"{self._UM_PATH}/{_id_int}",
                            query={"company_id": self.company_id})
                print(f"{head} ✓ DELETE {info}")
                results.append({"id": _id_int, "success": True, "act": act})
                deleted.append(_id_int)
            except Exception as e:
                print(f"{head} ✗ DELETE id={_id_int}: {e}")
                results.append({"id": _id_int, "success": False, "error": str(e)})
                if stop_on_error:
                    break
        # 削除後verify: index を1回だけ再取得して membership で消失確認
        if deleted and not dry_run:
            try:
                after_by_id = self._um_index_by_id(self._um_index(refresh=True))
                remain = [i2 for i2 in deleted if i2 in after_by_id]
                if remain:
                    print(f"  ⚠ 削除後verify: まだ残っている id={remain}")
                else:
                    print(f"  ✓ 削除後verify: {len(deleted)}件の消失を index で確認")
                for r in results:
                    if r.get("success") is True:
                        r["verified"] = r["id"] not in after_by_id
            except Exception as e:
                print(f"  ⚠ 削除後verify失敗（DELETE自体は完了）: {e}")
        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        sk = sum(1 for r in results if r.get("skipped"))
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} skip={sk} dry-run={dr}")
        return results

    # ════════ Tier 1: フィルタ→変換→PUT ════════

    def _patch_deal_body(self, deal: dict, mutated: dict) -> tuple[dict, list]:
        """patch_deals の PUT body を組み立てる → (body, errors)。errors が非空なら PUT しない。

        deal: GET /deals 一覧の1件（entry_side＋正値・*_code 付きの明細を含む）
        mutated: mutator_fn の戻り値（スリムな {"issue_date": ...} だけでもよい）
        """
        new_body = dict(mutated)
        # OpenAPI dealUpdateParams 必須(type/issue_date/details) ＋ 過去事故対策で
        # partner_id を既存値から自動継承。mutator が明示指定していれば上書きしない。
        # → スリムな mutator(例: {"issue_date": "..."} だけ) でも 400 にならない
        for k in ("type", "issue_date", "partner_id", "details"):
            if k not in new_body:
                new_body[k] = deal.get(k) if k != "details" else deal.get(k, [])
        # READ-ONLY フィールドを除去 (API側でエラーになる) ※ _DEAL_PUT_STRIP_FIELDS 定数で統一
        for k in self._DEAL_PUT_STRIP_FIELDS:
            new_body.pop(k, None)
        # 証憑の自動継承: GET応答 receipts(objects) → PUT正規プロパティ receipt_ids(int配列)
        # (継承しないと証憑が外れる。mutator が receipt_ids を明示していれば優先)
        if "receipt_ids" not in new_body and deal.get("receipts"):
            new_body["receipt_ids"] = [r["id"] for r in deal["receipts"]
                                       if isinstance(r, dict) and r.get("id")]
        errors = []
        raw = new_body.get("details")
        if isinstance(raw, list):
            # 明細: 符号変換・*_code と GET 専用キーの除去（detail-id は保持＝in-place 更新）
            unchanged = raw == (deal.get("details") or [])
            details, errors = self._deal_details_for_put(
                raw, new_body.get("type"), orig_details=deal.get("details"), get_form=True)
            new_body["details"] = details
            # 明細が GET のまま（shift_issue_date 等）なら符号変換後Σ＝deal.amount のはず。
            # 合わなければ符号変換の前提が崩れたデータ＝PUT すると金額が壊れるので止める
            amt = deal.get("amount")
            if (unchanged and details and new_body.get("type") == deal.get("type")
                    and isinstance(amt, int) and not isinstance(amt, bool)):
                tot = sum((d.get("amount") or 0) for d in details)
                if tot != amt:
                    errors.append(f"符号変換後Σ({tot:,}) ≠ deal.amount({amt:,})。"
                                  f"データ不整合のため中断")
        # null フィールドを再帰除去 (top-level + details内 item_id/section_id 等)
        return self._strip_none(new_body), errors

    def patch_deals(self, filter_fn=None, mutator_fn=None,
                    dry_run: bool = False, **get_kwargs) -> list[dict]:
        """deals 一括取得→filter_fn でフィルタ→mutator_fn で変換→各々PUT。
        PUT の罠への対策（partner_id 維持／details 全件送信）を自動で行う。

        filter_fn: deal -> bool   (Noneなら全件)
        mutator_fn: deal -> dict  (PUT送信用body。Noneなら変更なし)

        【意図的な挙動: edit_deal_details_bulk との差】
        - 本 method は GETで取得した既存 details を **detail-id 付きのまま** PUT する。
          これは shift_issue_date の 12件バッチ等で実績がある(2026-05-20 13:40)。
        - 一方 edit_deal_details_bulk は user供給の新明細で総入替するため、
          stale detail-id を明示的に除去する(replace-all 意味論)。
        - 両者は意味論が異なるため意図的に処理が分かれている。混同しないこと。

        【明細の整形（2026-10-27〜・_patch_deal_body → _deal_details_for_put）】
        GET 応答の明細（entry_side＋正値・*_code 付き）は PUT 前に符号付き金額へ変換し、
        *_code と GET 応答専用キーを落とす。コードだけの指定・符号変換後Σ≠deal.amount
        （明細が GET のままのとき）は error として PUT しない（dry_run でも success=False）。
        dry_run の「変更」は、mutator を通さず同じ整形をした body との差分だけを出す
        （整形による見かけの差＝entry_side が消えた等を「変更」と表示しない）。
        """
        deals = self.get_deals(**get_kwargs)
        target = [d for d in deals if (filter_fn is None or filter_fn(d))]
        print(f"取得 {len(deals)}件 / フィルタ後 {len(target)}件")
        results = []
        for i, deal in enumerate(target, 1):
            new_body, errs = self._patch_deal_body(
                deal, mutator_fn(deal) if mutator_fn else deal)
            if errs:
                print(f"  [{i}/{len(target)}] ✗ deal_id={deal['id']} PUT しない: {'; '.join(errs)}")
                results.append({"deal_id": deal["id"], "success": False, "errors": errs})
                continue
            if dry_run:
                baseline, _ = self._patch_deal_body(deal, deal)
                changes = {k: v for k, v in new_body.items() if v != baseline.get(k)}
                print(f"  [{i}/{len(target)}] DRY-RUN deal_id={deal['id']} 変更: {changes}")
                results.append({"deal_id": deal["id"], "success": None, "dry_run": True, "changes": changes})
                continue
            try:
                self.update_deal(deal["id"], new_body)
                results.append({"deal_id": deal["id"], "success": True})
            except Exception as e:
                print(f"  [{i}/{len(target)}] ✗ deal_id={deal['id']}: {e}")
                results.append({"deal_id": deal["id"], "success": False, "error": str(e)})
        ok = sum(1 for r in results if r.get("success") is True)
        ng = sum(1 for r in results if r.get("success") is False)
        dr = sum(1 for r in results if r.get("dry_run"))
        print(f"  → 結果: ✓{ok} ✗{ng} dry-run={dr}")
        return results

    def shift_issue_date(self, filter_fn=None, date_fn=None,
                         dry_run: bool = False, **get_kwargs) -> list[dict]:
        """issue_date を日付計算で書き換える専用。
        date_fn(deal) -> 'YYYY-MM-DD' 文字列を返す関数。"""
        if date_fn is None:
            raise ValueError("date_fn は必須")
        def mutator(deal):
            return {**deal, "issue_date": date_fn(deal)}
        return self.patch_deals(filter_fn=filter_fn, mutator_fn=mutator,
                                dry_run=dry_run, **get_kwargs)

    # ════════ Tier 1: コンテキスト先読み ════════

    # load_context のリソース表: need → (path, 一覧キー, 名前候補フィールド, ページ件数)。
    # ページ件数 None＝**ページング無し**（OpenAPI の GET parameters に limit/offset が無い）
    # → 1回の GET で全件が返るので、limit/offset を付けずに1回で終える。
    # 2026-10-26 版スキーマで確認（2026-10-27）:
    #   ページングあり: partners（limit 最大3000）/ items（3000）/ tags（3000）
    #   ページング無し: account_items / walletables / sections / taxes/codes（parameters 自体が無い）
    # 旧実装は全リソースに offset ループを回しており、ページング無しのものは offset を無視して
    # 毎回同じ全件が返る → 100件以上だと安全弁（offset>5000）まで 51回 GET して重複が積み上がった
    # （2026-10 実測: account_items 196件 → 51回GET・9,996件。
    #   2026-10-27 修正）。
    # ページ件数を 100 に据え置くのは従来値の踏襲（monitoring/run_check.py の GET 回数見積りも
    # 100件/回前提。manual_journals では大きい limit でサイレント欠落の実害があった）。
    _LOAD_CONTEXT_MAP = {
        "partners":      ("/api/1/partners",      "partners",      ("name", "shortcut1", "shortcut2", "code"), 100),
        "account_items": ("/api/1/account_items", "account_items", ("name", "shortcut_num", "shortcut"),       None),
        "items":         ("/api/1/items",         "items",         ("name", "shortcut1", "shortcut2"),         100),
        "sections":      ("/api/1/sections",      "sections",      ("name", "shortcut1", "shortcut2"),         None),
        "tags":          ("/api/1/tags",          "tags",          ("name", "shortcut1", "shortcut2"),         100),
        "walletables":   ("/api/1/walletables",   "walletables",   ("name",),                                  None),
        "taxes":         ("/api/1/taxes/codes",   "taxes",         ("name_ja", "name"),                        None),
        # 事業所別の税区分（2026-11-12 追加）。path の {company_id} は load_context が
        # 展開する。parameters は path の company_id と display_category/available だけ＝ページング無し。
        # 応答行は code/name/name_ja/display_category/available。taxes/codes（廃止予定）が返さない
        # 非推奨税区分（0 未選択・1 課税・3 非課税・4 輸出等・20 不課税・126 課税8%）も含む。
        # 用途は tax_code の実在確認。名前→コード解決（_by_name）は従来どおり "taxes" を使うこと
        # （こちらは非推奨の「課税」「非課税」等も名前で引けてしまう）
        "company_taxes": ("/api/1/taxes/companies/{company_id}", "taxes", ("name_ja", "name"),              None),
    }
    # ページングありリソースの暴走止め（offset がこれを超えたら警告して打切り）
    _LOAD_CONTEXT_MAX_OFFSET = 50000

    def _load_master_rows(self, path: str, key: str, page_limit) -> tuple[list, int]:
        """マスタ一覧を取得して (rows, GET回数) を返す（load_context の取得部）。

        page_limit=None: ページング無し＝limit/offset を付けず1回だけ GET。
        page_limit=N   : offset ページング。次のいずれかで打ち切る（安全弁を多重に）:
          - 件数が N 未満（最終ページ）・空ページ
          - 先頭 id が前ページの先頭 id と同じ（offset が無視されて同じページが返っている）
          - そのページの id が全部取得済み（新しい行が1件も無い）
          - offset > _LOAD_CONTEXT_MAX_OFFSET（警告を出す）
        id が取得済みの行は追加しない（重複を積まない）。id の無い行はそのまま足す。
        """
        if page_limit is None:
            chunk = self.get(path).get(key) or []
            return list(chunk), 1
        rows, seen = [], set()
        offset, n_get, prev_first = 0, 0, None
        while True:
            chunk = self.get(path, {"limit": page_limit, "offset": offset}).get(key) or []
            n_get += 1
            if not chunk:
                break
            first = chunk[0].get("id") if isinstance(chunk[0], dict) else None
            if n_get > 1 and first is not None and first == prev_first:
                print(f"  [load_context] {path}: offset={offset} で前ページと同じ先頭 id={first}"
                      f" → ページングが効いていないため打切り")
                break
            prev_first = first
            added = 0
            for it in chunk:
                iid = it.get("id") if isinstance(it, dict) else None
                if iid is not None:
                    if iid in seen:
                        continue
                    seen.add(iid)
                rows.append(it)
                added += 1
            if len(chunk) < page_limit:
                break
            if added == 0:
                print(f"  [load_context] {path}: offset={offset} のページが全件取得済み"
                      f" → 打切り")
                break
            offset += page_limit
            if offset > self._LOAD_CONTEXT_MAX_OFFSET:
                print(f"  ⚠ [load_context] {path}: offset>{self._LOAD_CONTEXT_MAX_OFFSET}"
                      f" で打切り（{len(rows)}件取得済）")
                break
        return rows, n_get

    def load_context(self, needs: list = None) -> dict:
        """よく使うリソースを一括取得して辞書化。
        needs候補: 'partners', 'account_items', 'items', 'sections',
                   'tags', 'walletables', 'taxes', 'company_taxes'（事業所別税区分・実在確認用）
        戻り値: {need: [...items...], f"{need}_by_name": {name: id}, f"{need}_by_id": {id: item}}
        取得方法（ページング有無）はリソース表 _LOAD_CONTEXT_MAP に従う。
        """
        if needs is None:
            needs = ["partners", "account_items", "tags", "walletables"]
        out = {}
        for need in needs:
            if need not in self._LOAD_CONTEXT_MAP:
                print(f"  [load_context] 未知のリソース: {need}")
                continue
            path, key, name_fields, page_limit = self._LOAD_CONTEXT_MAP[need]
            if "{company_id}" in path:
                path = path.format(company_id=self.company_id)
            try:
                items, n_get = self._load_master_rows(path, key, page_limit)
                out[need] = items
                # 名前→ID 辞書 (複数の name候補を試す)
                by_name = {}
                for it in items:
                    for nf in name_fields:
                        nm = it.get(nf)
                        if nm:
                            by_name.setdefault(nm, it.get("id"))
                out[f"{need}_by_name"] = by_name
                # ID→item 辞書
                out[f"{need}_by_id"] = {it.get("id"): it for it in items if it.get("id")}
                print(f"  [load_context] {need}: {len(items)}件（GET {n_get}回）")
                # 税区分を読んだら、経過措置コード表（静的表）を API の name で上書きする
                # （以後の validate_before_post の控NN 判定に使われる。0件なら静的表のまま）
                if need == "taxes" and items:
                    n_ex = self._set_exempt_taxes(items)
                    print(f"  [load_context] 経過措置の税区分: {n_ex}件（name の *_exempt_NN）")
            except Exception as e:
                print(f"  [load_context] {need} 取得失敗: {e}")
                out[need] = []
        return out

    # ════════ 月ズレ検出（読取り専用・GETのみ） ════════

    def detect_tsukizure(self, months_back: int = 6, as_of: str = None,
                         s1_min_days: int = 30, s1_small_amount: int = 1000,
                         s2_days: int = 20, s2_recurring_min: int = 3,
                         s3_min_deals: int = 2, deal_type: str = "expense",
                         show_small: bool = True, limit_rows: int = 60) -> list[dict]:
        """定額dealの消込「月ズレ」を検出する（**GETのみ・freeeへの書込みは一切しない**）。

        背景（2026-09 の34社横断調査）:
        「未決済取引の消込をする」自動登録ルール(act=7)は**同一取引先の未決済dealが
        複数あると古い方を掴む**（決済期日が明細日付と完全一致する新しいdealがあっても）。
        その結果、古い月の銀行明細が未処理のまま取り残され、新しい月の明細が
        古い月のdealに充当される＝1か月ズレが**サイレントに**固定化する。
        act=7が無い先でも手作業の消込で同型のズレが起きる（実測）。

        検出3系統（閾値は引数で上書き可。既定値は上記調査の実証値）:
          S1 wallet_txn だけで分かる「取り残し」。status=1(未処理)かつ as_of から
             s1_min_days 日以上前の明細のうち、**同口座・同entry_side・同額・摘要正規化キー
             一致**で、より新しい status=2(処理済) の明細が存在するもの。
             （実データの既知15件を 15/15 検出・見逃し0 を検証済み）
          S2 settled deal の「決済日 − 決済期日」が s2_days 日以上。
             due_date が無い deal は (partner_id, amount) 群の「決済日 − 発生日」中央値
             + s2_days で判定（群は s2_recurring_min 本以上を要求＝単発の偶然を除く）。
          S3 同partner・同額の**未決済deal**が s3_min_deals 本以上（＝次の同期・
             ルール一括適用で取り違える予備軍）。

        **読取り専用opなので dry_run→nonce→--confirm の確認ゲートを通さない**
        （CLI 側 `_READONLY_OPS`）。確認ゲートは「確認表に出した内容＝実際に書き込む内容」
        を担保する仕組みであり、書込みが無いこのopには守る対象が無い。sidecar を作ると
        「検出結果を見るだけで .approved が生まれる」「2回runしないと結果が出ない」という
        害だけが残るため、1回の run で完結させる。

        戻り値: `[{...}]`（他opと同形式の list。success はGET成否＝検出件数とは無関係。
        件数は summary と stdout のサマリ行を見る）。ファイル出力はしない
        （残したい場合は呼び出し側でリダイレクトする）。
        """
        as_of = as_of or datetime.now().strftime("%Y-%m-%d")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(as_of)):
            raise ValueError(f"as_of は YYYY-MM-DD: {as_of!r}")
        if not isinstance(months_back, int) or months_back < 1:
            raise ValueError(f"months_back は1以上の整数: {months_back!r}")
        if deal_type not in ("expense", "income", "both"):
            raise ValueError(f"deal_type は expense/income/both: {deal_type!r}")
        start_date = _ts_month_start_back(as_of, months_back)
        cutoff = _ts_shift_days(as_of, -s1_min_days)

        print(f"\n=== 月ズレ検出（GETのみ・書込みゼロ）===")
        print(f" 期間: {start_date} 〜 {as_of}（months_back={months_back}）")
        print(f" 閾値: S1 未処理が{s1_min_days}日以上前(≦{cutoff})・少額枠<{s1_small_amount:,}円 / "
              f"S2 決済−期日≧{s2_days}日(期日なしは中央値+{s2_days}日・群{s2_recurring_min}本以上) / "
              f"S3 同partner同額の未決済{s3_min_deals}本以上")

        # ── 1) 同期口座の wallet_txn（全件・get_all でページング）──
        # walletables は limit/offset を持たない（1回で全件）。get_all だと100口座以上で
        # 同じ全件を取り直し続ける（load_context と同じ型・2026-10-27）→ 素の get を1回
        walletables = self.get("/api/1/walletables").get("walletables") or []
        sync = [w for w in walletables if w.get("type") in _TS_SYNC_WALLET_TYPES]
        txns = []
        for w in sync:
            rows = self.get_all(
                "/api/1/wallet_txns", "wallet_txns",
                params={"walletable_id": w.get("id"), "walletable_type": w.get("type"),
                        "start_date": start_date, "end_date": as_of}, limit=100)
            for t in rows:
                txns.append({
                    "id": t.get("id"), "walletable_id": w.get("id"),
                    "walletable_name": w.get("name"), "walletable_type": w.get("type"),
                    "date": t.get("date"), "amount": t.get("amount"),
                    "due_amount": t.get("due_amount"), "entry_side": t.get("entry_side"),
                    "status": t.get("status"), "description": t.get("description"),
                    "rule_matched": t.get("rule_matched"),
                })
        print(f" 取得: 同期口座{len(sync)}/{len(walletables)}件・wallet_txn {len(txns)}件"
              f"（未処理 {sum(1 for t in txns if t['status'] == 1)}件）")

        # ── 2) deal（payments 入り）──
        dparams = {"start_issue_date": start_date, "end_issue_date": as_of}
        if deal_type != "both":
            dparams["type"] = deal_type
        raw_deals = self.get_all("/api/1/deals", "deals", params=dparams, limit=100)
        deals = [{
            "id": d.get("id"), "issue_date": d.get("issue_date"),
            "due_date": d.get("due_date"), "status": d.get("status"),
            "amount": d.get("amount"), "partner_id": d.get("partner_id"),
            "payments": [{"id": p.get("id"), "date": p.get("date"),
                          "amount": p.get("amount")} for p in (d.get("payments") or [])],
        } for d in raw_deals]
        # partner_name は deals レスポンスでは常に null → 事前に辞書化
        pmap = {p.get("id"): p.get("name")
                for p in self.get_all("/api/1/partners", "partners", limit=100)}
        print(f" 取得: deal {len(deals)}件（type={deal_type}）・partner {len(pmap)}件")

        # ── 3) 検出（純関数。ロジックの正否はここだけ読めば分かる） ──
        s1, s1_small = _ts_detect_s1(txns, cutoff_date=cutoff,
                                     small_amount=s1_small_amount)
        s2 = _ts_detect_s2(deals, days_margin=s2_days,
                           recurring_min=s2_recurring_min, partner_names=pmap)
        s3 = _ts_detect_s3(deals, min_deals=s3_min_deals, partner_names=pmap)

        _ts_print_s1(s1, s1_small, limit_rows=limit_rows, show_small=show_small)
        _ts_print_s2(s2, limit_rows=limit_rows)
        _ts_print_s3(s3, limit_rows=limit_rows)

        total = len(s1) + len(s2) + len(s3)
        print("\n────────── サマリ ──────────")
        print(f" S1 取り残し(未処理明細)  : {len(s1)}件 ¥{sum(abs(r['amount']) for r in s1):,}"
              f"（別枠の少額 {len(s1_small)}件）")
        print(f" S2 決済が期日から大幅遅延: {len(s2)}件 ¥{sum(abs(r['amount']) for r in s2):,}")
        print(f" S3 同額未決済dealの滞留  : {len(s3)}群 "
              f"¥{sum(abs(r['amount']) * r['count'] for r in s3):,}")
        if total == 0:
            print(" ✅ 月ズレ候補 0件（少額枠は別途確認）")
        else:
            print(f" ⚠ 月ズレ候補 合計 {total}件 — 1件ずつ一次資料（通帳・請求書）で裏取りすること")
        print(" ※ 本opは検出のみ。修正は Web UI で「旧dealから決済を外す→古い明細を旧dealへ"
              "消込→新しい明細を新dealへ消込」の順（新dealへ寄せるとズレが固定化する）")

        return [{
            "index": 0, "op": "detect_tsukizure", "success": True,
            "company_id": self.company_id,
            "params": {"start_date": start_date, "as_of": as_of, "cutoff": cutoff,
                       "months_back": months_back, "s1_min_days": s1_min_days,
                       "s1_small_amount": s1_small_amount, "s2_days": s2_days,
                       "s2_recurring_min": s2_recurring_min,
                       "s3_min_deals": s3_min_deals, "deal_type": deal_type},
            "summary": {"sync_accounts": len(sync), "txns": len(txns),
                        "unprocessed_txns": sum(1 for t in txns if t["status"] == 1),
                        "deals": len(deals), "s1": len(s1), "s1_small": len(s1_small),
                        "s2": len(s2), "s3": len(s3), "total": total},
            "s1": s1, "s1_small": s1_small, "s2": s2, "s3": s3,
        }]


# ════════════════════════════════════════════════════════════
#  月ズレ検出（detect_tsukizure）— 検出ロジックの純関数
#  参照実装（先行検証済み・リポジトリ外）からの移植:
#    tsukizure_verify_timing.py (T2=S1)
#    scripts/tmp/tsukizure_scan_step2.py (S1・34社横断版)
#    同 step3.py / step3c.py (S2=recurring群＋実日数margin) / step3.py (S3)
#  API を叩かないのでオフライン検証できる（テスト test_tsukizure.py）。
# ════════════════════════════════════════════════════════════

_TS_SYNC_WALLET_TYPES = ("bank_account", "credit_card")
_TS_TXN_STATUS = {1: "未処理", 2: "処理済", 3: "無視", 4: "対象外"}


def _ts_day(s: str):
    return datetime.strptime(s, "%Y-%m-%d").date()


def _ts_shift_days(s: str, days: int) -> str:
    return (_ts_day(s) + timedelta(days=days)).strftime("%Y-%m-%d")


def _ts_diff_days(a: str, b: str) -> int:
    """実日数差 a − b（'YYYY-MM-DD'）。月ズレは暦月差でなく実日数で見る
    （月末月初の発生・支払で暦月差が±1ぶれて偽陽性になるため。step3c の裁定）。"""
    return (_ts_day(a) - _ts_day(b)).days


def _ts_month_start_back(as_of: str, months_back: int) -> str:
    """as_of の月から months_back か月前の月初。months_back=6 / 2026-09-23 → 2026-03-01。"""
    y, m = int(as_of[:4]), int(as_of[5:7])
    total = y * 12 + (m - 1) - months_back
    return f"{total // 12:04d}-{total % 12 + 1:02d}-01"


def _ts_median(values):
    xs = sorted(values)
    n = len(xs)
    if not n:
        return None
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2


def _ts_norm_desc(desc, keep: int = 12) -> str:
    """摘要の正規化キー: NFC → 空白除去 → 末尾の数字・日付記号を落として先頭 keep 文字。

    - NFC: macOS由来のNFD（濁点分離）で同一摘要が別キーになるのを防ぐ
    - 空白除去: 銀行摘要は桁揃えで空白が入る（`str.split()` は全角空白も空白扱い）
    - 末尾の数字・日付剥がし: 「…ﬁ 7月分」「…0731」等の月違いを同一系列に寄せる
    - 先頭12文字: 摘要末尾に付く可変部（枝番・店番）を捨てる
    """
    t = unicodedata.normalize("NFC", desc or "")
    t = "".join(t.split())
    while t and t[-1] in "0123456789/-.年月日 ()（）":
        t = t[:-1]
    return t[:keep]


def _ts_detect_s1(txns: list, cutoff_date: str, small_amount: int = 1000):
    """S1: 古い明細が未処理のまま、同系列の新しい明細だけ処理済＝**取り残し**。

    同一系列の定義: 同口座(walletable_id)・同entry_side・同額・摘要正規化キー一致。
    戻り: (main, small)。`abs(amount) < small_amount` は別枠（振込手数料等のノイズ）。
    """
    groups = defaultdict(list)
    for t in txns:
        key = (t.get("walletable_id"), t.get("entry_side"), t.get("amount"),
               _ts_norm_desc(t.get("description")))
        groups[key].append(t)
    main, small = [], []
    for rows in groups.values():
        done = sorted([r for r in rows if r.get("status") == 2
                       and r.get("date")], key=lambda r: r["date"])
        if not done:
            continue
        for r in rows:
            if r.get("status") != 1 or not r.get("date"):
                continue
            if r["date"] > cutoff_date:
                continue        # 直近の明細は「これから処理する」だけの可能性が高い
            later = [d for d in done if d["date"] > r["date"]]
            if not later:
                continue
            rec = {
                "txn_id": r.get("id"), "date": r["date"],
                "amount": r.get("amount") or 0, "entry_side": r.get("entry_side"),
                "walletable_id": r.get("walletable_id"),
                "walletable_name": r.get("walletable_name"),
                "description": r.get("description"),
                "key": _ts_norm_desc(r.get("description")),
                "rule_matched": r.get("rule_matched"),
                "later_done_dates": [d["date"] for d in later],
                "later_done_txn_ids": [d.get("id") for d in later],
                "group_size": len(rows), "group_done_count": len(done),
            }
            (small if abs(rec["amount"]) < small_amount else main).append(rec)
    main.sort(key=lambda x: (-abs(x["amount"]), x["date"]))
    small.sort(key=lambda x: (-abs(x["amount"]), x["date"]))
    return main, small


def _ts_detect_s2(deals: list, days_margin: int = 20, recurring_min: int = 3,
                  partner_names: dict = None):
    """S2: settled deal の決済が期日から大幅に遅れているもの（＝実質1か月ズレ）。

    - due_date あり: `決済日 − 期日 ≧ days_margin` で判定（basis='due_date'）
    - due_date なし: (partner_id, amount) 群の `決済日 − 発生日` 中央値 + days_margin
      で判定（basis='median'）。群は recurring_min 本以上を要求＝単発の偶然を拾わない
    決済日は payments の最終日（複数決済は最後の充当日で見る）。
    """
    pnames = partner_names or {}
    settled = []
    for d in deals:
        if d.get("status") != "settled":
            continue
        pays = [p for p in (d.get("payments") or []) if p.get("date")]
        if not pays or not d.get("issue_date"):
            continue
        row = dict(d)
        row["_pay_date"] = max(p["date"] for p in pays)
        row["_lag_issue"] = _ts_diff_days(row["_pay_date"], d["issue_date"])
        settled.append(row)
    med_by_group = {}
    groups = defaultdict(list)
    for r in settled:
        groups[(r.get("partner_id"), r.get("amount"))].append(r)
    for key, rows in groups.items():
        if len(rows) >= recurring_min:
            med_by_group[key] = _ts_median([r["_lag_issue"] for r in rows])
    out = []
    for r in settled:
        key = (r.get("partner_id"), r.get("amount"))
        if r.get("due_date"):
            lag = _ts_diff_days(r["_pay_date"], r["due_date"])
            if lag < days_margin:
                continue
            basis, base_val = "due_date", r["due_date"]
        else:
            med = med_by_group.get(key)
            if med is None or r["_lag_issue"] - med < days_margin:
                continue
            basis, base_val, lag = "median", med, r["_lag_issue"] - med
        out.append({
            "deal_id": r.get("id"), "partner_id": r.get("partner_id"),
            "partner": pnames.get(r.get("partner_id")) or f"id{r.get('partner_id')}",
            "amount": r.get("amount") or 0, "issue_date": r.get("issue_date"),
            "due_date": r.get("due_date"), "payment_date": r["_pay_date"],
            "lag_days": int(lag), "basis": basis, "basis_value": base_val,
            "lag_from_issue": r["_lag_issue"],
            "group_size": len(groups.get(key, [])),
        })
    out.sort(key=lambda x: (-abs(x["amount"]), x["issue_date"]))
    return out


def _ts_detect_s3(deals: list, min_deals: int = 2, partner_names: dict = None):
    """S3: 同partner・同額の**未決済deal**が min_deals 本以上たまっている群。

    act=7（未決済取引の消込）は古い方を掴むため、この状態は次の同期・ルール一括適用で
    取り違えが起きる予備軍そのもの（調査した実データの12系列がこの形から発生）。
    """
    pnames = partner_names or {}
    groups = defaultdict(list)
    for d in deals:
        if d.get("status") == "settled":
            continue
        groups[(d.get("partner_id"), d.get("amount"))].append(d)
    out = []
    for (pid, amt), rows in groups.items():
        if len(rows) < min_deals:
            continue
        rows.sort(key=lambda r: (r.get("issue_date") or "", r.get("id") or 0))
        out.append({
            "partner_id": pid, "partner": pnames.get(pid) or f"id{pid}",
            "amount": amt or 0, "count": len(rows),
            "deal_ids": [r.get("id") for r in rows],
            "issue_dates": [r.get("issue_date") for r in rows],
            "due_dates": [r.get("due_date") for r in rows],
        })
    out.sort(key=lambda x: (-x["count"], -abs(x["amount"])))
    return out


def _ts_cut(s, width: int) -> str:
    """表示用の切り詰め（全角も1文字として扱う簡易版。桁が崩れても内容は落とさない）。"""
    t = unicodedata.normalize("NFC", str(s or "")).replace("\n", " ")
    return t if len(t) <= width else t[:width - 1] + "…"


def _ts_print_s1(main: list, small: list, limit_rows: int = 60, show_small: bool = True):
    print(f"\n── S1: 取り残し（古い未処理明細＋同系列の新しい処理済明細あり）{len(main)}件 ──")
    if not main:
        print("  （なし）")
    else:
        print("  " + " │ ".join(["明細日      ", "    金額", "口座        ",
                                 "摘要(正規化キー)      ", "txn_id     ",
                                 "rule", "より新しい処理済明細"]))
        for r in main[:limit_rows]:
            print(f"  {r['date']} │ {r['amount']:>9,} │ {_ts_cut(r['walletable_name'], 12):<12}"
                  f" │ {_ts_cut(r['key'], 22):<22} │ {r['txn_id']:<11} │ "
                  f"{str(r['rule_matched'])[:5]:<5} │ "
                  f"{','.join(r['later_done_dates'][:3])}"
                  f"{'…' if len(r['later_done_dates']) > 3 else ''}")
        if len(main) > limit_rows:
            print(f"  … 他 {len(main) - limit_rows}件（limit_rows で表示上限を調整）")
    if show_small and small:
        print(f"\n  ＜別枠＞少額（手数料等）{len(small)}件:")
        for r in small[:limit_rows]:
            print(f"   {r['date']} {r['amount']:>7,} {_ts_cut(r['walletable_name'], 10):<10} "
                  f"{_ts_cut(r['key'], 20):<20} txn={r['txn_id']} "
                  f"→新しい処理済 {','.join(r['later_done_dates'][:2])}")


def _ts_print_s2(rows: list, limit_rows: int = 60):
    print(f"\n── S2: 決済が期日から大幅遅延した settled deal {len(rows)}件 ──")
    if not rows:
        print("  （なし）")
        return
    print("  " + " │ ".join(["deal_id    ", "    金額", "発生日    ", "期日      ",
                             "決済日    ", "ズレ", "基準", "取引先"]))
    for r in rows[:limit_rows]:
        print(f"  {r['deal_id']:<11} │ {r['amount']:>9,} │ {r['issue_date']} │ "
              f"{str(r['due_date'] or '—'):<10} │ {r['payment_date']} │ "
              f"{r['lag_days']:>3}日 │ {'期日' if r['basis'] == 'due_date' else '中央値'} │ "
              f"{_ts_cut(r['partner'], 24)}")
    if len(rows) > limit_rows:
        print(f"  … 他 {len(rows) - limit_rows}件")


def _ts_print_s3(rows: list, limit_rows: int = 60):
    print(f"\n── S3: 同partner・同額の未決済dealが複数（取り違え予備軍）{len(rows)}群 ──")
    if not rows:
        print("  （なし）")
        return
    for r in rows[:limit_rows]:
        print(f"  {_ts_cut(r['partner'], 24):<24} ¥{r['amount']:>10,} × {r['count']}本")
        for did, iss, due in zip(r["deal_ids"], r["issue_dates"], r["due_dates"]):
            print(f"      deal={did} 発生{iss} 期日{due or '—'}")
    if len(rows) > limit_rows:
        print(f"  … 他 {len(rows) - limit_rows}群")


# ════════════════════════════════════════════════════════════
#  CLI ディスパッチャ
#  目的: 事業所ごと・作業ごとにスクリプトを増やさず、本モジュール1本で
#        全 freee 一括書込みを賄う（実行の確認と監査ログが1か所に集まる）。
#  安全ゲート(プロンプト代替): dry_run 必須 → nonce付き sidecar →
#        --confirm <nonce> 復唱かつペイロード不変でのみ本実行。
# ════════════════════════════════════════════════════════════
import argparse
import hashlib
import secrets
from datetime import date as _date


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _payload_fingerprint(job: dict) -> str:
    """ジョブの本質部分(op/company_id/items/ids/filter/date_rule/実行フラグ)のハッシュ。
    note 等の付帯情報は除外。dry_run後に内容が変わったら検知する。

    ※ 2026-07-31 改修（**指紋の仕様変更＝既存 sidecar は無効化される。再 dry_run が必要**）:
      (a) `ids` が core に無く、**delete系ジョブは dry_run 後に ids を差し替えても指紋が一致し
          --confirm が通る**という穴があった（確認表に出した対象と別のIDを消せてしまう）。
      (b) 実行挙動を変える job直下フラグ（keep_detail_ids / allow_bank_payments /
          skip_existing / stop_on_error / verify_get）も未収録で、dry_run 後にフラグだけ
          差し替えて本実行、が可能だった（例: allow_bank_payments を後付けして
          bank_account×payments のブロックを承認後に外す）。
      → 「確認表に出した内容 == 実際に書き込む内容」を構造的に担保するため core に追加する。

    ※ lot_id は意図的に core へ含めない（2026-07-29 ロットID導入時の設計判断）。
      指紋は「何を登録するか＝ペイロードの実体」の同一性ゲート、
      lot_id は「どの承認1回か」を指す実行インスタンス識別子で層が違う。
      core に入れると次の3つが壊れる:
        (1) dry_runでは自動採番、本実行ではsidecarから復元 という順序依存が生まれ、
            「sidecarを読む前に指紋を検証する」現在の流れと循環する
        (2) --lot-id を片方のフェーズだけで付けると指紋不一致で確認ゲートが誤発火する
        (3) 既存 job.json の指紋が変わり、後方互換（dry_run済ジョブの本実行）が切れる
      lot_id は nonce と同じ sidecar 側に保存し、本実行では sidecar の値を正とする。
      → 「確認表に出したロットID」と「実際に登録されるロットID」の一致はこれで担保される。
    """
    core = {
        "op": job.get("op"),
        "company_id": job.get("company_id"),
        "items": job.get("items"),
        "ids": job.get("ids"),  # bulk_delete_* の削除対象（2026-07-31 追加。差し替え防止）
        "get_kwargs": job.get("get_kwargs"),
        "client_filter": job.get("client_filter"),
        "date_rule": job.get("date_rule"),
        "kind": job.get("kind"),  # bulk_create_masters の対象マスタ種別も指紋に含める
        # 実行挙動を変える job直下フラグ（2026-07-31 追加）。note/lot_id 以外で
        # 「何が・どう書き込まれるか」を左右するものは全部入れる方針。
        "keep_detail_ids": job.get("keep_detail_ids"),      # 明細の総入替 or in-place
        "allow_bank_payments": job.get("allow_bank_payments"),  # 既定ブロックの解除
        "skip_existing": job.get("skip_existing"),          # マスタ重複作成の可否
        "stop_on_error": job.get("stop_on_error"),          # 途中エラー時の書込み範囲
        "verify_get": job.get("verify_get"),                # 削除後の実在検証
        # 2026-09-23 追加: マスタの類似名(包含関係)ガードの解除。dry_run で類似名エラーを
        # 見た後に force_create を後付けして承認済みnonceで通す、を塞ぐ（既存 sidecar は
        # また無効化される＝再dry_runが必要。allow_bank_payments と同じ性質のフラグ）。
        "force_create": job.get("force_create"),
    }
    # 2026-10-27 追加: インボイス経過措置の割合不一致の opt-in 解除。dry_run でエラーを見た後に
    # 後付けして承認済み nonce で通す、を塞ぐ。**job にキーがあるときだけ** core に入れる
    # ＝キーの無い既存ジョブの指紋は変わらない（承認待ちの sidecar を無効化しない）。
    if "allow_exempt_mismatch" in job:
        core["allow_exempt_mismatch"] = job.get("allow_exempt_mismatch")
    # 2026-11-12 追加: API登録タグを付けない（既存の編集系 op だけ）。dry_run 後の後付け・外しを塞ぐ。
    # allow_exempt_mismatch と同じく **job にキーがあるときだけ**＝既存ジョブの指紋は変わらない
    if "no_api_tag" in job:
        core["no_api_tag"] = job.get("no_api_tag")
    return hashlib.sha256(_canonical(core).encode()).hexdigest()[:16]


def _sidecar_path(job_path: str) -> Path:
    return Path(job_path + ".approved")


def _result_path(job_path: str) -> Path:
    """本実行の結果ファイル（消込系 op の取消用の正本）。sidecar と同じくジョブの隣に置く。"""
    return Path(str(job_path) + ".result.json")


def _save_result_run(job_path: str, op: str, company_id: int, run: dict):
    """本実行1回分（run）を `<job>.result.json` に保存する（同じ run_id は上書き更新）。

    形: {"op", "company_id", "job", "runs": [{run_id, op, ts, lot_id, items: [...]}]}
    同じジョブを複数回本実行しても過去の run は消さない（取消の手掛かりを失わない）。
    壊れたファイルは消さずに `.corrupt-<時刻>` へ退避してから作り直す。
    書込み失敗でもメイン処理は止めない（POST 自体は監査ログにも残る）。"""
    if not job_path:
        return None
    p = _result_path(job_path)
    try:
        data = None
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                bad = p.with_name(p.name + ".corrupt-" + datetime.now().strftime("%Y%m%dT%H%M%S"))
                os.replace(p, bad)
                sys.stderr.write(f"[result.json] 読めないため退避: {bad}\n")
                data = None
        if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
            data = {"op": op, "company_id": company_id, "job": str(job_path), "runs": []}
        runs = data["runs"]
        for k, r in enumerate(runs):
            if isinstance(r, dict) and r.get("run_id") == run.get("run_id"):
                runs[k] = run
                break
        else:
            runs.append(run)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)
        return p
    except Exception as e:
        sys.stderr.write(f"[result.json] 書込み失敗 {p}: {e}\n")
        return None


def _build_client_filter(spec):
    """簡易述語リスト [{field, op, value}] → deal->bool。
    op: eq / ne / in / lt / gt / contains"""
    if not spec:
        return None
    conds = list(spec)

    def pred(deal):
        for c in conds:
            f, op, v = c.get("field"), c.get("op", "eq"), c.get("value")
            dv = deal.get(f)
            if op == "eq" and not (dv == v):
                return False
            if op == "ne" and not (dv != v):
                return False
            if op == "in" and dv not in (v or []):
                return False
            if op == "lt" and not (dv is not None and dv < v):
                return False
            if op == "gt" and not (dv is not None and dv > v):
                return False
            if op == "contains" and (dv is None or str(v) not in str(dv)):
                return False
        return True

    return pred


def _build_date_fn(date_rule: dict):
    """date_rule → date_fn(deal)->'YYYY-MM-DD'。
    kind: fixed {date} / month_end_of_issue / fiscal_year_end {date}"""
    if not date_rule:
        raise ValueError("shift_issue_date には date_rule が必須")
    kind = date_rule.get("kind")
    if kind in ("fixed", "fiscal_year_end"):
        d = date_rule["date"]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(d)):
            raise ValueError(f"date_rule.date 不正: {d}")
        return lambda deal: d
    if kind == "month_end_of_issue":
        import calendar

        def fn(deal):
            iso = deal.get("issue_date")
            y, m, _ = (int(x) for x in iso.split("-"))
            last = calendar.monthrange(y, m)[1]
            return f"{y:04d}-{m:02d}-{last:02d}"

        return fn
    raise ValueError(f"未知の date_rule.kind: {kind}")


_VALID_OPS = {
    "bulk_create_deals", "bulk_create_journals",
    "bulk_create_wallet_txns", "bulk_create_transfers",
    "bulk_create_masters", "shift_issue_date",
    "edit_deal_details", "edit_deal_details_inplace", "edit_manual_journal_details",
    "bulk_update_deals",  # dealヘッダ項目のみの部分更新 — 2026-07-31 追加
    "bulk_delete_deals", "bulk_delete_manual_journals", "bulk_delete_wallet_txns",
    "bulk_delete_transfers",
    # user_matchers（自動登録ルール）CRUD — 2026-07-31 追加
    "bulk_create_user_matchers", "update_user_matchers", "bulk_delete_user_matchers",
    # 検出系（読取り専用・GETのみ） — 2026-09-23 追加
    "detect_tsukizure",
    # ロット取消用の検索（読取り専用・GETのみ） — 2026-10-27 追加
    "find_lot",
    # 消込（口座明細×未決済取引）とその取消 — 2026-10-27 追加
    "reconcile_wallet_txns", "reset_wallet_txns",
    # 消込API フェーズ2（明細から取引・ルール一括適用・無視）— 2026-10-27 追加
    # create_private_deal は需要が出てから
    "create_deal_from_wallet_txns", "apply_user_matchers", "ignore_wallet_txns",
    # 明細から振替（POST /wallet_txns/{id}/create_transfer）— 2026-11-24 追加
    "create_transfer_from_wallet_txns",
    # 既存マスタ（品目/メモタグ/部門）の名称等の一括更新 — 2026-11-16 追加
    "bulk_update_masters",
}

# 消込系 op の job 直下で有効なキー（綴り違いのフラグをサイレント無視しない）
_WT_JOB_KEYS = {
    "reconcile_wallet_txns": ("op", "company_id", "note", "items", "stop_on_error",
                              "allow_exempt_mismatch", "lot_id"),
    "reset_wallet_txns": ("op", "company_id", "note", "ids", "stop_on_error", "result_json"),
    "create_deal_from_wallet_txns": ("op", "company_id", "note", "items", "stop_on_error",
                                     "allow_exempt_mismatch", "lot_id"),
    # 振替には管理番号が無い＝lot_id を受けない（綴り違い扱いで rc=2）
    "create_transfer_from_wallet_txns": ("op", "company_id", "note", "items", "stop_on_error"),
    # apply は1回の POST で全件を送る＝stop_on_error に意味が無いので受けない（綴り違い扱いで rc=2）。
    # wait_seconds は送信後の待ち時間だけ＝書き込む内容を変えないので指紋には入れない（result_json と同じ）
    "apply_user_matchers": ("op", "company_id", "note", "ids", "wait_seconds"),
    "ignore_wallet_txns": ("op", "company_id", "note", "ids", "stop_on_error"),
}

# bulk_update_masters の job 直下で有効なキー（_WT_JOB_KEYS と同じ流儀。綴り違いは rc=2）
_MASTER_UPDATE_JOB_KEYS = ("op", "company_id", "note", "kind", "items", "stop_on_error", "lot_id")
# 対応 kind はクラス定数が正。import 時に写しておく（テストが fc.FreeeClient を Fake に差し替えても
# _exec_op の kind 検査が Fake の属性に依存しないように）
_MASTER_UPDATE_KINDS = tuple(sorted(FreeeClient._MASTER_UPDATE_SPEC))

# 読取り専用op（**GETのみ・freeeへの書込みゼロ**）。
# dry_run→nonce→--confirm の確認ゲートを通さず、1回の run で結果を出す。
#   理由: 確認ゲートは「確認表に出した内容 == 実際に書き込む内容」を構造的に担保する
#         仕組み（_payload_fingerprint + sidecar）であり、書込みが無いopには守る対象が無い。
#         むしろ sidecar を作ると (a) 検出結果を見るだけで .approved が生まれて
#         承認済み書込みジョブと混ざる (b) 2回 run しないと結果が出ない、という害だけが残る。
#   ここに追加する op は「内部で post/put/delete を一切呼ばない」ことが条件
#   （test_freee_cli.py が `client.post` 等を呼ばないことを回帰で確認する）。
_READONLY_OPS = {"detect_tsukizure", "find_lot"}

# job 直下 "no_api_tag": true を受け付ける op（2026-11-12）。
# 既存の取引・振替伝票を PUT する編集系だけ（_inject_api_tag を通る PUT 経路を grep で確定）:
#   edit_deal_details（edit_deal_details_bulk）/ edit_deal_details_inplace（…_inplace_bulk）/
#   bulk_update_deals / edit_manual_journal_details（edit_manual_journal_details_bulk）/
#   shift_issue_date（patch_deals → update_deal）
# 新規作成系（bulk_create_*・reconcile の adjustment_deal・create_deal_from_wallet_txns）は対象外
# ＝ rc=2 で拒否（タグ本来の目的＝API で作ったものの目印、を守る）。その他の op も拒否（意味が無い）。
_NO_API_TAG_OPS = {"edit_deal_details", "edit_deal_details_inplace", "bulk_update_deals",
                   "edit_manual_journal_details", "shift_issue_date"}

# ロットIDを採番・付与する op。deal・journal とも ref_number（管理番号）に載る
# （journal は 2026-10-26 まで details[].description 末尾。過去ロットは find_lot が備考で拾う）。
# wallet_txns / transfers は載せる先が無いので採番自体しない（空振りの表示を避ける）。
_LOT_OPS = {"bulk_create_deals", "bulk_create_journals"}


def _lot_wanted(op: str, job: dict) -> bool:
    """ロットIDを採番するか。_LOT_OPS は常に。reconcile_wallet_txns は差額取引
    （adjustment_deal）が1件でもあるときだけ（その管理番号 ref に載せる）。
    差額なしの消込は新しいレコードを作らない＝載せる先が無いので採番しない（空振り表示を避ける）。"""
    if op in _LOT_OPS:
        return True
    if op == "create_deal_from_wallet_txns":
        # 明細から必ず新しい取引を作る＝管理番号 ref に載せる（指定済みの ref は上書きしない）
        return True
    if op == "bulk_update_masters":
        # マスタに載せる欄は無いが、監査ログ bulk_lot 行と result.json に記録して取消の手掛かりにする
        return True
    if op == "reconcile_wallet_txns":
        return any(isinstance(it, dict) and it.get("adjustment_deal") is not None
                   for it in (job.get("items") or []) if isinstance(job.get("items"), list))
    return False


def _cli_run(args):
    job_path = args.job
    with open(job_path, encoding="utf-8") as f:
        job = json.load(f)

    op = job.get("op")
    if op not in _VALID_OPS:
        print(f"✗ 未対応 op: {op}（対応: {sorted(_VALID_OPS)}）", file=sys.stderr)
        return 2
    company_id = job.get("company_id")
    if not isinstance(company_id, int):
        print("✗ job.company_id (int) が必須", file=sys.stderr)
        return 2

    client = FreeeClient(company_id=company_id)
    try:
        info = client.get(f"/api/1/companies/{company_id}")
        cname = info.get("company", {}).get("display_name", "?")
    except Exception:
        cname = "?"

    is_confirm = bool(args.confirm)
    cli_lot_id = getattr(args, "lot_id", None)

    print(f"=== freee_client run ===")
    print(f" 事業所: {cname} (company_id={company_id})")
    print(f" op: {op} / note: {job.get('note','')}")

    if op in _READONLY_OPS:
        # 読取り専用op（GETのみ・書込みゼロ）は確認ゲートを通さない。理由は _READONLY_OPS 参照。
        # sidecar（.approved）も指紋も作らない＝承認済み書込みジョブと混ざらない。
        print(" 種別: 読取り専用（GETのみ・freeeへの書込みゼロ）"
              "→ dry_run/nonce/--confirm の関門なし・1回のrunで完結")
        if is_confirm:
            print(" ※ --confirm は読取り専用opでは不要（無視して実行します）")
        return _exec_op(client, op, job, dry_run=False, lot_id=None, job_path=job_path)

    fp = _payload_fingerprint(job)
    sidecar = _sidecar_path(job_path)
    print(f" ペイロード指紋: {fp}")

    if not is_confirm:
        # ── dry_run フェーズ ──
        # ロットIDは dry_run 時点で確定させる（確認表に載せたIDをそのまま本実行で使う）。
        # nonce は従来 dry_run 成功後に採番していたが、ロットIDの素材にするため先に採番する。
        # sidecar を書くのは従来どおり dry_run 成功後だけ＝確認ゲートの強度は変わらない。
        nonce = secrets.token_hex(4)
        lot_id = None
        if _lot_wanted(op, job):
            # 優先順: --lot-id（同一ロットへの追加投入・再実行用） > job.lot_id > 自動採番
            lot_id = cli_lot_id or job.get("lot_id") or _make_lot_id(nonce)
            print(f" ロットID: {lot_id}")
        rc = _exec_op(client, op, job, dry_run=True, lot_id=lot_id, job_path=job_path)
        if rc != 0:
            # dry_run失敗時は sidecar を作らない(失敗ジョブの本実行を物理的に塞ぐ)
            sidecar.unlink(missing_ok=True)
            print("\n✗ dry_runでエラー発生。job仕様を修正してから再実行してください。", file=sys.stderr)
            return rc
        sidecar.write_text(json.dumps({
            "fingerprint": fp, "nonce": nonce, "op": op,
            "company_id": company_id,
            "lot_id": lot_id,  # 承認1回＝1ロット。本実行はこの値を正として使う
            "ts": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False), encoding="utf-8")
        print("\n────────── 確認 ──────────")
        print(" 上記が dry_run の登録予定内容です。")
        if lot_id and op == "reconcile_wallet_txns":
            print(f" ロットID: {lot_id}"
                  f"（差額取引 adjustment_deal の管理番号 ref。取消時は op=find_lot kind=deal で引ける）")
        elif lot_id and op == "create_deal_from_wallet_txns":
            print(f" ロットID: {lot_id}"
                  f"（明細から作る取引の管理番号 ref。取消時は op=find_lot kind=deal で引ける）")
        elif lot_id and op == "bulk_update_masters":
            print(f" ロットID: {lot_id}"
                  f"（マスタには載せる欄が無い。監査ログ bulk_lot 行と <job>.result.json に旧値つきで記録。"
                  f"取消は result.json の undo_job）")
        elif lot_id:
            print(f" ロットID: {lot_id}"
                  f"（deals・MJ とも管理番号 ref_number。取消時は op=find_lot で引ける）")
        print(" 内容をユーザーに提示し『明示承認』を得てから本実行すること。")
        print(f" 本実行コマンド:")
        # パスに空白（ボリューム名・フォルダ名の全角空白など）があるので shell クォートして出す（2026-10-27）
        print(f"   python3 {shlex.quote(os.path.relpath(__file__))} run {shlex.quote(str(job_path))} --confirm {nonce}")
        print(" ※ job の op・company_id・items・ids・kind・絞込/日付ルール・実行フラグを変えたら"
              "指紋不一致で再dry_runが必要（note・lot_id・result_json・wait_seconds は指紋の対象外）")
        return 0

    # ── 本実行フェーズ ──
    if not sidecar.exists():
        print("✗ sidecar が無い。先に dry_run を実行してください", file=sys.stderr)
        return 2
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    if meta.get("fingerprint") != fp:
        print("✗ ジョブ内容が dry_run 後に変更された。再 dry_run が必要", file=sys.stderr)
        sidecar.unlink(missing_ok=True)
        return 2
    if meta.get("nonce") != args.confirm:
        print("✗ confirm トークン不一致。dry_run 出力のトークンを使うこと", file=sys.stderr)
        return 2

    # ロットIDは sidecar（＝確認表を出したときの値）を正とする。ここで採番し直さない。
    # 旧sidecar(lot_id キー無し)でも None のまま素通りする＝後方互換。
    lot_id = meta.get("lot_id")
    if lot_id is None and _lot_wanted(op, job):
        # 旧sidecar互換: 承認済みの値が無い場合のみ、明示指定があればそれを使う
        lot_id = cli_lot_id or job.get("lot_id")
    if cli_lot_id and lot_id and cli_lot_id != lot_id:
        print(f"✗ --lot-id={cli_lot_id} が承認時のロットID({lot_id})と不一致。"
              f"確認表と別のIDで登録されるため中止。再 dry_run すること", file=sys.stderr)
        return 2
    if lot_id:
        print(f" ロットID: {lot_id}（dry_run時に確定・確認表と同一）")

    print(" ✓ ゲート通過。本実行します。")
    rc = _exec_op(client, op, job, dry_run=False, lot_id=lot_id, job_path=job_path)
    sidecar.unlink(missing_ok=True)  # 使い捨て
    return rc


def _with_no_api_tag(fn):
    """_exec_op の前後で job 直下 no_api_tag（既存の編集系 op だけ・既定 false）を扱う。
    キーがあれば型と op を先に検査し（不正は rc=2・本体を呼ばない）、true のときだけ
    実行中 client.no_api_tag=True にして終わったら戻す。
    ※ デコレータにしたのは _exec_op の本体（op 分岐）を1関数のまま保つため
      （scripts/tmp の検証が inspect.getsource(_exec_op) で配線を見ている。wraps で原関数を辿れる）。"""

    @functools.wraps(fn)
    def wrapper(client, op, job, dry_run, lot_id=None, job_path=None):
        if "no_api_tag" not in job:
            return fn(client, op, job, dry_run, lot_id=lot_id, job_path=job_path)
        nat = job.get("no_api_tag")
        if not isinstance(nat, bool):
            print(f"✗ no_api_tag は true/false: {nat!r}", file=sys.stderr)
            return 2
        if nat and op not in _NO_API_TAG_OPS:
            print(f"✗ no_api_tag は既存の編集系 op（{'/'.join(sorted(_NO_API_TAG_OPS))}）だけで有効。"
                  f"{op} は新規作成系または対象外（API で作ったものには API登録タグを必ず付ける）",
                  file=sys.stderr)
            return 2
        if not nat:
            return fn(client, op, job, dry_run, lot_id=lot_id, job_path=job_path)
        print(" API登録タグ: 付与しない（no_api_tag）— 既存の tag_ids をそのまま再送する")
        prev = getattr(client, "no_api_tag", False)
        client.no_api_tag = True
        try:
            return fn(client, op, job, dry_run, lot_id=lot_id, job_path=job_path)
        finally:
            client.no_api_tag = prev
    return wrapper


@_with_no_api_tag
def _exec_op(client: "FreeeClient", op: str, job: dict, dry_run: bool,
             lot_id: str = None, job_path: str = None) -> int:
    if op in ("bulk_create_deals", "bulk_create_journals", "bulk_create_wallet_txns",
              "bulk_create_transfers"):
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list) が必須", file=sys.stderr)
            return 2
        fn = getattr(client, op)
        kw = {}
        if op == "bulk_create_deals":
            # bank_account×payments の opt-in 解除は deals 専用
            # （journals/wallet_txns/transfers のシグネチャには存在しない＝波及させない）
            kw["allow_bank_payments"] = job.get("allow_bank_payments", False)
        if op in ("bulk_create_deals", "bulk_create_journals"):
            # インボイス経過措置の割合不一致の opt-in 解除（明細に tax_code を持つ deal/MJ のみ）
            kw["allow_exempt_mismatch"] = bool(job.get("allow_exempt_mismatch", False))
        results = fn(items, dry_run=dry_run, validate=True,
                     stop_on_error=job.get("stop_on_error", False),
                     lot_id=lot_id, job_path=job_path, **kw)
    elif op == "bulk_create_masters":
        kind = job.get("kind")
        if kind not in FreeeClient._MASTER_KIND_MAP:
            print(f"✗ kind (対応: {sorted(FreeeClient._MASTER_KIND_MAP)}) が必須",
                  file=sys.stderr)
            return 2
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list) が必須", file=sys.stderr)
            return 2
        results = client.bulk_create_masters(
            kind, items, dry_run=dry_run,
            stop_on_error=job.get("stop_on_error", False),
            skip_existing=job.get("skip_existing", True),
            # 類似名(包含関係)ガードの解除。kind問わず job単位で全itemに適用される
            force_create=job.get("force_create", False))
    elif op == "bulk_update_masters":
        # 既存マスタの名称等の一括更新（2026-11-16 追加）。job 直下の未知キーは綴り違いとして止める
        unknown = [k for k in job if k not in _MASTER_UPDATE_JOB_KEYS]
        if unknown:
            print(f"✗ {op} の未知キー {unknown}（有効: {list(_MASTER_UPDATE_JOB_KEYS)}）",
                  file=sys.stderr)
            return 2
        kind = job.get("kind")
        if kind not in _MASTER_UPDATE_KINDS:
            extra = ("（partners は未対応: PUT の省略時挙動が未実測＝country_code / "
                     "transfer_fee_handling_side が既定値に戻る恐れ）" if kind == "partners" else "")
            print(f"✗ kind (対応: {list(_MASTER_UPDATE_KINDS)}) が必須: {kind!r}{extra}",
                  file=sys.stderr)
            return 2
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list の [{id, name?, old_name?, …}]) が必須", file=sys.stderr)
            return 2
        results = client.bulk_update_masters(
            kind, items, dry_run=dry_run, stop_on_error=job.get("stop_on_error", False),
            lot_id=lot_id, job_path=job_path)
    elif op in ("bulk_create_user_matchers", "update_user_matchers"):
        # user_matchers は details を持たずロットID(ref_number/備考)の付与先が無いため
        # lot_id は渡さない（bulk_create_* 系とは別分岐）。
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list) が必須", file=sys.stderr)
            return 2
        fn = getattr(client, op)
        results = fn(items, dry_run=dry_run, validate=True,
                     stop_on_error=job.get("stop_on_error", False),
                     allow_exempt_mismatch=bool(job.get("allow_exempt_mismatch", False)))
    elif op == "edit_deal_details":
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list) が必須", file=sys.stderr)
            return 2
        results = client.edit_deal_details_bulk(
            items, dry_run=dry_run, validate=True,
            stop_on_error=job.get("stop_on_error", False),
            keep_detail_ids=job.get("keep_detail_ids", False),
            allow_exempt_mismatch=bool(job.get("allow_exempt_mismatch", False)))
    elif op == "edit_deal_details_inplace":
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list) が必須", file=sys.stderr)
            return 2
        results = client.edit_deal_details_inplace_bulk(
            items, dry_run=dry_run, validate=True,
            stop_on_error=job.get("stop_on_error", False),
            allow_exempt_mismatch=bool(job.get("allow_exempt_mismatch", False)))
    elif op == "bulk_update_deals":
        # dealヘッダ項目のみの部分更新（明細は既存を符号変換して全行そのまま再送）
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list) が必須", file=sys.stderr)
            return 2
        results = client.bulk_update_deals(
            items, dry_run=dry_run, validate=True,
            stop_on_error=job.get("stop_on_error", False),
            allow_exempt_mismatch=bool(job.get("allow_exempt_mismatch", False)))
    elif op == "edit_manual_journal_details":
        items = job.get("items")
        if not isinstance(items, list) or not items:
            print("✗ items (非空list) が必須", file=sys.stderr)
            return 2
        results = client.edit_manual_journal_details_bulk(
            items, dry_run=dry_run, validate=True,
            stop_on_error=job.get("stop_on_error", False),
            keep_detail_ids=job.get("keep_detail_ids", False),
            allow_exempt_mismatch=bool(job.get("allow_exempt_mismatch", False)))
    elif op == "shift_issue_date":
        date_fn = _build_date_fn(job.get("date_rule"))
        filt = _build_client_filter(job.get("client_filter"))
        get_kwargs = job.get("get_kwargs") or {}
        results = client.shift_issue_date(
            filter_fn=filt, date_fn=date_fn, dry_run=dry_run, **get_kwargs)
    elif op in ("bulk_delete_deals", "bulk_delete_manual_journals", "bulk_delete_wallet_txns",
                "bulk_delete_transfers", "bulk_delete_user_matchers"):
        # bulk_delete_user_matchers はシグネチャ互換だが中身は index membership 判定
        # （act=5〜9 が per-id GET で400になるため。既存4opの挙動は不変）
        ids = job.get("ids")
        if not isinstance(ids, list) or not ids:
            print("✗ ids (非空list of int) が必須", file=sys.stderr)
            return 2
        fn = getattr(client, op)
        results = fn(ids, dry_run=dry_run,
                     stop_on_error=job.get("stop_on_error", False),
                     verify_get=job.get("verify_get", True))
    elif op == "detect_tsukizure":
        # 読取り専用（GETのみ）。dry_run フラグは意味を持たないので渡さない
        # ＝「dry_runなら検出しない」という無意味な分岐を作らない。
        opt_keys = ("months_back", "as_of", "s1_min_days", "s1_small_amount",
                    "s2_days", "s2_recurring_min", "s3_min_deals", "deal_type",
                    "show_small", "limit_rows")
        unknown = [k for k in job
                   if k not in opt_keys and k not in ("op", "company_id", "note")]
        if unknown:
            # 綴り違いのオプションをサイレント無視して「既定閾値で0件でした」を出さない
            print(f"✗ detect_tsukizure の未知キー {unknown}（有効: {list(opt_keys)}）",
                  file=sys.stderr)
            return 2
        results = client.detect_tsukizure(**{k: job[k] for k in opt_keys if k in job})
    elif op == "find_lot":
        # 読取り専用（GETのみ）。ロットIDで登録済みレコードを探し、取消 job 用の ids を出す
        opt_keys = ("lot_id", "kind", "start_issue_date", "end_issue_date")
        unknown = [k for k in job
                   if k not in opt_keys and k not in ("op", "company_id", "note")]
        if unknown:
            print(f"✗ find_lot の未知キー {unknown}（有効: {list(opt_keys)}）", file=sys.stderr)
            return 2
        if not isinstance(job.get("lot_id"), str) or not job["lot_id"].strip():
            print("✗ find_lot には lot_id（例 L20261027-abcd1234）が必須", file=sys.stderr)
            return 2
        if job.get("kind") not in _FIND_LOT_KINDS:
            print(f"✗ find_lot の kind は {'/'.join(_FIND_LOT_KINDS)} のどちらか"
                  f"（監査ログ bulk_lot 行の kind）が必須", file=sys.stderr)
            return 2
        try:
            results = client.find_lot(**{k: job[k] for k in opt_keys if k in job})
        except ValueError as e:
            print(f"✗ {e}", file=sys.stderr)
            return 2
    elif op in ("reconcile_wallet_txns", "reset_wallet_txns"):
        # 消込（POST /wallet_txns/{id}/reconcile）とその取消（…/reset）。2026-10-27 追加
        unknown = [k for k in job if k not in _WT_JOB_KEYS[op]]
        if unknown:
            # 綴り違いのフラグ（stop_on_eror 等）をサイレント無視して既定値で走らせない
            print(f"✗ {op} の未知キー {unknown}（有効: {list(_WT_JOB_KEYS[op])}）", file=sys.stderr)
            return 2
        if op == "reconcile_wallet_txns":
            items = job.get("items")
            if not isinstance(items, list) or not items:
                print("✗ items (非空list の [{wallet_txn_id, deals, adjustment_deal?}]) が必須",
                      file=sys.stderr)
                return 2
            results = client.reconcile_wallet_txns(
                items, dry_run=dry_run, stop_on_error=job.get("stop_on_error", False),
                lot_id=lot_id, job_path=job_path,
                allow_exempt_mismatch=bool(job.get("allow_exempt_mismatch", False)))
        else:
            ids = job.get("ids")
            if not isinstance(ids, list) or not ids:
                print("✗ ids (非空list of 明細ID) が必須", file=sys.stderr)
                return 2
            rj = job.get("result_json")
            if rj is not None and not isinstance(rj, str):
                print("✗ result_json は reconcile ジョブの .result.json のパス（文字列）",
                      file=sys.stderr)
                return 2
            results = client.reset_wallet_txns(
                ids, dry_run=dry_run, stop_on_error=job.get("stop_on_error", False),
                job_path=job_path, result_json=rj)
    elif op in ("create_deal_from_wallet_txns", "apply_user_matchers", "ignore_wallet_txns",
                "create_transfer_from_wallet_txns"):
        # 消込API フェーズ2（2026-10-27 追加）。job 直下の未知キーは綴り違いとして止める
        unknown = [k for k in job if k not in _WT_JOB_KEYS[op]]
        if unknown:
            print(f"✗ {op} の未知キー {unknown}（有効: {list(_WT_JOB_KEYS[op])}）", file=sys.stderr)
            return 2
        if op == "create_transfer_from_wallet_txns":
            # 明細から振替（2026-11-24 追加）
            items = job.get("items")
            if not isinstance(items, list) or not items:
                print("✗ items (非空list の [{wallet_txn_id, transfer_from_line, transfer_to_lines, "
                      "charge_lines?}]) が必須", file=sys.stderr)
                return 2
            results = client.create_transfer_from_wallet_txns(
                items, dry_run=dry_run, stop_on_error=job.get("stop_on_error", False),
                job_path=job_path)
        elif op == "create_deal_from_wallet_txns":
            items = job.get("items")
            if not isinstance(items, list) or not items:
                print("✗ items (非空list の [{wallet_txn_id, partner_id, deal_lines, …}]) が必須",
                      file=sys.stderr)
                return 2
            results = client.create_deal_from_wallet_txns(
                items, dry_run=dry_run, stop_on_error=job.get("stop_on_error", False),
                lot_id=lot_id, job_path=job_path,
                allow_exempt_mismatch=bool(job.get("allow_exempt_mismatch", False)))
        else:
            ids = job.get("ids")
            if not isinstance(ids, list) or not ids:
                print("✗ ids (非空list of 明細ID) が必須", file=sys.stderr)
                return 2
            if op == "apply_user_matchers":
                if len(ids) > _APPLY_MAX_IDS:
                    print(f"✗ ids は {_APPLY_MAX_IDS}件まで（API の maxItems）: {len(ids)}件"
                          f"。ジョブを分ける", file=sys.stderr)
                    return 2
                ws = job.get("wait_seconds", 60)
                if (not isinstance(ws, int) or isinstance(ws, bool)
                        or not 0 <= ws <= _APPLY_MAX_WAIT):
                    print(f"✗ wait_seconds は 0〜{_APPLY_MAX_WAIT} の整数（秒）: {ws!r}",
                          file=sys.stderr)
                    return 2
                results = client.apply_user_matchers(ids, dry_run=dry_run, wait_seconds=ws,
                                                     job_path=job_path)
            else:
                results = client.ignore_wallet_txns(
                    ids, dry_run=dry_run, stop_on_error=job.get("stop_on_error", False),
                    job_path=job_path)
    else:
        print(f"✗ 未対応 op: {op}", file=sys.stderr)
        return 2
    ng = sum(1 for r in results if r.get("success") is False)
    return 1 if ng else 0


def _build_cli():
    p = argparse.ArgumentParser(
        prog="freee_client",
        description="freee 一括書込みの CLI。既定は dry_run（確認表）、本実行は --confirm <nonce> のときだけ。")
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run", help="ジョブJSONを実行(既定dry_run)")
    pr.add_argument("job", help="ジョブ仕様JSONのパス")
    pr.add_argument("--confirm", metavar="NONCE",
                    help="dry_run出力のnonceを渡すと本実行")
    pr.add_argument("--lot-id", dest="lot_id", metavar="LOT_ID",
                    help="ロットID(管理番号)を明示指定。既存ロットへ追加投入するとき用。"
                         "省略時は L{YYYYMMDD}-{nonce} で自動採番")
    pr.set_defaults(func=_cli_run)
    ps = sub.add_parser("selftest", help="疎通確認(ローカル設定 selftest_company_id の事業所)")
    ps.set_defaults(func=lambda a: _cli_selftest())
    return p


def _cli_selftest():
    if not SELFTEST_COMPANY_ID:
        print("✗ selftest の事業所が未設定です（ローカル設定 selftest_company_id）", file=sys.stderr)
        return 2
    cid = int(SELFTEST_COMPANY_ID)
    client = FreeeClient(company_id=cid)
    info = client.get(f"/api/1/companies/{cid}")
    print(f"事業所: {info['company']['display_name']}")
    print(f"API登録タグID: {client.api_tag_id}")
    print("OK")
    return 0


if __name__ == "__main__":
    parser = _build_cli()
    ns = parser.parse_args()
    sys.exit(ns.func(ns))
