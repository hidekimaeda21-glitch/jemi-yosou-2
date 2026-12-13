import csv
import itertools
import json
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Dict, Any


@dataclass
class HorseEntry:
    race_id: str
    race_name: str
    venue: str
    race_no: int
    start_time: str
    surface: str          # "turf" or "dirt"
    distance: int
    going: str            # "良", "稍重", "重", "不良"
    field_size: int
    is_handicap: bool
    is_international: bool
    gate: int
    number: int
    horse_name: str
    jockey: str
    weight: float
    running_style: str    # "逃", "先", "差", "追"
    ability_raw: float    # 0-40 (オッズ・人気・印は除外した純粋能力評価)
    stability_raw: float  # 0-25 (近5走の着順・着差・クラス重み)
    physics_raw: float    # 0-20 (枠順・直線・坂・馬場適合)
    scenario_raw: float   # 0-15 (展開3シナリオ加重平均)
    tetsuo_protected: bool = False
    overseas_missing_gap: bool = False
    early_1111_count: int = 0
    distance_untested: bool = False
    adjustment: float = 0.0  # -3.0 〜 +3.0


def calc_horse_score(h: HorseEntry) -> Dict[str, Any]:
    ability = min(40.0, max(0.0, h.ability_raw))
    stability = min(25.0, max(0.0, h.stability_raw))
    physics = min(20.0, max(0.0, h.physics_raw))
    scenario = min(15.0, max(0.0, h.scenario_raw))

    # Ver.2.1 継承：保護ルール
    if h.tetsuo_protected and stability < 18.0:
        stability = 18.0  # 休み明け減点の過剰抑制
    if h.overseas_missing_gap and h.is_international:
        physics = max(physics, 15.5)  # 海外着差欠損時は物理を中立維持
    if h.early_1111_count >= 2 and h.gate <= 4:
        scenario = min(15.0, scenario + 1.0)  # 内枠先行1-1-1-1馬のハイペース適性加味

    adj = min(3.0, max(-3.0, h.adjustment))
    total = round(ability + stability + physics + scenario + adj, 1)

    return {
        "gate": h.gate,
        "number": h.number,
        "name": h.horse_name,
        "jockey": h.jockey,
        "weight": h.weight,
        "style": h.running_style,
        "scores": {
            "ability": round(ability, 1),
            "stability": round(stability, 1),
            "physics": round(physics, 1),
            "scenario": round(scenario, 1),
            "adjustment": round(adj, 1),
            "total": total,
        },
        "tags": [
            t for t, flag in [
                ("鉄砲保護", h.tetsuo_protected),
                ("海外欠損保護", h.overseas_missing_gap and h.is_international),
                ("1-1-1-1先行", h.early_1111_count >= 2),
            ] if flag
        ],
    }


def build_race_prediction(horses: List[HorseEntry]) -> Dict[str, Any]:
    meta = horses[0]
    scored = [calc_horse_score(h) for h in horses]
    scored.sort(key=lambda x: x["scores"]["total"], reverse=True)

    marks = ["◎", "○", "▲", "☆", "△1", "△2", "△3"]
    for idx, item in enumerate(scored):
        item["mark"] = marks[idx] if idx < len(marks) else "—"

    # 信頼度算出（上位5頭平均ベース + Ver.2.1 混戦減算フィルター）
    top5 = scored[:5]
    raw_confidence = sum(x["scores"]["total"] for x in top5) / len(top5)

    untested_top5 = sum(1 for h in horses if any(t["number"] == h.number for t in top5) and h.distance_untested)
    overseas_gap_count = sum(1 for h in horses if h.is_international and h.overseas_missing_gap)

    penalties = 0.0
    if untested_top5 >= 3:
        penalties += 4.0
    if meta.field_size >= 16 and meta.is_handicap:
        penalties += 4.0
    if overseas_gap_count >= 3 and meta.is_international:
        penalties += 4.0

    # A+ランク上限89.0点ルール
    confidence = round(min(89.0, max(50.0, raw_confidence - penalties)), 1)

    if confidence >= 90.0:
        rank = "S"
        action = "BUY"
    elif confidence >= 85.0:
        rank = "A+"
        action = "BUY"
    else:
        rank = "A"
        action = "SKIP"

    box_nums = sorted([x["number"] for x in top5])
    combos = [list(c) for c in itertools.combinations(box_nums, 3)]
    stake_per_combo = 100
    total_stake = len(combos) * stake_per_combo

    # 展開3シナリオ（データから比率を算出）
    escapers = sum(1 for h in horses if h.running_style == "逃")
    front_runners = sum(1 for h in horses if h.running_style == "先")
    pace_pressure = escapers * 1.5 + front_runners * 0.6

    if pace_pressure >= 6.5:
        scenarios = {"high": 50, "average": 40, "slow": 10}
    elif pace_pressure <= 3.5:
        scenarios = {"high": 10, "average": 40, "slow": 50}
    else:
        scenarios = {"high": 30, "average": 50, "slow": 20}

    return {
        "race_id": meta.race_id,
        "race_name": meta.race_name,
        "venue": meta.venue,
        "race_no": meta.race_no,
        "start_time": meta.start_time,
        "condition": f"{'芝' if meta.surface == 'turf' else 'ダート'}{meta.distance}m / {meta.going} / {meta.field_size}頭",
        "confidence": confidence,
        "rank": rank,
        "action": action,
        "penalties_applied": penalties,
        "scenarios": scenarios,
        "box_numbers": box_nums,
        "combo_count": len(combos),
        "stake_amount": total_stake,
        "combos": combos,
        "horses": scored,
    }


def load_csv_and_run(csv_path: Path, out_path: Path) -> None:
    grouped: Dict[str, List[HorseEntry]] = {}
    with csv_path.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            entry = HorseEntry(
                race_id=row["race_id"],
                race_name=row["race_name"],
                venue=row["venue"],
                race_no=int(row["race_no"]),
                start_time=row["start_time"],
                surface=row["surface"],
                distance=int(row["distance"]),
                going=row["going"],
                field_size=int(row["field_size"]),
                is_handicap=row["is_handicap"].lower() == "true",
                is_international=row["is_international"].lower() == "true",
                gate=int(row["gate"]),
                number=int(row["number"]),
                horse_name=row["horse_name"],
                jockey=row["jockey"],
                weight=float(row["weight"]),
                running_style=row["running_style"],
                ability_raw=float(row["ability_raw"]),
                stability_raw=float(row["stability_raw"]),
                physics_raw=float(row["physics_raw"]),
                scenario_raw=float(row["scenario_raw"]),
                tetsuo_protected=row.get("tetsuo_protected", "false").lower() == "true",
                overseas_missing_gap=row.get("overseas_missing_gap", "false").lower() == "true",
                early_1111_count=int(row.get("early_1111_count", "0") or "0"),
                distance_untested=row.get("distance_untested", "false").lower() == "true",
                adjustment=float(row.get("adjustment", "0") or "0"),
            )
            grouped.setdefault(entry.race_id, []).append(entry)

    races_out = [build_race_prediction(hs) for hs in grouped.values()]
    races_out.sort(key=lambda r: r["start_time"])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": "JEMI-YOSOU-2-AUTO-V2.1",
        "total_races": len(races_out),
        "races": races_out,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    base = Path(__file__).resolve().parent.parent
    load_csv_and_run(base / "data" / "races_input.csv", base / "docs" / "predictions.json")
