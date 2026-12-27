"""
ジェミ予想2（SIM1000 V3.3）即PAT 選択式自動購入スクリプト

特徴:
- 買い方選択モード: box（5頭BOX 10点）/ formation（案B 7頭12点）/ both（両方）
- デフォルトはドライラン（本番送信なし）。--live 指定時のみ即PATへ送信
- 二重購入防止台帳（data/bet_ledger.json）、予算上限ガード（--max-budget）、発走直前スキップガード
- トリガミ回避フィルタ（torigami_filtered=True）および SKIP 判定レースを自動除外
- 7頭未満のレースでもフォーメーション点数を自動算出（5頭=6点、6頭=9点 等）
"""

import argparse
import csv
import datetime
import json
import os
import re
import sys
import time
import unicodedata
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

JST = datetime.timezone(datetime.timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
DOW_JA = ["月", "火", "水", "木", "金", "土", "日"]
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

VENUE_TO_IPAT_CODE = {
    "札幌": "1",
    "函館": "2",
    "福島": "3",
    "新潟": "4",
    "東京": "5",
    "中山": "6",
    "中京": "7",
    "京都": "8",
    "阪神": "9",
    "小倉": "0",
}

BET_KIND_LABELS = {
    "box": "3連複 5頭BOX",
    "formation": "3連複 フォーメーションB",
}


def _strip_env_ws(text: str) -> str:
    """半角空白・タブ・改行・BOM・全角スペースを前後から除去"""
    return text.strip(" \t\r\n\ufeff\u3000")


def _decode_env_bytes(raw: bytes) -> str:
    """Windowsメモ帳等による各種文字コード（UTF-16 BOM / UTF-8 BOM / CP932）に対応"""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp932")


def load_env_file(env_path: Path) -> None:
    """外部dotenvライブラリ非依存で .env.ipat を安全に読み込む（非空の既存環境変数を優先）"""
    if not env_path.exists():
        return
    try:
        text = _decode_env_bytes(env_path.read_bytes())
        for raw_line in text.splitlines():
            line = _strip_env_ws(raw_line)
            if not line or line.startswith("#"):
                continue
            line = re.sub(r"^export\s+", "", line)
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = _strip_env_ws(k)
            v = _strip_env_ws(v)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = _strip_env_ws(v[1:-1])
            else:
                v = _strip_env_ws(re.split(r"\s+#", v, maxsplit=1)[0])
            if k and not os.environ.get(k, "").strip():
                os.environ[k] = v
    except Exception as exc:
        print(f"[WARN] 認証ファイル読み込みエラー ({env_path}): {exc}")


def resolve_target_date(base: Path, explicit_date: Optional[str], races: List[Dict[str, Any]]) -> str:
    if explicit_date:
        if not re.fullmatch(r"\d{8}", explicit_date):
            raise ValueError(f"--date は YYYYMMDD 形式で指定してください: {explicit_date}")
        return explicit_date
    active_file = base / "data" / "active_date.txt"
    if active_file.exists():
        txt = active_file.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"\d{8}", txt):
            return txt
    dates = sorted({str(r.get("race_date") or "").strip() for r in races if re.fullmatch(r"\d{8}", str(r.get("race_date") or "").strip())})
    if dates:
        return dates[-1]
    return datetime.datetime.now(JST).strftime("%Y%m%d")


def _build_box_combos(race: Dict[str, Any]) -> List[Tuple[int, int, int]]:
    nums = sorted({int(x) for x in (race.get("box_numbers") or []) if int(x or 0) > 0})
    if len(nums) < 3:
        return []
    return [tuple(sorted(c)) for c in combinations(nums, 3)]


def _build_formation_b_combos(race: Dict[str, Any]) -> Tuple[List[Tuple[int, int, int]], Dict[str, Any]]:
    fb = race.get("formation_b")
    col1: List[int] = []
    col2: List[int] = []
    col3: List[int] = []
    horse_count = 0
    if isinstance(fb, dict) and fb.get("col1") and fb.get("col2") and fb.get("col3"):
        col1 = [int(x) for x in fb["col1"] if int(x or 0) > 0]
        col2 = [int(x) for x in fb["col2"] if int(x or 0) > 0]
        col3 = [int(x) for x in fb["col3"] if int(x or 0) > 0]
        horse_count = int(fb.get("horse_count") or len(set(col1 + col2 + col3)))
    else:
        horses = sorted(
            list(race.get("horses") or []),
            key=lambda h: (
                float(h.get("sim_place_rate") or 0.0),
                float(h.get("sim_win_rate") or 0.0),
                float(h.get("base_power") or 0.0),
                -int(h.get("number") or 0),
            ),
            reverse=True,
        )
        top = horses[:7]
        if len(top) >= 3:
            col1 = [int(top[0].get("number") or 0)]
            col2 = [int(h.get("number") or 0) for h in top[1:4] if int(h.get("number") or 0) > 0]
            col3 = [int(h.get("number") or 0) for h in top[1:7] if int(h.get("number") or 0) > 0]
            horse_count = len(top)

    combo_set: Set[Tuple[int, int, int]] = set()
    for a in col1:
        for b in col2:
            for c in col3:
                if len({a, b, c}) == 3 and a > 0 and b > 0 and c > 0:
                    combo_set.add(tuple(sorted((a, b, c))))
    meta = {
        "col1": col1,
        "col2": col2,
        "col3": col3,
        "horse_count": horse_count,
    }
    return sorted(combo_set), meta


def _parse_race_start_jst(race: Dict[str, Any]) -> Optional[datetime.datetime]:
    d_str = str(race.get("race_date") or "").strip()
    t_str = str(race.get("start_time") or "").strip()
    if not (re.fullmatch(r"\d{8}", d_str) and re.fullmatch(r"\d{1,2}:\d{2}", t_str)):
        return None
    hh, mm = [int(x) for x in t_str.split(":")]
    try:
        return datetime.datetime(
            int(d_str[:4]), int(d_str[4:6]), int(d_str[6:8]), hh, mm, tzinfo=JST
        )
    except ValueError:
        return None


