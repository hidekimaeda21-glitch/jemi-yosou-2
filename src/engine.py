import csv
import datetime
import json
from pathlib import Path
from typing import Any, Dict, List

JST = datetime.timezone(datetime.timedelta(hours=9))

DEFAULT_LEARNING_PARAMS = {
    "w_ability": 1.00,
    "w_stability": 1.00,
    "w_physics": 1.00,
    "w_scenario": 1.00,
    "turf_style_bias": 0.00,  # 芝：＋で逃げ・先行有利 / −で差し・追込有利（-1.5〜+1.5）
    "dirt_style_bias": 0.00,  # ダ：＋で逃げ・先行有利 / −で差し・追込有利（-1.5〜+1.5）
    "turf_inner_bias": 0.00,  # 芝内枠（1〜3枠）の学習補正
    "dirt_outer_bias": 0.00,  # ダート外枠（6〜8枠）の学習補正
    "untested_penalty": 0.50, # 距離未経験馬の減点係数（0.0〜1.5）
}

MARKS = ["◎", "○", "▲", "☆", "△1", "△2"]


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
                # 旧バージョン（front_bias / closer_bias）からの安全なフォールバック
                if "turf_style_bias" not in saved_p and ("front_bias" in saved_p or "closer_bias" in saved_p):
                    net = round(float(saved_p.get("front_bias", 0.0)) - float(saved_p.get("closer_bias", 0.0)), 3)
                    params["turf_style_bias"] = max(-1.5, min(1.5, net))
                    params["dirt_style_bias"] = max(-1.5, min(1.5, net))
                learned_count = len(loaded.get("learned_race_ids") or [])
        except Exception:
            pass
    return {"params": params, "learned_count": learned_count}


def estimate_scenarios(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    escapers = sum(1 for r in rows if (r.get("running_style") or "").strip() in ("逃", "逃げ"))
    fronts = sum(1 for r in rows if (r.get("running_style") or "").strip() in ("先", "先行"))
    pressure = escapers * 1.5 + fronts * 0.6
    if pressure >= 6.5:
        return {"high": 50, "average": 35, "slow": 15}
    if pressure <= 3.5:
        return {"high": 10, "average": 40, "slow": 50}
    return {"high": 30, "average": 50, "slow": 20}


def score_race(race_id: str, rows: List[Dict[str, Any]], params: Dict[str, float]) -> Dict[str, Any]:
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
    scenarios = estimate_scenarios(rows)

    # 芝・ダート別の相対脚質バイアス（ゼロサム：先行＋なら差し−）
    style_axis = params["turf_style_bias"] if surface == "turf" else params["dirt_style_bias"]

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
        physics_raw = safe_float(r.get("physics_raw"), 15.5)
        scenario_raw = safe_float(r.get("scenario_raw"), 12.5)
        adjustment = safe_float(r.get("adjustment"), 0.0)

        tetsuo_protected = safe_bool(r.get("tetsuo_protected"))
        overseas_missing = safe_bool(r.get("overseas_missing_gap"))
        dist_untested = safe_bool(r.get("distance_untested"))

        ability = round(max(20.0, min(40.0, ability_raw * params["w_ability"])), 1)

        stab_adj = 0.0
        if tetsuo_protected:
            stab_adj += 0.4
        if overseas_missing:
            stab_adj += 0.4
        stability = round(max(10.0, min(25.0, stability_raw * params["w_stability"] + stab_adj)), 1)

        gate_bonus = 0.0
        if surface == "turf" and gate <= 3:
            gate_bonus += params["turf_inner_bias"]
        elif surface == "dirt" and gate >= 6:
            gate_bonus += params["dirt_outer_bias"]
        if dist_untested:
            gate_bonus -= params["untested_penalty"]
        physics = round(max(10.0, min(20.0, physics_raw * params["w_physics"] + gate_bonus)), 1)

        style_bonus = 0.0
        if style in ("逃", "逃げ", "先", "先行"):
            style_bonus += style_axis
        elif style in ("差", "差し", "追", "追込"):
            style_bonus -= style_axis
        scenario = round(max(8.0, min(15.0, scenario_raw * params["w_scenario"] + style_bonus)), 1)

        total = round(max(40.0, min(100.0, ability + stability + physics + scenario + adjustment)), 1)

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
            "scores": {
                "ability": ability,
                "stability": stability,
                "physics": physics,
                "scenario": scenario,
                "total": total,
            },
        })

    horses_out.sort(key=lambda h: (h["scores"]["total"], h["scores"]["ability"], -h["number"]), reverse=True)
    for idx, h in enumerate(horses_out):
        h["mark"] = MARKS[idx] if idx < len(MARKS) else ""

    top5 = horses_out[:5]
    top_avg = sum(h["scores"]["total"] for h in top5) / max(1, len(top5))
    top1 = horses_out[0]["scores"]["total"] if horses_out else 75.0
    fifth = horses_out[4]["scores"]["total"] if len(horses_out) > 4 else top_avg
    sixth = horses_out[5]["scores"]["total"] if len(horses_out) > 5 else (fifth - 2.0)

    gap_top = max(0.0, top1 - sixth)
    gap_5_6 = round(max(0.0, fifth - sixth), 1)

    # 信頼度算出と厳選フィルター
    confidence = top_avg * 0.98 + gap_top * 0.45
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
    if len(horses_out) > 5 and gap_5_6 < 1.0:
        confidence -= 3.0
        caution_notes.append(f"5-6位僅差({gap_5_6}点)")

    confidence = round(max(60.0, min(95.0, confidence)), 1)

    # 購入対象（BUY）の厳選基準：通常84.5点以上／ハンデ戦・16頭以上は87.0点以上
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
        "caution_notes": caution_notes,
        "skip_reason": skip_reason,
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

    races_csv = base / "data" / "races_input.csv"
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    if races_csv.exists():
        with races_csv.open("r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                rid = (row.get("race_id") or "").strip()
                if rid:
                    grouped.setdefault(rid, []).append(row)

    races_list = [score_race(rid, rows, params) for rid, rows in grouped.items() if rows]
    races_list.sort(key=lambda r: (r["start_time"], r["race_no"], r["venue"]))

    payload = {
        "version": "Ver.2.2 Auto-Learning",
        "updated_at": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        "learning_races_count": learning["learned_count"],
        "learning_params": params,
        "total_races": len(races_list),
        "races": races_list,
    }

    out_path = base / "docs" / "predictions.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ENGINE OK] {len(races_list)}レース採点完了（学習反映済みレース数: {learning['learned_count']}）")


if __name__ == "__main__":
    main()
