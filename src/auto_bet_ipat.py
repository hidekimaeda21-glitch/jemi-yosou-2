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
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

JST = datetime.timezone(datetime.timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent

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


def load_env_file(env_path: Path) -> None:
    """外部dotenvライブラリ非依存で .env.ipat を安全に読み込む（既存環境変数を優先）"""
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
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

            if kind == "box":
                combos = _build_box_combos(race)
                summary = f"BOX({','.join(str(x) for x in sorted(race.get('box_numbers') or []))})"
            else:
                combos, meta = _build_formation_b_combos(race)
                summary = (
                    f"F({meta['horse_count']}頭): "
                    f"◎{','.join(map(str, meta['col1']))} - "
                    f"○▲☆{','.join(map(str, meta['col2']))} - "
                    f"相手{','.join(map(str, meta['col3']))}"
                )

            if not combos:
                skipped_logs.append(f"[SKIP] {title} ({rid}) [{BET_KIND_LABELS[kind]}]: 有効組合せなし")
                continue

            points = len(combos)
            plan.append({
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
            })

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


class IpatClient:
    """
    JRA 即PAT（PC/SP Web画面）投票クライアント。
    認証情報は環境変数または .env.ipat から取得し、絶対にコードやログへ出力しない。
    """

    BASE_URL = "https://www.ipat.jra.go.jp/"

    def __init__(self, inet_id: str, subscriber_no: str, pin: str, pars_no: str) -> None:
        if requests is None:
            raise IpatError("requests パッケージが見つかりません。`pip install requests` を実行してください。")
        self.inet_id = inet_id.strip()
        self.subscriber_no = subscriber_no.strip()
        self.pin = pin.strip()
        self.pars_no = pars_no.strip()
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        })
        self.hidden_tokens: Dict[str, str] = {}

    @classmethod
    def from_env(cls) -> "IpatClient":
        inet_id = os.environ.get("IPAT_INET_ID", "").strip()
        sub_no = os.environ.get("IPAT_SUBSCRIBER_NO", "").strip()
        pin = os.environ.get("IPAT_PIN", "").strip()
        pars_no = os.environ.get("IPAT_PARS_NO", "").strip()
        missing = [
            name for name, val in (
                ("IPAT_INET_ID", inet_id),
                ("IPAT_SUBSCRIBER_NO", sub_no),
                ("IPAT_PIN", pin),
                ("IPAT_PARS_NO", pars_no),
            ) if not val
        ]
        if missing:
            raise IpatError(
                f"即PAT認証情報が不足しています: {', '.join(missing)}\n"
                "`.env.ipat.example` を `.env.ipat` にコピーして設定するか、環境変数を指定してください。"
            )
        return cls(inet_id, sub_no, pin, pars_no)

    @staticmethod
    def _extract_hidden_inputs(html: str) -> Dict[str, str]:
        tokens: Dict[str, str] = {}
        for m in re.finditer(r'<input[^>]*type=["\']?hidden["\']?[^>]*>', html, re.I):
            tag = m.group(0)
            mn = re.search(r'name=["\']?([^"\'\s>]+)', tag, re.I)
            mv = re.search(r'value=["\']?([^"\'>]*)', tag, re.I)
            if mn:
                tokens[mn.group(1)] = mv.group(1) if mv else ""
        return tokens

    def login(self) -> None:
        r0 = self.session.get(self.BASE_URL, timeout=15)
        if r0.status_code != 200:
            raise IpatError(f"即PATトップ画面の取得に失敗しました (HTTP {r0.status_code})。発売時間外またはメンテ中の可能性があります。")
        r1 = self.session.post(
            f"{self.BASE_URL}pw_040_i.cgi",
            data={"inetid": self.inet_id},
            timeout=15,
        )
        html1 = r1.content.decode("cp932", errors="replace")
        if "加入者番号" not in html1 and "pw_740_i.cgi" not in html1:
            raise IpatError("即PATログイン画面に遷移できませんでした（INET-ID不備または発売時間外）。")
        tokens1 = self._extract_hidden_inputs(html1)
        payload = {
            **tokens1,
            "inetid": self.inet_id,
            "i": self.subscriber_no,
            "p": self.pin,
            "r": self.pars_no,
        }
        r2 = self.session.post(f"{self.BASE_URL}pw_740_i.cgi", data=payload, timeout=15)
        html2 = r2.content.decode("cp932", errors="replace")
        if "エラー" in html2 or "投票メニュー" not in html2:
            raise IpatError("即PATログインに失敗しました（認証情報誤りまたは発売時間外の可能性があります）。")
        self.hidden_tokens = self._extract_hidden_inputs(html2)

    @staticmethod
    def encode_trio_vote_payload(item: Dict[str, Any]) -> Tuple[str, int]:
        """
        3連複（式別7: 通常）の投票行フォーマットへ変換。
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
        1件（1レース×1券種モード）を即PATの投票確認画面→金額検証→確定送信まで実行する。
        """
        if not self.hidden_tokens:
            raise IpatError("即PAT未ログイン状態です。")
        encoded_votes, calc_total = self.encode_trio_vote_payload(item)
        if calc_total != int(item["total_yen"]):
            raise IpatError(f"金額検証エラー: 計算¥{calc_total:,} != 予定¥{item['total_yen']:,}")

        # 投票送信画面（通常投票）へのPOST
        r_confirm = self.session.post(
            f"{self.BASE_URL}pw_741_i.cgi",
            data={
                **self.hidden_tokens,
                "uh": self.hidden_tokens.get("uh", ""),
                "k": "7",  # 3連複
                "v": encoded_votes,
                "s": str(calc_total),
            },
            timeout=20,
        )
        html_confirm = r_confirm.content.decode("cp932", errors="replace")
        if "エラー" in html_confirm or "受付" not in html_confirm and "合計" not in html_confirm:
            raise IpatError(f"即PAT投票確認エラー ({item['venue']}{item['race_no']}R {item['bet_label']})")
        tokens_confirm = self._extract_hidden_inputs(html_confirm)
        r_done = self.session.post(
            f"{self.BASE_URL}pw_742_i.cgi",
            data={
                **tokens_confirm,
                "s": str(calc_total),
            },
            timeout=20,
        )
        html_done = r_done.content.decode("cp932", errors="replace")
        m_rcpt = re.search(r"受付番号[:：\s]*(\d+)", html_done)
        if "受付完了" in html_done or m_rcpt:
            self.hidden_tokens = self._extract_hidden_inputs(html_done) or self.hidden_tokens
            return m_rcpt.group(1) if m_rcpt else "OK"
        raise IpatError(f"即PAT確定応答を確認できませんでした ({item['venue']}{item['race_no']}R {item['bet_label']})")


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
    parser.add_argument("--yes", action="store_true", help="本番モード時の対話確認(YES)をスキップ")
    parser.add_argument("--min-minutes-before", type=int, default=2, help="発走何分前まで購入するか（既定2）")
    parser.add_argument("--ignore-time", action="store_true", help="発走時刻チェックを無視（ドライラン検証用）")
    parser.add_argument("--export-csv", default=None, help="展開後の3連複買い目をCSV出力するパス")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    load_env_file(ROOT_DIR / ".env.ipat")
    args = parse_args(argv)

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
        client = IpatClient.from_env()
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

    try:
        client.login()
    except IpatError as exc:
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
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 6

    print(f"[DONE] 本番購入完了: {succeeded}/{len(plan)}件 / 総額 ¥{total_yen:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
