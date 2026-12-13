import csv
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}

VENUE_MAP = {
    "01": "札幌", "02": "函館", "03": "福島", "04": "新潟", "05": "東京",
    "06": "中山", "07": "中京", "08": "京都", "09": "阪神", "10": "小倉",
}

TARGET_RACE_NUMBERS = {9, 10, 11, 12}  # 自動抽出時の対象レース番号（9R〜12R）


def fetch_html(url: str) -> Optional[BeautifulSoup]:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return None
        resp.encoding = resp.apparent_encoding or "EUC-JP"
        return BeautifulSoup(resp.text, "html.parser")
    except Exception:
        return None


def get_target_race_ids(target_file: Path, date_str: str) -> List[str]:
    # 1. data/target_races.txt に12桁IDがあれば最優先で使用
    if target_file.exists():
        manual_ids = []
        for line in target_file.read_text(encoding="utf-8-sig").splitlines():
            clean = line.split("#")[0].strip()
            if re.fullmatch(r"\d{12}", clean):
                manual_ids.append(clean)
        if manual_ids:
            return manual_ids

    # 2. 手動指定が空なら開催日のレース一覧からJRA 9R〜12Rを自動抽出
    url = f"https://race.netkeiba.com/top/race_list_sub.html?kaisai_date={date_str}"
    soup = fetch_html(url)
    if not soup:
        return []

    found_ids: List[str] = []
    seen = set()
    for a in soup.select("a[href*='race_id=']"):
        m = re.search(r"race_id=(\d{12})", a.get("href", ""))
        if not m:
            continue
        rid = m.group(1)
        venue_code = rid[4:6]
        race_no = int(rid[10:12])
        if venue_code in VENUE_MAP and race_no in TARGET_RACE_NUMBERS and rid not in seen:
            seen.add(rid)
            found_ids.append(rid)

    return sorted(found_ids)


def parse_past_runs(row: Any, race_date: datetime, target_surface: str, target_dist: int) -> Dict[str, Any]:
    past_cells = row.select("td.Past")
    finishes: List[int] = []
    gaps: List[float] = []
    front_scores: List[float] = []
    early_1111_count = 0
    same_dist_ok = False
    overseas_missing_gap = False
    days_since_last: Optional[int] = None

    for idx, cell in enumerate(past_cells[:5]):
        text = cell.get_text(" ", strip=True)
        if not text:
            continue

        # 日付抽出（前走からの休養日数を算出）
        if idx == 0:
            dm = re.search(r"(\d{4})\.(\d{2})\.(\d{2})", text)
            if dm:
                try:
                    last_dt = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
                    days_since_last = (race_date - last_dt).days
                except ValueError:
                    pass

        # 着順抽出
        num_el = cell.select_one(".Num")
        if num_el:
            fm = re.search(r"\d+", num_el.get_text(strip=True))
            if fm:
                finishes.append(int(fm.group()))

        # 距離・馬場抽出
        dist_m = re.search(r"(芝|ダ)(\d{3,4})", text)
        if dist_m:
            s_type = "turf" if dist_m.group(1) == "芝" else "dirt"
            d_val = int(dist_m.group(2))
            if s_type == target_surface and abs(d_val - target_dist) <= 200:
                same_dist_ok = True

        # 通過順位抽出（例: 1-1-1-1 や 5-5-4-3）
        pass_m = re.search(r"\b(\d{1,2}-\d{1,2}(?:-\d{1,2})*)\b", text)
        if pass_m:
            parts = [int(x) for x in pass_m.group(1).split("-")]
            if all(p == 1 for p in parts):
                early_1111_count += 1
            front_scores.append(sum(parts) / len(parts))

        # 着差抽出（例: (0.3) や (-0.1)）
        gap_m = re.search(r"\(([+-]?\d+\.\d+)\)", text)
        if gap_m:
            gaps.append(float(gap_m.group(1)))
        elif any(k in text for k in ["海外", "香港", "ドバイ", "仏", "英", "米", "豪", "サウジ"]):
            overseas_missing_gap = True

    # 脚質判定
    if front_scores:
        avg_pos = sum(front_scores) / len(front_scores)
        if avg_pos <= 2.2:
            style = "逃"
        elif avg_pos <= 5.5:
            style = "先"
        elif avg_pos <= 10.0:
            style = "差"
        else:
            style = "追"
    else:
        style = "差"

    return {
        "finishes": finishes,
        "gaps": gaps,
        "style": style,
        "early_1111_count": early_1111_count,
        "distance_untested": not same_dist_ok,
        "tetsuo_protected": days_since_last is not None and days_since_last >= 90,
        "overseas_missing_gap": overseas_missing_gap,
    }


