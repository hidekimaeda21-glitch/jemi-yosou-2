import csv
import datetime
import json
import re
import time
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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


def derive_fuku3_combos_from_top3(top3: List[Dict[str, Any]]) -> List[List[int]]:
    """1〜3着の同着情報（top3）からJRAルールに沿った3連複的中組合せを導出"""
    r1 = [int(e["num"]) for e in top3 if int(e.get("rank", 0)) == 1]
    r2 = [int(e["num"]) for e in top3 if int(e.get("rank", 0)) == 2]
    r3 = [int(e["num"]) for e in top3 if int(e.get("rank", 0)) == 3]

    combos: List[List[int]] = []
    if len(r1) >= 3:
        combos = [sorted(c) for c in combinations(r1, 3)]
    elif len(r1) == 2:
        third_pool = r2 if r2 else r3
        combos = [sorted([r1[0], r1[1], x]) for x in third_pool]
    elif len(r1) == 1:
        if len(r2) >= 2:
            combos = [sorted([r1[0], a, b]) for a, b in combinations(r2, 2)]
        elif len(r2) == 1:
            combos = [sorted([r1[0], r2[0], x]) for x in r3]

    uniq: List[List[int]] = []
    seen = set()
    for c in combos:
        t = tuple(c)
        if len(set(c)) == 3 and t not in seen:
            seen.add(t)
            uniq.append(list(c))
    return uniq


def _extract_fuku3_combos(result_td: Any) -> List[List[int]]:
    """3連複の結果セル（td.Result）から全ての的中組合せ（3頭組）を抽出"""
    if not result_td:
        return []

    combos: List[List[int]] = []
    seen = set()

    def _add_if_valid(nums: List[int]) -> None:
        valid = [n for n in nums if 1 <= n <= 18]
        if len(valid) == 3 and len(set(valid)) == 3:
            c = sorted(valid)
            t = tuple(c)
            if t not in seen:
                seen.add(t)
                combos.append(c)

    # 1. netkeiba標準: 組合せごとに <ul> が分かれているケース
    uls = result_td.find_all("ul")
    if uls:
        for ul in uls:
            nums = [int(x) for x in re.findall(r"\d+", ul.get_text(" ", strip=True))]
            _add_if_valid(nums)
        if combos:
            return combos

    # 2. <div> や <br> 区切りで複数行になっているケース
    divs = [d for d in result_td.find_all("div") if not d.find("div")]
    if divs:
        for d in divs:
            nums = [int(x) for x in re.findall(r"\d+", d.get_text(" ", strip=True))]
            _add_if_valid(nums)
        if combos:
            return combos

    # 3. 改行 / <br> ごとに抽出
    raw_lines = result_td.get_text("\n", strip=True).splitlines()
    for line in raw_lines:
        nums = [int(x) for x in re.findall(r"\d+", line)]
        _add_if_valid(nums)
    if combos:
        return combos

    # 4. フォールバック: 全数字を3頭ずつチャンク分割
    all_nums = [int(x) for x in re.findall(r"\d+", result_td.get_text(" ", strip=True)) if 1 <= int(x) <= 18]
    if len(all_nums) >= 3 and len(all_nums) % 3 == 0:
        for i in range(0, len(all_nums), 3):
            _add_if_valid(all_nums[i : i + 3])

    return combos


def _extract_fuku3_payout_amounts(pay_td: Any) -> List[int]:
    """3連複の払戻セル（td.Payout）から全ての払戻金額（円）を順番に抽出"""
    if not pay_td:
        return []

    text = pay_td.get_text("\n", strip=True)
    matches = re.findall(r"([\d,]+)\s*円", text)
    amounts = [safe_int(m, 0) for m in matches if safe_int(m, 0) > 0]
    if amounts:
        return amounts

    # 「円」表記がない場合のフォールバック
    fallback: List[int] = []
    for token in re.findall(r"[\d,]+", text):
        val = safe_int(token, 0)
        if val >= 100:
            fallback.append(val)
    return fallback


