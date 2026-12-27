import csv
import datetime
import json
import random
import re
from collections import Counter
from itertools import combinations, permutations
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

JST = datetime.timezone(datetime.timedelta(hours=9))

DEFAULT_LEARNING_PARAMS = {
    "w_ability": 1.00,
    "w_stability": 1.00,
    "w_physics": 1.00,
    "turf_style_bias": 0.00,   # 芝：＋先行寄り / −差し寄り（-0.80〜+0.80）
    "dirt_style_bias": 0.00,   # ダ：＋先行寄り / −差し寄り（-0.80〜+0.80）
    "turf_inner_bias": 0.00,   # 芝内枠補正（-0.60〜+0.60）
    "dirt_outer_bias": 0.00,   # ダ外枠補正（-0.60〜+0.60）
    "untested_penalty": 0.00,  # 距離未経験の減点（-0.50〜+1.00 / ニュートラル初期値0.00）
}

MARKS = ["◎", "○", "▲", "☆", "△1", "△2"]

# 映像学習DB（手動メモ vs 自動生成分）の厳密分離レンジ
MANUAL_VIDEO_MIN_BONUS = -1.0
MANUAL_VIDEO_MAX_BONUS = 3.0
AUTO_VIDEO_MIN_BONUS = -0.3
AUTO_VIDEO_MAX_BONUS = 0.6

# Ver.3.3 キャリブレーション済み試走ノイズ標準偏差（過信補正）
SIM_NOISE_SIGMA_NORMAL = 8.0
SIM_NOISE_SIGMA_VOLATILE = 8.6

# BUY判定の統一閾値＆トリガミ防止フィルタ基準（投資額1,000円＝3連複5頭BOX 10点前提）
BUY_THRESHOLD = 84.5
JRA_TRIO_RETURN_RATE = 0.75

TORIGAMI_MIN_EXPECTED_HIT_PAYOUT = 1200  # オッズ取得時：的中時期待配当の下限（円）
TORIGAMI_MAX_HIT_SHARE_PCT = 50.0        # オッズ取得時：的中時トリガミ（¥1,000未満）割合の上限（%）
TORIGAMI_MIN_EV_YEN = 800                # オッズ取得時：期待回収額の下限（円＝EV 80%）

FALLBACK_SMALL_FIELD_MAX_N = 10          # オッズ未取得時：少頭数ガチガチ判定の頭数上限
FALLBACK_SMALL_FIELD_BOX_PCT = 45.0      # オッズ未取得時：少頭数での試走BOX的中率上限（%）
FALLBACK_TOP_COMBO_MAX_PCT = 12.0        # オッズ未取得時：最頻出1組の試走確率上限（% ≒ 想定最低¥620）
FALLBACK_CONCENTRATED_BOX_PCT = 42.0     # オッズ未取得時：集中決着での試走BOX的中率上限（%）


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


def load_odds_cache(path: Path) -> Dict[str, Dict[str, float]]:
    """3連複オッズキャッシュ（data/odds_cache.json）を安全に読み込む"""
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("trio_odds"), dict):
            return loaded["trio_odds"]
    except Exception:
        pass
    return {}


def is_auto_video_feature(feat: Any) -> bool:
    """data/horse_features.json のエントリが自動生成分（auto_result等）か判定"""
    if not isinstance(feat, dict):
        return False
    src = str(feat.get("source") or "").strip().lower()
    return src.startswith("auto")


