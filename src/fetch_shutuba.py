import csv
import datetime
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
from bs4 import BeautifulSoup

JST = datetime.timezone(datetime.timedelta(hours=9))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

VENUE_MAP = {
    "01": "札幌", "02": "函館", "03": "福島", "04": "新潟", "05": "東京",
    "06": "中山", "07": "中京", "08": "京都", "09": "阪神", "10": "小倉",
}

TARGET_RACE_NUMBERS = {9, 10, 11, 12}

OVERSEAS_KEYWORDS = (
    "アスコット", "ヨーク", "ニューマ", "エプソム", "グッドウ", "サンダウ", "ドンカス",
    "ロンシャン", "パリロン", "シャンティ", "サンクル", "ドーヴィ", "カラ", "レパーズ",
    "メイダン", "ドバイ", "キングア", "サウジ", "リヤド", "シャティ", "香港", "ハッピー",
    "デルマー", "チャーチ", "サンタア", "キーンラ", "ベルモン", "サラトガ", "ブリーダー",
    "ランドウ", "フレミン", "コーフィ", "ムーニー", "ローズヒ", "海外", "豪", "英", "仏", "愛", "米", "独", "首", "沙",
)

BABA_LABEL_MAP = {
    "良": "良",
    "稍": "稍重",
    "稍重": "稍重",
    "重": "重",
    "不": "不良",
    "不良": "不良",
}


def _norm_horse_name(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).strip()


def _is_overseas_run(p_txt: str) -> bool:
    t = str(p_txt or "")
    return any(kw in t for kw in OVERSEAS_KEYWORDS)


def fetch_html(url: str, default_enc: str = "euc_jp", retries: int = 3) -> str:
    for i in range(retries):
        try:
            res = requests.get(url, headers=HEADERS, timeout=15)
            if res.status_code >= 400:
                return ""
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
            time.sleep(1.0)
    return ""


def fetch_official_kaisai_dates(cand_dates: List[str]) -> Set[str]:
    """netkeiba公式カレンダーからJRA開催日一覧を取得し、非開催日の誤取得を防止"""
    official_dates: Set[str] = set()
    ym_pairs = sorted({(int(d[:4]), int(d[4:6])) for d in cand_dates if re.fullmatch(r"\d{8}", d)})

    for y, m in ym_pairs:
        cal_url = f"https://race.netkeiba.com/top/calendar.html?year={y}&month={m}"
        html = fetch_html(cal_url, default_enc="euc_jp", retries=2)
        if html:
            for fd in re.findall(r"kaisai_date=(\d{8})", html):
                official_dates.add(fd)

    if not official_dates:
        for d in cand_dates:
            if not re.fullmatch(r"\d{8}", d):
                continue
            y, mm, dd = d[:4], d[4:6], d[6:8]
            jra_day_url = f"https://www.jra.go.jp/keiba/calendar{y}/{y}/{mm}/{mm}{dd}.html"
            html = fetch_html(jra_day_url, default_enc="cp932", retries=1)
            if html and ("競馬番組" in html or "レース" in html):
                official_dates.add(d)

    return official_dates


def build_candidate_dates(now_jst: datetime.datetime) -> List[str]:
    """
    17:30未満：当日開催を最優先し、非開催日なら翌日・翌々日の枠順確定分を探索
    17:30以降：当日レース終了後とみなし、翌日・翌々日の枠順確定分へ自動切替
    """
    is_after_races = (now_jst.hour > 17) or (now_jst.hour == 17 and now_jst.minute >= 30)
    offsets = [1, 2] if is_after_races else [0, 1, 2]
    return [(now_jst + datetime.timedelta(days=off)).strftime("%Y%m%d") for off in offsets]