class BetLedger:
    """二重購入防止台帳（race_id:bet_kind 単位で記録・ドライラン時は書き込まない）"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: Dict[str, Dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self.entries = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                self.entries = data["entries"]
        except Exception as exc:
            print(f"[WARN] 購入台帳の読み込みに失敗したため空として扱います ({self.path}): {exc}")
            self.entries = {}

    @staticmethod
    def key(race_id: str, bet_kind: str) -> str:
        return f"{race_id}:{bet_kind}"

    def is_purchased(self, race_id: str, bet_kind: str) -> bool:
        return self.key(race_id, bet_kind) in self.entries

    def record(self, item: Dict[str, Any], receipt: str) -> None:
        now_str = datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
        self.entries[self.key(item["race_id"], item["bet_kind"])] = {
            "race_id": item["race_id"],
            "race_date": item["race_date"],
            "venue": item["venue"],
            "race_no": item["race_no"],
            "race_name": item["race_name"],
            "bet_kind": item["bet_kind"],
            "points": item["points"],
            "unit_yen": item["unit_yen"],
            "total_yen": item["total_yen"],
            "receipt": receipt,
            "purchased_at": now_str,
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            "entries": self.entries,
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def build_race_tickets(
    races: List[Dict[str, Any]],
    target_date: str,
    bet_type: str,
    unit_yen: int,
    ledger: BetLedger,
    now_jst: datetime.datetime,
    min_minutes_before: int = 2,
    ignore_time: bool = False,
    race_id_filter: Optional[Set[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    購入対象（BUYかつトリガミ回避でない）レースの3連複買い目プランを構築。
    bet_type: "box" | "formation" | "both"
    """
    kinds = ["box", "formation"] if bet_type == "both" else [bet_type]
    plan: List[Dict[str, Any]] = []
    skipped_logs: List[str] = []

    for race in races:
        rid = str(race.get("race_id") or "").strip()
        if not rid:
            continue
        if race_id_filter and rid not in race_id_filter:
            continue
        if not race_id_filter and str(race.get("race_date") or "").strip() != target_date:
            continue

        title = f"{race.get('race_date', '')} {race.get('venue', '')}{race.get('race_no', '')}R {race.get('race_name', '')}"
        if race.get("action") != "BUY":
            reason = "トリガミ回避" if race.get("torigami_filtered") else "SKIP判定"
            skipped_logs.append(f"[SKIP] {title} ({rid}): {reason}")
            continue
        if race.get("torigami_filtered"):
            skipped_logs.append(f"[SKIP] {title} ({rid}): トリガミ回避フィルタ該当")
            continue

        start_dt = _parse_race_start_jst(race)
        if start_dt and not ignore_time:
            cutoff = start_dt - datetime.timedelta(minutes=min_minutes_before)
            if now_jst >= cutoff:
                skipped_logs.append(
                    f"[SKIP] {title} ({rid}): 発走時刻({race.get('start_time')})間近または締切済"
                )
                continue

        for kind in kinds:
            if ledger.is_purchased(rid, kind):
                skipped_logs.append(
                    f"[DUP]  {title} ({rid}) [{BET_KIND_LABELS[kind]}]: 購入台帳に記録済み（二重購入防止）"
                )
                continue

            box_numbers: List[int] = []
            formation_meta: Optional[Dict[str, Any]] = None
            if kind == "box":
                box_numbers = sorted({int(x) for x in (race.get("box_numbers") or []) if int(x or 0) > 0})
                combos = _build_box_combos(race)
                summary = f"BOX({','.join(str(x) for x in box_numbers)})"
            else:
                combos, formation_meta = _build_formation_b_combos(race)
                summary = (
                    f"F({formation_meta['horse_count']}頭): "
                    f"◎{','.join(map(str, formation_meta['col1']))} - "
                    f"○▲☆{','.join(map(str, formation_meta['col2']))} - "
                    f"相手{','.join(map(str, formation_meta['col3']))}"
                )

            if not combos:
                skipped_logs.append(f"[SKIP] {title} ({rid}) [{BET_KIND_LABELS[kind]}]: 有効組合せなし")
                continue

            points = len(combos)
            item: Dict[str, Any] = {
                "race_id": rid,
                "race_date": str(race.get("race_date") or target_date),
                "venue": str(race.get("venue") or ""),
                "race_no": int(race.get("race_no") or 0),
                "race_name": str(race.get("race_name") or ""),
                "start_time": str(race.get("start_time") or ""),
                "rank": str(race.get("rank") or ""),
                "bet_kind": kind,
                "bet_label": BET_KIND_LABELS[kind],
                "summary": summary,
                "combos": combos,
                "points": points,
                "unit_yen": unit_yen,
                "total_yen": points * unit_yen,
            }
            if kind == "box":
                item["box_numbers"] = box_numbers
            elif formation_meta is not None:
                item["formation_meta"] = formation_meta
            plan.append(item)

    return plan, skipped_logs


def export_plan_csv(plan: List[Dict[str, Any]], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["race_id", "race_date", "venue", "race_no", "bet_kind", "combo", "yen"])
        for item in plan:
            for combo in item["combos"]:
                writer.writerow([
                    item["race_id"],
                    item["race_date"],
                    item["venue"],
                    item["race_no"],
                    item["bet_kind"],
                    "-".join(str(n) for n in combo),
                    item["unit_yen"],
                ])


class IpatError(RuntimeError):
    pass


def _normalize_text(text: str) -> str:
    """全角英数・空白を正規化して比較しやすくする（例: ３連複 -> 3連複）"""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip()


def _match_race_button_text(text: str, race_no: int) -> bool:
    """レース番号ボタンの厳密一致（1R が 10R/11R/12R に誤マッチしないよう境界判定）"""
    norm = _normalize_text(text)
    if not norm:
        return False
    if re.search(rf"(?<!\d){race_no}R(?!\d)", norm, re.I):
        return True
    first_token = norm.split(" ")[0]
    return bool(re.fullmatch(rf"{race_no}R?", first_token, re.I))


def _match_normalized_option_text(option_text: str, candidates: Tuple[str, ...]) -> bool:
    norm_opt = _normalize_text(option_text)
    for cand in candidates:
        if norm_opt == _normalize_text(cand):
            return True
    return False


def _scrub_secrets(text: str, secrets: Tuple[str, ...]) -> str:
    """診断ログや例外メッセージから認証情報を確実に伏字化する"""
    out = str(text or "")
    for sec in sorted({s for s in secrets if s and len(s) >= 2}, key=len, reverse=True):
        out = out.replace(sec, "***")
    return out