def calc_video_qualitative_bonus(feat: Dict[str, Any], now_jst: datetime.datetime) -> Tuple[float, str]:
    """
    映像学習DBから独立した補正値とメモを算出。
    - 人間の手動映像メモ（source != auto*）: -1.0〜+3.0点（フル活用）
    - 自動生成分（source == auto_result等）: -0.3〜+0.6点へ厳格圧縮（+3.0飽和を防止）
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

    clamped_manual = max(MANUAL_VIDEO_MIN_BONUS, min(MANUAL_VIDEO_MAX_BONUS, bonus * decay))
    is_auto = is_auto_video_feature(feat)
    if is_auto:
        # 自動生成分は -0.3〜+0.6 へ比例圧縮し、手動映像メモ（最大+3.0）と明確に分離
        scaled = clamped_manual * (AUTO_VIDEO_MAX_BONUS / MANUAL_VIDEO_MAX_BONUS)
        final_bonus = round(max(AUTO_VIDEO_MIN_BONUS, min(AUTO_VIDEO_MAX_BONUS, scaled)), 2)
    else:
        final_bonus = round(clamped_manual, 1)

    memo = str(feat.get("memo", "")).strip()
    if not memo and ((not is_auto and (abs(final_bonus) >= 0.4 or flags)) or (is_auto and abs(final_bonus) >= 0.3)):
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
    return final_bonus, memo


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
    is_handicap: bool = False,
    n_trials: int = 1000,
) -> Tuple[Dict[int, Dict[str, float]], Dict[str, int], Dict[Tuple[int, int, int], float]]:
    n_horses = len(horses)
    if n_horses == 0:
        return {}, {"high": 33, "average": 34, "slow": 33}, {}

    seed_val = safe_int(race_id[-6:], 42) + 2026
    rng = random.Random(seed_val)

    closer_bias, straight_type, frame_bias = get_course_sim_profile(venue, surface, distance)
    style_axis = params["turf_style_bias"] if surface == "turf" else params["dirt_style_bias"]
    noise_sigma = SIM_NOISE_SIGMA_VOLATILE if (n_horses >= 16 or is_handicap) else SIM_NOISE_SIGMA_NORMAL

    nige_cnt = sum(1 for h in horses if h["running_style"] in ("逃", "逃げ"))
    senko_cnt = sum(1 for h in horses if h["running_style"] in ("先", "先行"))
    pace_mean = max(-1.4, min(1.4, (nige_cnt - 1) * 0.55 + (senko_cnt / max(1, n_horses) - 0.28) * 1.8))

    win_counts = {h["number"]: 0 for h in horses}
    place_counts = {h["number"]: 0 for h in horses}
    pace_counts = {"high": 0, "average": 0, "slow": 0}
    combo_counts: Counter = Counter()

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

            if style in ("逃", "逃げ"):
                style_eff = -pace_idx * 0.95 - (0.50 if nige_cnt >= 3 and pace_idx > 0.5 else 0.0)
                if pace_idx < -0.5:
                    style_eff += 0.85
                style_eff += -closer_bias * 0.40 + style_axis
            elif style in ("先", "先行"):
                style_eff = -pace_idx * 0.35 + (0.35 if pace_idx < -0.3 else 0.0)
                style_eff += -closer_bias * 0.20 + style_axis * 0.7
            elif style in ("差", "差し"):
                style_eff = pace_idx * 0.65 + closer_bias * 0.50 - style_axis * 0.7
            else:
                style_eff = pace_idx * 0.85 + closer_bias * 0.65 - style_axis
                if pace_idx <= -0.65 and straight_type == "short":
                    style_eff -= 1.00

            gate_eff = 0.0
            if surface == "turf":
                if gate <= 3:
                    gate_eff += frame_bias * 0.65 + params["turf_inner_bias"]
                elif gate >= 7 and n_horses >= 15:
                    gate_eff -= frame_bias * 0.70
                if gate <= 2 and style in ("差", "差し", "追", "追込") and straight_type != "long" and n_horses >= 14:
                    if rng.random() < 0.14:
                        gate_eff -= 1.8
            else:
                if gate >= 6:
                    gate_eff += abs(frame_bias) * 0.65 + params["dirt_outer_bias"]
                elif gate <= 2 and style not in ("逃", "逃げ"):
                    gate_eff -= abs(frame_bias) * 0.60

            if gate in (7, 8) and style in ("逃", "逃げ") and frame_bias > 0.3:
                gate_eff -= 0.95

            noise = rng.gauss(0.0, noise_sigma)
            trial_scores.append((base_power + style_eff + gate_eff + noise, num))

        trial_scores.sort(key=lambda x: x[0], reverse=True)
        win_counts[trial_scores[0][1]] += 1
        top3_nums = [p_num for _, p_num in trial_scores[:3]]
        for p_num in top3_nums:
            place_counts[p_num] += 1
        if len(top3_nums) == 3:
            combo_counts[tuple(sorted(top3_nums))] += 1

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
    diff_pct = 100 - (scenarios["high"] + scenarios["average"] + scenarios["slow"])
    scenarios["average"] += diff_pct
    combo_probs = {c: cnt / float(n_trials) for c, cnt in combo_counts.items()}
    return sim_stats, scenarios, combo_probs


def estimate_trio_payouts_from_win_odds(
    win_odds_map: Dict[int, float],
    combos: List[Tuple[int, int, int]],
    field_size: int,
) -> Dict[Tuple[int, int, int], int]:
    """
    単勝オッズから Harville（Plackett-Luce）公式で各3連複組合せの想定配当（100円あたり）を推定。
    ※予想順位・印には一切使用せず、BUY/SKIPのトリガミ判定専用。
    """
    valid = {num: o for num, o in win_odds_map.items() if o >= 1.0}
    if not valid or len(valid) < max(5, int(field_size * 0.75)):
        return {}

    inv_sum = sum(1.0 / o for o in valid.values())
    if inv_sum <= 0.0:
        return {}
    q = {num: (1.0 / o) / inv_sum for num, o in valid.items()}

    est_map: Dict[Tuple[int, int, int], int] = {}
    for combo in combos:
        if not all(n in q for n in combo):
            return {}
        q_trio = 0.0
        for i, j, k in permutations(combo, 3):
            qi, qj, qk = q[i], q[j], q[k]
            d1 = 1.0 - qi
            d2 = 1.0 - qi - qj
            if d1 > 1e-9 and d2 > 1e-9:
                q_trio += qi * (qj / d1) * (qk / d2)
        if q_trio <= 1e-9:
            est_map[combo] = 99990
        else:
            raw_pay = (100.0 * JRA_TRIO_RETURN_RATE) / q_trio
            est_map[combo] = max(100, int(raw_pay // 10) * 10)
    return est_map


def evaluate_torigami_filter(
    box_numbers: List[int],
    field_size: int,
    stake_amount: int,
    combo_probs: Dict[Tuple[int, int, int], float],
    win_odds_map: Dict[int, float],
    trio_odds_for_race: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    3連複5頭BOX（10点・投資1,000円）に対するトリガミ防止＆EV投資フィルタ。
    - オッズは予想順位・印・BOX5頭には一切関与せず、ここで最終投資適否のみ判定する。
    - 優先順位: (1) 3連複実オッズ → (2) 単勝オッズからHarville推定 → (3) オッズ未取得フォールバック（試走分布のみ）
    """
    box_combos: List[Tuple[int, int, int]] = [
        tuple(sorted(c)) for c in combinations(sorted(box_numbers), 3)
    ]
    sim_box_hit_prob = sum(combo_probs.get(c, 0.0) for c in box_combos)
    sim_box_hit_rate = round(sim_box_hit_prob * 100.0, 1)
    sim_top_combo_prob = round(
        max((combo_probs.get(c, 0.0) for c in box_combos), default=0.0) * 100.0, 1
    )
    sim_implied_min_payout = (
        max(100, int(((100.0 * JRA_TRIO_RETURN_RATE) / (sim_top_combo_prob / 100.0)) // 10) * 10)
        if sim_top_combo_prob > 0.0
        else 0
    )

    # 1. 3連複オッズ（type=7）があれば最優先で使用
    combo_payouts: Dict[Tuple[int, int, int], int] = {}
    odds_source = "fallback_sim"
    if isinstance(trio_odds_for_race, dict) and trio_odds_for_race and box_combos:
        matched: Dict[Tuple[int, int, int], int] = {}
        for c in box_combos:
            key = "-".join(str(n) for n in c)
            val = safe_float(trio_odds_for_race.get(key), 0.0)
            if val >= 1.0:
                matched[c] = max(100, int(round(val * 100.0)))
        if len(matched) == len(box_combos):
            combo_payouts = matched
            odds_source = "jra_trio"

    # 2. 単勝オッズ（type=1）があればHarville公式で3連複想定配当を推定
    if not combo_payouts and win_odds_map and box_combos:
        harville = estimate_trio_payouts_from_win_odds(win_odds_map, box_combos, field_size)
        if len(harville) == len(box_combos):
            combo_payouts = harville
            odds_source = "harville_win"

    # オッズ取得時（jra_trio / harville_win）の投資フィルタ評価
    if combo_payouts:
        payout_vals = list(combo_payouts.values())
        est_min_payout = min(payout_vals)
        est_max_payout = max(payout_vals)
        est_ev_yen = int(round(sum(combo_probs.get(c, 0.0) * combo_payouts[c] for c in box_combos)))
        est_ev_pct = round((est_ev_yen / stake_amount * 100.0), 1) if stake_amount > 0 else 0.0

        if sim_box_hit_prob > 1e-6:
            est_expected_hit_payout = int(round(est_ev_yen / sim_box_hit_prob))
            torigami_prob = sum(
                combo_probs.get(c, 0.0) for c in box_combos if combo_payouts[c] < stake_amount
            )
            torigami_hit_share = round((torigami_prob / sim_box_hit_prob) * 100.0, 1)
        else:
            est_expected_hit_payout = int(round(sum(payout_vals) / len(payout_vals)))
            torigami_hit_share = round(
                sum(1 for p in payout_vals if p < stake_amount) / len(payout_vals) * 100.0, 1
            )

        reasons: List[str] = []
        if est_expected_hit_payout < TORIGAMI_MIN_EXPECTED_HIT_PAYOUT:
            reasons.append(f"的中時期待配当 ¥{est_expected_hit_payout:,}（基準¥{TORIGAMI_MIN_EXPECTED_HIT_PAYOUT:,}未満）")
        if torigami_hit_share >= TORIGAMI_MAX_HIT_SHARE_PCT:
            reasons.append(f"トリガミ率 {torigami_hit_share:.0f}%（最低想定¥{est_min_payout:,}）")
        if est_ev_yen < TORIGAMI_MIN_EV_YEN:
            reasons.append(f"期待回収率 {est_ev_pct:.1f}%（基準80%未満）")

        source_label = "3連複オッズ" if odds_source == "jra_trio" else "単勝オッズ推定"
        should_skip = len(reasons) > 0
        skip_reason = (
            f"トリガミ回避見送り（{' ／ '.join(reasons)}・{source_label}）"
            if should_skip
            else ""
        )
        return {
            "odds_available": True,
            "odds_source": odds_source,
            "odds_source_label": source_label,
            "sim_box_hit_rate": sim_box_hit_rate,
            "sim_top_combo_prob": sim_top_combo_prob,
            "est_min_payout": est_min_payout,
            "est_max_payout": est_max_payout,
            "est_expected_hit_payout": est_expected_hit_payout,
            "torigami_hit_share": torigami_hit_share,
            "est_ev_yen": est_ev_yen,
            "est_ev_pct": est_ev_pct,
            "should_skip": should_skip,
            "skip_reason": skip_reason,
        }

    # 3. オッズ未取得時（前日予想など）の安全フォールバック判定
    is_small_chalk = (field_size <= FALLBACK_SMALL_FIELD_MAX_N and sim_box_hit_rate >= FALLBACK_SMALL_FIELD_BOX_PCT)
    is_concentrated_chalk = (
        sim_top_combo_prob >= FALLBACK_TOP_COMBO_MAX_PCT
        and sim_box_hit_rate >= FALLBACK_CONCENTRATED_BOX_PCT
    )
    should_skip = is_small_chalk or is_concentrated_chalk

    fb_reasons: List[str] = []
    if is_small_chalk:
        fb_reasons.append(f"少頭数({field_size}頭)・試走BOX的中率 {sim_box_hit_rate:.1f}%")
    if is_concentrated_chalk:
        fb_reasons.append(f"最頻出1組 {sim_top_combo_prob:.1f}%（試走想定最低≒¥{sim_implied_min_payout:,}）")

    skip_reason = (
        f"トリガミ回避見送り（{' ／ '.join(fb_reasons)}・オッズ未取得フォールバック）"
        if should_skip
        else ""
    )
    return {
        "odds_available": False,
        "odds_source": "fallback_sim",
        "odds_source_label": "試走分布フォールバック（オッズ未取得）",
        "sim_box_hit_rate": sim_box_hit_rate,
        "sim_top_combo_prob": sim_top_combo_prob,
        "est_min_payout": sim_implied_min_payout,
        "est_max_payout": 0,
        "est_expected_hit_payout": 0,
        "torigami_hit_share": 0.0,
        "est_ev_yen": 0,
        "est_ev_pct": 0.0,
        "should_skip": should_skip,
        "skip_reason": skip_reason,
    }


def build_formation_b(horses_out: List[Dict[str, Any]], field_size: int) -> Dict[str, Any]:
    """試走3着内確率上位7頭から案Bフォーメーション（◎ − ○▲☆ − ○▲☆△1△2・7番手）の正式買い目メタ情報を算出"""
    top = horses_out[:7]
    if len(top) < 3:
        return {
            "col1": [],
            "col2": [],
            "col3": [],
            "horse_count": len(top),
            "points": 0,
            "stake_amount": 0,
            "is_large_field": field_size >= 15,
        }
    col1 = [int(top[0]["number"])]
    col2 = [int(h["number"]) for h in top[1:4]]
    col3 = [int(h["number"]) for h in top[1:7]]
    combos_set = set()
    for a in col1:
        for b in col2:
            for c in col3:
                if len({a, b, c}) == 3:
                    combos_set.add(tuple(sorted((a, b, c))))
    points = len(combos_set)
    return {
        "col1": col1,
        "col2": col2,
        "col3": col3,
        "horse_count": len(top),
        "points": points,
        "stake_amount": points * 100,
        "is_large_field": field_size >= 15,
    }


def score_race(
    race_id: str,
    rows: List[Dict[str, Any]],
    params: Dict[str, float],
    horse_features: Dict[str, Dict[str, Any]],
    now_jst: datetime.datetime,
    trio_odds_for_race: Optional[Dict[str, float]] = None,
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

    # オッズは能力評価・試走順位には一切使わない（後段のトリガミ判定専用に別枠で退避）
    win_odds_map: Dict[int, float] = {}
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

        w_odds = safe_float(r.get("win_odds"), 0.0)
        pop_num = safe_int(r.get("popularity"), 0)
        if number > 0 and w_odds >= 1.0:
            win_odds_map[number] = round(w_odds, 1)

        ability_raw = safe_float(r.get("ability_raw"), 30.0)
        stability_raw = safe_float(r.get("stability_raw"), 17.0)
        adjustment = safe_float(r.get("adjustment"), 0.0)

        tetsuo_protected = safe_bool(r.get("tetsuo_protected"))
        overseas_missing = safe_bool(r.get("overseas_missing_gap"))
        dist_untested = safe_bool(r.get("distance_untested"))

        ability = round(max(20.0, min(40.0, ability_raw * params["w_ability"])), 1)
        stab_adj = (0.4 if tetsuo_protected else 0.0) + (0.4 if overseas_missing else 0.0)
        stability = round(max(10.0, min(25.0, stability_raw * params["w_stability"] + stab_adj)), 1)

        # 初距離の固定+1.8格差を撤廃しニュートラル基準17.0へ統一（学習パラメータのみで制御）
        phys_base = 17.0 - (params["untested_penalty"] if dist_untested else 0.0)
        if weight <= 54.0:
            phys_base += 0.5
        elif weight >= 58.5:
            phys_base -= 0.4
        physics = round(max(10.0, min(20.0, phys_base * params["w_physics"])), 1)

        feat = horse_features.get(norm_horse_name(name), {})
        video_bonus, video_memo = calc_video_qualitative_bonus(feat, now_jst)
        video_is_manual = bool(feat) and (not is_auto_video_feature(feat)) and (abs(video_bonus) > 0.0 or bool(video_memo))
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
            "video_is_manual": video_is_manual,
            "win_odds": round(w_odds, 1) if w_odds >= 1.0 else None,
            "popularity": pop_num if pop_num > 0 else None,
            "base_power": base_power,
            "scores": {
                "ability": ability,
                "stability": stability,
                "physics": physics,
                "video": video_bonus,
                "total": base_power,
            },
        })

    sim_stats, scenarios, combo_probs = simulate_race_monte_carlo(
        race_id, venue, surface, distance, horses_out, params,
        is_handicap=is_handicap, n_trials=1000
    )

    for h in horses_out:
        st = sim_stats.get(h["number"], {"win_rate": 0.0, "place_rate": 0.0})
        h["sim_win_rate"] = st["win_rate"]
        h["sim_place_rate"] = st["place_rate"]
        h["scores"]["sim_win_rate"] = st["win_rate"]
        h["scores"]["sim_place_rate"] = st["place_rate"]

    horses_out.sort(
        key=lambda h: (h["sim_place_rate"], h["sim_win_rate"], h["base_power"], -h["number"]),
        reverse=True,
    )
    for idx, h in enumerate(horses_out):
        h["mark"] = MARKS[idx] if idx < len(MARKS) else ""

    top5 = horses_out[:5]
    top5_place_sum = sum(h["sim_place_rate"] for h in top5)
    top1_place = horses_out[0]["sim_place_rate"] if horses_out else 35.0
    fifth_place = horses_out[4]["sim_place_rate"] if len(horses_out) > 4 else 20.0
    sixth_place = horses_out[5]["sim_place_rate"] if len(horses_out) > 5 else 10.0
    gap_5_6 = round(max(0.0, fifth_place - sixth_place), 1)

    # 少頭数バイアス解消：出走頭数Nにおけるランダム期待値（5/N × 300%）からの超過分で正規化
    effective_n = max(5, len(horses_out))
    rand_top5_sum = min(300.0, (5.0 / effective_n) * 300.0)
    top5_excess = round(max(0.0, top5_place_sum - rand_top5_sum), 1)
    rand_top1 = min(100.0, 300.0 / max(3, len(horses_out)))
    top1_excess = round(max(0.0, top1_place - rand_top1), 1)

    confidence = (
        65.0
        + top5_excess * 0.20
        + max(-3.0, min(6.0, (top1_excess - 28.0) * 0.22))
        + min(4.5, gap_5_6 * 0.45)
    )
    caution_notes: List[str] = []

    if is_handicap:
        confidence -= 2.0
        caution_notes.append("ハンデ戦")
    if is_international:
        confidence -= 1.0
        caution_notes.append("国際戦")
    if field_size >= 16:
        confidence -= 1.5
        caution_notes.append("多頭数16頭以上")
    if going in ("重", "不良"):
        confidence -= 1.5
        caution_notes.append(f"道悪({going})")
    if len(horses_out) > 5 and gap_5_6 < 2.0:
        confidence -= 3.0
        caution_notes.append(f"5-6位確率僅差({gap_5_6}%)")

    confidence = round(max(55.0, min(95.0, confidence)), 1)
    buy_threshold = BUY_THRESHOLD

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

    box_numbers = sorted(h["number"] for h in top5)
    formation_b = build_formation_b(horses_out, field_size)
    stake_amount = 1000

    # 最終投資フィルタ：トリガミ防止（順位・印・BOX確定後に独立評価）
    inv_filter = evaluate_torigami_filter(
        box_numbers=box_numbers,
        field_size=field_size,
        stake_amount=stake_amount,
        combo_probs=combo_probs,
        win_odds_map=win_odds_map,
        trio_odds_for_race=trio_odds_for_race,
    )

    torigami_filtered = False
    skip_type = ""
    skip_reason = ""
    if action == "BUY" and inv_filter["should_skip"]:
        action = "SKIP"
        torigami_filtered = True
        skip_type = "TORIGAMI"
        skip_reason = inv_filter["skip_reason"]
    elif action == "SKIP":
        skip_type = "CONFIDENCE"
        tags = "・".join(caution_notes) if caution_notes else "信頼度不足"
        skip_reason = f"厳選見送り（基準{buy_threshold}点未満 / {tags}）"

    manual_video_notes = [
        f"【手動映像】{h['number']}番{h['name']}({h['mark'] or '無'} / {h['video_bonus']:+.1f}点): {h['video_memo'] or '映像特注'}"
        for h in horses_out[:7]
        if h.get("video_is_manual") and (abs(h["video_bonus"]) >= 0.3 or h["video_memo"])
    ]
    auto_video_notes = [
        f"【自動回顧】{h['number']}番{h['name']}({h['mark'] or '無'} / {h['video_bonus']:+.2f}点): {h['video_memo']}"
        for h in horses_out[:7]
        if (not h.get("video_is_manual")) and abs(h["video_bonus"]) >= 0.4 and h["video_memo"]
    ]
    video_notes = manual_video_notes + auto_video_notes

    return {
        "race_date": race_date,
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
        "top5_excess": top5_excess,
        "gap_5_6": gap_5_6,
        "sim_trials": 1000,
        "sim_box_hit_rate": inv_filter["sim_box_hit_rate"],
        "caution_notes": caution_notes,
        "skip_type": skip_type,
        "skip_reason": skip_reason,
        "torigami_filtered": torigami_filtered,
        "investment_filter": inv_filter,
        "video_notes": video_notes,
        "manual_video_notes": manual_video_notes,
        "auto_video_notes": auto_video_notes,
        "rank": rank,
        "action": action,
        "combo_count": 10,
        "stake_amount": stake_amount,
        "box_numbers": box_numbers,
        "formation_b": formation_b,
        "scenarios": scenarios,
        "horses": horses_out,
    }


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)

    learning = load_learning_state(base / "data" / "learning_state.json")
    params = learning["params"]
    horse_features = load_horse_features(base / "data" / "horse_features.json")
    odds_cache = load_odds_cache(base / "data" / "odds_cache.json")

    races_csv = base / "data" / "races_input.csv"
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    if races_csv.exists():
        with races_csv.open("r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                rid = (row.get("race_id") or "").strip()
                if rid:
                    grouped.setdefault(rid, []).append(row)

    races_list = [
        score_race(rid, rows, params, horse_features, now_jst, trio_odds_for_race=odds_cache.get(rid))
        for rid, rows in grouped.items()
        if rows
    ]
    races_list.sort(key=lambda r: (r["race_date"], r["start_time"], r["race_no"], r["venue"]))
    available_dates = sorted({r["race_date"] for r in races_list if r["race_date"]})

    buy_cnt = sum(1 for r in races_list if r["action"] == "BUY")
    tori_cnt = sum(1 for r in races_list if r.get("torigami_filtered"))

    payload = {
        "version": "Ver.3.3 Calibrated Sim1000 + Features + Video Separation",
        "updated_at": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        "available_dates": available_dates,
        "learning_races_count": learning["learned_count"],
        "video_features_count": len(horse_features),
        "learning_params": params,
        "total_races": len(races_list),
        "races": races_list,
    }

    out_path = base / "docs" / "predictions.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[ENGINE OK] Ver.3.3 {len(races_list)}レース採点完了"
        f"（BUY:{buy_cnt}戦 / トリガミ回避:{tori_cnt}戦 / 日程:{available_dates or ['最新開催']} / 映像DB:{len(horse_features)}頭）"
    )


if __name__ == "__main__":
    main()