def fetch_race_ids_for_date(date_str: str) -> List[str]:
    list_url = f"https://race.netkeiba.com/top/race_list_sub.html?kaisai_date={date_str}"
    html = fetch_html(list_url, default_enc="utf-8")
    if not html:
        return []

    r_ids = re.findall(r"race_id=(\d{12})", html)
    found_ids: List[str] = []
    seen = set()
    for rid in sorted(set(r_ids)):
        venue_code = rid[4:6]
        race_no = int(rid[-2:])
        if venue_code in VENUE_MAP and race_no in TARGET_RACE_NUMBERS and rid not in seen:
            seen.add(rid)
            found_ids.append(rid)
    return found_ids


def load_manual_race_ids(target_file: Path) -> List[str]:
    if not target_file.exists():
        return []
    manual_ids: List[str] = []
    for line in target_file.read_text(encoding="utf-8-sig").splitlines():
        clean = line.split("#")[0].strip()
        if re.fullmatch(r"\d{12}", clean):
            manual_ids.append(clean)
    return manual_ids


def _extract_sex_age(tr_el: Any) -> str:
    barei_el = tr_el.select_one("td.Barei, td[class*='Barei'], .Barei")
    if barei_el:
        m = re.search(r"(牡|牝|セ|せん)\s*(\d{1,2})", barei_el.get_text(" ", strip=True))
        if m:
            sex = "セ" if m.group(1) == "せん" else m.group(1)
            return f"{sex}{m.group(2)}"
    for td_el in tr_el.select("td"):
        txt = td_el.get_text(strip=True)
        m = re.match(r"^(牡|牝|セ|せん)\s*(\d{1,2})$", txt)
        if m:
            sex = "セ" if m.group(1) == "せん" else m.group(1)
            return f"{sex}{m.group(2)}"
    m = re.search(r"(牡|牝|セ)\s*(\d{1,2})", tr_el.get_text(" ", strip=True))
    if m:
        return f"{m.group(1)}{m.group(2)}"
    return "—"


def _extract_weight(tr_el: Any) -> float:
    for td_el in tr_el.select("td"):
        txt = td_el.get_text(strip=True)
        if re.match(r"^\d{2}\.\d$", txt):
            val = float(txt)
            if 48.0 <= val <= 64.0:
                return val
    return 56.0


def _extract_trainer(tr_el: Any) -> str:
    el = tr_el.select_one("td.Trainer, td[class*='Trainer']")
    if not el:
        return "—"
    txt = re.sub(r"\s+", "", el.get_text(" ", strip=True))
    return txt[:10] if txt else "—"


def _extract_horse_weight(tr_el: Any) -> str:
    el = tr_el.select_one("td.Weight, td[class*='Weight']")
    if not el:
        return "—"
    txt = re.sub(r"\s+", "", el.get_text(" ", strip=True))
    if re.search(r"\d{3}", txt):
        return txt[:12]
    return "—"


def _extract_corner_pass(p_txt: str) -> Tuple[int, int, str]:
    for m in re.finditer(r"(?<![0-9./-])(\d{1,2}(?:-\d{1,2}){1,3})(?![0-9./-])", str(p_txt or "")):
        parts = [int(x) for x in m.group(1).split("-")]
        if all(1 <= x <= 18 for x in parts):
            return parts[0], parts[-1], m.group(1)
    return 0, 0, ""