def compute_ver21_raw_scores(
    past: Dict[str, Any],
    gate: int,
    field_size: int,
    surface: str,
    weight: float,
    pace_type: str,
) -> Tuple[float, float, float, float]:
    finishes = past["finishes"]
    gaps = past["gaps"]

    # 1. 能力評価 (0-40): 着順と着差のみから純粋算出（オッズ・人気は一切不使用）
    if finishes:
        top3_rate = sum(1 for f in finishes if f <= 3) / len(finishes)
        win_rate = sum(1 for f in finishes if f == 1) / len(finishes)
        avg_gap = sum(gaps) / len(gaps) if gaps else 0.7
        gap_bonus = max(-4.0, min(5.0, (0.6 - avg_gap) * 5.0))
        ability = 30.5 + top3_rate * 4.5 + win_rate * 2.5 + gap_bonus
    else:
        ability = 31.0
    ability = round(max(24.0, min(38.5, ability)), 1)

    # 2. 安定性評価 (0-25): 近走の崩れにくさ・掲示板率
    if finishes:
        board_rate = sum(1 for f in finishes if f <= 5) / len(finishes)
        big_loss = sum(1 for f in finishes if f >= 10)
        stability = 16.0 + board_rate * 7.5 - big_loss * 1.2
    else:
        stability = 17.5
    stability = round(max(12.0, min(24.0, stability)), 1)

    # 3. 物理・コース適合評価 (0-20): 同距離実績・枠順・斤量バランス
    physics = 15.5
    if not past["distance_untested"]:
        physics += 1.8
    if surface == "dirt" and gate >= 5:
        physics += 0.6
    elif surface == "turf" and gate <= 4:
        physics += 0.6
    if weight <= 54.0:
        physics += 0.5
    elif weight >= 58.5:
        physics -= 0.4
    physics = round(max(12.0, min(19.0, physics)), 1)

    # 4. 展開適性評価 (0-15): 想定ペースと脚質の噛み合わせ
    style = past["style"]
    scenario = 12.5
    if pace_type == "HIGH":
        scenario += 1.5 if style in ("差", "追") else -0.5
    elif pace_type == "SLOW":
        scenario += 1.5 if style in ("逃", "先") else -0.5
    else:
        scenario += 1.0 if style in ("先", "差") else 0.0
    if field_size <= 12 and style in ("逃", "先"):
        scenario += 0.4
    scenario = round(max(10.0, min(14.5, scenario)), 1)

    return ability, stability, physics, scenario


def scrape_shutuba_race(race_id: str, race_date: datetime) -> List[Dict[str, Any]]:
    url = f"https://race.netkeiba.com/race/shutuba_past.html?race_id={race_id}"
    soup = fetch_html(url)
    if not soup:
        return []

    race_name_el = soup.select_one(".RaceName")
    race_name = race_name_el.get_text(strip=True) if race_name_el else f"{int(race_id[10:12])}R"
    venue = VENUE_MAP.get(race_id[4:6], "JRA")
    race_no = int(race_id[10:12])

    data01 = soup.select_one(".RaceData01")
    data01_txt = data01.get_text(" ", strip=True) if data01 else ""
    data02 = soup.select_one(".RaceData02")
    data02_txt = data02.get_text(" ", strip=True) if data02 else ""

    time_m = re.search(r"(\d{2}:\d{2})発走", data01_txt)
    default_times = {9: "14:25", 10: "15:00", 11: "15:35", 12: "16:10"}
    start_time = time_m.group(1) if time_m else default_times.get(race_no, "15:00")

    sd_m = re.search(r"(芝|ダ)(\d{3,4})m", data01_txt)
    surface = "turf" if (sd_m and sd_m.group(1) == "芝") else "dirt"
    distance = int(sd_m.group(2)) if sd_m else 1600

    going_m = re.search(r"馬場:(良|稍重|稍|重|不良)", data01_txt)
    going_raw = going_m.group(1) if going_m else "良"
    going = "稍重" if going_raw == "稍" else going_raw

    is_handicap = "ハンデ" in data02_txt
    is_international = "国際" in data02_txt

    horse_rows = soup.select("table.Shutuba_Past5_Table tr.HorseList")
    if not horse_rows:
        return []

    temp_horses = []
    for row in horse_rows:
        # 取消・除外馬をスキップ
        if "Cancel" in (row.get("class") or []):
            continue

        gate_el = row.select_one("td[class^='Waku']")
        umaban_el = row.select_one("td.Umaban")
        if not gate_el or not umaban_el:
            continue

        gate_digits = re.sub(r"[^\d]", "", gate_el.get_text(strip=True))
        num_digits = re.sub(r"[^\d]", "", umaban_el.get_text(strip=True))
        if not gate_digits or not num_digits:
            continue

        name_el = row.select_one(".Horse02 a") or row.select_one(".HorseName a")
        horse_name = name_el.get_text(strip=True) if name_el else f"馬{num_digits}"

        jockey_el = row.select_one(".Jockey a")
        jockey = jockey_el.get_text(strip=True) if jockey_el else "未定"

        # 斤量抽出（40.0〜62.9の小数パターン）
        w_m = re.search(r"\b(5\d\.\d|6[0-2]\.\d|4\d\.\d)\b", row.get_text(" ", strip=True))
        weight = float(w_m.group(1)) if w_m else 56.0

        past = parse_past_runs(row, race_date, surface, distance)
        temp_horses.append({
            "gate": int(gate_digits),
            "number": int(num_digits),
            "horse_name": horse_name,
            "jockey": jockey,
            "weight": weight,
            "past": past,
        })

    if not temp_horses:
        return []

    field_size = len(temp_horses)
    escapers = sum(1 for h in temp_horses if h["past"]["style"] == "逃")
    fronts = sum(1 for h in temp_horses if h["past"]["style"] == "先")
    pressure = escapers * 1.5 + fronts * 0.6
    pace_type = "HIGH" if pressure >= 6.5 else ("SLOW" if pressure <= 3.5 else "AVG")

    records: List[Dict[str, Any]] = []
    for h in temp_horses:
        past = h["past"]
        ability, stability, physics, scenario = compute_ver21_raw_scores(
            past, h["gate"], field_size, surface, h["weight"], pace_type
        )
        records.append({
            "race_id": race_id,
            "race_name": race_name,
            "venue": venue,
            "race_no": race_no,
            "start_time": start_time,
            "surface": surface,
            "distance": distance,
            "going": going,
            "field_size": field_size,
            "is_handicap": str(is_handicap).lower(),
            "is_international": str(is_international).lower(),
            "gate": h["gate"],
            "number": h["number"],
            "horse_name": h["horse_name"],
            "jockey": h["jockey"],
            "weight": h["weight"],
            "running_style": past["style"],
            "ability_raw": ability,
            "stability_raw": stability,
            "physics_raw": physics,
            "scenario_raw": scenario,
            "tetsuo_protected": str(past["tetsuo_protected"]).lower(),
            "overseas_missing_gap": str(past["overseas_missing_gap"]).lower(),
            "early_1111_count": past["early_1111_count"],
            "distance_untested": str(past["distance_untested"]).lower(),
            "adjustment": 0.0,
        })

    return records


