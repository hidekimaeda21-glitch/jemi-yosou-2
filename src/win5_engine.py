import csv
import datetime
import json
import os
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import requests
from bs4 import BeautifulSoup

from engine import (
    SIM_NOISE_SIGMA_NORMAL,
    SIM_NOISE_SIGMA_VOLATILE,
    calc_video_qualitative_bonus,
    get_course_sim_profile,
    is_auto_video_feature,
    load_horse_features,
    load_learning_state,
    norm_horse_name,
    safe_bool,
    safe_float,
    safe_int,
)

JST = datetime.timezone(datetime.timedelta(hours=9))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

WIN5_MARKS = ["◎", "○", "▲", "☆", "△"]


def fetch_html(url: str, default_enc: str = "euc_jp") -> str:
    try:
        res = requests.get(url, headers=HEADERS, timeout=12)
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
    except Exception:
        return ""


def fetch_netkeiba_win5_sets() -> List[List[str]]:
    win5_sets: List[List[str]] = []
    urls = [
        "https://race.netkeiba.com/top/win5.html",
        "https://race.netkeiba.com/top/win5.html?idx=0",
        "https://race.netkeiba.com/top/win5.html?idx=1",
        "https://race.netkeiba.com/top/win5.html?idx=2",
    ]
    for url in urls:
        html = fetch_html(url, default_enc="euc_jp")
        if not html:
            continue
        found = re.findall(r"race_id=(\d{12})", html)
        ordered: List[str] = []
        for rid in found:
            if rid not in ordered:
                ordered.append(rid)
        if len(ordered) >= 5:
            cand = ordered[:5]
            if cand not in win5_sets:
                win5_sets.append(cand)
    return win5_sets