def validate_ipat_credentials(inet_id: str, subscriber_no: str, pin: str, pars_no: str) -> None:
    """認証情報の形式を起動前にチェック（値は一切エラー文に出力しない）"""
    missing = [
        name for name, val in (
            ("IPAT_INET_ID", inet_id),
            ("IPAT_SUBSCRIBER_NO", subscriber_no),
            ("IPAT_PIN", pin),
            ("IPAT_PARS_NO", pars_no),
        ) if not val
    ]
    if missing:
        raise IpatError(
            f"即PAT認証情報が不足しています: {', '.join(missing)}\n"
            "`.env.ipat.example` を `.env.ipat` にコピーして設定するか、環境変数を指定してください。"
        )
    errors: List[str] = []
    if not re.fullmatch(r"[A-Za-z0-9]{4,12}", inet_id):
        errors.append(f"IPAT_INET_ID は半角英数字(通常8桁)で指定してください（現在の文字数: {len(inet_id)}）")
    if not re.fullmatch(r"\d{8}", subscriber_no):
        errors.append(f"IPAT_SUBSCRIBER_NO は半角数字8桁で指定してください（現在の文字数: {len(subscriber_no)}）")
    if not re.fullmatch(r"\d{4}", pin):
        errors.append(f"IPAT_PIN は半角数字4桁で指定してください（現在の文字数: {len(pin)}）")
    if not re.fullmatch(r"\d{4}", pars_no):
        errors.append(f"IPAT_PARS_NO は半角数字4桁で指定してください（現在の文字数: {len(pars_no)}）")
    if errors:
        raise IpatError(
            "即PAT認証情報の形式に誤りがあります（全角文字・余分な空白・引用符の混入を確認してください）:\n  - "
            + "\n  - ".join(errors)
        )


def preflight_check_ipat_top(timeout: int = 15) -> Dict[str, Any]:
    """
    即PATトップ画面（EUC-JP）への読み取り専用HTTPプリフライト診断。
    ブラウザ起動前にHTTPステータス・受付時間外・メンテナンス状態を高速判定する。
    """
    url = "https://www.ipat.jra.go.jp/index.cgi"
    if requests is None:
        return {"skipped": True, "url": url, "status_code": None, "ok": True, "detail": "requests未導入のためスキップ"}
    try:
        resp = requests.get(url, headers={"User-Agent": DEFAULT_UA}, timeout=timeout)
        html = resp.content.decode("euc-jp", errors="replace")
        m_title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        title = _normalize_text(re.sub(r"<[^>]+>", "", m_title.group(1))) if m_title else ""
        is_off_hours = "投票受付時間外" in html or "受付時間外" in html
        is_maintenance = "メンテナンス" in html
        has_form1 = bool(re.search(r"name=[\"']?FORM1[\"']?", html, re.I))
        has_pw080 = "pw_080_i.cgi" in html
        return {
            "skipped": False,
            "url": resp.url,
            "status_code": resp.status_code,
            "title": title,
            "is_off_hours": is_off_hours,
            "is_maintenance": is_maintenance,
            "has_form1": has_form1,
            "has_pw080": has_pw080,
            "ok": resp.status_code == 200 and not is_off_hours and not is_maintenance,
            "detail": (
                f"FORM1={has_form1}, pw_080={has_pw080}, "
                f"off_hours={is_off_hours}, maintenance={is_maintenance}"
            ),
        }
    except Exception as exc:
        return {
            "skipped": False,
            "url": url,
            "status_code": None,
            "title": "",
            "is_off_hours": False,
            "is_maintenance": False,
            "has_form1": False,
            "has_pw080": False,
            "ok": False,
            "error": str(exc),
            "detail": f"接続エラー: {exc}",
        }