def summarize_past_runs(
    past_runs: List[Dict[str, Any]],
    corner_positions: List[int],
    race_date: datetime.datetime,
    target_surface: str,
    target_dist: int,
) -> Dict[str, Any]:
    finishes: List[int] = []
    gaps: List[float] = []
    early_1111_count = 0
    same_dist_ok = False
    overseas_missing_gap = False
    days_since_last: Optional[int] = None
    recent_labels: List[str] = []

    for idx, run in enumerate(past_runs[:5]):
        rk = int(run.get("rank", 0) or 0)
        if rk > 0:
            finishes.append(rk)

        if idx < 3:
            s_char = "ダ" if bool(run.get("isDirt", False)) else "芝"
            d_val = int(run.get("dist", 0) or 0)
            rk_txt = f"{rk}着" if rk > 0 else "—"
            d_txt = f"{s_char}{d_val}" if d_val > 0 else ""
            recent_labels.append(f"{rk_txt}{d_txt}".strip())

        if idx == 0:
            d_str = str(run.get("dateStr", "")).strip()
            if re.match(r"^\d{4}-\d{2}-\d{2}$", d_str):
                try:
                    last_dt = datetime.datetime.strptime(d_str, "%Y-%m-%d")
                    days_since_last = (race_date - last_dt).days
                except ValueError:
                    pass

        dist_val = int(run.get("dist", 0) or 0)
        run_surface = "dirt" if bool(run.get("isDirt", False)) else "turf"
        if dist_val > 0 and run_surface == target_surface and abs(dist_val - target_dist) <= 200:
            same_dist_ok = True

        pass_str = str(run.get("passStr", "")).strip()
        if pass_str:
            parts = [int(x) for x in pass_str.split("-")]
            if parts and all(p == 1 for p in parts):
                early_1111_count += 1

        if bool(run.get("hasMargin", False)):
            gaps.append(float(run.get("margin", 0.0)))
        elif bool(run.get("isOverseas", False)):
            overseas_missing_gap = True

    if corner_positions:
        avg_pos = sum(corner_positions) / len(corner_positions)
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
        "distance_untested": (len(past_runs) > 0 and not same_dist_ok),
        "tetsuo_protected": (days_since_last is not None and days_since_last >= 90),
        "overseas_missing_gap": overseas_missing_gap,
        "recent_runs": " / ".join(recent_labels) if recent_labels else "初出走・データなし",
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

    if finishes:
        top3_rate = sum(1 for f in finishes if f <= 3) / len(finishes)
        win_rate = sum(1 for f in finishes if f == 1) / len(finishes)
        avg_gap = sum(gaps) / len(gaps) if gaps else 0.7
        gap_bonus = max(-4.0, min(5.0, (0.6 - avg_gap) * 5.0))
        ability = 30.5 + top3_rate * 4.5 + win_rate * 2.5 + gap_bonus
    else:
        ability = 31.0
    ability = round(max(24.0, min(38.5, ability)), 1)

    if finishes:
        board_rate = sum(1 for f in finishes if f <= 5) / len(finishes)
        big_loss = sum(1 for f in finishes if f >= 10)
        stability = 16.0 + board_rate * 7.5 - big_loss * 1.2
    else:
        stability = 17.5
    stability = round(max(12.0, min(24.0, stability)), 1)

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


