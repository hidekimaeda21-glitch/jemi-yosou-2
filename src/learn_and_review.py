import datetime
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

JST = datetime.timezone(datetime.timedelta(hours=9))

SCHEMA_VERSION = 3  # Ver.3.0: 重複ゼロ＋正則化（過学習防止）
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
    "untested_penalty": 0.50,
}

# 過学習を完全に防ぐ安全レンジ
PARAM_BOUNDS = {
    "w_ability": (0.90, 1.10),
    "w_stability": (0.90, 1.10),
    "w_physics": (0.90, 1.10),
    "turf_style_bias": (-0.80, 0.80),
    "dirt_style_bias": (-0.80, 0.80),
    "turf_inner_bias": (-0.60, 0.60),
    "dirt_outer_bias": (-0.60, 0.60),
    "untested_penalty": (0.00, 1.00),
}


def clamp_param(key: str, val: float) -> float:
    lo, hi = PARAM_BOUNDS[key]
    return round(max(lo, min(hi, val)), 3)


def apply_regularization(params: Dict[str, float], decay_ratio: float = 0.05) -> None:
    """正則化：学習サイクルごとに全パラメータを基準値側へ5%引き戻し、過学習・張り付きを防止"""
    for k, default_val in DEFAULT_PARAMS.items():
        cur = float(params.get(k, default_val))
        pulled = cur + (default_val - cur) * decay_ratio
        params[k] = clamp_param(k, pulled)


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


def analyze_single_race(race: Dict[str, Any], res: Dict[str, Any]) -> Dict[str, Any]:
    p1 = int(res.get("p1") or 0)
    p2 = int(res.get("p2") or 0)
    p3 = int(res.get("p3") or 0)
    payout = int(res.get("payout") or 0)
    top3_nums = [p1, p2, p3]

    box_set = set(int(x) for x in race.get("box_numbers", []))
    is_hit = all(n > 0 for n in top3_nums) and len(set(top3_nums)) == 3 and all(n in box_set for n in top3_nums)
    match_cnt = sum(1 for n in top3_nums if n in box_set)

    horses = race.get("horses", [])
    surface = (race.get("surface") or "turf").lower()
    rank_map: Dict[int, Tuple[int, Dict[str, Any]]] = {int(h["number"]): (idx, h) for idx, h in enumerate(horses, 1)}

    # 予想印ごとの着順結果を集計用に記録
    mark_outcomes: Dict[str, Dict[str, int]] = {}
    for h in horses:
        mk = h.get("mark") or ""
        if mk in MARK_ORDER:
            num = int(h.get("number") or 0)
            mark_outcomes[mk] = {
                "runs": 1,
                "win": 1 if num == p1 else 0,
                "quinella": 1 if num in (p1, p2) else 0,
                "place": 1 if num in (p1, p2, p3) else 0,
            }

    axis_ranks: Dict[str, Dict[int, int]] = {}
    for axis_key in ("ability", "stability", "physics"):
        ordered = sorted(horses, key=lambda x: x["scores"].get(axis_key, 0.0), reverse=True)
        axis_ranks[axis_key] = {int(h["number"]): idx for idx, h in enumerate(ordered, 1)}

    missed_horses: List[Dict[str, Any]] = []
    cause_codes: List[str] = []
    cause_labels: List[str] = []

    if not is_hit:
        for finish_pos, num in enumerate(top3_nums, 1):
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
            if style in ("逃", "逃げ", "先", "先行"):
                cause_codes.append(f"{prefix}_FRONT_MISSED")
                cause_labels.append(f"{surface_jp}・前残り取りこぼし({num}番:{style})")
            elif style in ("差", "差し", "追", "追込"):
                cause_codes.append(f"{prefix}_CLOSER_MISSED")
                cause_labels.append(f"{surface_jp}・差し追込台頭({num}番:{style})")

            if surface == "turf" and gate <= 3:
                cause_codes.append("TURF_INNER_MISSED")
                cause_labels.append(f"芝内枠有利の過小評価({gate}枠{num}番)")
            elif surface == "dirt" and gate >= 6:
                cause_codes.append("DIRT_OUTER_MISSED")
                cause_labels.append(f"ダート外枠有利の過小評価({gate}枠{num}番)")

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

        if race.get("is_handicap"):
            cause_codes.append("HANDICAP_VOLATILITY")
            cause_labels.append("ハンデ戦の紛れ")
        if int(race.get("field_size", 0)) >= 16:
            cause_codes.append("LARGE_FIELD_VOLATILITY")
            cause_labels.append("多頭数(16頭以上)の紛れ")

    if is_hit:
        comment = f"1,000回試走の上位BOX内で的確に捕捉（払戻 ¥{payout:,}）。重複ゼロ設計が正常に機能しています。"
    else:
        uniq_labels = list(dict.fromkeys(cause_labels))[:3]
        if missed_horses:
            m_txt = "・".join(f"{m['finish_pos']}着{m['number']}番{m['name']}(確率{m['pred_rank']}位)" for m in missed_horses)
            reason_txt = "、".join(uniq_labels) if uniq_labels else "混戦による着順入れ替わり"
            comment = f"BOX漏れ：{m_txt}。主因は【{reason_txt}】と分析。過学習防止ガード付きで次回へ微調整します。"
        else:
            comment = "確定データの照合に失敗したか、極端な波乱決着となりました。"

    base_stake = int(race.get("stake_amount", 1000))
    stake = base_stake if race.get("action") == "BUY" else 0
    ret = payout if (race.get("action") == "BUY" and is_hit) else 0

    return {
        "race_id": race["race_id"],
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
            "p1": p1, "p1_name": res.get("p1_name", ""),
            "p2": p2, "p2_name": res.get("p2_name", ""),
            "p3": p3, "p3_name": res.get("p3_name", ""),
            "payout": payout,
        },
        "is_hit": is_hit,
        "match_count": match_cnt,
        "stake": stake,
        "ref_stake": base_stake,
        "ref_return_yen": payout if is_hit else 0,
        "return_yen": ret,
        "profit": ret - stake,
        "mark_outcomes": mark_outcomes,
        "missed_horses": missed_horses,
        "cause_codes": list(dict.fromkeys(cause_codes)),
        "cause_labels": list(dict.fromkeys(cause_labels)),
        "ai_comment": comment,
    }