class IpatClient:
    """
    JRA 即PAT（PC Web / AngularJS SPA）投票クライアント。
    Selenium 4（Chrome / Edge 自動フォールバック）を使用し、
    index.cgi（EUC-JP, JSフォーム）→ pw_080_i.cgi → 2017/pw_890_i.cgi（SPA）を確実に遷移する。
    認証情報は環境変数または .env.ipat から取得し、絶対にコードやログへ出力しない。
    """

    BASE_URL = "https://www.ipat.jra.go.jp/"
    TOP_URL = "https://www.ipat.jra.go.jp/index.cgi"

    def __init__(
        self,
        inet_id: str,
        subscriber_no: str,
        pin: str,
        pars_no: str,
        browser: str = "auto",
        headless: bool = False,
        wait_sec: float = 1.2,
        timeout_sec: int = 20,
        screenshot_dir: Optional[Path] = None,
    ) -> None:
        self.inet_id = _strip_env_ws(inet_id)
        self.subscriber_no = _strip_env_ws(subscriber_no)
        self.pin = _strip_env_ws(pin)
        self.pars_no = _strip_env_ws(pars_no)
        self.browser = (browser or "auto").lower()
        self.headless = bool(headless)
        self.wait_sec = float(wait_sec)
        self.timeout_sec = int(timeout_sec)
        self.screenshot_dir = Path(screenshot_dir) if screenshot_dir else (ROOT_DIR / "logs")
        self.driver: Any = None
        self.logged_in = False
        self.balance_text = ""
        self.last_http_status: Optional[int] = None
        self._by: Any = None
        self._select_cls: Any = None
        self._wait_cls: Any = None
        self._ec: Any = None

    def __enter__(self) -> "IpatClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @classmethod
    def from_env(
        cls,
        browser: str = "auto",
        headless: bool = False,
        wait_sec: float = 1.2,
        timeout_sec: int = 20,
    ) -> "IpatClient":
        inet_id = _strip_env_ws(os.environ.get("IPAT_INET_ID", ""))
        sub_no = _strip_env_ws(os.environ.get("IPAT_SUBSCRIBER_NO", ""))
        pin = _strip_env_ws(os.environ.get("IPAT_PIN", ""))
        pars_no = _strip_env_ws(os.environ.get("IPAT_PARS_NO", ""))
        validate_ipat_credentials(inet_id, sub_no, pin, pars_no)
        return cls(
            inet_id,
            sub_no,
            pin,
            pars_no,
            browser=browser,
            headless=headless,
            wait_sec=wait_sec,
            timeout_sec=timeout_sec,
        )

    def _secrets(self) -> Tuple[str, ...]:
        return (self.inet_id, self.subscriber_no, self.pin, self.pars_no)

    def _scrub(self, text: str) -> str:
        return _scrub_secrets(text, self._secrets())

    def _format_diag(
        self,
        step: str,
        detail: str,
        http_status: Optional[int] = None,
        save_screenshot: bool = False,
        url_override: Optional[str] = None,
        title_override: Optional[str] = None,
    ) -> str:
        status = http_status if http_status is not None else self.last_http_status
        url = url_override or "N/A"
        title = title_override or "N/A"
        shot_note = ""
        if self.driver is not None:
            try:
                if url_override is None:
                    url = self.driver.current_url or "N/A"
            except Exception:
                pass
            try:
                if title_override is None:
                    title = self.driver.title or "N/A"
            except Exception:
                pass
            if save_screenshot:
                try:
                    self.screenshot_dir.mkdir(parents=True, exist_ok=True)
                    ts = datetime.datetime.now(JST).strftime("%Y%m%d_%H%M%S")
                    safe_step = re.sub(r"[^A-Za-z0-9_-]", "_", step)
                    shot_path = self.screenshot_dir / f"ipat_diag_{safe_step}_{ts}.png"
                    self.driver.save_screenshot(str(shot_path))
                    shot_note = f" | screenshot={shot_path}"
                except Exception:
                    pass
        safe_url = self._scrub(url)
        safe_title = self._scrub(title)
        safe_detail = self._scrub(re.sub(r"\s+", " ", str(detail or "")).strip())[:180]
        http_str = str(status) if status is not None else "N/A"
        return f"[DIAG] step={step} | http={http_str} | url={safe_url} | title={safe_title} | detail={safe_detail}{shot_note}"

    def _body_text_snippet(self, max_len: int = 160) -> str:
        if self.driver is None:
            return ""
        try:
            body = self.driver.find_element(self._by.TAG_NAME, "body").text
            cleaned = re.sub(r"\s+", " ", body or "").strip()
            return self._scrub(cleaned)[:max_len]
        except Exception:
            return ""

    def _start_driver(self) -> None:
        if self.driver is not None:
            return
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options as ChromeOptions
            from selenium.webdriver.common.by import By
            from selenium.webdriver.edge.options import Options as EdgeOptions
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.webdriver.support.select import Select
            from selenium.webdriver.support.ui import WebDriverWait
        except ImportError as exc:
            raise IpatError(
                "Selenium がインストールされていません。\n"
                "コマンドプロンプトで `pip install selenium` を実行してから再試行してください。\n"
                "（Selenium 4 は Windows にインストール済みの Chrome / Edge ドライバを自動管理します）"
            ) from exc

        self._by = By
        self._select_cls = Select
        self._wait_cls = WebDriverWait
        self._ec = EC

        candidates = ["chrome", "edge"] if self.browser == "auto" else [self.browser]
        errors: List[str] = []
        for kind in candidates:
            try:
                if kind == "chrome":
                    opts = ChromeOptions()
                    opts.add_argument(f"--user-agent={DEFAULT_UA}")
                    opts.add_argument("--window-size=1280,900")
                    opts.add_argument("--disable-gpu")
                    opts.add_argument("--no-sandbox")
                    opts.add_argument("--disable-dev-shm-usage")
                    opts.add_experimental_option("excludeSwitches", ["enable-logging"])
                    if self.headless:
                        opts.add_argument("--headless=new")
                    self.driver = webdriver.Chrome(options=opts)
                elif kind == "edge":
                    opts = EdgeOptions()
                    opts.add_argument(f"--user-agent={DEFAULT_UA}")
                    opts.add_argument("--window-size=1280,900")
                    opts.add_argument("--disable-gpu")
                    opts.add_experimental_option("excludeSwitches", ["enable-logging"])
                    if self.headless:
                        opts.add_argument("--headless=new")
                    self.driver = webdriver.Edge(options=opts)
                else:
                    raise ValueError(f"未対応のブラウザ指定です: {kind}")
                self.driver.set_page_load_timeout(max(30, self.timeout_sec))
                print(f"[INFO] ブラウザを起動しました ({kind}, headless={self.headless})")
                return
            except Exception as exc:
                errors.append(f"{kind}: {exc}")

        diag = self._format_diag("browser_start", " / ".join(errors))
        raise IpatError(f"自動操作用ブラウザ（Chrome / Edge）の起動に失敗しました。\n{diag}")

    def close(self) -> None:
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None
        self.logged_in = False

    def _js_click(self, el: Any) -> None:
        self.driver.execute_script("arguments[0].click();", el)

    def _find_visible_input_exact(self, name: str) -> Any:
        for el in self.driver.find_elements(self._by.CSS_SELECTOR, f"input[name='{name}']"):
            try:
                inp_type = (el.get_attribute("type") or "").lower()
                if inp_type != "hidden" and el.is_displayed():
                    return el
            except Exception:
                continue
        return None

    def _select_option_normalized(self, select_el: Any, candidates: Tuple[str, ...], step_name: str) -> str:
        sel = self._select_cls(select_el)
        available: List[str] = []
        for idx, opt in enumerate(sel.options):
            txt = opt.text or ""
            available.append(_normalize_text(txt))
            if _match_normalized_option_text(txt, candidates):
                sel.select_by_index(idx)
                return _normalize_text(txt)
        diag = self._format_diag(
            step_name,
            f"選択肢が見つかりません target={candidates}, available={available}",
            save_screenshot=True,
        )
        raise IpatError(f"即PATプルダウン選択エラー ({step_name})。\n{diag}")

    def _click_horse_number(self, num: int) -> None:
        selectors = [
            f"label[for='no{num}']",
            f"label[for='no{num:02d}']",
            f"input#no{num}",
            f"input#no{num:02d}",
        ]
        for css in selectors:
            els = self.driver.find_elements(self._by.CSS_SELECTOR, css)
            for el in els:
                try:
                    self._js_click(el)
                    return
                except Exception:
                    continue
        diag = self._format_diag("select_horse", f"馬番 {num} の選択要素が見つかりません", save_screenshot=True)
        raise IpatError(f"即PAT馬番選択エラー (馬番 {num})。\n{diag}")

    def _clear_selected_horses(self) -> None:
        inputs = self.driver.find_elements(self._by.CSS_SELECTOR, "input[type='checkbox'][id^='no']")
        for inp in inputs:
            try:
                if inp.is_selected():
                    inp_id = inp.get_attribute("id") or ""
                    labels = self.driver.find_elements(self._by.CSS_SELECTOR, f"label[for='{inp_id}']") if inp_id else []
                    if labels:
                        self._js_click(labels[0])
                    else:
                        self._js_click(inp)
            except Exception:
                continue

    def _set_unit(self, unit_100: int) -> None:
        unit_el = self._wait_cls(self.driver, self.timeout_sec).until(
            self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "input[ng-model^='vm.nUnit']"))
        )
        unit_el.clear()
        unit_el.send_keys(str(unit_100))
        self.driver.execute_script(
            "arguments[0].dispatchEvent(new Event('input', {bubbles: true}));"
            "arguments[0].dispatchEvent(new Event('change', {bubbles: true}));",
            unit_el,
        )

    def login(self) -> None:
        # 0) 読み取り専用HTTPプリフライト診断（EUC-JP）
        pf = preflight_check_ipat_top(timeout=15)
        self.last_http_status = pf.get("status_code")
        if not pf.get("skipped"):
            if pf.get("status_code") is not None and pf["status_code"] != 200:
                diag = self._format_diag(
                    "preflight_http",
                    pf.get("detail", ""),
                    http_status=pf.get("status_code"),
                    url_override=pf.get("url"),
                    title_override=pf.get("title") or "N/A",
                )
                raise IpatError(f"即PATトップ画面の取得に失敗しました (HTTP {pf['status_code']})。\n{diag}")
            if pf.get("is_off_hours") or pf.get("is_maintenance"):
                diag = self._format_diag(
                    "preflight_off_hours",
                    pf.get("detail", ""),
                    http_status=pf.get("status_code"),
                    url_override=pf.get("url"),
                    title_override=pf.get("title") or "N/A",
                )
                raise IpatError(f"即PATは現在受付時間外またはメンテナンス中です。\n{diag}")
            if pf.get("error"):
                diag = self._format_diag("preflight_connect", pf["error"], url_override=pf.get("url"))
                raise IpatError(f"即PATへ接続できませんでした。\n{diag}")
            print(f"[INFO] プリフライト確認OK (HTTP {pf['status_code']}, {pf['detail']})")

        # 1) ブラウザ起動 & index.cgi（INET-ID入力画面）
        self._start_driver()
        try:
            self.driver.get(self.TOP_URL)
        except Exception as exc:
            diag = self._format_diag("open_top", str(exc))
            raise IpatError(f"即PATトップ画面の表示に失敗しました。\n{diag}") from exc

        try:
            self._wait_cls(self.driver, self.timeout_sec).until(
                lambda d: (
                    self._find_visible_input_exact("inetid") is not None
                    or "受付時間外" in (d.find_element(self._by.TAG_NAME, "body").text or "")
                    or "メンテナンス" in (d.find_element(self._by.TAG_NAME, "body").text or "")
                )
            )
        except Exception as exc:
            diag = self._format_diag("inetid_page", f"入力欄待機タイムアウト: {exc} | body={self._body_text_snippet(100)}")
            raise IpatError(f"即PATのINET-ID入力画面を表示できませんでした。\n{diag}") from exc

        inet_input = self._find_visible_input_exact("inetid")
        if inet_input is None:
            diag = self._format_diag("inetid_page", f"INET-ID入力欄なし | body={self._body_text_snippet(120)}")
            raise IpatError(f"即PATは現在受付時間外またはメンテナンス中の可能性があります。\n{diag}")

        inet_input.clear()
        inet_input.send_keys(self.inet_id)

        clicked = False
        for a in self.driver.find_elements(self._by.CSS_SELECTOR, "a[onclick]"):
            try:
                oc = (a.get_attribute("onclick") or "").lower()
                if a.is_displayed() and ("send(" in oc or oc.startswith("javascript:")):
                    self._js_click(a)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            self.driver.execute_script(
                "if (typeof send === 'function') { send(); } else if (document.FORM1) { document.FORM1.submit(); }"
            )

        # 2) pw_080_i.cgi（加入者番号・暗証番号・P-ARS番号入力画面）
        def _auth_page_state(d: Any) -> Optional[str]:
            if (
                self._find_visible_input_exact("i") is not None
                and self._find_visible_input_exact("p") is not None
                and self._find_visible_input_exact("r") is not None
            ):
                return "form"
            try:
                txt = d.find_element(self._by.TAG_NAME, "body").text or ""
            except Exception:
                return None
            if any(k in txt for k in ("INET-IDに誤り", "初期画面から", "受付時間外", "メンテナンス", "エラー")):
                return "error"
            return None

        try:
            state1 = self._wait_cls(self.driver, self.timeout_sec).until(_auth_page_state)
        except Exception as exc:
            diag = self._format_diag("inetid_submit", f"遷移タイムアウト: {exc} | body={self._body_text_snippet(100)}")
            raise IpatError(f"即PATログイン画面に遷移できませんでした。\n{diag}") from exc

        if state1 != "form":
            diag = self._format_diag("inetid_submit", self._body_text_snippet(140))
            raise IpatError(
                "即PATログイン画面に遷移できませんでした（INET-ID不備・Cookie/セッション切れ・受付時間外等）。\n"
                f"{diag}"
            )

        inp_i = self._find_visible_input_exact("i")
        inp_p = self._find_visible_input_exact("p")
        inp_r = self._find_visible_input_exact("r")
        inp_i.clear()
        inp_i.send_keys(self.subscriber_no)
        inp_p.clear()
        inp_p.send_keys(self.pin)
        inp_r.clear()
        inp_r.send_keys(self.pars_no)

        clicked_login = False
        for a in self.driver.find_elements(self._by.CSS_SELECTOR, "a[onclick]"):
            try:
                oc = (a.get_attribute("onclick") or "").lower()
                if a.is_displayed() and ("tomenu" in oc or oc.startswith("javascript:")):
                    self._js_click(a)
                    clicked_login = True
                    break
            except Exception:
                continue
        if not clicked_login:
            submits = self.driver.find_elements(self._by.CSS_SELECTOR, "input[type='submit'], button[type='submit']")
            for sb in submits:
                try:
                    if sb.is_displayed():
                        self._js_click(sb)
                        clicked_login = True
                        break
                except Exception:
                    continue
        if not clicked_login:
            diag = self._format_diag("auth_submit_btn", "ログイン送信ボタンが見つかりませんでした")
            raise IpatError(f"即PATログインボタンの操作に失敗しました。\n{diag}")

        # 3) 2017/pw_890_i.cgi（AngularJS SPA: announce / メインメニュー）
        def _post_login_state(d: Any) -> Optional[str]:
            cur = d.current_url or ""
            if d.find_elements(self._by.CSS_SELECTOR, "button[href^='#!/bet/basic']"):
                return "menu"
            if "announce" in cur or d.find_elements(self._by.CSS_SELECTOR, "button[href^='#!/']"):
                if "/2017/" in cur or "#!/" in cur:
                    return "announce"
            if "/2017/" in cur and "#!/" in cur:
                return "spa"
            try:
                txt = d.find_element(self._by.TAG_NAME, "body").text or ""
            except Exception:
                return None
            if any(k in txt for k in ("誤りがあります", "エラー", "初期画面から", "受付時間外", "ログインできません")):
                return "error"
            return None

        try:
            state2 = self._wait_cls(self.driver, self.timeout_sec).until(_post_login_state)
        except Exception as exc:
            diag = self._format_diag("auth_submit", f"ログイン後画面タイムアウト: {exc} | body={self._body_text_snippet(100)}")
            raise IpatError(f"即PATログイン後のメニュー画面遷移を確認できませんでした。\n{diag}") from exc

        if state2 == "error":
            diag = self._format_diag("auth_submit", self._body_text_snippet(140))
            raise IpatError(f"即PATログインに失敗しました（認証情報誤りまたは受付時間外）。\n{diag}")

        if state2 in ("announce", "spa"):
            time.sleep(self.wait_sec)
            if not self.driver.find_elements(self._by.CSS_SELECTOR, "button[href^='#!/bet/basic']"):
                ok_btns = self.driver.find_elements(self._by.CSS_SELECTOR, "button[href^='#!/']")
                for b in ok_btns:
                    try:
                        href = b.get_attribute("href") or ""
                        if b.is_displayed() and href.rstrip("/").endswith("#!"):
                            self._js_click(b)
                            break
                    except Exception:
                        continue

        try:
            self._wait_cls(self.driver, self.timeout_sec).until(
                self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "button[href^='#!/bet/basic']"))
            )
        except Exception as exc:
            diag = self._format_diag(
                "main_menu",
                f"通常投票ボタン未検出: {exc} | body={self._body_text_snippet(100)}",
                save_screenshot=True,
            )
            raise IpatError(f"即PATメインメニューの確認に失敗しました。\n{diag}") from exc

        try:
            bal_el = self.driver.find_element(self._by.CSS_SELECTOR, ".text-lg.text-right.ng-binding")
            self.balance_text = _normalize_text(bal_el.text)
        except Exception:
            self.balance_text = ""

        self.logged_in = True

    @staticmethod
    def encode_trio_vote_payload(item: Dict[str, Any]) -> Tuple[str, int]:
        """
        3連複（式別7: 通常）の投票行フォーマットへ変換（互換・CSV/検証用ユーティリティ）。
        返り値: (送信レコード文字列, 合計金額)
        """
        v_code = VENUE_TO_IPAT_CODE.get(item["venue"])
        if v_code is None:
            raise IpatError(f"未対応の競馬場名です: {item['venue']}")
        race_no_2 = f"{int(item['race_no']):02d}"
        unit_100 = int(item["unit_yen"]) // 100
        lines: List[str] = []
        total_yen = 0
        for a, b, c in item["combos"]:
            combo_str = f"{int(a):02d}{int(b):02d}{int(c):02d}"
            lines.append(f"{v_code}{race_no_2}71{combo_str}{unit_100:04d}")
            total_yen += item["unit_yen"]
        return "\n".join(lines), total_yen

    def submit_bet_item(self, item: Dict[str, Any]) -> str:
        """
        1件（1レース×1券種モード）を即PAT AngularJS画面上で入力→金額検証→確定送信する。
        """
        if not self.logged_in or self.driver is None:
            raise IpatError("即PAT未ログイン状態です。")
        calc_total = len(item["combos"]) * int(item["unit_yen"])
        if calc_total != int(item["total_yen"]):
            raise IpatError(f"金額検証エラー: 計算¥{calc_total:,} != 予定¥{item['total_yen']:,}")
        unit_100 = int(item["unit_yen"]) // 100
        if unit_100 < 1 or int(item["unit_yen"]) % 100 != 0:
            raise IpatError(f"1点金額が100円単位ではありません: ¥{item['unit_yen']}")

        # 通常投票画面へ遷移
        if "#!/bet/basic" not in (self.driver.current_url or ""):
            basic_btn = self._wait_cls(self.driver, self.timeout_sec).until(
                self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "button[href^='#!/bet/basic']"))
            )
            self._js_click(basic_btn)
            time.sleep(self.wait_sec)

        # 競馬場 + 曜日選択
        d_str = str(item["race_date"])
        dow = DOW_JA[datetime.date(int(d_str[:4]), int(d_str[4:6]), int(d_str[6:8])).isoweekday() - 1]
        course_btns = self._wait_cls(self.driver, self.timeout_sec).until(
            lambda d: d.find_elements(self._by.CSS_SELECTOR, "button[ng-click^='vm.selectCourse']")
        )
        matched_course = None
        venue_only: List[Any] = []
        avail_courses: List[str] = []
        for btn in course_btns:
            txt = _normalize_text(btn.text)
            avail_courses.append(txt)
            if item["venue"] in txt:
                venue_only.append(btn)
                if dow in txt:
                    matched_course = btn
                    break
        if matched_course is None and len(venue_only) == 1:
            matched_course = venue_only[0]
        if matched_course is None:
            diag = self._format_diag(
                "select_course",
                f"対象={item['venue']}({dow}) | 候補={avail_courses}",
                save_screenshot=True,
            )
            raise IpatError(f"即PAT上で対象競馬場が見つかりません ({item['venue']} {dow})。\n{diag}")
        self._js_click(matched_course)
        time.sleep(self.wait_sec)

        # レース番号選択（境界判定で 1R と 10R/11R/12R の誤一致を防止）
        race_no = int(item["race_no"])
        race_btns = self._wait_cls(self.driver, self.timeout_sec).until(
            lambda d: d.find_elements(self._by.CSS_SELECTOR, "button[ng-click^='vm.selectRace']")
        )
        matched_race = None
        avail_races: List[str] = []
        for btn in race_btns:
            txt = _normalize_text(btn.text)
            avail_races.append(txt)
            if _match_race_button_text(txt, race_no):
                matched_race = btn
                break
        if matched_race is None:
            diag = self._format_diag(
                "select_race",
                f"対象={item['venue']}{race_no}R | 候補={avail_races[:15]}",
                save_screenshot=True,
            )
            raise IpatError(f"即PAT上で対象レースが見つかりません ({item['venue']}{race_no}R)。\n{diag}")
        self._js_click(matched_race)
        time.sleep(self.wait_sec)

        # 式別選択（全角「３連複」対応）
        type_sel = self._wait_cls(self.driver, self.timeout_sec).until(
            self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "select[ng-model^='vm.oSelectType']"))
        )
        self._select_option_normalized(type_sel, ("3連複", "三連複"), "select_bet_type")
        time.sleep(0.4)

        # 方式選択 & 馬番セット
        method_sel = self._wait_cls(self.driver, self.timeout_sec).until(
            self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "select[ng-model^='vm.oSelectMethod']"))
        )
        if item["bet_kind"] == "box":
            self._select_option_normalized(method_sel, ("ボックス",), "select_method_box")
            time.sleep(0.4)
            self._clear_selected_horses()
            box_nums = item.get("box_numbers") or sorted({n for c in item["combos"] for n in c})
            for num in box_nums:
                self._click_horse_number(int(num))
                time.sleep(0.15)
            self._set_unit(unit_100)
            set_btn = self._wait_cls(self.driver, self.timeout_sec).until(
                self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "button[ng-click^='vm.onSet()']"))
            )
            self._js_click(set_btn)
            time.sleep(0.6)
        else:
            self._select_option_normalized(method_sel, ("通常",), "select_method_normal")
            time.sleep(0.4)
            for combo in item["combos"]:
                self._clear_selected_horses()
                for num in combo:
                    self._click_horse_number(int(num))
                    time.sleep(0.1)
                self._set_unit(unit_100)
                set_btn = self._wait_cls(self.driver, self.timeout_sec).until(
                    self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "button[ng-click^='vm.onSet()']"))
                )
                self._js_click(set_btn)
                time.sleep(0.4)

        # 入力終了（投票内容一覧）→ 合計金額の厳密検証
        show_list_btn = self._wait_cls(self.driver, self.timeout_sec).until(
            self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "button[ng-click^='vm.onShowBetList()']"))
        )
        self._js_click(show_list_btn)
        total_el = self._wait_cls(self.driver, self.timeout_sec).until(
            self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "span[ng-bind*='getCalcTotalAmount']"))
        )
        time.sleep(0.4)
        ipat_total_yen = int(re.sub(r"\D", "", total_el.text or "") or "0")
        if ipat_total_yen != calc_total:
            diag = self._format_diag(
                "amount_mismatch",
                f"{item['venue']}{race_no}R {item['bet_label']} | 予定=¥{calc_total:,} != IPAT画面=¥{ipat_total_yen:,}",
                save_screenshot=True,
            )
            raise IpatError(f"合計金額不一致のため投票を中止しました。\n{diag}")

        amt_input = self._wait_cls(self.driver, self.timeout_sec).until(
            self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "input[ng-model^='vm.cAmountTotal']"))
        )
        amt_input.clear()
        amt_input.send_keys(str(ipat_total_yen))

        purchase_btn = self._wait_cls(self.driver, self.timeout_sec).until(
            self._ec.presence_of_element_located((self._by.CSS_SELECTOR, "button[ng-click^='vm.clickPurchase()']"))
        )
        self._js_click(purchase_btn)

        # 最終確認モーダル（OK / 投票 / はい）
        dismiss_btns = self._wait_cls(self.driver, self.timeout_sec).until(
            lambda d: [b for b in d.find_elements(self._by.CSS_SELECTOR, "button[ng-click^='vm.dismiss()']") if b.is_displayed()]
        )
        confirm_btn = None
        for b in dismiss_btns:
            txt = _normalize_text(b.text)
            if any(k in txt for k in ("OK", "投票", "はい", "実行")):
                confirm_btn = b
                break
        if confirm_btn is None:
            confirm_btn = dismiss_btns[1] if len(dismiss_btns) >= 2 else dismiss_btns[0]
        self._js_click(confirm_btn)

        # 投票完了・受付番号の確認
        try:
            self._wait_cls(self.driver, self.timeout_sec).until(
                lambda d: (
                    bool(d.find_elements(self._by.CSS_SELECTOR, "bet-list-result"))
                    or any(k in (d.find_element(self._by.TAG_NAME, "body").text or "") for k in ("受付番号", "投票を受け付けました", "投票が完了"))
                )
            )
        except Exception as exc:
            diag = self._format_diag(
                "purchase_confirm",
                f"完了画面未検出: {exc} | body={self._body_text_snippet(120)}",
                save_screenshot=True,
            )
            raise IpatError(f"即PAT確定応答を確認できませんでした ({item['venue']}{race_no}R {item['bet_label']})。\n{diag}") from exc

        body_done = self._body_text_snippet(400)
        m_rcpt = re.search(r"受付番号[:：\s]*(\d+)", body_done)
        receipt = m_rcpt.group(1) if m_rcpt else "OK"

        # 続けて投票する
        cont_btns = self.driver.find_elements(self._by.CSS_SELECTOR, "button[ng-click^='vm.clickContinue()']")
        for cb in cont_btns:
            try:
                if cb.is_displayed():
                    self._js_click(cb)
                    time.sleep(self.wait_sec)
                    break
            except Exception:
                continue

        return receipt


