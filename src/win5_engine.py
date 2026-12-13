import csv
import datetime
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

JST = datetime.timezone(datetime.timedelta(hours=9))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

LARGE_BOX_VENUES = {"東京", "新潟", "京都", "阪神", "中京"}
WIN5_MARKS = ["◎", "○", "▲", "☆", "△"]


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return default


def safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def safe_bool(val: Any) -> bool:
    return str(val or "").strip().lower() in ("true", "1", "yes", "y")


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
    """全開催日（土日・3日間開催含む）のnetkeiba公式WIN5対象セットを取得"""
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
    """JRA公式のWIN5対象レース一覧（全開催日分）を取得"""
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
            if not rid:
                continue
            grouped.setdefault(rid, []).append(row)
    return grouped


def evaluate_win5_race(race_id: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    ジェミ予想ノーコード版【WIN5専用システム】Ver.2.1 準拠：
    1着の勝ち切り能力に特化した100点満点評価（オッズ・人気完全非依存）
    ① 絶対能力(40) + ② 勝ち切り再現性(25) + ③ コース物理(20) + ④ 展開シナリオ(15)
    """
    first = rows[0]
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

    # 脚質構成から想定ペースを算出
    escapers = sum(1 for r in rows if (r.get("running_style") or "").strip() in ("逃", "逃げ"))
    fronts = sum(1 for r in rows if (r.get("running_style") or "").strip() in ("先", "先行"))
    pressure = escapers * 1.5 + fronts * 0.6
    if pressure >= 6.5:
        pace_type = "HIGH"
        pace_label = "ハイペース想定"
    elif pressure <= 3.5:
        pace_type = "SLOW"
        pace_label = "スローペース想定"
    else:
        pace_type = "AVG"
        pace_label = "平均ペース想定"

    is_large_box = venue in LARGE_BOX_VENUES and surface == "turf"

    evaluated_horses: List[Dict[str, Any]] = []
    for r in rows:
        number = safe_int(r.get("number"), 0)
        gate = safe_int(r.get("gate"), 1)
        name = (r.get("horse_name") or f"{number}番").strip()
        jockey = (r.get("jockey") or "未定").strip()
        style = (r.get("running_style") or "差").strip()

        ability_raw = safe_float(r.get("ability_raw"), 30.0)
        stability_raw = safe_float(r.get("stability_raw"), 17.0)
        physics_raw = safe_float(r.get("physics_raw"), 15.5)
        scenario_raw = safe_float(r.get("scenario_raw"), 12.5)
        adjustment = safe_float(r.get("adjustment"), 0.0)

        tetsuo_protected = safe_bool(r.get("tetsuo_protected"))
        overseas_missing = safe_bool(r.get("overseas_missing_gap"))
        early_1111 = safe_int(r.get("early_1111_count"), 0)
        dist_untested = safe_bool(r.get("distance_untested"))

        # ① 絶対能力 (0〜40点): 1着を取り切るピーク能力を重視
        ability_win = ability_raw
        if ability_raw >= 35.0:
            ability_win += 0.8
        ability_win = round(max(20.0, min(40.0, ability_win)), 1)

        # ② 勝ち切り再現性 (0〜25点): 2・3着の安定よりも押し切り・差し切り再現性を評価
        win_repro = stability_raw * 0.92 + (ability_raw - 31.0) * 0.35
        if early_1111 >= 1 and escapers <= 2:
            win_repro += 1.2
        elif early_1111 >= 2 and escapers >= 3:
            win_repro -= 0.9
        if tetsuo_protected:
            win_repro += 0.4
        if overseas_missing:
            win_repro += 0.5
        win_repro = round(max(10.0, min(25.0, win_repro)), 1)

        # ③ コース物理 (0〜20点): Ver.2.1 高齢馬の機械的減点なし
        physics_win = physics_raw
        if dist_untested:
            physics_win -= 0.7
        if surface == "turf" and field_size >= 15 and gate <= 3:
            physics_win += 0.4
        elif surface == "dirt" and gate >= 6:
            physics_win += 0.4
        physics_win = round(max(10.0, min(20.0, physics_win)), 1)

        # ④ 展開シナリオ (0〜15点): Ver.2.1 大箱コースでのスロー評価是正
        scenario_win = scenario_raw
        if is_large_box and pace_type == "SLOW" and style in ("差", "差し", "追", "追込"):
            scenario_win += 0.9
        elif (not is_large_box) and pace_type == "SLOW" and style in ("逃", "逃げ", "先", "先行"):
            scenario_win += 0.6
        elif pace_type == "HIGH" and style in ("差", "差し", "追", "追込"):
            scenario_win += 0.6
        scenario_win = round(max(8.0, min(15.0, scenario_win)), 1)

        total = round(max(40.0, min(100.0, ability_win + win_repro + physics_win + scenario_win + adjustment)), 1)

        tags: List[str] = []
        if early_1111 >= 1 and escapers <= 2:
            tags.append("単騎主導権")
        if tetsuo_protected:
            tags.append("休み明け保護")
        if overseas_missing:
            tags.append("海外実績保護")
        if is_large_box and pace_type == "SLOW" and style in ("差", "差し", "追", "追込"):
            tags.append("大箱瞬発補正")

        evaluated_horses.append({
            "number": number,
            "gate": gate,
            "name": name,
            "jockey": jockey,
            "style": style,
            "scores": {
                "ability": ability_win,
                "win_repro": win_repro,
                "physics": physics_win,
                "scenario": scenario_win,
                "total": total,
            },
            "tags": tags,
        })

    evaluated_horses.sort(key=lambda h: (h["scores"]["total"], h["scores"]["ability"], -h["number"]), reverse=True)
    for idx, h in enumerate(evaluated_horses):
        h["mark"] = WIN5_MARKS[idx] if idx < len(WIN5_MARKS) else ""

    # 信頼度スコア＆混戦減算フィルター算出
    top1 = evaluated_horses[0]["scores"]["total"]
    top2 = evaluated_horses[1]["scores"]["total"] if len(evaluated_horses) > 1 else top1
    top4 = evaluated_horses[3]["scores"]["total"] if len(evaluated_horses) > 3 else top2
    gap_1_2 = round(top1 - top2, 1)
    gap_1_4 = round(top1 - top4, 1)

    confidence = top1 - 4.0 + gap_1_2 * 1.8 + gap_1_4 * 0.7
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
    if gap_1_2 <= 0.8:
        confidence -= 3.0
        filter_notes.append("上位僅差(-3.0)")

    confidence = round(max(55.0, min(96.0, confidence)), 1)

    # WIN5専用ランク・基本推奨頭数（Ver.2.1 基準）
    if confidence >= 88.0 and gap_1_2 >= 2.0:
        rank = "S"
        base_picks = 1
        strategy_hint = "1点突破候補（実力断層あり）"
    elif confidence >= 82.0:
        rank = "A+"
        base_picks = 2
        strategy_hint = "2頭絞り推奨（上位有力）"
    elif confidence >= 76.0:
        rank = "A"
        base_picks = 3
        strategy_hint = "3頭押さえ推奨（やや混戦）"
    else:
        rank = "B"
        base_picks = 4
        strategy_hint = "広め3〜4頭警戒（波乱含み）"

    return {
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
    """信頼度差に基づき、合計点数が24〜64点に収まるよう5レースの頭数を傾斜配分"""
    counts = [leg["base_picks"] for leg in legs]

    def prod(arr: List[int]) -> int:
        p = 1
        for x in arr:
            p *= max(1, x)
        return p

    while prod(counts) > max_combos:
        candidates = [i for i, c in enumerate(counts) if c > 1]
        if not candidates:
            break
        best_i = max(candidates, key=lambda i: (legs[i]["confidence"], legs[i]["gap_1_2"]))
        counts[best_i] -= 1

    while prod(counts) < min_combos:
        candidates = [i for i, c in enumerate(counts) if c < min(4, len(legs[i]["horses"]))]
        if not candidates:
            break
        worst_i = min(candidates, key=lambda i: (legs[i]["confidence"], legs[i]["gap_1_2"]))
        counts[worst_i] += 1

    return counts


def build_presets(legs: List[Dict[str, Any]], ai_counts: List[int]) -> Dict[str, List[int]]:
    n = len(legs)
    if n == 0:
        return {}

    order_conf_desc = sorted(range(n), key=lambda i: (legs[i]["confidence"], legs[i]["gap_1_2"]), reverse=True)
    order_conf_asc = list(reversed(order_conf_desc))

    def clamp(idx: int, val: int) -> int:
        return max(1, min(val, len(legs[idx]["horses"])))

    even_32 = [clamp(i, 2) for i in range(n)]

    tight_16 = [clamp(i, 2) for i in range(n)]
    if n >= 5:
        tight_16[order_conf_desc[0]] = 1

    balance_24 = [clamp(i, 2) for i in range(n)]
    if n >= 5:
        balance_24[order_conf_desc[0]] = 1
        balance_24[order_conf_asc[0]] = clamp(order_conf_asc[0], 3)

    wide_48 = [clamp(i, 2) for i in range(n)]
    if n >= 5:
        wide_48[order_conf_asc[0]] = clamp(order_conf_asc[0], 3)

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
) -> Tuple[List[Dict[str, Any]], bool, str]:
    all_races = list(evaluated_map.values())
    if not all_races:
        return [], False, "対象レースなし"

    # 1. netkeiba公式WIN5ページからrace_id一致を確認
    for w5_ids in fetch_netkeiba_win5_sets():
        matched = [evaluated_map[rid] for rid in w5_ids if rid in evaluated_map]
        if len(matched) == 5:
            matched.sort(key=lambda r: (r["start_time"], r["race_no"]))
            return matched, True, "netkeiba公式WIN5対象5レース"

    # 2. JRA公式WIN5日程（全開催日掲載）から(競馬場, レース番号)一致を確認
    vr_map = {(r["venue"], r["race_no"]): r for r in all_races}
    jra_sched = fetch_jra_win5_schedule()
    if re.fullmatch(r"\d{8}", target_date_str):
        md = (int(target_date_str[4:6]), int(target_date_str[6:8]))
        if md in jra_sched:
            matched = [vr_map[k] for k in jra_sched[md] if k in vr_map]
            if len(matched) == 5:
                matched.sort(key=lambda r: (r["start_time"], r["race_no"]))
                return matched, True, "JRA公式WIN5対象5レース"

    # 3. 通信エラー等で公式一覧が取れなかった場合の代替抽出
    #    9R〜11Rを発走順に並べ後ろ5戦を採用（2場開催:9R+10R×2+11R×2、3場開催:10R×2+11R×3に対応）
    priority = [r for r in all_races if r["race_no"] in (9, 10, 11)]
    priority.sort(key=lambda r: (r["start_time"], r["race_no"]))
    if len(priority) >= 5:
        selected = priority[-5:]
    else:
        others = [r for r in all_races if r not in priority]
        others.sort(key=lambda r: (r["start_time"], r["race_no"]))
        selected = (priority + others)[:5]
        selected.sort(key=lambda r: (r["start_time"], r["race_no"]))

    return selected, False, "主要5レース自動抽出（公式一覧未取得時の代替）"


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)
    date_str = os.environ.get("TARGET_DATE", "").strip()
    if not re.fullmatch(r"\d{8}", date_str):
        date_str = now_jst.strftime("%Y%m%d")

    grouped = load_races_from_csv(base / "data" / "races_input.csv")
    evaluated_map = {rid: evaluate_win5_race(rid, rows) for rid, rows in grouped.items() if rows}

    selected_legs, is_official, source_label = select_win5_races(evaluated_map, date_str)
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
        "version": "WIN5専用システム Ver.2.1",
        "updated_at": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        "target_date": date_str,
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
    print(f"[WIN5 OK] {source_label} / {len(legs_out)}戦 / AI推奨 {payload['ai_total_combos']}点")


if __name__ == "__main__":
    main()