def aggregate_rank_and_mark_stats(
    records: List[Dict[str, Any]],
    only_buy: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """累積レコードから信頼度ランク別・予想印別の成績を集計"""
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
        rk = rec.get("rank")
        if rk:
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
        if d["races"] == 0 and only_buy:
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


def apply_learning_step(
    learning_state: Dict[str, Any],
    new_reviews: List[Dict[str, Any]],
    now_str: str,
) -> List[str]:
    """過学習防止（正則化＋小歩幅＋厳格クランプ）付きで未学習レースのみ反映"""
    params = dict(DEFAULT_PARAMS)
    saved_p = learning_state.get("params") or {}
    for k in DEFAULT_PARAMS:
        if k in saved_p:
            params[k] = float(saved_p[k])

    learned_ids = set(learning_state.get("learned_race_ids") or [])
    unlearned = [rev for rev in new_reviews if rev["race_id"] not in learned_ids]
    if not unlearned:
        return []

    apply_regularization(params, decay_ratio=0.05)

    applied_notes: List[str] = []
    for rev in unlearned:
        learned_ids.add(rev["race_id"])
        if rev["is_hit"]:
            continue

        codes = set(rev["cause_codes"])
        if "TURF_FRONT_MISSED" in codes and "TURF_CLOSER_MISSED" not in codes:
            params["turf_style_bias"] = clamp_param("turf_style_bias", params["turf_style_bias"] + 0.08)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: 芝・脚質を先行寄りへ (+0.08)")
        elif "TURF_CLOSER_MISSED" in codes and "TURF_FRONT_MISSED" not in codes:
            params["turf_style_bias"] = clamp_param("turf_style_bias", params["turf_style_bias"] - 0.08)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: 芝・脚質を差し寄りへ (-0.08)")

        if "DIRT_FRONT_MISSED" in codes and "DIRT_CLOSER_MISSED" not in codes:
            params["dirt_style_bias"] = clamp_param("dirt_style_bias", params["dirt_style_bias"] + 0.08)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: ダ・脚質を先行寄りへ (+0.08)")
        elif "DIRT_CLOSER_MISSED" in codes and "DIRT_FRONT_MISSED" not in codes:
            params["dirt_style_bias"] = clamp_param("dirt_style_bias", params["dirt_style_bias"] - 0.08)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: ダ・脚質を差し寄りへ (-0.08)")

        if "TURF_INNER_MISSED" in codes:
            params["turf_inner_bias"] = clamp_param("turf_inner_bias", params["turf_inner_bias"] + 0.06)
        if "DIRT_OUTER_MISSED" in codes:
            params["dirt_outer_bias"] = clamp_param("dirt_outer_bias", params["dirt_outer_bias"] + 0.06)
        if "UNTESTED_OVERPENALIZED" in codes:
            params["untested_penalty"] = clamp_param("untested_penalty", params["untested_penalty"] - 0.05)

        weight_triggers = [
            ("ABILITY_UNDERWEIGHTED", "w_ability", "能力"),
            ("STABILITY_UNDERWEIGHTED", "w_stability", "安定性"),
            ("PHYSICS_UNDERWEIGHTED", "w_physics", "物理"),
        ]
        hit_axes = [(w_key, label) for code, w_key, label in weight_triggers if code in codes]
        if len(hit_axes) == 1:
            boost_k, lbl = hit_axes[0]
            others = [k for k in ("w_ability", "w_stability", "w_physics") if k != boost_k]
            params[boost_k] = clamp_param(boost_k, params[boost_k] + 0.010)
            for k in others:
                params[k] = clamp_param(k, params[k] - 0.005)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: {lbl}ウェイトを微調整 (+0.01)")

    history = list(learning_state.get("history") or [])
    history.insert(0, {
        "updated_at": now_str,
        "learned_count": len(unlearned),
        "notes": applied_notes[:6] if applied_notes else ["正則化による安定維持のみ"],
    })
    learning_state["schema_version"] = SCHEMA_VERSION
    learning_state["params"] = params
    learning_state["learned_race_ids"] = sorted(learned_ids)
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
            "title": "芝レース：逃げ・先行馬のシミュレーション補正を微増",
            "evidence": f"芝の不的中レースで先行抜け {t_front}件（差し抜け {t_closer}件）でした。",
            "suggestion": "試走内の芝脚質バイアスを先行寄りへ小幅に調整済みです（重複防止のため基礎点には加算しません）。",
            "auto_applied": True,
        })
    elif t_closer - t_front >= 2:
        proposals.append({
            "priority": "高",
            "title": "芝レース：差し・追込馬のシミュレーション補正を微増",
            "evidence": f"芝の不的中レースで差し抜け {t_closer}件（先行抜け {t_front}件）でした。",
            "suggestion": "試走内の芝脚質バイアスを差し寄りへ小幅に調整済みです。",
            "auto_applied": True,
        })

    d_front, d_closer = cause_freq.get("DIRT_FRONT_MISSED", 0), cause_freq.get("DIRT_CLOSER_MISSED", 0)
    if d_front - d_closer >= 2:
        proposals.append({
            "priority": "高",
            "title": "ダートレース：先行・好位抜け出し補正を微増",
            "evidence": f"ダートの不的中レースで先行抜け {d_front}件（差し抜け {d_closer}件）でした。",
            "suggestion": "試走内のダート脚質バイアスを先行寄りへ調整済みです。",
            "auto_applied": True,
        })
    elif d_closer - d_front >= 2:
        proposals.append({
            "priority": "高",
            "title": "ダートレース：差し・捲り勢の補正を微増",
            "evidence": f"ダートの不的中レースで差し抜け {d_closer}件（先行抜け {d_front}件）でした。",
            "suggestion": "試走内のダート脚質バイアスを差し寄りへ調整済みです。",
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
            "title": f"{top_axis_label}のウェイトバランスを微調整",
            "evidence": f"{top_axis_label}上位でありながら試走確率でBOX漏れした好走が {cause_freq[top_axis_code]}件ありました。",
            "suggestion": f"過学習ガード（0.90〜1.10倍制限・5%正則化）の範囲内で{top_axis_label}ウェイトを微増しました。",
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
            "suggestion": "過学習を防ぐため、無理な補正を行わず正則化でバランスを維持しながらサンプル数を蓄積します。",
            "auto_applied": True,
        })

    t_buy, t_hits, t_skip, t_all = today_stats["buy_races"], today_stats["hits"], today_stats["skip_races"], today_stats["confirmed_races"]
    t_buy_miss = t_buy - t_hits
    roi = today_stats["roi"]
    scope_txt = f"見送り {t_skip}戦を含め全 {t_all}戦を分析" if t_skip > 0 else f"全 {t_all}戦を分析"

    if t_buy == 0:
        summary = f"本日の購入対象レースはまだありません（{scope_txt}）。1,000回試走と過学習防止ガード付きでデータを蓄積しています。"
    elif roi >= 100.0:
        summary = (
            f"本日は購入対象 {t_buy}戦（{t_hits}的中・{t_buy_miss}不的中 / 回収率 {roi:.1f}% / 収支 {today_stats['profit']:+,}円）とプラス収支。"
            f"{scope_txt}し、過学習防止ガード付きで次回パラメータを安定更新しました。"
        )
    else:
        summary = (
            f"本日は購入対象 {t_buy}戦（{t_hits}的中・{t_buy_miss}不的中 / 回収率 {roi:.1f}% / 収支 {today_stats['profit']:+,}円）。"
            f"{scope_txt}した結果、最優先の改善点は「{proposals[0]['title']}」と特定しました。安全上限内で次回へ反映済みです。"
        )

    return summary, proposals


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)
    now_str = now_jst.strftime("%Y-%m-%d %H:%M:%S JST")

    pred_data = load_json(base / "docs" / "predictions.json", {"races": []})
    res_data = load_json(base / "docs" / "results.json", {"results": {}})
    results_map: Dict[str, Dict[str, Any]] = res_data.get("results") or {}

    learning_path = base / "data" / "learning_state.json"
    cum_path = base / "data" / "cumulative_stats.json"

    learning_state = load_json(learning_path, {
        "schema_version": SCHEMA_VERSION,
        "params": dict(DEFAULT_PARAMS),
        "learned_race_ids": [],
        "history": [],
        "updated_at": "",
    })
    if int(learning_state.get("schema_version") or 1) < SCHEMA_VERSION:
        learning_state = {
            "schema_version": SCHEMA_VERSION,
            "params": dict(DEFAULT_PARAMS),
            "learned_race_ids": [],
            "history": [],
            "updated_at": "",
        }

    cum_state = load_json(cum_path, {"records": {}, "all_records": {}, "updated_at": ""})
    records_map: Dict[str, Dict[str, Any]] = cum_state.get("records") or {}
    all_records_map: Dict[str, Dict[str, Any]] = cum_state.get("all_records") or {}

    today_reviews: List[Dict[str, Any]] = []
    for race in pred_data.get("races", []):
        rid = race.get("race_id", "")
        res = results_map.get(rid)
        if not res or not res.get("p1") or not res.get("p2") or not res.get("p3"):
            continue

        rev = analyze_single_race(race, res)
        today_reviews.append(rev)

        rec_detail = {
            "race_id": rid,
            "date": rid[:8] if len(rid) >= 8 else now_jst.strftime("%Y%m%d"),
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
            "mark_outcomes": rev["mark_outcomes"],
        }
        all_records_map[rid] = rec_detail

        if rev["action"] == "BUY":
            records_map[rid] = rec_detail

    apply_learning_step(learning_state, today_reviews, now_str)
    save_json(learning_path, learning_state)

    cum_records = list(records_map.values())
    cum_buy = len(cum_records)
    cum_hits = sum(1 for r in cum_records if r.get("is_hit"))
    cum_stake = sum(int(r.get("stake", 0)) for r in cum_records)
    cum_return = sum(int(r.get("return_yen", 0)) for r in cum_records)
    cum_profit = cum_return - cum_stake
    cum_hit_rate = round((cum_hits / cum_buy * 100.0), 1) if cum_buy > 0 else 0.0
    cum_roi = round((cum_return / cum_stake * 100.0), 1) if cum_stake > 0 else 0.0

    # 信頼度ランク別・予想印別の通算累積集計
    all_records_list = list(all_records_map.values())
    buy_rank_stats, buy_mark_stats = aggregate_rank_and_mark_stats(all_records_list, only_buy=True)
    all_rank_stats, all_mark_stats = aggregate_rank_and_mark_stats(all_records_list, only_buy=False)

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

    ai_summary, proposals = build_proposals(today_reviews, today_stats)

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
        "cumulative_rank_stats": {
            "BUY": buy_rank_stats,
            "ALL": all_rank_stats,
        },
        "cumulative_mark_stats": {
            "BUY": buy_mark_stats,
            "ALL": all_mark_stats,
        },
        "today": today_stats,
        "ai_summary": ai_summary,
        "proposals": proposals,
        "learning_state": {
            "learned_races_count": len(learning_state.get("learned_race_ids") or []),
            "guard_info": "過学習防止ガード稼働中（ウェイト 0.90〜1.10倍 / 毎回5%正則化）",
            "params": learning_state.get("params") or dict(DEFAULT_PARAMS),
            "history": (learning_state.get("history") or [])[:5],
        },
        "race_reviews": today_reviews,
    }

    save_json(base / "docs" / "review.json", review_payload)
    print(f"[LEARN & REVIEW OK] Ver.3.0 通算:{cum_buy}戦{cum_hits}的中(回収率{cum_roi}%)")


if __name__ == "__main__":
    main()