def prompt_bet_type_interactive() -> str:
    print("購入する買い方を選択してください:")
    print("  1) box       : 3連複 5頭BOX（10点）のみ")
    print("  2) formation : 3連複 フォーメーションB（7頭12点）のみ")
    print("  3) both      : 5頭BOX ＋ フォーメーションB 両方")
    mapping = {"1": "box", "box": "box", "2": "formation", "formation": "formation", "3": "both", "both": "both"}
    while True:
        choice = input("選択 [1/2/3]: ").strip().lower()
        if choice in mapping:
            return mapping[choice]
        print("1, 2, 3（または box / formation / both）を入力してください。")


def print_plan_summary(
    plan: List[Dict[str, Any]],
    skipped_logs: List[str],
    bet_type: str,
    target_date: str,
    live: bool,
) -> int:
    mode_str = "【本番送信モード】" if live else "【ドライラン（テスト実行・送信なし）】"
    print("=" * 68)
    print(f"ジェミ予想2 即PAT自動購入 {mode_str}")
    print(f"対象日: {target_date} ／ 買い方モード: {bet_type}")
    print("=" * 68)

    if skipped_logs:
        print("--- 除外・スキップ対象 ---")
        for line in skipped_logs:
            print(" ", line)

    print("--- 購入対象プラン ---")
    total_yen = 0
    total_points = 0
    for idx, item in enumerate(plan, 1):
        total_yen += item["total_yen"]
        total_points += item["points"]
        print(
            f"  {idx:2d}. {item['start_time']} {item['venue']}{item['race_no']:2d}R {item['race_name']} "
            f"[{item['rank']}] | {item['bet_label']} | {item['points']:2d}点 × ¥{item['unit_yen']} = ¥{item['total_yen']:,}"
        )
        print(f"      {item['summary']}")
        combo_preview = ", ".join("-".join(map(str, c)) for c in item["combos"])
        print(f"      組合せ: {combo_preview}")

    print("-" * 68)
    print(f"合計: {len(plan)}件 / {total_points}点 / 総投資予定額 ¥{total_yen:,}")
    print("=" * 68)
    return total_yen


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ジェミ予想2 即PAT 選択式自動購入スクリプト")
    parser.add_argument(
        "--bet-type",
        choices=["box", "formation", "both"],
        default=None,
        help="購入する券種モード（box / formation / both）",
    )
    parser.add_argument("--date", default=None, help="対象開催日 YYYYMMDD（未指定時は active_date.txt）")
    parser.add_argument("--unit-yen", type=int, default=100, help="1点あたりの金額（100円単位・既定100）")
    parser.add_argument("--max-budget", type=int, default=30000, help="総投資上限額（円・既定30000）")
    parser.add_argument(
        "--predictions",
        default=str(ROOT_DIR / "docs" / "predictions.json"),
        help="予想JSONパス（既定 docs/predictions.json）",
    )
    parser.add_argument(
        "--ledger",
        default=str(ROOT_DIR / "data" / "bet_ledger.json"),
        help="二重購入防止台帳JSONパス（既定 data/bet_ledger.json）",
    )
    parser.add_argument(
        "--race-id",
        action="append",
        dest="race_ids",
        default=None,
        help="特定レースIDのみ対象にする場合に指定（複数指定可）",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="本番送信モード（省略時はドライラン：送信も台帳書込も行わない）",
    )
    parser.add_argument(
        "--login-test",
        action="store_true",
        help="即PATログイン接続テストのみ実行（購入・台帳記録なし）",
    )
    parser.add_argument(
        "--browser",
        choices=["auto", "chrome", "edge"],
        default="auto",
        help="自動操作ブラウザ選択（既定 auto: Chrome→Edge）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="ブラウザを非表示（ヘッドレス）で実行する",
    )
    parser.add_argument(
        "--keep-open-on-error",
        action="store_true",
        help="エラー発生時にブラウザを閉じず、Enter入力まで確認用に保持する（対話実行時のみ）",
    )
    parser.add_argument("--yes", action="store_true", help="本番モード時の対話確認(YES)をスキップ")
    parser.add_argument("--min-minutes-before", type=int, default=2, help="発走何分前まで購入するか（既定2）")
    parser.add_argument("--ignore-time", action="store_true", help="発走時刻チェックを無視（ドライラン検証用）")
    parser.add_argument("--export-csv", default=None, help="展開後の3連複買い目をCSV出力するパス")
    return parser.parse_args(argv)


