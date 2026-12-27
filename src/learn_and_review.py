import datetime
import json
import math
import re
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

JST = datetime.timezone(datetime.timedelta(hours=9))

SCHEMA_VERSION = 4  # Ver.4.0: 双方向・全レース残差バッチ学習＋レース数ベース正則化＋同着対応
RANK_ORDER = ["S", "A+", "A", "B"]
MARK_ORDER = ["◎", "○", "▲", "☆", "△1", "△2"]

DEFAULT_PARAMS = {
    "w_ability": 1.00,
    "w_stability": 1.00,
    "w_physics": 1.00,
    "turf_style_bias": 0.00,
    "dirt_style_bias": 0.00,
    "turf_inner_bias": 0.00,
    "dirt_outer_bias": 0.00,
    "untested_penalty": 0.00,
}

# 過学習を防ぐ安全レンジ
PARAM_BOUNDS = {
    "w_ability": (0.90, 1.10),
    "w_stability": (0.90, 1.10),
    "w_physics": (0.90, 1.10),
    "turf_style_bias": (-0.80, 0.80),
    "dirt_style_bias": (-0.80, 0.80),
    "turf_inner_bias": (-0.60, 0.60),
    "dirt_outer_bias": (-0.60, 0.60),
    "untested_penalty": (-0.50, 1.00),
}

# バッチ学習・正則化の制御パラメータ
MIN_BATCH_RACES = 8        # 最低8戦（約1開催日分）蓄積してからバッチ更新
MIN_SUBSAMPLE = 2          # 馬場別・条件別パラメータ更新に必要な最低該当レース数
TARGET_SUBSAMPLE = 6       # フル強度で更新する基準レース数（未満は比例縮小）
DECAY_PER_RACE = 0.005     # 1レースあたりの正則化率（10戦で4.9%・実行回数非依存）

STYLE_STEP_GAIN = 0.15
STYLE_MAX_DELTA = 0.05
FRAME_STEP_GAIN = 0.12
FRAME_MAX_DELTA = 0.04
UNTESTED_STEP_GAIN = 0.12
UNTESTED_MAX_DELTA = 0.04
AXIS_STEP_GAIN = 0.03
AXIS_MAX_DELTA = 0.012

FRONT_STYLES = ("逃", "逃げ", "先", "先行")
CLOSER_STYLES = ("差", "差し", "追", "追込")


def clamp_param(key: str, val: float) -> float:
    lo, hi = PARAM_BOUNDS[key]
    return round(max(lo, min(hi, val)), 3)


def clamp_delta(delta: float, max_abs: float) -> float:
    return max(-max_abs, min(max_abs, delta))


def apply_regularization(
    params: Dict[str, float],
    n_races: int,
    decay_per_race: float = DECAY_PER_RACE,
) -> float:
    """レース数ベースの正則化：実行回数ではなく処理レース数に比例して基準値へ引き戻す"""
    if n_races <= 0:
        return 0.0
    effective_decay = 1.0 - ((1.0 - decay_per_race) ** n_races)
    for k, default_val in DEFAULT_PARAMS.items():
        cur = float(params.get(k, default_val))
        pulled = cur + (default_val - cur) * effective_decay
        params[k] = clamp_param(k, pulled)
    return effective_decay


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def is_valid_yyyymmdd(val: Any) -> bool:
    s = str(val or "").strip()
    if not re.fullmatch(r"\d{8}", s):
        return False
    try:
        datetime.datetime.strptime(s, "%Y%m%d")
        return True
    except ValueError:
        return False


def load_active_date(base: Path) -> str:
    active_file = base / "data" / "active_date.txt"
    if active_file.exists():
        txt = active_file.read_text(encoding="utf-8").strip()
        if is_valid_yyyymmdd(txt):
            return txt
    return ""


def resolve_race_date(
    race: Dict[str, Any],
    active_date: str,
    now_jst: datetime.datetime,
) -> str:
    """正しい開催日（YYYYMMDD）を取得。rid[:8]（年＋場＋回）は絶対に使わない"""
    cand = str(race.get("race_date") or "").strip()
    if is_valid_yyyymmdd(cand):
        return cand
    if is_valid_yyyymmdd(active_date):
        return active_date
    return now_jst.strftime("%Y%m%d")


def extract_top3_entries(res: Dict[str, Any]) -> List[Dict[str, Any]]:
    """結果データから1〜3着全頭（同着含む）を正規化して取得"""
    raw_top3 = res.get("top3")
    entries: List[Dict[str, Any]] = []
    seen_nums: Set[int] = set()
    if isinstance(raw_top3, list):
        for item in raw_top3:
            if not isinstance(item, dict):
                continue
            rank = int(item.get("rank") or 0)
            num = int(item.get("num") or 0)
            if rank in (1, 2, 3) and num > 0 and num not in seen_nums:
                seen_nums.add(num)
                entries.append({
                    "rank": rank,
                    "num": num,
                    "name": str(item.get("name") or "").strip(),
                })
    if len(entries) >= 3:
        entries.sort(key=lambda e: e["rank"])
        return entries

    # 後方互換: p1/p2/p3 形式からのフォールバック
    fallback: List[Dict[str, Any]] = []
    for rk, k_num, k_name in ((1, "p1", "p1_name"), (2, "p2", "p2_name"), (3, "p3", "p3_name")):
        num = int(res.get(k_num) or 0)
        if num > 0 and num not in seen_nums:
            seen_nums.add(num)
            fallback.append({
                "rank": rk,
                "num": num,
                "name": str(res.get(k_name) or "").strip(),
            })
    return fallback


def derive_fuku3_combos_from_top3(top3: List[Dict[str, Any]]) -> List[List[int]]:
    """同着含むtop3からJRAルールに沿った3連複的中組合せを導出"""
    r1 = [e["num"] for e in top3 if e["rank"] == 1]
    r2 = [e["num"] for e in top3 if e["rank"] == 2]
    r3 = [e["num"] for e in top3 if e["rank"] == 3]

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
            uniq.append(c)
    return uniq


