import csv
import datetime
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

import requests
from bs4 import BeautifulSoup

JST = datetime.timezone(datetime.timedelta(hours=9))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


def safe_int(val: Any, default: int = 0) -> int:
    try:
        cleaned = re.sub(r"[^\d]", "", str(val or ""))
        return int(cleaned) if cleaned else default
    except (TypeError, ValueError):
        return default


def fetch_html(url: str, default_enc: str = "euc_jp", retries: int = 3) -> str:
    """文字コードの誤判定を防ぐ安全なHTML取得処理"""
    for i in range(retries):
        try:
            res = requests.get(url, headers=HEADERS, timeout=15)
            if res.status_code >= 400:
                time.sleep(1.0)
                continue
            raw = res.content
            if b"utf-8" in raw[:1200].lower() or b"utf8" in raw[:1200].lower():
                return raw.decode("utf-8", errors="replace")
            for enc in (default_enc, "cp932", "euc_jp", "utf-8"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode(default_enc, errors="replace")
        except Exception as e:
            print(f"[RETRY {i + 1}/{retries}] {url}: {e}")
            time.sleep(1.2)
    return ""


def scrape_race_result(netkeiba_race_id: str) -> Optional[Dict[str, Any]]:
    """netkeibaの結果ページから1〜3着の馬番・馬名と3連複払戻金を取得"""
    url = f"https://race.netkeiba.com/race/result.html?race_id={netkeiba_race_id}"
    html = fetch_html(url, default_enc="euc_jp", retries=3)
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("#All_Result_Table") or soup.select_one("table.RaceTable01")
    if not table:
        return None

    top3: Dict[int, Dict[str, Any]] = {}
    for tr in table.select("tbody tr, tr.HorseList"):
        rank_el = tr.select_one("td.Result_Num") or tr.find("td")
        if not rank_el:
            continue
        rank_txt = rank_el.get_text(strip=True)
        if not re.fullmatch(r"[123]", rank_txt):
            continue
        rank_num = int(rank_txt)
        if rank_num in top3:
            continue

        # 馬番抽出（Wakuクラスを除いた数字セル、または3列目から取得）
        umaban = 0
        uma_el = tr.select_one("td.Num.Txt_C") or tr.select_one("td[class*='Umaban']")
        if uma_el:
            umaban = safe_int(uma_el.get_text(strip=True), 0)
        if umaban == 0:
            tds = tr.find_all("td", recursive=False)
            if len(tds) >= 3:
                umaban = safe_int(tds[2].get_text(strip=True), 0)

        name_el = tr.select_one("span.Horse_Name a, .Horse_Name a, a[href*='/horse/']")
        horse_name = name_el.get_text(strip=True) if name_el else ""

        if 1 <= umaban <= 18:
            top3[rank_num] = {"num": umaban, "name": horse_name}

    if not ({1, 2, 3}.issubset(top3.keys())):
        return None

    # 3連複払戻金の抽出
    payout = 0
    fuku3_row = soup.select_one("tr.Fuku3")
    if not fuku3_row:
        for tr in soup.select("table.Payout_Detail_Table tr, tr"):
            th = tr.find("th")
            if th and ("3連複" in th.get_text(strip=True) or "三連複" in th.get_text(strip=True)):
                fuku3_row = tr
                break

    if fuku3_row:
        pay_td = fuku3_row.select_one("td.Payout") or fuku3_row.find_all("td")[-1]
        if pay_td:
            m_pay = re.search(r"([\d,]+)\s*円?", pay_td.get_text(" ", strip=True))
            if m_pay:
                payout = safe_int(m_pay.group(1), 0)

    return {
        "p1": top3[1]["num"],
        "p1_name": top3[1]["name"],
        "p2": top3[2]["num"],
        "p2_name": top3[2]["name"],
        "p3": top3[3]["num"],
        "p3_name": top3[3]["name"],
        "payout": payout,
    }


def is_valid_result(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    return (
        safe_int(entry.get("p1"), 0) > 0
        and safe_int(entry.get("p2"), 0) > 0
        and safe_int(entry.get("p3"), 0) > 0
    )


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)
    results_csv = base / "data" / "results_input.csv"
    out_path = base / "docs" / "results.json"

    # 既存の確定済み結果を読み込み（通信エラー時に消さないための保護）
    existing_results: Dict[str, Dict[str, Any]] = {}
    if out_path.exists():
        try:
            loaded = json.loads(out_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("results"), dict):
                existing_results = loaded["results"]
        except Exception:
            existing_results = {}

    if not results_csv.exists():
        print("[INFO] data/results_input.csv が存在しないため既存結果を保持します。")
        return

    merged_results: Dict[str, Dict[str, Any]] = {}
    fetched_cnt = 0
    reused_cnt = 0

    with results_csv.open("r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    for row in rows:
        rid = (row.get("race_id") or "").strip()
        if not rid:
            continue

        # 1. CSVに手動入力があれば最優先
        p1 = safe_int(row.get("p1"), 0)
        p2 = safe_int(row.get("p2"), 0)
        p3 = safe_int(row.get("p3"), 0)
        if p1 > 0 and p2 > 0 and p3 > 0:
            merged_results[rid] = {
                "p1": p1,
                "p1_name": (row.get("p1_name") or "").strip(),
                "p2": p2,
                "p2_name": (row.get("p2_name") or "").strip(),
                "p3": p3,
                "p3_name": (row.get("p3_name") or "").strip(),
                "payout": safe_int(row.get("payout"), 0),
            }
            continue

        # 2. すでに確定済みの結果（払戻金あり）が保存されていれば再取得せず保護
        prev = existing_results.get(rid)
        if is_valid_result(prev) and safe_int(prev.get("payout"), 0) > 0:
            merged_results[rid] = prev
            reused_cnt += 1
            continue

        # 3. 未確定・未取得分のみnetkeibaから取得
        nk_id = (row.get("netkeiba_race_id") or rid).strip()
        if re.fullmatch(r"\d{12}", nk_id):
            scraped = scrape_race_result(nk_id)
            if scraped:
                merged_results[rid] = scraped
                fetched_cnt += 1
                print(f"[RESULT OK] {rid}: {scraped['p1']}-{scraped['p2']}-{scraped['p3']} (¥{scraped['payout']:,})")
            elif is_valid_result(prev):
                merged_results[rid] = prev
                reused_cnt += 1
            time.sleep(0.8)

    # 今回1件も取れず既存データがある場合は、空で上書きせず既存データを保持
    if not merged_results and existing_results:
        print("[WARN] 結果取得0件のため、既存の docs/results.json を保持します。")
        return

    payload = {
        "updated_at": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        "total_confirmed": len(merged_results),
        "results": merged_results,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[RESULTS DONE] 合計 {len(merged_results)}レース確定（新規取得:{fetched_cnt} / 既存保護:{reused_cnt}）")


if __name__ == "__main__":
    main()