def _pause_if_keep_open(client: IpatClient, keep_open: bool) -> None:
    if keep_open and client.driver is not None and sys.stdin.isatty():
        try:
            input("確認が終わったら Enter キーを押してブラウザを閉じてください...")
        except EOFError:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    load_env_file(ROOT_DIR / ".env.ipat")
    args = parse_args(argv)

    if args.login_test:
        print("=" * 68)
        print("ジェミ予想2 即PAT ログイン接続テスト（購入・台帳記録なし）")
        print("=" * 68)
        try:
            client = IpatClient.from_env(browser=args.browser, headless=args.headless)
        except IpatError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 4
        had_error = False
        try:
            client.login()
            bal_msg = f"（購入限度額表示: {client.balance_text}）" if client.balance_text else ""
            print(f"[LOGIN TEST OK] 即PATログインに成功しました{bal_msg}。購入・台帳記録は行っていません。")
            return 0
        except IpatError as exc:
            had_error = True
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 5
        finally:
            if had_error:
                _pause_if_keep_open(client, args.keep_open_on_error)
            client.close()

    if args.unit_yen < 100 or args.unit_yen % 100 != 0 or args.unit_yen > 10000:
        print(f"[ERROR] --unit-yen は 100〜10000 の100円単位で指定してください: {args.unit_yen}", file=sys.stderr)
        return 2
    if args.max_budget <= 0:
        print(f"[ERROR] --max-budget は正の整数で指定してください: {args.max_budget}", file=sys.stderr)
        return 2

    bet_type = args.bet_type
    if not bet_type:
        if sys.stdin.isatty():
            bet_type = prompt_bet_type_interactive()
        else:
            print("[ERROR] 非対話実行では --bet-type box|formation|both の指定が必須です。", file=sys.stderr)
            return 2

    pred_path = Path(args.predictions)
    if not pred_path.exists():
        print(f"[ERROR] 予想ファイルが見つかりません: {pred_path}", file=sys.stderr)
        return 2
    pred_data = json.loads(pred_path.read_text(encoding="utf-8"))
    races = pred_data.get("races") or []
    target_date = resolve_target_date(ROOT_DIR, args.date, races)

    ledger = BetLedger(Path(args.ledger))
    now_jst = datetime.datetime.now(JST)
    race_id_filter = {r.strip() for r in (args.race_ids or []) if r.strip()} or None

    plan, skipped_logs = build_race_tickets(
        races=races,
        target_date=target_date,
        bet_type=bet_type,
        unit_yen=args.unit_yen,
        ledger=ledger,
        now_jst=now_jst,
        min_minutes_before=args.min_minutes_before,
        ignore_time=args.ignore_time,
        race_id_filter=race_id_filter,
    )

    total_yen = print_plan_summary(plan, skipped_logs, bet_type, target_date, live=args.live)

    if args.export_csv:
        export_path = Path(args.export_csv)
        export_plan_csv(plan, export_path)
        print(f"[EXPORT] 買い目CSVを出力しました: {export_path}")

    if not plan:
        print("[INFO] 新規購入対象レースはありません。処理を終了します。")
        return 0

    if total_yen > args.max_budget:
        print(
            f"[ABORT] 総投資予定額 ¥{total_yen:,} が上限予算 ¥{args.max_budget:,} を超えているため安全停止しました。",
            file=sys.stderr,
        )
        return 3

    if not args.live:
        print("[DRY-RUN OK] ドライラン完了。即PAT送信および購入台帳への書き込みは行っていません。")
        return 0

    # 本番送信前の認証情報チェック（通信前に即エラー停止）
    try:
        client = IpatClient.from_env(browser=args.browser, headless=args.headless)
    except IpatError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 4

    if not args.yes:
        if not sys.stdin.isatty():
            print("[ABORT] 非対話の本番実行には --yes の明示指定が必要です。", file=sys.stderr)
            return 2
        confirm = input(f"本当に ¥{total_yen:,} 分を即PATへ本番送信しますか？ [YES と入力]: ").strip()
        if confirm != "YES":
            print("[CANCEL] ユーザー確認により本番送信をキャンセルしました。")
            return 0

    had_error = False
    try:
        try:
            client.login()
            if client.balance_text:
                print(f"[INFO] 即PATログイン成功（購入限度額表示: {client.balance_text}）")
            else:
                print("[INFO] 即PATログイン成功")
        except IpatError as exc:
            had_error = True
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 5

        succeeded = 0
        for item in plan:
            try:
                receipt = client.submit_bet_item(item)
                ledger.record(item, receipt)
                ledger.save()
                succeeded += 1
                print(f"[OK] 購入受付完了: {item['venue']}{item['race_no']}R {item['bet_label']} ¥{item['total_yen']:,} (受付:{receipt})")
            except IpatError as exc:
                had_error = True
                print(f"[ERROR] {exc}", file=sys.stderr)
                return 6

        print(f"[DONE] 本番購入完了: {succeeded}/{len(plan)}件 / 総額 ¥{total_yen:,}")
        return 0
    finally:
        if had_error:
            _pause_if_keep_open(client, args.keep_open_on_error)
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
