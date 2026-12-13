import csv
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, Optional

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    requests = None
    BeautifulSoup = None


def scrape_netkeiba_result(netkeiba_race_id: str) -> Optional[Dict[str, Any]]:
    """netkeibaの確定結果ページから1〜3着と3連複払戻金の取得を試みる（失敗時はNone）"""
    if not requests or not BeautifulSoup or not re.fullmatch(r"\d{12}", netkeiba_race_id):
        return None

    url = f"https://race.netkeiba.com/race/result.html?race_id={netkeiba_race_id}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }

    try:
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return None
        resp.encoding = resp.apparent_encoding
        soup = BeautifulSoup(resp.text, "html.parser")

        rows = soup.select("table.RaceTable01 tr.HorseList")
        if len(rows) < 3:
            return None

        top3 = []
        for row in rows[:3]:
            num_el = row.select_one("td.Num.Txt_C") or row.select_one("td.Umaban")
            name_el = row.select_one("span.Horse_Name") or row.select_one("td.Horse_Info")
            if not num_el:
                return None
            num_digits = re.sub(r"[^\d]", "", num_el.get_text(strip=True))
            if not num_digits:
                return None
            horse_name = name_el.get_text(strip=True) if name_el else ""
            top3.append((int(num_digits), horse_name))

        payout = 0
        fuku3_row = soup.select_one("tr.Fuku3")
        if fuku3_row:
            pay_el = fuku3_row.select_one("td.Payout")
            if pay_el:
                # 同着等で複数ある場合は先頭の金額を採用
                first_line = pay_el.get_text("\n", strip=True).split("\n")[0]
                pay_digits = re.sub(r"[^\d]", "", first_line)
                if pay_digits:
                    payout = int(pay_digits)

        return {
            "p1": top3[0][0],
            "p1_name": top3[0][1],
            "p2": top3[1][0],
            "p2_name": top3[1][1],
            "p3": top3[2][0],
            "p3_name": top3[2][1],
            "payout": payout,
            "source": "netkeiba_auto",
        }
    except Exception:
        return None


def build_results_json(csv_path: Path, out_path: Path) -> None:
    results: Dict[str, Any] = {}

    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                race_id = (row.get("race_id") or "").strip()
                if not race_id:
                    continue

                p1 = (row.get("p1") or "").strip()
                p2 = (row.get("p2") or "").strip()
                p3 = (row.get("p3") or "").strip()
                payout = (row.get("payout") or "").strip()
                nk_id = (row.get("netkeiba_race_id") or "").strip()

                # 1. CSVに確定値が入力されていれば優先採用
                if p1.isdigit() and p2.isdigit() and p3.isdigit():
                    results[race_id] = {
                        "p1": int(p1),
                        "p1_name": (row.get("p1_name") or "").strip(),
                        "p2": int(p2),
                        "p2_name": (row.get("p2_name") or "").strip(),
                        "p3": int(p3),
                        "p3_name": (row.get("p3_name") or "").strip(),
                        "payout": int(payout) if payout.isdigit() else 0,
                        "source": "csv",
                    }
                    continue

                # 2. CSVが空欄でnetkeibaの12桁IDがあれば自動取得を試行
                if nk_id:
                    scraped = scrape_netkeiba_result(nk_id)
                    if scraped:
                        results[race_id] = scraped

    jst = timezone(timedelta(hours=9))
    payload = {
        "updated_at": datetime.now(jst).strftime("%Y-%m-%d %H:%M:%S JST"),
        "results": results,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    base = Path(__file__).resolve().parent.parent
    build_results_json(base / "data" / "results_input.csv", base / "docs" / "results.json")