def scrape_shutuba_race(race_id: str, race_date: datetime.datetime) -> Tuple[List[Dict[str, Any]], str]:
    url_basic = f"https://race.netkeiba.com/race/shutuba.html?race_id={race_id}"
    html = fetch_html(url_basic, default_enc="euc_jp")

    url_past = f"https://race.netkeiba.com/race/shutuba_past.html?race_id={race_id}"
    html_past = fetch_html(url_past, default_enc="euc_jp")

    if not html or "HorseList" not in html:
        html = html_past

    if not html:
        return [], "HTML取得失敗"

    soup = BeautifulSoup(html, "html.parser")

    v_code = race_id[4:6]
    venue = VENUE_MAP.get(v_code, "JRA")
    race_no = int(race_id[-2:])

    r_name_el = soup.select_one(".RaceName")
    race_name = r_name_el.get_text(strip=True) if r_name_el else f"{race_no}R"
    race_name = re.sub(r"[\r\n\t]+", "", race_name).strip()

    r_data01 = soup.select_one(".RaceData01")
    data01_txt = r_data01.get_text(" ", strip=True) if r_data01 else ""

    r_data02 = soup.select_one(".RaceData02")
    data02_txt = r_data02.get_text(" ", strip=True) if r_data02 else ""

    is_handicap = ("ハンデ" in data02_txt) or ("ハンデ" in race_name)
    is_international = "国際" in data02_txt

    default_times = {9: "14:25", 10: "15:00", 11: "15:35", 12: "16:10"}
    m_time = re.search(r"(\d{1,2}:\d{2})\s*発走", data01_txt)
    start_time = m_time.group(1) if m_time else default_times.get(race_no, "15:00")
    if len(start_time) == 4:
        start_time = "0" + start_time

    m_course = re.search(r"(芝|ダ|障)[^\d]*(\d{3,4})m", data01_txt)
    surface = "turf" if (m_course and m_course.group(1) == "芝") else "dirt"
    distance = int(m_course.group(2)) if m_course else 1600

    m_baba = re.search(r"馬場[:：]?\s*(良|稍重|稍|重|不良|不)", data01_txt)
    if not m_baba:
        m_baba = re.search(r"\s(良|稍重|稍|重|不良|不)(?:\s|$)", data01_txt)
    going = BABA_LABEL_MAP.get(m_baba.group(1), "良") if m_baba else "良"

    past_map: Dict[str, Dict[str, Any]] = {}
    if html_past and ("Shutuba_Past5_Table" in html_past or "HorseList" in html_past or "Past" in html_past):
        soup_past = BeautifulSoup(html_past, "html.parser")
        past_rows = soup_past.select("table.Shutuba_Past5_Table tbody tr, table.Shutuba_Past5_Table tr, tr.HorseList")
        for ptr in past_rows:
            p_name_el = ptr.select_one(".Horse02 a, .HorseName a, .Horse_Name a, .HorseName, .Horse_Info a")
            p_name = p_name_el.get_text(strip=True) if p_name_el else ""
            p_name_key = _norm_horse_name(p_name)
            if not p_name_key:
                continue

            p_sex_age = _extract_sex_age(ptr)
            p_runs: List[Dict[str, Any]] = []
            c_pos: List[int] = []
            for p_td in ptr.select("td.Past")[:5]:
                p_txt = p_td.get_text(" ", strip=True)
                if not p_txt or len(p_txt) < 6:
                    continue

                rank_num = 0
                rank_el = p_td.select_one(".Num")
                if rank_el and rank_el.get_text(strip=True).isdigit():
                    rank_num = int(rank_el.get_text(strip=True))
                else:
                    d1_spans = p_td.select(".Data01 span")
                    if len(d1_spans) >= 2 and d1_spans[1].get_text(strip=True).isdigit():
                        rank_num = int(d1_spans[1].get_text(strip=True))

                m_dist = re.search(r"(芝|ダ|障)\s*(\d{3,4})", p_txt)
                is_dirt_run = (m_dist.group(1) == "ダ") if m_dist else ("ダ" in p_txt)
                dist_val = int(m_dist.group(2)) if m_dist else 0

                m_margin = re.search(r"\((-?\d\.\d)\)", p_txt)
                has_margin = m_margin is not None
                margin_val = float(m_margin.group(1)) if m_margin else 0.0

                pass1_val, pass4_val, pass_str = _extract_corner_pass(p_txt)
                if pass1_val > 0:
                    c_pos.append(pass1_val)

                m_pdate = re.search(r"(\d{4})\.(\d{2})\.(\d{2})", p_txt)
                run_date_str = f"{m_pdate.group(1)}-{m_pdate.group(2)}-{m_pdate.group(3)}" if m_pdate else ""

                p_runs.append({
                    "rank": rank_num if rank_num > 0 else 6,
                    "dist": dist_val,
                    "isDirt": is_dirt_run,
                    "margin": margin_val,
                    "hasMargin": has_margin,
                    "pass1": pass1_val,
                    "pass4": pass4_val,
                    "passStr": pass_str,
                    "isOverseas": _is_overseas_run(p_txt),
                    "dateStr": run_date_str,
                })

            if p_runs or p_sex_age != "—":
                past_map[p_name_key] = {
                    "pastRuns": p_runs,
                    "corner_positions": c_pos,
                    "sex_age": p_sex_age,
                }

    raw_rows_data: List[Dict[str, Any]] = []
    seen_names = set()
    rows = soup.select("tr.HorseList")
    has_official_umaban = False

    for tr in rows:
        if "Cancel" in (tr.get("class") or []) or "除外" in tr.get_text() or "取消" in tr.get_text():
            continue

        name_el = tr.select_one(".HorseName a, .Horse_Name a, .HorseName")
        h_name = name_el.get_text(strip=True) if name_el else ""
        if not h_name or h_name in seen_names:
            continue
        seen_names.add(h_name)

        if len(raw_rows_data) >= 18:
            break

        uma_td = tr.select_one("td[class*='Umaban']")
        uma_txt = uma_td.get_text(strip=True) if uma_td else ""
        if uma_txt.isdigit() and 1 <= int(uma_txt) <= 18:
            umaban = int(uma_txt)
            has_official_umaban = True
        else:
            umaban = 0

        waku_td = tr.select_one("td[class*='Waku']")
        waku_txt = waku_td.get_text(strip=True) if waku_td else ""
        waku = int(waku_txt) if (waku_txt.isdigit() and 1 <= int(waku_txt) <= 8) else 0

        jockey_el = tr.select_one(".Jockey a, .Jockey")
        jockey = jockey_el.get_text(strip=True) if jockey_el else "未定"
        jockey = re.sub(r"[▲△☆◇★\s]+", "", jockey)[:6] or "未定"

        weight_kg = _extract_weight(tr)
        trainer = _extract_trainer(tr)
        horse_weight = _extract_horse_weight(tr)

        h_name_key = _norm_horse_name(h_name)
        p_info = past_map.get(h_name_key, {"pastRuns": [], "corner_positions": [], "sex_age": "—"})
        sex_age = _extract_sex_age(tr)
        if sex_age == "—" and p_info.get("sex_age"):
            sex_age = p_info["sex_age"]

        raw_rows_data.append({
            "umaban": umaban,
            "waku": waku,
            "name": h_name,
            "sex_age": sex_age,
            "jockey": jockey,
            "trainer": trainer,
            "horse_weight": horse_weight,
            "weight": weight_kg,
            "pastRuns": p_info["pastRuns"],
            "corner_positions": p_info["corner_positions"],
        })

    if len(raw_rows_data) < 5:
        return [], f"出走頭数不足 ({len(raw_rows_data)}頭)"

    official_uma_cnt = sum(1 for item in raw_rows_data if 1 <= item["umaban"] <= 18)
    if (not has_official_umaban) or (official_uma_cnt < len(raw_rows_data)):
        return [], "枠順未確定（正式馬番なし）"

    temp_horses = []
    matched_past_cnt = 0
    for idx, item in enumerate(raw_rows_data, 1):
        umaban = item["umaban"] if 1 <= item["umaban"] <= 18 else idx
        waku = item["waku"] if 1 <= item["waku"] <= 8 else min(8, (umaban - 1) // 2 + 1)
        if item["pastRuns"]:
            matched_past_cnt += 1

        past = summarize_past_runs(
            item["pastRuns"],
            item["corner_positions"],
            race_date,
            surface,
            distance,
        )
        temp_horses.append({
            "gate": waku,
            "number": umaban,
            "horse_name": item["name"],
            "sex_age": item["sex_age"],
            "jockey": item["jockey"],
            "trainer": item["trainer"],
            "horse_weight": item["horse_weight"],
            "weight": item["weight"],
            "past": past,
        })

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
            "sex_age": h["sex_age"],
            "jockey": h["jockey"],
            "trainer": h["trainer"],
            "horse_weight": h["horse_weight"],
            "weight": h["weight"],
            "running_style": past["style"],
            "recent_runs": past["recent_runs"],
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

    return records, f"{venue}{race_no}R {race_name} / 過去走紐づけ:{matched_past_cnt}/{field_size}頭"


def sync_results_input_csv(results_csv: Path, race_ids: List[str]) -> None:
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


def scrape_date_batch(
    date_str: str,
    race_ids: List[str],
    require_majority: bool = True,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    race_date = datetime.datetime.strptime(date_str, "%Y%m%d")
    all_records: List[Dict[str, Any]] = []
    fetched_race_ids: List[str] = []

    for rid in race_ids:
        recs, detail = scrape_shutuba_race(rid, race_date)
        if recs:
            all_records.extend(recs)
            fetched_race_ids.append(rid)
            print(f"[OK] {date_str} {rid}: {len(recs)}頭を取得 ({detail})")
        else:
            print(f"[SKIP] {date_str} {rid}: 取得スキップ ({detail})")
        time.sleep(0.45)

    # G1単体の先行枠順発表で中途半端に切り替わるのを防止（半数以上かつ最低4レース確定で採用）
    if require_majority and race_ids:
        min_required = min(len(race_ids), max(4, (len(race_ids) + 1) // 2))
        if len(fetched_race_ids) < min_required:
            print(f"[WAIT] {date_str}: 確定レース {len(fetched_race_ids)}/{len(race_ids)}件（基準{min_required}件未満のため枠順確定待ち）")
            return [], []

    return all_records, fetched_race_ids


def write_outputs(base: Path, active_date: str, all_records: List[Dict[str, Any]], fetched_race_ids: List[str]) -> None:
    races_csv = base / "data" / "races_input.csv"
    fieldnames = list(all_records[0].keys())
    with races_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_records)

    sync_results_input_csv(base / "data" / "results_input.csv", fetched_race_ids)

    active_date_file = base / "data" / "active_date.txt"
    active_date_file.write_text(f"{active_date}\n", encoding="utf-8")
    print(f"[DONE] 開催日 {active_date}: 合計 {len(fetched_race_ids)}レース / {len(all_records)}頭を出力しました。")


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)

    # 1. target_races.txt に手動レースID指定がある場合は最優先
    manual_ids = load_manual_race_ids(base / "data" / "target_races.txt")
    if manual_ids:
        env_date = os.environ.get("TARGET_DATE", "").strip()
        date_str = env_date if re.fullmatch(r"\d{8}", env_date) else now_jst.strftime("%Y%m%d")
        recs, fids = scrape_date_batch(date_str, manual_ids, require_majority=False)
        if recs:
            write_outputs(base, date_str, recs, fids)
        else:
            print("[INFO] 手動指定レースの有効な出馬表が0件のため既存CSVを保持します。")
        return

    # 2. ワークフロー入力で TARGET_DATE が手動指定された場合はその日のみ取得
    env_date = os.environ.get("TARGET_DATE", "").strip()
    if re.fullmatch(r"\d{8}", env_date):
        rids = fetch_race_ids_for_date(env_date)
        if not rids:
            print(f"[INFO] 指定日 {env_date}: 対象レースなしのため既存CSVを保持します。")
            return
        recs, fids = scrape_date_batch(env_date, rids, require_majority=False)
        if recs:
            write_outputs(base, env_date, recs, fids)
        else:
            print(f"[INFO] 指定日 {env_date}: 枠順未確定のため既存CSVを保持します。")
        return

    # 3. 自動実行：公式開催日の中から「枠順が確定している直近の開催日」を自動選択
    cand_dates = build_candidate_dates(now_jst)
    official_dates = fetch_official_kaisai_dates(cand_dates)
    print(f"[CHECK] 候補日 {cand_dates} / 公式開催日 {sorted(official_dates)}")

    for d_str in cand_dates:
        if official_dates and d_str not in official_dates:
            print(f"[SKIP] {d_str}: 非開催日のためスキップ")
            continue

        rids = fetch_race_ids_for_date(d_str)
        if not rids:
            print(f"[SKIP] {d_str}: 9R〜12Rの対象レース一覧なし")
            continue

        recs, fids = scrape_date_batch(d_str, rids, require_majority=True)
        if recs:
            write_outputs(base, d_str, recs, fids)
            return

    print("[INFO] 枠順確定済みの次開催レースがまだないため、既存CSVを保持します。")


if __name__ == "__main__":
    main()