def fetch_jra_win5_schedule() -> Dict[Tuple[int, int], List[Tuple[str, int]]]:
    url = "https://www.jra.go.jp/kouza/win5/info/racelist.html"
    html = fetch_html(url, default_enc="cp932")
    if not html:
        return {}
    soup = BeautifulSoup(html, "html.parser")
    schedule: Dict[Tuple[int, int], List[Tuple[str, int]]] = {}
    for tr in soup.select("table tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.select("th, td")]
        if len(cells) < 7:
            continue
        m_date = re.search(r"(\d{1,2})月\s*(\d{1,2})日", cells[0])
        if not m_date:
            continue
        month, day = int(m_date.group(1)), int(m_date.group(2))
        targets: List[Tuple[str, int]] = []
        for cell in cells[2:7]:
            m_r = re.search(r"(札幌|函館|福島|新潟|東京|中山|中京|京都|阪神|小倉)\s*(\d{1,2})R", cell)
            if m_r:
                targets.append((m_r.group(1), int(m_r.group(2))))
        if len(targets) == 5:
            schedule[(month, day)] = targets
    return schedule


def load_races_from_csv(csv_path: Path) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    if not csv_path.exists():
        return grouped
    with csv_path.open("r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            rid = (row.get("race_id") or "").strip()
            if rid:
                grouped.setdefault(rid, []).append(row)
    return grouped


def resolve_target_date(base: Path, now_jst: datetime.datetime) -> str:
    env_raw = os.environ.get("TARGET_DATE", "").strip()
    if env_raw:
        dates = [d.strip() for d in env_raw.split(",") if re.fullmatch(r"\d{8}", d.strip())]
        if dates:
            return sorted(dates)[-1]
    active_file = base / "data" / "active_date.txt"
    if active_file.exists():
        txt = active_file.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"\d{8}", txt):
            return txt
    return now_jst.strftime("%Y%m%d")


def evaluate_win5_race(
    race_id: str,
    rows: List[Dict[str, Any]],
    params: Dict[str, float],
    horse_features: Dict[str, Dict[str, Any]],
    now_jst: datetime.datetime,
) -> Dict[str, Any]:
    first = rows[0]
    raw_date = (first.get("race_date") or "").strip()
    race_date = raw_date if re.fullmatch(r"\d{8}", raw_date) else ""
    venue = (first.get("venue") or "").strip()
    race_no = safe_int(first.get("race_no"), 10)
    race_name = (first.get("race_name") or f"{race_no}R").strip()
    start_time = (first.get("start_time") or "15:00").strip()
    surface = (first.get("surface") or "turf").strip().lower()
    distance = safe_int(first.get("distance"), 1600)
    going = (first.get("going") or "良").strip()
    field_size = safe_int(first.get("field_size"), len(rows))
    is_handicap = safe_bool(first.get("is_handicap"))
    is_international = safe_bool(first.get("is_international"))

    surface_jp = "芝" if surface == "turf" else "ダート"
    condition = f"{surface_jp}{distance}m / {going} / {field_size}頭"

    escapers = sum(1 for r in rows if (r.get("running_style") or "").strip() in ("逃", "逃げ"))
    fronts = sum(1 for r in rows if (r.get("running_style") or "").strip() in ("先", "先行"))

    evaluated_horses: List[Dict[str, Any]] = []
    for r in rows:
        number = safe_int(r.get("number"), 0)
        gate = safe_int(r.get("gate"), 1)
        name = (r.get("horse_name") or f"{number}番").strip()
        jockey = (r.get("jockey") or "未定").strip()
        style = (r.get("running_style") or "差").strip()
        weight = safe_float(r.get("weight"), 56.0)

        ability_raw = safe_float(r.get("ability_raw"), 30.0)
        stability_raw = safe_float(r.get("stability_raw"), 17.0)
        adjustment = safe_float(r.get("adjustment"), 0.0)

        tetsuo_protected = safe_bool(r.get("tetsuo_protected"))
        overseas_missing = safe_bool(r.get("overseas_missing_gap"))
        early_1111 = safe_int(r.get("early_1111_count"), 0)
        dist_untested = safe_bool(r.get("distance_untested"))

        ability_win = ability_raw * params["w_ability"] + (0.8 if ability_raw >= 35.0 else 0.0)
        ability_win = round(max(20.0, min(40.0, ability_win)), 1)

        win_repro = (stability_raw * 0.90 + (ability_raw - 31.0) * 0.35) * params["w_stability"]
        if early_1111 >= 1 and escapers <= 2:
            win_repro += 1.0
        if tetsuo_protected:
            win_repro += 0.4
        if overseas_missing:
            win_repro += 0.5
        win_repro = round(max(10.0, min(25.0, win_repro)), 1)

        phys_base = 17.0 - (params["untested_penalty"] if dist_untested else 0.0)
        if weight <= 54.0:
            phys_base += 0.5
        elif weight >= 58.5:
            phys_base -= 0.4
        physics_win = round(max(10.0, min(20.0, phys_base * params["w_physics"])), 1)

        feat = horse_features.get(norm_horse_name(name), {})
        video_bonus, video_memo = calc_video_qualitative_bonus(feat, now_jst)
        video_is_manual = bool(feat) and (not is_auto_video_feature(feat)) and (abs(video_bonus) > 0.0 or bool(video_memo))

        win_base_power = round(ability_win + win_repro + physics_win + video_bonus + adjustment, 1)

        tags: List[str] = []
        if early_1111 >= 1 and escapers <= 2:
            tags.append("単騎主導権")
        if video_is_manual and (abs(video_bonus) >= 0.3 or video_memo):
            tags.append(f"手動映像:{video_memo or '映像特注'}")
        elif (not video_is_manual) and abs(video_bonus) >= 0.4 and video_memo:
            tags.append(f"自動回顧:{video_memo}")

        evaluated_horses.append({
            "number": number,
            "gate": gate,
            "name": name,
            "jockey": jockey,
            "style": style,
            "video_bonus": video_bonus,
            "video_memo": video_memo,
            "video_is_manual": video_is_manual,
            "win_base_power": win_base_power,
            "scores": {
                "ability": ability_win,
                "win_repro": win_repro,
                "physics": physics_win,
                "video": video_bonus,
                "total": win_base_power,
            },
            "tags": tags,
        })

    n_trials = 1000
    rng = random.Random(safe_int(race_id[-6:], 42) + 5555)
    closer_bias, straight_type, frame_bias = get_course_sim_profile(venue, surface, distance)
    style_axis = params["turf_style_bias"] if surface == "turf" else params["dirt_style_bias"]
    noise_sigma = SIM_NOISE_SIGMA_VOLATILE if (field_size >= 16 or is_handicap) else SIM_NOISE_SIGMA_NORMAL
    pace_mean = max(-1.4, min(1.4, (escapers - 1) * 0.55 + (fronts / max(1, len(evaluated_horses)) - 0.28) * 1.8))

    win_counts = {h["number"]: 0 for h in evaluated_horses}
    place_counts = {h["number"]: 0 for h in evaluated_horses}
    pace_counts = {"high": 0, "average": 0, "slow": 0}

    for _ in range(n_trials):
        pace_idx = max(-2.2, min(2.2, pace_mean + rng.gauss(0.0, 0.95)))
        if pace_idx >= 0.75:
            pace_counts["high"] += 1
        elif pace_idx <= -0.65:
            pace_counts["slow"] += 1
        else:
            pace_counts["average"] += 1

        trial_scores: List[Tuple[float, int]] = []
        for h in evaluated_horses:
            style = h["style"]
            gate = h["gate"]
            if style in ("逃", "逃げ"):
                s_eff = -pace_idx * 0.95 - closer_bias * 0.40 + style_axis
            elif style in ("先", "先行"):
                s_eff = -pace_idx * 0.35 - closer_bias * 0.20 + style_axis * 0.7
            elif style in ("差", "差し"):
                s_eff = pace_idx * 0.65 + closer_bias * 0.50 - style_axis * 0.7
            else:
                s_eff = pace_idx * 0.85 + closer_bias * 0.65 - style_axis

            g_eff = 0.0
            if surface == "turf":
                if gate <= 3:
                    g_eff += frame_bias * 0.65 + params["turf_inner_bias"]
                elif gate >= 7 and field_size >= 15:
                    g_eff -= frame_bias * 0.70
            else:
                if gate >= 6:
                    g_eff += abs(frame_bias) * 0.65 + params["dirt_outer_bias"]
                elif gate <= 2 and style not in ("逃", "逃げ"):
                    g_eff -= abs(frame_bias) * 0.60

            perf = h["win_base_power"] + s_eff + g_eff + rng.gauss(0.0, noise_sigma)
            trial_scores.append((perf, h["number"]))

        trial_scores.sort(key=lambda x: x[0], reverse=True)
        win_counts[trial_scores[0][1]] += 1
        for _, p_num in trial_scores[:3]:
            place_counts[p_num] += 1

    for h in evaluated_horses:
        w_rate = round(win_counts[h["number"]] * 100.0 / n_trials, 1)
        p_rate = round(place_counts[h["number"]] * 100.0 / n_trials, 1)
        h["sim_win_rate"] = w_rate
        h["sim_place_rate"] = p_rate
        h["scores"]["sim_win_rate"] = w_rate
        h["scores"]["sim_place_rate"] = p_rate

    evaluated_horses.sort(
        key=lambda h: (h["sim_win_rate"], h["sim_place_rate"], h["win_base_power"], -h["number"]),
        reverse=True,
    )
    for idx, h in enumerate(evaluated_horses):
        h["mark"] = WIN5_MARKS[idx] if idx < len(WIN5_MARKS) else ""

    dom_pace = max(pace_counts, key=pace_counts.get)
    pace_label = {"high": "ハイペース想定", "average": "平均ペース想定", "slow": "スローペース想定"}[dom_pace]

    top1_w = evaluated_horses[0]["sim_win_rate"]
    top2_w = evaluated_horses[1]["sim_win_rate"] if len(evaluated_horses) > 1 else 0.0
    top3_w_sum = sum(h["sim_win_rate"] for h in evaluated_horses[:3])
    gap_1_2 = round(max(0.0, top1_w - top2_w), 1)

    # 少頭数バイアス解消：出走頭数Nのランダム期待値（1/N×100%, 3/N×100%）からの超過分で正規化
    effective_n = max(5, len(evaluated_horses))
    rand_top1_w = 100.0 / effective_n
    rand_top3_w = min(100.0, 300.0 / effective_n)
    top1_w_excess = round(max(0.0, top1_w - rand_top1_w), 1)
    top3_w_excess = round(max(0.0, top3_w_sum - rand_top3_w), 1)

    confidence = (
        62.0
        + top1_w_excess * 0.58
        + min(8.0, gap_1_2 * 0.45)
        + min(8.0, top3_w_excess * 0.18)
    )
    filter_notes: List[str] = []
    if is_handicap:
        confidence -= 4.5
        filter_notes.append("ハンデ戦(-4.5)")
    if is_international:
        confidence -= 2.0
        filter_notes.append("国際戦(-2.0)")
    if field_size >= 16:
        confidence -= 2.5
        filter_notes.append("多頭数16頭以上(-2.5)")
    if going in ("重", "不良"):
        confidence -= 2.5
        filter_notes.append(f"道悪{going}(-2.5)")
    if gap_1_2 < 2.5:
        confidence -= 3.0
        filter_notes.append(f"1着率僅差({gap_1_2}%)")

    confidence = round(max(55.0, min(95.0, confidence)), 1)

    if confidence >= 88.0 and top1_w_excess >= 22.0 and gap_1_2 >= 10.0:
        rank = "S"
        base_picks = 1
        strategy_hint = "1点突破候補（1着確率突出）"
    elif confidence >= 80.0:
        rank = "A+"
        base_picks = 2
        strategy_hint = "2頭絞り推奨（上位2頭有力）"
    elif confidence >= 73.0:
        rank = "A"
        base_picks = 3
        strategy_hint = "3頭押さえ推奨（やや混戦）"
    else:
        rank = "B"
        base_picks = 4
        strategy_hint = "広め3〜4頭警戒（波乱含み）"

    return {
        "race_date": race_date,
        "race_id": race_id,
        "venue": venue,
        "race_no": race_no,
        "race_name": race_name,
        "start_time": start_time,
        "condition": condition,
        "pace_label": pace_label,
        "confidence": confidence,
        "rank": rank,
        "gap_1_2": gap_1_2,
        "base_picks": min(base_picks, len(evaluated_horses)),
        "strategy_hint": strategy_hint,
        "filter_notes": filter_notes,
        "horses": evaluated_horses,
    }


def optimize_pick_counts(legs: List[Dict[str, Any]], min_combos: int = 24, max_combos: int = 64) -> List[int]:
    counts = [leg["base_picks"] for leg in legs]

    def prod(arr: List[int]) -> int:
        p = 1
        for x in arr:
            p *= max(1, x)
        return p

    while prod(counts) > max_combos:
        cands = [i for i, c in enumerate(counts) if c > 1]
        if not cands:
            break
        best_i = max(cands, key=lambda i: (legs[i]["confidence"], legs[i]["gap_1_2"]))
        counts[best_i] -= 1

    while prod(counts) < min_combos:
        cands = [i for i, c in enumerate(counts) if c < min(4, len(legs[i]["horses"]))]
        if not cands:
            break
        worst_i = min(cands, key=lambda i: (legs[i]["confidence"], legs[i]["gap_1_2"]))
        counts[worst_i] += 1

    return counts


def build_presets(legs: List[Dict[str, Any]], ai_counts: List[int]) -> Dict[str, List[int]]:
    n = len(legs)
    if n == 0:
        return {}
    order_desc = sorted(range(n), key=lambda i: (legs[i]["confidence"], legs[i]["gap_1_2"]), reverse=True)
    order_asc = list(reversed(order_desc))

    def clamp_cnt(idx: int, val: int) -> int:
        return max(1, min(val, len(legs[idx]["horses"])))

    even_32 = [clamp_cnt(i, 2) for i in range(n)]
    tight_16 = [clamp_cnt(i, 2) for i in range(n)]
    balance_24 = [clamp_cnt(i, 2) for i in range(n)]
    wide_48 = [clamp_cnt(i, 2) for i in range(n)]
    if n >= 5:
        tight_16[order_desc[0]] = 1
        balance_24[order_desc[0]] = 1
        balance_24[order_asc[0]] = clamp_cnt(order_asc[0], 3)
        wide_48[order_asc[0]] = clamp_cnt(order_asc[0], 3)

    return {
        "ai_auto": ai_counts,
        "even_32": even_32,
        "tight_16": tight_16,
        "balance_24": balance_24,
        "wide_48": wide_48,
    }


def select_win5_races(
    evaluated_map: Dict[str, Dict[str, Any]],
    target_date_str: str,
) -> Tuple[List[Dict[str, Any]], bool, str, str]:
    """土日複数日が同時格納されていても、WIN5対象日の5レースだけを正確に抽出"""
    all_races = list(evaluated_map.values())
    if not all_races:
        return [], False, "対象レースなし", target_date_str

    # 1. netkeiba公式WIN5対象race_id照合（race_id完全一致のため土日混在でも確実）
    for w5_ids in fetch_netkeiba_win5_sets():
        matched = [evaluated_map[rid] for rid in w5_ids if rid in evaluated_map]
        if len(matched) == 5:
            matched.sort(key=lambda r: (r["start_time"], r["race_no"]))
            resolved_d = matched[0].get("race_date") or target_date_str
            return matched, True, "netkeiba公式WIN5対象5レース", resolved_d

    # 2. JRA公式スケジュール照合（格納済み日付のうち最新側からチェックし土日衝突を回避）
    jra_sched = fetch_jra_win5_schedule()
    unique_dates = sorted({r["race_date"] for r in all_races if r.get("race_date")}, reverse=True)
    check_dates = unique_dates if unique_dates else ([target_date_str] if re.fullmatch(r"\d{8}", target_date_str) else [])

    for d_str in check_dates:
        md = (int(d_str[4:6]), int(d_str[6:8]))
        if md not in jra_sched:
            continue
        day_races = [r for r in all_races if (not r.get("race_date")) or r["race_date"] == d_str]
        vr_map = {(r["venue"], r["race_no"]): r for r in day_races}
        matched = [vr_map[k] for k in jra_sched[md] if k in vr_map]
        if len(matched) == 5:
            matched.sort(key=lambda r: (r["start_time"], r["race_no"]))
            return matched, True, "JRA公式WIN5対象5レース", d_str

    # 3. 代替抽出：最新開催日のレースのみに絞って5戦抽出（土日混在を防止）
    fallback_date = unique_dates[0] if unique_dates else target_date_str
    day_races = [r for r in all_races if (not unique_dates) or r.get("race_date") == fallback_date]
    priority = [r for r in day_races if r["race_no"] in (9, 10, 11)]
    priority.sort(key=lambda r: (r["start_time"], r["race_no"]))
    if len(priority) >= 5:
        selected = priority[-5:]
    else:
        others = [r for r in day_races if r not in priority]
        others.sort(key=lambda r: (r["start_time"], r["race_no"]))
        selected = (priority + others)[:5]
        selected.sort(key=lambda r: (r["start_time"], r["race_no"]))
    return selected, False, "主要5レース自動抽出（公式一覧未取得時の代替）", fallback_date


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)
    date_str = resolve_target_date(base, now_jst)

    learning = load_learning_state(base / "data" / "learning_state.json")
    horse_features = load_horse_features(base / "data" / "horse_features.json")
    grouped = load_races_from_csv(base / "data" / "races_input.csv")

    evaluated_map = {
        rid: evaluate_win5_race(rid, rows, learning["params"], horse_features, now_jst)
        for rid, rows in grouped.items()
        if rows
    }

    selected_legs, is_official, source_label, resolved_date = select_win5_races(evaluated_map, date_str)
    ai_counts = optimize_pick_counts(selected_legs, min_combos=24, max_combos=64) if selected_legs else []
    presets = build_presets(selected_legs, ai_counts) if selected_legs else {}

    legs_out: List[Dict[str, Any]] = []
    for idx, leg in enumerate(selected_legs):
        leg_copy = dict(leg)
        leg_copy["leg_no"] = idx + 1
        leg_copy["ai_picks_count"] = ai_counts[idx] if idx < len(ai_counts) else 2
        legs_out.append(leg_copy)

    total_combos = 1
    for c in ai_counts:
        total_combos *= max(1, c)

    payload = {
        "version": "WIN5専用 Ver.3.3 Calibrated Sim1000",
        "updated_at": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        "target_date": resolved_date,
        "is_official_win5": is_official,
        "source_label": source_label,
        "ai_total_combos": total_combos if legs_out else 0,
        "ai_budget_yen": (total_combos * 100) if legs_out else 0,
        "presets": presets,
        "legs": legs_out,
    }

    out_path = base / "docs" / "win5.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[WIN5 OK] 対象日:{resolved_date} / {source_label} / AI推奨 {payload['ai_total_combos']}点")


if __name__ == "__main__":
    main()