def sync_results_input_csv(results_csv: Path, race_ids: List[str]) -> None:
    """取得したレースIDを results_input.csv にも自動同期（既存の手動入力行は保持）"""
    fieldnames = [
        "race_id", "p1", "p1_name", "p2", "p2_name", "p3", "p3_name", "payout", "netkeiba_race_id"
    ]
    existing: Dict[str, Dict[str, str]] = {}
    if results_csv.exists():
        with results_csv.open("r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                rid = (row.get("race_id") or "").strip()
                if rid:
                    existing[rid] = row

    updated_rows = []
    for rid in race_ids:
        if rid in existing:
            row = existing[rid]
            if not row.get("netkeiba_race_id"):
                row["netkeiba_race_id"] = rid
            updated_rows.append(row)
        else:
            updated_rows.append({
                "race_id": rid,
                "p1": "", "p1_name": "", "p2": "", "p2_name": "",
                "p3": "", "p3_name": "", "payout": "",
                "netkeiba_race_id": rid,
            })

    with results_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(updated_rows)


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    jst = timezone(timedelta(hours=9))
    now_jst = datetime.now(jst)

    date_str = os.environ.get("TARGET_DATE", "").strip()
    if not re.fullmatch(r"\d{8}", date_str):
        date_str = now_jst.strftime("%Y%m%d")

    race_date = datetime.strptime(date_str, "%Y%m%d")
    race_ids = get_target_race_ids(base / "data" / "target_races.txt", date_str)

    if not race_ids:
        print(f"[INFO] {date_str}: 対象レースが見つからないため既存CSVを保持します。")
        return

    all_records: List[Dict[str, Any]] = []
    fetched_race_ids: List[str] = []

    for rid in race_ids:
        recs = scrape_shutuba_race(rid, race_date)
        if recs:
            all_records.extend(recs)
            fetched_race_ids.append(rid)
            print(f"[OK] {rid}: {len(recs)}頭を取得")
        else:
            print(f"[SKIP] {rid}: 出馬表を取得できませんでした")
        time.sleep(1.5)  # サーバー負荷軽減のための待機

    if not all_records:
        print("[INFO] 有効な出馬表が0件のため既存CSVを保持します。")
        return

    races_csv = base / "data" / "races_input.csv"
    fieldnames = list(all_records[0].keys())
    with races_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_records)

    sync_results_input_csv(base / "data" / "results_input.csv", fetched_race_ids)
    print(f"[DONE] 合計 {len(fetched_race_ids)}レース / {len(all_records)}頭を出力しました。")


if __name__ == "__main__":
    main()
