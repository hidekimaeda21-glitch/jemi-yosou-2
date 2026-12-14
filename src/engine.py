import csv
import datetime
import json
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

JST = datetime.timezone(datetime.timedelta(hours=9))

DEFAULT_LEARNING_PARAMS = {
    "w_ability": 1.00,
    "w_stability": 1.00,
    "w_physics": 1.00,
    "turf_style_bias": 0.00,   # 芝：＋先行寄り / −差し寄り（-0.80〜+0.80）
    "dirt_style_bias": 0.00,   # ダ：＋先行寄り / −差し寄り（-0.80〜+0.80）
    "turf_inner_bias": 0.00,   # 芝内枠補正（-0.60〜+0.60）
    "dirt_outer_bias": 0.00,   # ダ外枠補正（-0.60〜+0.60）
    "untested_penalty": 0.50,  # 距離未経験の減点（0.00〜1.00）
}

MARKS = ["◎", "○", "▲", "☆", "△1", "△2"]
LONG_STRAIGHT_VENUES = {"東京", "新潟", "京都", "阪神", "中京"}
SHORT_STRAIGHT_VENUES = {"中山", "福島", "小倉", "札幌", "函館"}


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


def norm_horse_name(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).strip()


def load_horse_features(path: Path) -> Dict[str, Dict[str, Any]]:
    """映像・回顧の馬別定性DBを読み込む（旧ジェミ予想フォーマット完全互換）"""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {norm_horse_name(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        return {}


def calc_video_qualitative_bonus(feat: Dict[str, Any], now_jst: datetime.datetime) -> Tuple[float, str]:
    """
    映像学習DBから独立した補正値（-1.0〜+3.0点）とメモを算出。
    タイムディケイ：60日以内=1.0、61〜90日=0.5、91日以上=0.0
    """
    if not isinstance(feat, dict) or not feat:
        return 0.0, ""

    decay = 1.0
    upd = str(feat.get("updated_at", "")).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", upd):
        try:
            dt_upd = datetime.datetime.strptime(upd, "%Y-%m-%d").replace(tzinfo=JST)
            age_days = (now_jst - dt_upd).days
            if age_days > 90:
                return 0.0, ""
            if age_days > 60:
                decay = 0.5
        except Exception:
            pass

    flags = set(feat.get("trouble_flags") or [])
    if feat.get("blocked_in_straight"):
        flags.add("blocked_in_straight")
    if feat.get("interference"):
        flags.add("interference")

    if feat.get("video_bonus") is not None:
        bonus = safe_float(feat.get("video_bonus"), 0.0)
    else:
        traffic = safe_int(feat.get("traffic_disadvantage"), 0)
        radius = safe_float(feat.get("corner_radius"), 1.0)
        effort = safe_float(feat.get("finish_effort"), 0.0)

        traffic_map = {0: 0.0, 1: 0.7, 2: 1.6, 3: 2.2}
        bonus = traffic_map.get(traffic, 2.2 if traffic >= 3 else 0.0)
        if "blocked_in_straight" in flags and traffic < 2:
            bonus = max(bonus, 1.8)
        if "interference" in flags:
            bonus += 0.5
        if radius >= 1.5 or "wide_trip" in flags:
            bonus += 0.9
        elif radius >= 1.3:
            bonus += 0.45
        if effort >= 1.0 or "left_with_energy" in flags:
            bonus += 0.7
        elif effort <= -1.0:
            bonus -= 0.6

    bonus = round(max(-1.0, min(3.0, bonus * decay)), 1)
    memo = str(feat.get("memo", "")).strip()
    if not memo and (abs(bonus) >= 0.6 or flags):
        tags = []
        if "blocked_in_straight" in flags or safe_int(feat.get("traffic_disadvantage"), 0) >= 2:
            tags.append("前走直線不利")
        if "interference" in flags:
            tags.append("接触不利")
        if "slow_start" in flags:
            tags.append("出遅れ巻き返し")
        if safe_float(feat.get("corner_radius"), 1.0) >= 1.3 or "wide_trip" in flags:
            tags.append("外回しロス")
        if safe_float(feat.get("finish_effort"), 0.0) >= 1.0 or "left_with_energy" in flags:
            tags.append("余力残し")
        memo = "・".join(tags)
    return bonus, memo


def load_learning_state(path: Path) -> Dict[str, Any]:
    params = dict(DEFAULT_LEARNING_PARAMS)
    learned_count = 0
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved_p = loaded.get("params") or {}
                for k in DEFAULT_LEARNING_PARAMS:
                    if k in saved_p:
                        params[k] = float(saved_p[k])
                learned_count = len(loaded.get("learned_race_ids") or [])
        except Exception:
            pass
    return {"params": params, "learned_count": learned_count}


def get_course_sim_profile(venue: str, surface: str, distance: int) -> Tuple[float, str, float]:
    """シミュレーション専用のコース物理特性（差し有利度, 直線タイプ, 枠順有利度［＋内枠 / −外枠］）"""
    is_dirt = (surface == "dirt")
    if not is_dirt:
        if venue in ("東京", "新潟"):
            closer = 0.65 if distance >= 1600 else 0.15
            frame = 0.55 if (venue == "東京" and distance == 2000) else 0.25
            return closer, "long", frame
        if venue in ("京都", "阪神", "中京"):
            closer = 0.35 if distance >= 1600 else -0.35
            frame = 0.45 if distance <= 1400 or distance == 2000 else 0.20
            return closer, "long" if distance >= 1600 else "middle", frame
        return -0.55, "short", 0.65
    else:
        if venue == "東京":
            return (0.25 if distance >= 1400 else -0.55), "long", (-0.60 if distance == 1600 else -0.20)
        if venue in ("阪神", "京都", "中京"):
            return (-0.45 if distance in (1200, 1800) else 0.25), "middle", -0.55
        return -0.60, "short", -0.45


def simulate_race_monte_carlo(
    race_id: str,
    venue: str,
    surface: str,
    distance: int,
    horses: List[Dict[str, Any]],
    params: Dict[str, float],
    n_trials: int = 1000,
) -> Tuple[Dict[int, Dict[str, float]], Dict[str, int]]:
    """
    【ステージ2】モンテカルロ・シミュレーション（1,000回）
    展開・ペース・枠順・進路詰まり・学習バイアスをこの関数内だけで一元計算し、評価重複を完全に防ぐ。
    """
    n_horses = len(horses)
    if n_horses == 0:
        return {}, {"high": 33, "average": 34, "slow": 33}

    seed_val = safe_int(race_id[-6:], 42) + 2026
    rng = random.Random(seed_val)

    closer_bias, straight_type, frame_bias = get_course_sim_profile(venue, surface, distance)
    style_axis = params["turf_style_bias"] if surface == "turf" else params["dirt_style_bias"]

    nige_cnt = sum(1 for h in horses if h["running_style"] in ("逃", "逃げ"))
    senko_cnt = sum(1 for h in horses if h["running_style"] in ("先", "先行"))
    pace_mean = max(-1.4, min(1.4, (nige_cnt - 1) * 0.55 + (senko_cnt / max(1, n_horses) - 0.28) * 1.8))

    win_counts = {h["number"]: 0 for h in horses}
    place_counts = {h["number"]: 0 for h in horses}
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
        for h in horses:
            num = h["number"]
            gate = h["gate"]
            style = h["running_style"]
            base_power = h["base_power"]

            # 1) ペース × 脚質 × 直線長 × 学習済み脚質バイアス
            if style in ("逃", "逃げ"):
                style_eff = -pace_idx * 0.85 - (0.45 if nige_cnt >= 3 and pace_idx > 0.5 else 0.0)
                if pace_idx < -0.5:
                    style_eff += 0.75
                style_eff += -closer_bias * 0.35 + style_axis
            elif style in ("先", "先行"):
                style_eff = -pace_idx * 0.30 + (0.30 if pace_idx < -0.3 else 0.0)
                style_eff += -closer_bias * 0.15 + style_axis * 0.7
            elif style in ("差", "差し"):
                style_eff = pace_idx * 0.60 + closer_bias * 0.45 - style_axis * 0.7
            else:
                style_eff = pace_idx * 0.80 + closer_bias * 0.60 - style_axis
                if pace_idx <= -0.65 and straight_type == "short":
                    style_eff -= 0.90

            # 2) 枠順 × 脚質 × 馬場コース物理 × 学習済み枠バイアス（進路詰まりの確率表現を含む）
            gate_eff = 0.0
            if surface == "turf":
                if gate <= 3:
                    gate_eff += frame_bias * 0.55 + params["turf_inner_bias"]
                elif gate >= 7 and n_horses >= 15:
                    gate_eff -= frame_bias * 0.60
                if gate <= 2 and style in ("差", "差し", "追", "追込") and straight_type != "long" and n_horses >= 14:
                    if rng.random() < 0.14:
                        gate_eff -= 1.5  # 小回り内枠差しの馬群詰まりリスク
            else:
                if gate >= 6:
                    gate_eff += abs(frame_bias) * 0.55 + params["dirt_outer_bias"]
                elif gate <= 2 and style not in ("逃", "逃げ"):
                    gate_eff -= abs(frame_bias) * 0.50  # ダート内枠砂被りリスク

            if gate in (7, 8) and style in ("逃", "逃げ") and frame_bias > 0.3:
                gate_eff -= 0.85

            # 3) 当日の気配・展開ブレ（正規分布ノイズ）
            noise = rng.gauss(0.0, 3.6)
            trial_scores.append((base_power + style_eff + gate_eff + noise, num))

        trial_scores.sort(key=lambda x: x[0], reverse=True)
        win_counts[trial_scores[0][1]] += 1
        for _, p_num in trial_scores[:3]:
            place_counts[p_num] += 1

    sim_stats = {
        h["number"]: {
            "win_rate": round(win_counts[h["number"]] * 100.0 / n_trials, 1),
            "place_rate": round(place_counts[h["number"]] * 100.0 / n_trials, 1),
        }
        for h in horses
    }
    scenarios = {
        "high": round(pace_counts["high"] * 100 / n_trials),
        "average": round(pace_counts["average"] * 100 / n_trials),
        "slow": round(pace_counts["slow"] * 100 / n_trials),
    }
    # 合計100%への丸め誤差補正
    diff_pct = 100 - (scenarios["high"] + scenarios["average"] + scenarios["slow"])
    scenarios["average"] += diff_pct
    return sim_stats, scenarios


def score_race(
    race_id: str,
    rows: List[Dict[str, Any]],
    params: Dict[str, float],
    horse_features: Dict[str, Dict[str, Any]],
    now_jst: datetime.datetime,
) -> Dict[str, Any]:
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

    # 【ステージ1】重複なしの馬単体「基礎地力（能力・安定・距離/斤量物理・映像学習1回）」を算出
    # ※展開・ペース・枠順の有利不利はここでは加算せず、ステージ2の1,000回試走へ完全分離
    horses_out: List[Dict[str, Any]] = []
    for r in rows:
        gate = safe_int(r.get("gate"), 1)
        number = safe_int(r.get("number"), 0)
        name = (r.get("horse_name") or f"{number}番").strip()
        sex_age = (r.get("sex_age") or "—").strip()
        jockey = (r.get("jockey") or "未定").strip()
        trainer = (r.get("trainer") or "—").strip()
        horse_weight = (r.get("horse_weight") or "—").strip()
        weight = safe_float(r.get("weight"), 56.0)
        style = (r.get("running_style") or "差").strip()
        recent_runs = (r.get("recent_runs") or "—").strip()

        ability_raw = safe_float(r.get("ability_raw"), 30.0)
        stability_raw = safe_float(r.get("stability_raw"), 17.0)
        adjustment = safe_float(r.get("adjustment"), 0.0)

        tetsuo_protected = safe_bool(r.get("tetsuo_protected"))
        overseas_missing = safe_bool(r.get("overseas_missing_gap"))
        dist_untested = safe_bool(r.get("distance_untested"))

        ability = round(max(20.0, min(40.0, ability_raw * params["w_ability"])), 1)

        stab_adj = (0.4 if tetsuo_protected else 0.0) + (0.4 if overseas_missing else 0.0)
        stability = round(max(10.0, min(25.0, stability_raw * params["w_stability"] + stab_adj)), 1)

        # 物理スコアは「距離適性・斤量」の馬単体条件のみ（枠順はシミュレーションに一本化して重複ゼロ）
        phys_base = 15.5 + (0.0 if dist_untested else 1.8) - (params["untested_penalty"] if dist_untested else 0.0)
        if weight <= 54.0:
            phys_base += 0.5
        elif weight >= 58.5:
            phys_base -= 0.4
        physics = round(max(10.0, min(20.0, phys_base * params["w_physics"])), 1)

        # 映像学習ボーナス（1回だけ基礎地力へ統合）
        feat = horse_features.get(norm_horse_name(name), {})
        video_bonus, video_memo = calc_video_qualitative_bonus(feat, now_jst)

        base_power = round(ability + stability + physics + video_bonus + adjustment, 1)

        horses_out.append({
            "gate": gate,
            "number": number,
            "name": name,
            "sex_age": sex_age,
            "weight": weight,
            "jockey": jockey,
            "trainer": trainer,
            "horse_weight": horse_weight,
            "running_style": style,
            "recent_runs": recent_runs,
            "distance_untested": dist_untested,
            "video_bonus": video_bonus,
            "video_memo": video_memo,
            "base_power": base_power,
            "scores": {
                "ability": ability,
                "stability": stability,
                "physics": physics,
                "video": video_bonus,
                "total": base_power,
            },
        })

    # 【ステージ2】展開・枠順込みの1,000回モンテカルロ・シミュレーション
    sim_stats, scenarios = simulate_race_monte_carlo(
        race_id, venue, surface, distance, horses_out, params, n_trials=1000
    )

    for h in horses_out:
        st = sim_stats.get(h["number"], {"win_rate": 0.0, "place_rate": 0.0})
        h["sim_win_rate"] = st["win_rate"]
        h["sim_place_rate"] = st["place_rate"]
        h["scores"]["sim_win_rate"] = st["win_rate"]
        h["scores"]["sim_place_rate"] = st["place_rate"]

    # 【ステージ3】重複加算ゼロ：1,000回試走の「3着内確率」降順でそのまま印と3連複5頭BOXを決定
    horses_out.sort(
        key=lambda h: (h["sim_place_rate"], h["sim_win_rate"], h["base_power"], -h["number"]),
        reverse=True,
    )
    for idx, h in enumerate(horses_out):
        h["mark"] = MARKS[idx] if idx < len(MARKS) else ""

    top5 = horses_out[:5]
    top5_place_sum = sum(h["sim_place_rate"] for h in top5)
    top1_place = horses_out[0]["sim_place_rate"] if horses_out else 25.0
    fifth_place = horses_out[4]["sim_place_rate"] if len(horses_out) > 4 else 20.0
    sixth_place = horses_out[5]["sim_place_rate"] if len(horses_out) > 5 else 10.0
    gap_5_6 = round(max(0.0, fifth_place - sixth_place), 1)

    # シミュレーション確率ベースで信頼度を算出
    confidence = (
        67.0
        + (top5_place_sum - 100.0) * 0.23
        + max(0.0, top1_place - 25.0) * 0.18
        + min(5.0, gap_5_6 * 0.65)
    )
    caution_notes: List[str] = []

    if is_handicap:
        confidence -= 3.0
        caution_notes.append("ハンデ戦")
    if is_international:
        confidence -= 1.0
        caution_notes.append("国際戦")
    if field_size >= 16:
        confidence -= 2.0
        caution_notes.append("多頭数16頭以上")
    if going in ("重", "不良"):
        confidence -= 1.5
        caution_notes.append(f"道悪({going})")
    if len(horses_out) > 5 and gap_5_6 < 1.5:
        confidence -= 3.0
        caution_notes.append(f"5-6位確率僅差({gap_5_6}%)")

    confidence = round(max(58.0, min(95.0, confidence)), 1)

    is_volatile = is_handicap or field_size >= 16
    buy_threshold = 87.0 if is_volatile else 84.5

    if confidence >= 90.0 and confidence >= buy_threshold:
        rank = "S"
        action = "BUY"
    elif confidence >= buy_threshold:
        rank = "A+"
        action = "BUY"
    elif confidence >= 78.0:
        rank = "A"
        action = "SKIP"
    else:
        rank = "B"
        action = "SKIP"

    skip_reason = ""
    if action == "SKIP":
        tags = "・".join(caution_notes) if caution_notes else "信頼度不足"
        skip_reason = f"厳選見送り（基準{buy_threshold}点未満 / {tags}）"

    video_notes = [
        f"{h['number']}番{h['name']}({h['mark'] or '無'} / 映像{h['video_bonus']:+.1f}点): {h['video_memo'] or '映像特注'}"
        for h in horses_out[:7]
        if abs(h["video_bonus"]) >= 0.6 or h["video_memo"]
    ]

    box_numbers = sorted(h["number"] for h in top5)

    return {
        "race_id": race_id,
        "venue": venue,
        "race_no": race_no,
        "race_name": race_name,
        "start_time": start_time,
        "surface": surface,
        "distance": distance,
        "going": going,
        "field_size": field_size,
        "is_handicap": is_handicap,
        "is_international": is_international,
        "condition": condition,
        "confidence": confidence,
        "buy_threshold": buy_threshold,
        "gap_5_6": gap_5_6,
        "sim_trials": 1000,
        "caution_notes": caution_notes,
        "skip_reason": skip_reason,
        "video_notes": video_notes,
        "rank": rank,
        "action": action,
        "combo_count": 10,
        "stake_amount": 1000,
        "box_numbers": box_numbers,
        "scenarios": scenarios,
        "horses": horses_out,
    }


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)

    learning = load_learning_state(base / "data" / "learning_state.json")
    params = learning["params"]
    horse_features = load_horse_features(base / "data" / "horse_features.json")

    races_csv = base / "data" / "races_input.csv"
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    if races_csv.exists():
        with races_csv.open("r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                rid = (row.get("race_id") or "").strip()
                if rid:
                    grouped.setdefault(rid, []).append(row)

    races_list = [score_race(rid, rows, params, horse_features, now_jst) for rid, rows in grouped.items() if rows]
    races_list.sort(key=lambda r: (r["start_time"], r["race_no"], r["venue"]))

    payload = {
        "version": "Ver.3.0 No-Overlap Sim1000 + Video",
        "updated_at": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        "learning_races_count": learning["learned_count"],
        "video_features_count": len(horse_features),
        "learning_params": params,
        "total_races": len(races_list),
        "races": races_list,
    }

    out_path = base / "docs" / "predictions.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ENGINE OK] {len(races_list)}レース採点完了（1,000回試走 / 映像DB:{len(horse_features)}頭 / 学習済:{learning['learned_count']}戦）")


if __name__ == "__main__":
    main()