def parse_race_result_html(html: str) -> Optional[Dict[str, Any]]:
    """netkeiba結果ページのHTMLから1〜3着全頭（同着対応）と3連複払戻（複数組対応）を抽出"""
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("#All_Result_Table") or soup.select_one("table.RaceTable01")
    if not table:
        return None

    top3: List[Dict[str, Any]] = []
    seen_nums = set()
    for tr in table.select("tbody tr, tr.HorseList"):
        rank_el = tr.select_one("td.Result_Num") or tr.find("td")
        if not rank_el:
            continue
        rank_txt = rank_el.get_text(strip=True)
        if not re.fullmatch(r"[123]", rank_txt):
            continue
        rank_num = int(rank_txt)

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

        if 1 <= umaban <= 18 and umaban not in seen_nums:
            seen_nums.add(umaban)
            top3.append({"rank": rank_num, "num": umaban, "name": horse_name})

    # 1着が存在し、3着内（同着含む）が3頭以上確定していれば有効
    if len(top3) < 3 or not any(e["rank"] == 1 for e in top3):
        return None

    top3.sort(key=lambda e: e["rank"])

    # 3連複の組合せ・払戻金（同着による複数組・複数払戻に対応）
    fuku3_row = soup.select_one("tr.Fuku3")
    if not fuku3_row:
        for tr in soup.select("table.Payout_Detail_Table tr, tr"):
            th = tr.find("th")
            if th and ("3連複" in th.get_text(strip=True) or "三連複" in th.get_text(strip=True)):
                fuku3_row = tr
                break

    scraped_combos: List[List[int]] = []
    scraped_amounts: List[int] = []
    if fuku3_row:
        res_td = fuku3_row.select_one("td.Result")
        pay_td = fuku3_row.select_one("td.Payout")
        if not pay_td:
            tds = fuku3_row.find_all("td")
            if tds:
                pay_td = tds[-1]
        scraped_combos = _extract_fuku3_combos(res_td)
        scraped_amounts = _extract_fuku3_payout_amounts(pay_td)

    derived_combos = derive_fuku3_combos_from_top3(top3)
    combos_for_pairing = scraped_combos if scraped_combos else derived_combos

    fuku3_payouts: List[Dict[str, Any]] = []
    if combos_for_pairing and scraped_amounts:
        for idx, combo in enumerate(combos_for_pairing):
            pay_val = scraped_amounts[idx] if idx < len(scraped_amounts) else scraped_amounts[-1]
            fuku3_payouts.append({"combo": combo, "payout": pay_val})
    elif scraped_amounts and len(top3) >= 3:
        fuku3_payouts.append({
            "combo": sorted([top3[0]["num"], top3[1]["num"], top3[2]["num"]]),
            "payout": scraped_amounts[0],
        })

    payout = fuku3_payouts[0]["payout"] if fuku3_payouts else 0

    return {
        "p1": top3[0]["num"],
        "p1_name": top3[0]["name"],
        "p2": top3[1]["num"],
        "p2_name": top3[1]["name"],
        "p3": top3[2]["num"],
        "p3_name": top3[2]["name"],
        "payout": payout,
        "top3": top3,
        "fuku3_payouts": fuku3_payouts,
    }


def scrape_race_result(netkeiba_race_id: str) -> Optional[Dict[str, Any]]:
    """netkeibaの結果ページから1〜3着の馬番・馬名（同着含む）と3連複払戻金を取得"""
    url = f"https://race.netkeiba.com/race/result.html?race_id={netkeiba_race_id}"
    html = fetch_html(url, default_enc="euc_jp", retries=3)
    return parse_race_result_html(html)


def is_valid_result(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    top3 = entry.get("top3")
    if isinstance(top3, list) and len(top3) >= 3:
        valid_entries = [e for e in top3 if isinstance(e, dict) and safe_int(e.get("num"), 0) > 0]
        if len(valid_entries) >= 3:
            return True
    return (
        safe_int(entry.get("p1"), 0) > 0
        and safe_int(entry.get("p2"), 0) > 0
        and safe_int(entry.get("p3"), 0) > 0
    )


def has_valid_payout(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if safe_int(entry.get("payout"), 0) > 0:
        return True
    fuku3 = entry.get("fuku3_payouts")
    if isinstance(fuku3, list):
        return any(safe_int(item.get("payout"), 0) > 0 for item in fuku3 if isinstance(item, dict))
    return False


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
            pay = safe_int(row.get("payout"), 0)
            p1_name = (row.get("p1_name") or "").strip()
            p2_name = (row.get("p2_name") or "").strip()
            p3_name = (row.get("p3_name") or "").strip()
            merged_results[rid] = {
                "p1": p1,
                "p1_name": p1_name,
                "p2": p2,
                "p2_name": p2_name,
                "p3": p3,
                "p3_name": p3_name,
                "payout": pay,
                "top3": [
                    {"rank": 1, "num": p1, "name": p1_name},
                    {"rank": 2, "num": p2, "name": p2_name},
                    {"rank": 3, "num": p3, "name": p3_name},
                ],
                "fuku3_payouts": (
                    [{"combo": sorted([p1, p2, p3]), "payout": pay}]
                    if pay > 0 and len({p1, p2, p3}) == 3
                    else []
                ),
            }
            continue

        # 2. すでに確定済みの結果（払戻金あり）が保存されていれば再取得せず保護
        prev = existing_results.get(rid)
        if is_valid_result(prev) and has_valid_payout(prev):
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
                top3_str = " / ".join(f"{e['rank']}着:{e['num']}" for e in scraped.get("top3", []))
                pay_str = "・".join(f"¥{p['payout']:,}" for p in scraped.get("fuku3_payouts", [])) or f"¥{scraped['payout']:,}"
                print(f"[RESULT OK] {rid}: {top3_str} ({pay_str})")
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