def extract_fuku3_payouts(
    res: Dict[str, Any],
    top3: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """結果データから全ての3連複的中組合せと払戻金を取得（同着複数払戻対応）"""
    raw_list = res.get("fuku3_payouts")
    parsed: List[Dict[str, Any]] = []
    seen = set()
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            combo_raw = item.get("combo")
            if not isinstance(combo_raw, list):
                continue
            nums = [int(x) for x in combo_raw if int(x or 0) > 0]
            if len(nums) == 3 and len(set(nums)) == 3:
                c = sorted(nums)
                t = tuple(c)
                if t not in seen:
                    seen.add(t)
                    parsed.append({"combo": c, "payout": int(item.get("payout") or 0)})
    if parsed:
        return parsed

    # 後方互換: 単一 payout からのフォールバック
    pay = int(res.get("payout") or 0)
    combos = derive_fuku3_combos_from_top3(top3)
    if not combos and len(top3) >= 3:
        c = sorted([top3[0]["num"], top3[1]["num"], top3[2]["num"]])
        if len(set(c)) == 3:
            combos = [c]
    return [{"combo": c, "payout": pay} for c in combos]


def has_confirmed_result(res: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(res, dict):
        return False
    return len(extract_top3_entries(res)) >= 3


def extract_race_learning_signal(
    race: Dict[str, Any],
    place_nums: Set[int],
    is_hit: bool,
) -> Optional[Dict[str, Any]]:
    """
    全確定レース（的中・不的中の両方）から予測確率との残差ベースで対称な学習シグナルを抽出。
    各馬の残差 e_h = y_h (3着内=1/圏外=0) - sim_place_rate/100 を用いることで、
    片方向ドリフトを構造的に防止する。
    """
    horses = race.get("horses") or []
    if len(horses) < 4:
        return None

    surface = (race.get("surface") or "turf").lower()
    items: List[Tuple[Dict[str, Any], float]] = []
    for h in horses:
        num = int(h.get("number") or 0)
        if num <= 0:
            continue
        y = 1.0 if num in place_nums else 0.0
        p_hat = float(h.get("sim_place_rate") or 0.0) / 100.0
        items.append((h, y - p_hat))

    if len(items) < 4:
        return None

    def _mean(vals: List[float]) -> float:
        return sum(vals) / len(vals)

    sig: Dict[str, Any] = {
        "race_id": race["race_id"],
        "surface": surface,
        "is_hit": bool(is_hit),
    }

    # 1. 脚質バイアス（先行勢 vs 差し追込勢の残差差）
    front_e = [e for h, e in items if (h.get("running_style") or "") in FRONT_STYLES]
    closer_e = [e for h, e in items if (h.get("running_style") or "") in CLOSER_STYLES]
    if front_e and closer_e:
        style_diff = round(_mean(front_e) - _mean(closer_e), 5)
        sig["turf_style" if surface == "turf" else "dirt_style"] = style_diff

    # 2. 枠順バイアス（芝内枠 vs 芝中外枠、ダ外枠 vs ダ内中枠の残差差）
    if surface == "turf":
        inner_e = [e for h, e in items if int(h.get("gate") or 4) <= 3]
        non_inner_e = [e for h, e in items if int(h.get("gate") or 4) >= 4]
        if inner_e and non_inner_e:
            sig["turf_inner"] = round(_mean(inner_e) - _mean(non_inner_e), 5)
    else:
        outer_e = [e for h, e in items if int(h.get("gate") or 4) >= 6]
        non_outer_e = [e for h, e in items if int(h.get("gate") or 4) <= 5]
        if outer_e and non_outer_e:
            sig["dirt_outer"] = round(_mean(outer_e) - _mean(non_outer_e), 5)

    # 3. 距離初挑戦ペナルティ（初挑戦馬の残差 - 経験馬の残差：正なら過剰減点→減点緩和、負なら過小減点→減点強化）
    untested_e = [e for h, e in items if bool(h.get("distance_untested", False))]
    tested_e = [e for h, e in items if not bool(h.get("distance_untested", False))]
    if untested_e and tested_e:
        sig["untested_outperf"] = round(_mean(untested_e) - _mean(tested_e), 5)

    # 4. 3軸ウェイト（能力・安定性・物理）：分散のある有効軸（sd > 0）のみでセンタリングしゴースト学習を防止
    valid_axis_cov: Dict[str, float] = {}
    for axis_key in ("ability", "stability", "physics"):
        scores = [float((h.get("scores") or {}).get(axis_key, 0.0)) for h, _ in items]
        mu = _mean(scores)
        var = sum((s - mu) ** 2 for s in scores) / len(scores)
        sd = math.sqrt(var)
        if sd > 1e-6:
            cov = sum(((s - mu) / sd) * e for s, (_, e) in zip(scores, items)) / len(items)
            valid_axis_cov[axis_key] = cov

    if len(valid_axis_cov) >= 2:
        axis_mean = sum(valid_axis_cov.values()) / float(len(valid_axis_cov))
        for axis_key, cov_val in valid_axis_cov.items():
            sig[f"axis_{axis_key}"] = round(cov_val - axis_mean, 5)

    return sig


def build_formation_b_combos(race: Dict[str, Any]) -> Tuple[List[List[int]], int]:
    """案Bフォーメーション（◎ − ○▲☆ − ○▲☆△1△2・7番手）の重複なし3連複組合せと点数を算出"""
    fb = race.get("formation_b")
    col1: List[int] = []
    col2: List[int] = []
    col3: List[int] = []
    if isinstance(fb, dict) and fb.get("col1") and fb.get("col2") and fb.get("col3"):
        col1 = [int(x) for x in fb["col1"] if int(x or 0) > 0]
        col2 = [int(x) for x in fb["col2"] if int(x or 0) > 0]
        col3 = [int(x) for x in fb["col3"] if int(x or 0) > 0]
    else:
        horses = sorted(
            list(race.get("horses") or []),
            key=lambda h: (
                float(h.get("sim_place_rate") or 0.0),
                float(h.get("sim_win_rate") or 0.0),
                float(h.get("base_power") or 0.0),
                -int(h.get("number") or 0),
            ),
            reverse=True,
        )
        top = horses[:7]
        if len(top) >= 3:
            col1 = [int(top[0].get("number") or 0)]
            col2 = [int(h.get("number") or 0) for h in top[1:4] if int(h.get("number") or 0) > 0]
            col3 = [int(h.get("number") or 0) for h in top[1:7] if int(h.get("number") or 0) > 0]

    combo_set: Set[Tuple[int, int, int]] = set()
    for a in col1:
        for b in col2:
            for c in col3:
                if len({a, b, c}) == 3 and a > 0 and b > 0 and c > 0:
                    combo_set.add(tuple(sorted((a, b, c))))
    combos = [list(t) for t in sorted(combo_set)]
    return combos, len(combos)


def analyze_single_race(race: Dict[str, Any], res: Dict[str, Any]) -> Dict[str, Any]:
    top3 = extract_top3_entries(res)
    fuku3_payouts = extract_fuku3_payouts(res, top3)

    p1 = top3[0]["num"] if len(top3) > 0 else int(res.get("p1") or 0)
    p2 = top3[1]["num"] if len(top3) > 1 else int(res.get("p2") or 0)
    p3 = top3[2]["num"] if len(top3) > 2 else int(res.get("p3") or 0)
    p1_name = top3[0]["name"] if len(top3) > 0 else str(res.get("p1_name") or "")
    p2_name = top3[1]["name"] if len(top3) > 1 else str(res.get("p2_name") or "")
    p3_name = top3[2]["name"] if len(top3) > 2 else str(res.get("p3_name") or "")

    win_nums = {e["num"] for e in top3 if e["rank"] == 1}
    quinella_nums = {e["num"] for e in top3 if e["rank"] <= 2}
    place_nums = {e["num"] for e in top3 if e["rank"] <= 3}

    box_set = set(int(x) for x in race.get("box_numbers", []))

    # 同着複数払戻に対応した3連複BOX的中判定（複数組的中時は払戻合算）
    hit_combos = [
        item for item in fuku3_payouts
        if len(item["combo"]) == 3 and all(n in box_set for n in item["combo"])
    ]
    is_hit = len(hit_combos) > 0
    hit_payout = sum(int(item.get("payout") or 0) for item in hit_combos)
    display_payout = hit_payout if is_hit else (
        int(fuku3_payouts[0]["payout"]) if fuku3_payouts else int(res.get("payout") or 0)
    )

    # 案Bフォーメーション（7頭12点／7頭未満は自動点数調整）の的中・払戻判定（同着複数払戻対応）
    form_combos, form_points = build_formation_b_combos(race)
    form_set = {tuple(c) for c in form_combos}
    form_hit_combos = [
        item for item in fuku3_payouts
        if len(item["combo"]) == 3 and tuple(sorted(item["combo"])) in form_set
    ]
    form_is_hit = len(form_hit_combos) > 0
    form_hit_payout = sum(int(item.get("payout") or 0) for item in form_hit_combos)

    if fuku3_payouts:
        match_cnt = max(sum(1 for n in item["combo"] if n in box_set) for item in fuku3_payouts)
    else:
        match_cnt = sum(1 for n in place_nums if n in box_set)

    horses = race.get("horses", [])
    surface = (race.get("surface") or "turf").lower()
    rank_map: Dict[int, Tuple[int, Dict[str, Any]]] = {
        int(h["number"]): (idx, h) for idx, h in enumerate(horses, 1)
    }

    # 予想印ごとの着順結果を集計用に記録（同着全頭を正しくカウント）
    mark_outcomes: Dict[str, Dict[str, int]] = {}
    for h in horses:
        mk = h.get("mark") or ""
        if mk in MARK_ORDER:
            num = int(h.get("number") or 0)
            mark_outcomes[mk] = {
                "runs": 1,
                "win": 1 if num in win_nums else 0,
                "quinella": 1 if num in quinella_nums else 0,
                "place": 1 if num in place_nums else 0,
            }

    axis_ranks: Dict[str, Dict[int, int]] = {}
    for axis_key in ("ability", "stability", "physics"):
        ordered = sorted(horses, key=lambda x: x["scores"].get(axis_key, 0.0), reverse=True)
        axis_ranks[axis_key] = {int(h["number"]): idx for idx, h in enumerate(ordered, 1)}

    missed_horses: List[Dict[str, Any]] = []
    cause_codes: List[str] = []
    cause_labels: List[str] = []

    if not is_hit:
        for entry in top3:
            finish_pos = entry["rank"]
            num = entry["num"]
            if num <= 0 or num in box_set:
                continue
            pred_rank, h = rank_map.get(num, (99, None))
            if not h:
                continue

            style = h.get("running_style", "差")
            gate = int(h.get("gate", 4))
            dist_untested = bool(h.get("distance_untested", False))

            ab_r = axis_ranks["ability"].get(num, 99)
            st_r = axis_ranks["stability"].get(num, 99)
            ph_r = axis_ranks["physics"].get(num, 99)

            missed_horses.append({
                "finish_pos": finish_pos,
                "number": num,
                "name": h.get("name", f"{num}番"),
                "pred_rank": pred_rank,
                "sim_place_rate": h.get("sim_place_rate", 0.0),
                "style": style,
                "gate": gate,
            })

            prefix = "TURF" if surface == "turf" else "DIRT"
            surface_jp = "芝" if surface == "turf" else "ダ"
            if style in FRONT_STYLES:
                cause_codes.append(f"{prefix}_FRONT_MISSED")
                cause_labels.append(f"{surface_jp}・前残り取りこぼし({num}番:{style})")
            elif style in CLOSER_STYLES:
                cause_codes.append(f"{prefix}_CLOSER_MISSED")
                cause_labels.append(f"{surface_jp}・差し追込台頭({num}番:{style})")

            if surface == "turf":
                if gate <= 3:
                    cause_codes.append("TURF_INNER_MISSED")
                    cause_labels.append(f"芝内枠有利の過小評価({gate}枠{num}番)")
                elif gate >= 6:
                    cause_codes.append("TURF_OUTER_MISSED")
                    cause_labels.append(f"芝外枠好走の取りこぼし({gate}枠{num}番)")
            else:
                if gate >= 6:
                    cause_codes.append("DIRT_OUTER_MISSED")
                    cause_labels.append(f"ダート外枠有利の過小評価({gate}枠{num}番)")
                elif gate <= 3:
                    cause_codes.append("DIRT_INNER_MISSED")
                    cause_labels.append(f"ダート内枠好走の取りこぼし({gate}枠{num}番)")

            if ab_r <= 5 and ab_r + 1 < pred_rank:
                cause_codes.append("ABILITY_UNDERWEIGHTED")
                cause_labels.append(f"能力上位の取りこぼし({num}番:能力{ab_r}位)")
            if st_r <= 5 and st_r + 1 < pred_rank:
                cause_codes.append("STABILITY_UNDERWEIGHTED")
                cause_labels.append(f"安定性上位の取りこぼし({num}番:安定{st_r}位)")
            if ph_r <= 5 and ph_r + 1 < pred_rank:
                cause_codes.append("PHYSICS_UNDERWEIGHTED")
                cause_labels.append(f"物理適性上位の取りこぼし({num}番:物理{ph_r}位)")

            if dist_untested:
                cause_codes.append("UNTESTED_OVERPENALIZED")
                cause_labels.append(f"距離初挑戦馬の過剰減点({num}番)")

            if pred_rank in (6, 7):
                cause_codes.append("BORDER_MISS")
                cause_labels.append(f"惜敗ボーダー(確率{pred_rank}位が馬券内)")
            elif pred_rank >= 10:
                cause_codes.append("BIG_UPSET")
                cause_labels.append(f"伏兵激走(確率{pred_rank}位・映像チェック推奨)")

        # BOX内で馬券外に敗れた距離初挑戦馬も記録（逆方向の診断可視化）
        for num in sorted(box_set):
            if num in place_nums:
                continue
            _, h = rank_map.get(num, (99, None))
            if h and bool(h.get("distance_untested", False)):
                cause_codes.append("UNTESTED_UNDERPENALIZED")
                cause_labels.append(f"距離初挑戦馬の凡走({num}番)")

        if race.get("is_handicap"):
            cause_codes.append("HANDICAP_VOLATILITY")
            cause_labels.append("ハンデ戦の紛れ")
        if int(race.get("field_size", 0)) >= 16:
            cause_codes.append("LARGE_FIELD_VOLATILITY")
            cause_labels.append("多頭数(16頭以上)の紛れ")

    if is_hit:
        if len(hit_combos) >= 2:
            comment = (
                f"1,000回試走の上位BOX内で同着{len(hit_combos)}組をW捕捉（合算払戻 ¥{hit_payout:,}）。"
                "的中レースも全レース残差学習に反映されます。"
            )
        else:
            comment = (
                f"1,000回試走の上位BOX内で的確に捕捉（払戻 ¥{hit_payout:,}）。"
                "的中レースも全レース残差学習に反映されます。"
            )
    else:
        uniq_labels = list(dict.fromkeys(cause_labels))[:3]
        if missed_horses:
            m_txt = "・".join(
                f"{m['finish_pos']}着{m['number']}番{m['name']}(確率{m['pred_rank']}位)"
                for m in missed_horses
            )
            reason_txt = "、".join(uniq_labels) if uniq_labels else "混戦による着順入れ替わり"
            comment = f"BOX漏れ：{m_txt}。主因は【{reason_txt}】と分析。バッチ学習バッファへ蓄積し、一定戦数ごとにバランス調整します。"
        else:
            comment = "確定データの照合に失敗したか、極端な波乱決着となりました。"

    base_stake = int(race.get("stake_amount", 1000))
    stake = base_stake if race.get("action") == "BUY" else 0
    ret = hit_payout if (race.get("action") == "BUY" and is_hit) else 0
    form_base_stake = form_points * 100
    form_stake = form_base_stake if race.get("action") == "BUY" else 0
    form_return = form_hit_payout if (race.get("action") == "BUY" and form_is_hit) else 0
    learning_signal = extract_race_learning_signal(race, place_nums, is_hit)

    return {
        "race_id": race["race_id"],
        "race_date": race.get("race_date", ""),
        "venue": race["venue"],
        "race_no": race["race_no"],
        "race_name": race["race_name"],
        "start_time": race["start_time"],
        "surface": surface,
        "condition": race["condition"],
        "action": race["action"],
        "confidence": race["confidence"],
        "rank": race["rank"],
        "box_numbers": race["box_numbers"],
        "result": {
            "p1": p1, "p1_name": p1_name,
            "p2": p2, "p2_name": p2_name,
            "p3": p3, "p3_name": p3_name,
            "payout": display_payout,
            "top3": top3,
            "fuku3_payouts": fuku3_payouts,
            "hit_combos_count": len(hit_combos),
        },
        "is_hit": is_hit,
        "match_count": match_cnt,
        "stake": stake,
        "ref_stake": base_stake,
        "ref_return_yen": hit_payout if is_hit else 0,
        "return_yen": ret,
        "profit": ret - stake,
        "form_points": form_points,
        "form_is_hit": form_is_hit,
        "form_stake": form_stake,
        "form_ref_stake": form_base_stake,
        "form_return_yen": form_return,
        "form_ref_return_yen": form_hit_payout if form_is_hit else 0,
        "form_profit": form_return - form_stake,
        "mark_outcomes": mark_outcomes,
        "missed_horses": missed_horses,
        "cause_codes": list(dict.fromkeys(cause_codes)),
        "cause_labels": list(dict.fromkeys(cause_labels)),
        "ai_comment": comment,
        "_learning_signal": learning_signal,
    }


def aggregate_rank_and_mark_stats(
    records: List[Dict[str, Any]],
    only_buy: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """累積レコード（all_records）から信頼度ランク別・予想印別の成績を集計"""
    rank_acc: Dict[str, Dict[str, int]] = {
        rk: {"races": 0, "hits": 0, "stake": 0, "return_yen": 0}
        for rk in RANK_ORDER
    }
    mark_acc: Dict[str, Dict[str, int]] = {
        mk: {"runs": 0, "win": 0, "quinella": 0, "place": 0}
        for mk in MARK_ORDER
    }

    for rec in records:
        if only_buy and rec.get("action") != "BUY":
            continue
        rk = rec.get("rank") or "不明"
        if rk not in rank_acc:
            rank_acc[rk] = {"races": 0, "hits": 0, "stake": 0, "return_yen": 0}
        rank_acc[rk]["races"] += 1
        rank_acc[rk]["stake"] += int(rec.get("ref_stake", rec.get("stake", 1000)))
        if rec.get("is_hit"):
            rank_acc[rk]["hits"] += 1
            rank_acc[rk]["return_yen"] += int(rec.get("ref_return_yen", rec.get("return_yen", 0)))

        m_out = rec.get("mark_outcomes") or {}
        for mk in MARK_ORDER:
            if mk in m_out:
                d = m_out[mk]
                mark_acc[mk]["runs"] += int(d.get("runs", 0))
                mark_acc[mk]["win"] += int(d.get("win", 0))
                mark_acc[mk]["quinella"] += int(d.get("quinella", 0))
                mark_acc[mk]["place"] += int(d.get("place", 0))

    rank_list: List[Dict[str, Any]] = []
    for rk, d in rank_acc.items():
        if d["races"] == 0 and (only_buy or rk not in RANK_ORDER):
            continue
        hr = round((d["hits"] / d["races"] * 100.0), 1) if d["races"] > 0 else 0.0
        roi = round((d["return_yen"] / d["stake"] * 100.0), 1) if d["stake"] > 0 else 0.0
        rank_list.append({
            "rank": rk,
            "races": d["races"],
            "hits": d["hits"],
            "hit_rate": hr,
            "stake": d["stake"],
            "return_yen": d["return_yen"],
            "roi": roi,
        })

    mark_list: List[Dict[str, Any]] = []
    for mk in MARK_ORDER:
        d = mark_acc[mk]
        runs = d["runs"]
        mark_list.append({
            "mark": mk,
            "runs": runs,
            "win": d["win"],
            "win_rate": round((d["win"] / runs * 100.0), 1) if runs > 0 else 0.0,
            "quinella": d["quinella"],
            "quinella_rate": round((d["quinella"] / runs * 100.0), 1) if runs > 0 else 0.0,
            "place": d["place"],
            "place_rate": round((d["place"] / runs * 100.0), 1) if runs > 0 else 0.0,
        })

    return rank_list, mark_list


def summarize_bet_strategies(
    records: List[Dict[str, Any]],
    only_buy: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """3区分（box / formation / both）の正式な成績（戦数・的中・投資・払戻・純損益・回収率）を集計"""
    scoped = [r for r in records if (not only_buy) or r.get("action") == "BUY"]
    n = len(scoped)

    box_hits = 0
    box_stake = 0
    box_ret = 0

    form_hits = 0
    form_stake = 0
    form_ret = 0

    both_hits = 0
    both_double_hits = 0

    for r in scoped:
        is_buy = (r.get("action") == "BUY")
        b_hit = bool(r.get("is_hit"))
        if only_buy:
            b_st = int(r.get("stake", 0))
            b_rt = int(r.get("return_yen", 0))
        else:
            b_st = int(r.get("ref_stake", r.get("stake", 1000)))
            b_rt = int(r.get("ref_return_yen", r.get("return_yen", 0)))

        has_form = ("form_ref_stake" in r)
        if has_form:
            f_hit = bool(r.get("form_is_hit"))
            if only_buy:
                f_st = int(r.get("form_stake", 0))
                f_rt = int(r.get("form_return_yen", 0))
            else:
                f_st = int(r.get("form_ref_stake", 1200))
                f_rt = int(r.get("form_ref_return_yen", 0))
        else:
            f_hit = False
            f_st = 1200 if (not only_buy or is_buy) else 0
            f_rt = 0

        if b_hit:
            box_hits += 1
        if f_hit:
            form_hits += 1
        if b_hit or f_hit:
            both_hits += 1
        if b_hit and f_hit:
            both_double_hits += 1

        box_stake += b_st
        box_ret += b_rt
        form_stake += f_st
        form_ret += f_rt

    def _pack(hits: int, stake: int, ret: int, double_hits: Optional[int] = None) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "races": n,
            "hits": hits,
            "hit_rate": round((hits / n * 100.0), 1) if n > 0 else 0.0,
            "stake": stake,
            "return_yen": ret,
            "profit": ret - stake,
            "roi": round((ret / stake * 100.0), 1) if stake > 0 else 0.0,
        }
        if double_hits is not None:
            out["double_hits"] = double_hits
        return out

    return {
        "box": _pack(box_hits, box_stake, box_ret),
        "formation": _pack(form_hits, form_stake, form_ret),
        "both": _pack(both_hits, box_stake + form_stake, box_ret + form_ret, double_hits=both_double_hits),
    }


def apply_learning_step(
    learning_state: Dict[str, Any],
    new_reviews: List[Dict[str, Any]],
    now_str: str,
    min_batch_races: int = MIN_BATCH_RACES,
) -> List[str]:
    """
    双方向・全レース（的中＋不的中）残差ベース＋バッチ更新＋レース数ベース正則化。
    未処理レースのシグナルをバッファへ蓄積し、min_batch_races戦以上溜まった時点で
    平均シグナルによる安定したパラメータ更新を1回だけ実行する。
    """
    params = dict(DEFAULT_PARAMS)
    saved_p = learning_state.get("params") or {}
    for k in DEFAULT_PARAMS:
        if k in saved_p:
            params[k] = float(saved_p[k])

    learned_ids = set(learning_state.get("learned_race_ids") or [])
    pending_signals: List[Dict[str, Any]] = list(learning_state.get("pending_signals") or [])
    pending_ids = {str(s.get("race_id") or "") for s in pending_signals}

    added_cnt = 0
    for rev in new_reviews:
        rid = str(rev.get("race_id") or "")
        if not rid or rid in learned_ids or rid in pending_ids:
            continue
        learned_ids.add(rid)
        sig = rev.get("_learning_signal")
        if isinstance(sig, dict):
            pending_signals.append(sig)
            pending_ids.add(rid)
            added_cnt += 1

    learning_state["schema_version"] = SCHEMA_VERSION
    learning_state["learned_race_ids"] = sorted(learned_ids)

    # 最低バッチ戦数に満たない場合はパラメータ更新も正則化も行わず蓄積のみ
    if len(pending_signals) < min_batch_races:
        learning_state["params"] = params
        learning_state["pending_signals"] = pending_signals
        if added_cnt > 0:
            learning_state["updated_at"] = now_str
        return []

    batch = pending_signals
    batch_size = len(batch)
    hit_cnt = sum(1 for s in batch if s.get("is_hit"))
    miss_cnt = batch_size - hit_cnt

    # 1. レース数ベースの正則化（実行回数に依存しない）
    eff_decay = apply_regularization(params, n_races=batch_size, decay_per_race=DECAY_PER_RACE)

    applied_notes: List[str] = []

    def _apply_scalar_signal(
        sig_key: str,
        param_key: str,
        gain: float,
        max_delta: float,
        label_pos: str,
        label_neg: str,
        sign: float = 1.0,
    ) -> None:
        vals = [float(s[sig_key]) for s in batch if sig_key in s and s[sig_key] is not None]
        if len(vals) < MIN_SUBSAMPLE:
            return
        mean_sig = sum(vals) / len(vals)
        shrink = min(1.0, len(vals) / float(TARGET_SUBSAMPLE))
        raw_delta = sign * mean_sig * gain * shrink
        delta = clamp_delta(raw_delta, max_delta)
        before = params[param_key]
        after = clamp_param(param_key, before + delta)
        actual_delta = round(after - before, 3)
        params[param_key] = after
        if abs(actual_delta) >= 0.003:
            lbl = label_pos if actual_delta > 0 else label_neg
            applied_notes.append(f"{lbl} ({actual_delta:+.3f} / 対象{len(vals)}戦)")

    # 2. 脚質・枠順・距離初挑戦（すべて双方向・対称更新）
    _apply_scalar_signal(
        "turf_style", "turf_style_bias", STYLE_STEP_GAIN, STYLE_MAX_DELTA,
        "芝・脚質を先行寄りへ微調整", "芝・脚質を差し寄りへ微調整",
    )
    _apply_scalar_signal(
        "dirt_style", "dirt_style_bias", STYLE_STEP_GAIN, STYLE_MAX_DELTA,
        "ダ・脚質を先行寄りへ微調整", "ダ・脚質を差し寄りへ微調整",
    )
    _apply_scalar_signal(
        "turf_inner", "turf_inner_bias", FRAME_STEP_GAIN, FRAME_MAX_DELTA,
        "芝・内枠バイアスを微増", "芝・内枠バイアスを緩和（外枠寄り）",
    )
    _apply_scalar_signal(
        "dirt_outer", "dirt_outer_bias", FRAME_STEP_GAIN, FRAME_MAX_DELTA,
        "ダ・外枠バイアスを微増", "ダ・外枠バイアスを緩和（内枠寄り）",
    )
    # untested_outperf > 0 は初挑戦馬が予測以上に好走 → 減点を緩和（sign=-1.0）
    # untested_outperf < 0 は初挑戦馬が予測以下に凡走 → 減点を強化（sign=-1.0 で +方向へ）
    _apply_scalar_signal(
        "untested_outperf", "untested_penalty", UNTESTED_STEP_GAIN, UNTESTED_MAX_DELTA,
        "距離初挑戦の減点を強化", "距離初挑戦の減点を緩和",
        sign=-1.0,
    )

    # 3. 3軸ウェイト（能力・安定性・物理）：分散あり有効軸（MIN_SUBSAMPLE以上）のみでゼロサム対称更新
    axis_map = [
        ("axis_ability", "w_ability", "能力ウェイト"),
        ("axis_stability", "w_stability", "安定性ウェイト"),
        ("axis_physics", "w_physics", "物理ウェイト"),
    ]
    eligible_axes: List[Tuple[str, str, float, int]] = []
    for sig_k, param_k, lbl in axis_map:
        vals = [float(s[sig_k]) for s in batch if sig_k in s and s[sig_k] is not None]
        if len(vals) >= MIN_SUBSAMPLE:
            shrink = min(1.0, len(vals) / float(TARGET_SUBSAMPLE))
            weighted_mean = (sum(vals) / len(vals)) * shrink
            eligible_axes.append((param_k, lbl, weighted_mean, len(vals)))

    if len(eligible_axes) >= 2:
        center = sum(wm for _, _, wm, _ in eligible_axes) / float(len(eligible_axes))
        for param_k, lbl, wm, cnt in eligible_axes:
            centered = wm - center
            delta = clamp_delta(centered * AXIS_STEP_GAIN, AXIS_MAX_DELTA)
            before = params[param_k]
            after = clamp_param(param_k, before + delta)
            actual_delta = round(after - before, 3)
            params[param_k] = after
            if abs(actual_delta) >= 0.002:
                applied_notes.append(f"{lbl}を微調整 ({actual_delta:+.3f} / 対象{cnt}戦)")

    history = list(learning_state.get("history") or [])
    history.insert(0, {
        "updated_at": now_str,
        "learned_count": batch_size,
        "hit_races": hit_cnt,
        "miss_races": miss_cnt,
        "decay_pct": round(eff_decay * 100.0, 2),
        "notes": applied_notes[:8] if applied_notes else [f"バッチ{batch_size}戦集計：偏り軽微のため正則化のみ"],
    })

    learning_state["params"] = params
    learning_state["pending_signals"] = []
    learning_state["history"] = history[:20]
    learning_state["updated_at"] = now_str
    return applied_notes


def build_proposals(race_reviews: List[Dict[str, Any]], today_stats: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    if not race_reviews:
        return (
            "本日の確定結果がまだ読み込まれていません。レース確定後に自動集計と不的中原因の分析・修正提案が表示されます。",
            [],
        )

    miss_reviews = [r for r in race_reviews if not r["is_hit"]]
    cause_freq: Dict[str, int] = {}
    for r in miss_reviews:
        for c in r["cause_codes"]:
            cause_freq[c] = cause_freq.get(c, 0) + 1

    proposals: List[Dict[str, Any]] = []

    t_front, t_closer = cause_freq.get("TURF_FRONT_MISSED", 0), cause_freq.get("TURF_CLOSER_MISSED", 0)
    if t_front - t_closer >= 2:
        proposals.append({
            "priority": "高",
            "title": "芝レース：逃げ・先行馬のシミュレーション傾向を監視・微調整",
            "evidence": f"芝の不的中レースで先行抜け {t_front}件（差し抜け {t_closer}件）でした。",
            "suggestion": "的中・不的中を含む全レースの残差としてバッチ学習バッファへ反映します（重複防止のため基礎点には加算しません）。",
            "auto_applied": True,
        })
    elif t_closer - t_front >= 2:
        proposals.append({
            "priority": "高",
            "title": "芝レース：差し・追込馬のシミュレーション傾向を監視・微調整",
            "evidence": f"芝の不的中レースで差し抜け {t_closer}件（先行抜け {t_front}件）でした。",
            "suggestion": "的中・不的中を含む全レースの残差としてバッチ学習バッファへ反映します。",
            "auto_applied": True,
        })

    d_front, d_closer = cause_freq.get("DIRT_FRONT_MISSED", 0), cause_freq.get("DIRT_CLOSER_MISSED", 0)
    if d_front - d_closer >= 2:
        proposals.append({
            "priority": "高",
            "title": "ダートレース：先行・好位抜け出し傾向を監視・微調整",
            "evidence": f"ダートの不的中レースで先行抜け {d_front}件（差し抜け {d_closer}件）でした。",
            "suggestion": "的中・不的中を含む全レースの残差としてバッチ学習バッファへ反映します。",
            "auto_applied": True,
        })
    elif d_closer - d_front >= 2:
        proposals.append({
            "priority": "高",
            "title": "ダートレース：差し・捲り勢の傾向を監視・微調整",
            "evidence": f"ダートの不的中レースで差し抜け {d_closer}件（先行抜け {d_front}件）でした。",
            "suggestion": "的中・不的中を含む全レースの残差としてバッチ学習バッファへ反映します。",
            "auto_applied": True,
        })

    axis_counts = [
        ("ABILITY_UNDERWEIGHTED", "能力スコア"),
        ("STABILITY_UNDERWEIGHTED", "安定性スコア"),
        ("PHYSICS_UNDERWEIGHTED", "距離・斤量物理スコア"),
    ]
    top_axis_code, top_axis_label = max(axis_counts, key=lambda x: cause_freq.get(x[0], 0))
    if cause_freq.get(top_axis_code, 0) >= 2:
        proposals.append({
            "priority": "高",
            "title": f"{top_axis_label}のウェイトバランスをバッチ検証",
            "evidence": f"{top_axis_label}上位でありながら試走確率でBOX漏れした好走が {cause_freq[top_axis_code]}件ありました。",
            "suggestion": f"過学習ガード（0.90〜1.10倍制限・最低{MIN_BATCH_RACES}戦バッチ更新・レース数正則化）の範囲内でバランス調整します。",
            "auto_applied": True,
        })

    if cause_freq.get("BIG_UPSET", 0) >= 2:
        proposals.append({
            "priority": "中",
            "title": "レース映像チェック推奨（伏兵の不利・余力確認）",
            "evidence": f"試走確率10位以下の伏兵が馬券内に入ったケースが {cause_freq['BIG_UPSET']}件ありました。",
            "suggestion": "数字に表れにくい前走不利や外回しロスがあった馬を data/horse_features.json へ登録すると、次回から映像補正として1回だけ正確に反映されます。",
            "auto_applied": False,
        })

    if not proposals:
        proposals.append({
            "priority": "低",
            "title": "現行の重複ゼロ＋1,000回試走ロジックを継続",
            "evidence": f"購入対象 {today_stats['buy_races']}戦中 {today_stats['hits']}的中（回収率 {today_stats['roi']:.1f}%）。大きな偏りは検出されていません。",
            "suggestion": f"過学習を防ぐため、最低{MIN_BATCH_RACES}戦ごとの双方向バッチ学習とレース数正則化でバランスを維持しながらサンプル数を蓄積します。",
            "auto_applied": True,
        })

    t_buy, t_hits, t_skip, t_all = (
        today_stats["buy_races"],
        today_stats["hits"],
        today_stats["skip_races"],
        today_stats["confirmed_races"],
    )
    t_buy_miss = t_buy - t_hits
    roi = today_stats["roi"]
    scope_txt = f"見送り {t_skip}戦を含め全 {t_all}戦を分析" if t_skip > 0 else f"全 {t_all}戦を分析"

    if t_buy == 0:
        summary = f"本日の購入対象レースはまだありません（{scope_txt}）。1,000回試走と双方向バッチ学習ガード付きでデータを蓄積しています。"
    elif roi >= 100.0:
        summary = (
            f"本日は購入対象 {t_buy}戦（{t_hits}的中・{t_buy_miss}不的中 / 回収率 {roi:.1f}% / 収支 {today_stats['profit']:+,}円）とプラス収支。"
            f"{scope_txt}し、的中・不的中の両方から偏りのない残差データを蓄積しました。"
        )
    else:
        summary = (
            f"本日は購入対象 {t_buy}戦（{t_hits}的中・{t_buy_miss}不的中 / 回収率 {roi:.1f}% / 収支 {today_stats['profit']:+,}円）。"
            f"{scope_txt}した結果、注目点は「{proposals[0]['title']}」。ノイズ暴走を防ぐ双方向バッチ学習で安定運用しています。"
        )

    return summary, proposals


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)
    now_str = now_jst.strftime("%Y-%m-%d %H:%M:%S JST")
    active_date = load_active_date(base)

    pred_data = load_json(base / "docs" / "predictions.json", {"races": []})
    res_data = load_json(base / "docs" / "results.json", {"results": {}})
    results_map: Dict[str, Dict[str, Any]] = res_data.get("results") or {}

    learning_path = base / "data" / "learning_state.json"
    cum_path = base / "data" / "cumulative_stats.json"

    learning_state = load_json(learning_path, {
        "schema_version": SCHEMA_VERSION,
        "params": dict(DEFAULT_PARAMS),
        "learned_race_ids": [],
        "pending_signals": [],
        "history": [],
        "updated_at": "",
    })
    if int(learning_state.get("schema_version") or 1) < SCHEMA_VERSION:
        # 旧スキーマからの移行時は偏ったパラメータを初期値へリセットしつつ、既学習IDは引き継ぐ
        prev_ids = sorted(set(learning_state.get("learned_race_ids") or []))
        learning_state = {
            "schema_version": SCHEMA_VERSION,
            "params": dict(DEFAULT_PARAMS),
            "learned_race_ids": prev_ids,
            "pending_signals": [],
            "history": [{
                "updated_at": now_str,
                "learned_count": 0,
                "notes": [f"Ver.4.0移行: 偏ったパラメータを初期値へリセット（既処理{len(prev_ids)}戦を保持）"],
            }],
            "updated_at": now_str,
        }
    else:
        learning_state.setdefault("pending_signals", [])

    cum_state = load_json(cum_path, {"records": {}, "all_records": {}, "updated_at": ""})
    legacy_records_map: Dict[str, Dict[str, Any]] = cum_state.get("records") or {}
    all_records_map: Dict[str, Dict[str, Any]] = cum_state.get("all_records") or {}

    # 後方互換マイグレーション: records にのみ残っていた旧レコードがあれば all_records へ統合
    for rid, rec in legacy_records_map.items():
        if rid not in all_records_map and isinstance(rec, dict):
            migrated = dict(rec)
            migrated.setdefault("action", "BUY")
            migrated.setdefault("ref_stake", int(migrated.get("stake", 1000)))
            migrated.setdefault("ref_return_yen", int(migrated.get("return_yen", 0)))
            all_records_map[rid] = migrated

    today_reviews: List[Dict[str, Any]] = []
    for race in pred_data.get("races", []):
        rid = race.get("race_id", "")
        res = results_map.get(rid)
        if not has_confirmed_result(res):
            continue

        rev = analyze_single_race(race, res)
        today_reviews.append(rev)

        race_date = resolve_race_date(race, active_date, now_jst)
        rec_detail = {
            "race_id": rid,
            "date": race_date,
            "venue": rev["venue"],
            "race_no": rev["race_no"],
            "race_name": rev["race_name"],
            "action": rev["action"],
            "rank": rev["rank"],
            "stake": rev["stake"],
            "ref_stake": rev["ref_stake"],
            "return_yen": rev["return_yen"],
            "ref_return_yen": rev["ref_return_yen"],
            "is_hit": rev["is_hit"],
            "form_points": rev["form_points"],
            "form_stake": rev["form_stake"],
            "form_ref_stake": rev["form_ref_stake"],
            "form_return_yen": rev["form_return_yen"],
            "form_ref_return_yen": rev["form_ref_return_yen"],
            "form_is_hit": rev["form_is_hit"],
            "mark_outcomes": rev["mark_outcomes"],
        }
        all_records_map[rid] = rec_detail

    apply_learning_step(learning_state, today_reviews, now_str)
    save_json(learning_path, learning_state)

    # Single Source of Truth: all_records から BUY 分（records）と全通算統計を一貫生成
    records_map: Dict[str, Dict[str, Any]] = {
        rid: rec for rid, rec in all_records_map.items() if rec.get("action") == "BUY"
    }

    cum_records = list(records_map.values())
    cum_buy = len(cum_records)
    cum_hits = sum(1 for r in cum_records if r.get("is_hit"))
    cum_stake = sum(int(r.get("stake", 0)) for r in cum_records)
    cum_return = sum(int(r.get("return_yen", 0)) for r in cum_records)
    cum_profit = cum_return - cum_stake
    cum_hit_rate = round((cum_hits / cum_buy * 100.0), 1) if cum_buy > 0 else 0.0
    cum_roi = round((cum_return / cum_stake * 100.0), 1) if cum_stake > 0 else 0.0

    # 信頼度ランク別・予想印別・買い方3区分の通算累積集計（all_records 基準で完全一致）
    all_records_list = list(all_records_map.values())
    buy_rank_stats, buy_mark_stats = aggregate_rank_and_mark_stats(all_records_list, only_buy=True)
    all_rank_stats, all_mark_stats = aggregate_rank_and_mark_stats(all_records_list, only_buy=False)
    cumulative_by_strategy = {
        "BUY": summarize_bet_strategies(all_records_list, only_buy=True),
        "ALL": summarize_bet_strategies(all_records_list, only_buy=False),
    }

    cum_state["records"] = records_map
    cum_state["all_records"] = all_records_map
    cum_state["updated_at"] = now_str
    save_json(cum_path, cum_state)

    today_buy_revs = [r for r in today_reviews if r["action"] == "BUY"]
    t_buy = len(today_buy_revs)
    t_skip = len(today_reviews) - t_buy
    t_hits = sum(1 for r in today_buy_revs if r["is_hit"])
    t_stake = sum(r["stake"] for r in today_buy_revs)
    t_return = sum(r["return_yen"] for r in today_buy_revs)
    t_profit = t_return - t_stake
    t_hit_rate = round((t_hits / t_buy * 100.0), 1) if t_buy > 0 else 0.0
    t_roi = round((t_return / t_stake * 100.0), 1) if t_stake > 0 else 0.0

    today_stats = {
        "confirmed_races": len(today_reviews),
        "buy_races": t_buy,
        "skip_races": t_skip,
        "hits": t_hits,
        "hit_rate": t_hit_rate,
        "stake": t_stake,
        "return_yen": t_return,
        "profit": t_profit,
        "roi": t_roi,
    }
    today_by_strategy = {
        "BUY": summarize_bet_strategies(today_reviews, only_buy=True),
        "ALL": summarize_bet_strategies(today_reviews, only_buy=False),
    }

    ai_summary, proposals = build_proposals(today_reviews, today_stats)

    # 出力用レースレビューからは内部用学習シグナルを除外
    public_reviews = [
        {k: v for k, v in rev.items() if k != "_learning_signal"}
        for rev in today_reviews
    ]
    pending_cnt = len(learning_state.get("pending_signals") or [])

    review_payload = {
        "updated_at": now_str,
        "cumulative": {
            "buy_races": cum_buy,
            "hits": cum_hits,
            "hit_rate": cum_hit_rate,
            "stake": cum_stake,
            "return_yen": cum_return,
            "profit": cum_profit,
            "roi": cum_roi,
        },
        "cumulative_by_strategy": cumulative_by_strategy,
        "cumulative_rank_stats": {
            "BUY": buy_rank_stats,
            "ALL": all_rank_stats,
        },
        "cumulative_mark_stats": {
            "BUY": buy_mark_stats,
            "ALL": all_mark_stats,
        },
        "today": today_stats,
        "today_by_strategy": today_by_strategy,
        "ai_summary": ai_summary,
        "proposals": proposals,
        "learning_state": {
            "learned_races_count": len(learning_state.get("learned_race_ids") or []),
            "pending_batch_count": pending_cnt,
            "min_batch_races": MIN_BATCH_RACES,
            "guard_info": (
                f"双方向・全レース残差バッチ学習稼働中（最低{MIN_BATCH_RACES}戦バッチ / "
                f"蓄積 {pending_cnt}/{MIN_BATCH_RACES}戦 / 1戦0.5%正則化）"
            ),
            "params": learning_state.get("params") or dict(DEFAULT_PARAMS),
            "history": (learning_state.get("history") or [])[:5],
        },
        "race_reviews": public_reviews,
    }

    save_json(base / "docs" / "review.json", review_payload)
    print(f"[LEARN & REVIEW OK] Ver.4.0 通算:{cum_buy}戦{cum_hits}的中(回収率{cum_roi}%)")


if __name__ == "__main__":
    main()
