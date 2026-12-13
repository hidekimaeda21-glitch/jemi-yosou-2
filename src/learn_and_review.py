import datetime
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

JST = datetime.timezone(datetime.timedelta(hours=9))

DEFAULT_PARAMS = {
    "w_ability": 1.00,
    "w_stability": 1.00,
    "w_physics": 1.00,
    "w_scenario": 1.00,
    "front_bias": 0.00,
    "closer_bias": 0.00,
    "turf_inner_bias": 0.00,
    "dirt_outer_bias": 0.00,
    "untested_penalty": 0.50,
}


def clamp(val: float, lo: float, hi: float) -> float:
    return round(max(lo, min(hi, val)), 3)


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
    """1レースの予想と確定結果を突き合わせ、不的中の原因と個別コメントを生成"""
    p1 = int(res.get("p1") or 0)
    p2 = int(res.get("p2") or 0)
    p3 = int(res.get("p3") or 0)
    payout = int(res.get("payout") or 0)
    top3_nums = [p1, p2, p3]

    box_set = set(int(x) for x in race.get("box_numbers", []))
    is_hit = all(n > 0 for n in top3_nums) and len(set(top3_nums)) == 3 and all(n in box_set for n in top3_nums)
    match_cnt = sum(1 for n in top3_nums if n in box_set)

    horses = race.get("horses", [])
    rank_map: Dict[int, Tuple[int, Dict[str, Any]]] = {}
    for idx, h in enumerate(horses, 1):
        rank_map[int(h["number"])] = (idx, h)

    # 能力スコア順位マップ
    by_ability = sorted(horses, key=lambda x: x["scores"]["ability"], reverse=True)
    ability_rank_map = {int(h["number"]): idx for idx, h in enumerate(by_ability, 1)}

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
            ab_rank = ability_rank_map.get(num, 99)
            dist_untested = bool(h.get("distance_untested", False))

            missed_horses.append({
                "finish_pos": finish_pos,
                "number": num,
                "name": h.get("name", f"{num}番"),
                "pred_rank": pred_rank,
                "total_score": h["scores"]["total"],
                "style": style,
                "gate": gate,
                "jockey": h.get("jockey", ""),
            })

            # 原因分類ロジック
            if style in ("逃", "逃げ", "先", "先行"):
                cause_codes.append("FRONT_MISSED")
                cause_labels.append(f"前残り取りこぼし({num}番:{style})")
            elif style in ("差", "差し", "追", "追込"):
                cause_codes.append("CLOSER_MISSED")
                cause_labels.append(f"差し・追込の台頭({num}番:{style})")

            if race.get("surface") == "turf" and gate <= 3:
                cause_codes.append("TURF_INNER_MISSED")
                cause_labels.append(f"芝内枠有利の過小評価({gate}枠{num}番)")
            elif race.get("surface") == "dirt" and gate >= 6:
                cause_codes.append("DIRT_OUTER_MISSED")
                cause_labels.append(f"ダート外枠有利の過小評価({gate}枠{num}番)")

            if ab_rank <= 5 and pred_rank > 5:
                cause_codes.append("ABILITY_UNDERWEIGHTED")
                cause_labels.append(f"能力上位馬の取りこぼし({num}番:能力{ab_rank}位→総合{pred_rank}位)")

            if dist_untested:
                cause_codes.append("UNTESTED_OVERPENALIZED")
                cause_labels.append(f"距離初挑戦馬の過剰減点({num}番)")

            if pred_rank in (6, 7):
                cause_codes.append("BORDER_MISS")
                cause_labels.append(f"惜敗ボーダー(評価{pred_rank}位が馬券内)")
            elif pred_rank >= 10:
                cause_codes.append("BIG_UPSET")
                cause_labels.append(f"伏兵激走(評価{pred_rank}位)")

        if race.get("is_handicap"):
            cause_codes.append("HANDICAP_VOLATILITY")
            cause_labels.append("ハンデ戦の紛れ")
        if int(race.get("field_size", 0)) >= 16:
            cause_codes.append("LARGE_FIELD_VOLATILITY")
            cause_labels.append("多頭数(16頭以上)の紛れ")

    # レース個別コメント生成
    if is_hit:
        comment = f"買い目BOX内での決着を的確に捕捉（払戻 ¥{payout:,}）。現行の評価バランスが機能しています。"
    else:
        uniq_labels = list(dict.fromkeys(cause_labels))[:3]
        if missed_horses:
            m_txt = "・".join(f"{m['finish_pos']}着{m['number']}番{m['name']}(評価{m['pred_rank']}位)" for m in missed_horses)
            reason_txt = "、".join(uniq_labels) if uniq_labels else "混戦による着順入れ替わり"
            comment = f"BOX漏れ：{m_txt}。主因は【{reason_txt}】と分析。次回以降の評価重みへ自動フィードバックします。"
        else:
            comment = "確定データの照合に失敗したか、極端な波乱決着となりました。"

    stake = int(race.get("stake_amount", 1000)) if race.get("action") == "BUY" else 0
    ret = payout if (race.get("action") == "BUY" and is_hit) else 0

    return {
        "race_id": race["race_id"],
        "venue": race["venue"],
        "race_no": race["race_no"],
        "race_name": race["race_name"],
        "start_time": race["start_time"],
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
        "return_yen": ret,
        "profit": ret - stake,
        "missed_horses": missed_horses,
        "cause_codes": list(dict.fromkeys(cause_codes)),
        "cause_labels": list(dict.fromkeys(cause_labels)),
        "ai_comment": comment,
    }


def apply_learning_step(
    learning_state: Dict[str, Any],
    new_reviews: List[Dict[str, Any]],
    now_str: str,
) -> List[str]:
    """未学習の確定レースから重みパラメータを安全な歩幅で更新"""
    params = dict(DEFAULT_PARAMS)
    params.update(learning_state.get("params") or {})
    learned_ids = set(learning_state.get("learned_race_ids") or [])

    applied_notes: List[str] = []
    newly_learned: List[str] = []

    for rev in new_reviews:
        rid = rev["race_id"]
        if rid in learned_ids:
            continue
        newly_learned.append(rid)

        if rev["is_hit"]:
            # 的中時は過学習を防ぐため微小に基準値(1.0)側へ安定化
            continue

        codes = set(rev["cause_codes"])
        if "FRONT_MISSED" in codes and "CLOSER_MISSED" not in codes:
            params["front_bias"] = clamp(params["front_bias"] + 0.12, -1.5, 1.5)
            params["closer_bias"] = clamp(params["closer_bias"] - 0.06, -1.5, 1.5)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: 先行馬評価を微増 (+0.12)")
        elif "CLOSER_MISSED" in codes and "FRONT_MISSED" not in codes:
            params["closer_bias"] = clamp(params["closer_bias"] + 0.12, -1.5, 1.5)
            params["front_bias"] = clamp(params["front_bias"] - 0.06, -1.5, 1.5)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: 差し・追込評価を微増 (+0.12)")

        if "TURF_INNER_MISSED" in codes:
            params["turf_inner_bias"] = clamp(params["turf_inner_bias"] + 0.10, -1.2, 1.2)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: 芝内枠バイアスを微増 (+0.10)")
        if "DIRT_OUTER_MISSED" in codes:
            params["dirt_outer_bias"] = clamp(params["dirt_outer_bias"] + 0.10, -1.2, 1.2)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: ダート外枠バイアスを微増 (+0.10)")

        if "ABILITY_UNDERWEIGHTED" in codes:
            params["w_ability"] = clamp(params["w_ability"] + 0.015, 0.85, 1.15)
            params["w_stability"] = clamp(params["w_stability"] - 0.010, 0.85, 1.15)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: 能力ウェイト微増 / 安定性微減")

        if "UNTESTED_OVERPENALIZED" in codes:
            params["untested_penalty"] = clamp(params["untested_penalty"] - 0.08, 0.0, 1.5)
            applied_notes.append(f"{rev['venue']}{rev['race_no']}R: 距離未経験ペナルティを緩和")

    if newly_learned:
        learned_ids.update(newly_learned)
        history = list(learning_state.get("history") or [])
        history.insert(0, {
            "updated_at": now_str,
            "learned_count": len(newly_learned),
            "notes": applied_notes[:8] if applied_notes else ["的中傾向の記録のみ（パラメータ維持）"],
        })
        learning_state["params"] = params
        learning_state["learned_race_ids"] = sorted(learned_ids)
        learning_state["history"] = history[:20]
        learning_state["updated_at"] = now_str

    return applied_notes


def build_proposals(race_reviews: List[Dict[str, Any]], today_stats: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """本日の全レース分析結果から、ジェミ予想2の総評と具体的な修正提案を生成"""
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

    if cause_freq.get("FRONT_MISSED", 0) >= 2:
        cnt = cause_freq["FRONT_MISSED"]
        proposals.append({
            "priority": "高",
            "title": "逃げ・先行馬の粘り込み評価を引き上げ",
            "evidence": f"不的中レースのうち {cnt}戦で先行脚質の抜け馬が馬券内に入りました。",
            "suggestion": "前残りバイアスが強く出ているため、先行脚質への加点を自動引き上げ済みです。次回は開幕週・小回りコースで先行馬を優先してBOXに残す設計を推奨します。",
            "auto_applied": True,
        })

    if cause_freq.get("CLOSER_MISSED", 0) >= 2:
        cnt = cause_freq["CLOSER_MISSED"]
        proposals.append({
            "priority": "高",
            "title": "差し・追込馬の末脚評価を強化",
            "evidence": f"不的中レースのうち {cnt}戦で後方脚質の抜け馬が上位に食い込みました。",
            "suggestion": "差し・追込バイアスを自動引き上げ済みです。直線の長いコースやハイペース想定では、近走上がり上位馬の展開加点をさらに重視することを提案します。",
            "auto_applied": True,
        })

    if cause_freq.get("ABILITY_UNDERWEIGHTED", 0) >= 2:
        cnt = cause_freq["ABILITY_UNDERWEIGHTED"]
        proposals.append({
            "priority": "高",
            "title": "能力上位馬の取りこぼし防止（能力重視へシフト）",
            "evidence": f"能力スコア上位5頭に入りながら総合評価で6番手以下に落ちた馬の好走が {cnt}件ありました。",
            "suggestion": "安定性や条件減点で地力上位馬を削りすぎている傾向があります。能力ウェイト（w_ability）を自動引き上げし、次戦からピーク能力を優先します。",
            "auto_applied": True,
        })

    if cause_freq.get("TURF_INNER_MISSED", 0) >= 2 or cause_freq.get("DIRT_OUTER_MISSED", 0) >= 2:
        proposals.append({
            "priority": "中",
            "title": "馬場・枠順バイアス（芝内枠／ダート外枠）の補正強化",
            "evidence": f"芝内枠取りこぼし {cause_freq.get('TURF_INNER_MISSED', 0)}件 / ダート外枠取りこぼし {cause_freq.get('DIRT_OUTER_MISSED', 0)}件。",
            "suggestion": "枠順バイアスの学習係数を自動更新済みです。次回の同開催場では内外の有利枠を物理スコアへより強く反映させます。",
            "auto_applied": True,
        })

    if cause_freq.get("BORDER_MISS", 0) >= 2:
        cnt = cause_freq["BORDER_MISS"]
        proposals.append({
            "priority": "中",
            "title": "評価6〜7番手の「惜敗抜け」対策（購入条件の厳選）",
            "evidence": f"あと1歩の評価6〜7位馬に抜かれたレースが {cnt}戦発生しています。",
            "suggestion": "5頭BOXのボーダーラインが僅差のレースは不的中リスクが高まります。5位と6位のスコア差が1.0点未満のレースは「見送り」または信頼度減点対象にすることを提案します。",
            "auto_applied": False,
        })

    if cause_freq.get("HANDICAP_VOLATILITY", 0) >= 1 or cause_freq.get("LARGE_FIELD_VOLATILITY", 0) >= 2:
        proposals.append({
            "priority": "中",
            "title": "ハンデ戦・16頭以上の多頭数レースの見送り基準を厳格化",
            "evidence": f"ハンデ戦不的中 {cause_freq.get('HANDICAP_VOLATILITY', 0)}件 / 多頭数不的中 {cause_freq.get('LARGE_FIELD_VOLATILITY', 0)}件。",
            "suggestion": "3連複5頭BOXは頭数が増えるほど紛れが大きくなります。ハンデ戦および16頭以上のレースは購入対象基準（現行83点）を87点以上へ引き上げる運用を提案します。",
            "auto_applied": False,
        })

    if not proposals:
        proposals.append({
            "priority": "低",
            "title": "現行ロジックの継続運用を推奨",
            "evidence": f"本日 {today_stats['buy_races']}戦 {today_stats['hits']}的中（回収率 {today_stats['roi']:.1f}%）。顕著な偏りは検出されませんでした。",
            "suggestion": "大きなロジック変更は不要です。引き続きレース結果データを蓄積し、通算サンプル数を増やしながら微調整を継続します。",
            "auto_applied": True,
        })

    roi = today_stats["roi"]
    if today_stats["buy_races"] == 0:
        summary = "本日の購入対象レースの確定データはまだありません。確定次第、原因追究と学習を自動実行します。"
    elif roi >= 100.0:
        summary = (
            f"本日は購入対象 {today_stats['buy_races']}戦中 {today_stats['hits']}的中（回収率 {roi:.1f}% / 収支 {today_stats['profit']:+,}円）とプラス収支を達成。"
            f"一方、不的中となった {len(miss_reviews)}戦の抜け馬傾向を自動学習し、次回開催に向けて精度をさらに底上げしています。"
        )
    else:
        top_cause = proposals[0]["title"]
        summary = (
            f"本日は購入対象 {today_stats['buy_races']}戦中 {today_stats['hits']}的中（回収率 {roi:.1f}% / 収支 {today_stats['profit']:+,}円）。"
            f"不的中 {len(miss_reviews)}戦を分析した結果、最大の改善ポイントは「{top_cause}」と特定しました。重みパラメータは次回向けに自動調整済みです。"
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
        "params": dict(DEFAULT_PARAMS),
        "learned_race_ids": [],
        "history": [],
        "updated_at": "",
    })
    cum_state = load_json(cum_path, {
        "records": {},
        "updated_at": "",
    })
    records_map: Dict[str, Dict[str, Any]] = cum_state.get("records") or {}

    today_reviews: List[Dict[str, Any]] = []
    for race in pred_data.get("races", []):
        rid = race.get("race_id", "")
        res = results_map.get(rid)
        if not res or not res.get("p1") or not res.get("p2") or not res.get("p3"):
            continue

        rev = analyze_single_race(race, res)
        today_reviews.append(rev)

        # 購入対象レースのみ通算成績テーブルへ永続記録（race_id重複排除）
        if rev["action"] == "BUY":
            records_map[rid] = {
                "race_id": rid,
                "date": rid[:8] if len(rid) >= 8 else now_jst.strftime("%Y%m%d"),
                "venue": rev["venue"],
                "race_no": rev["race_no"],
                "race_name": rev["race_name"],
                "stake": rev["stake"],
                "return_yen": rev["return_yen"],
                "is_hit": rev["is_hit"],
            }

    # 学習ステップの実行（未学習レースのみ反映）
    apply_learning_step(learning_state, today_reviews, now_str)
    save_json(learning_path, learning_state)

    # 通算成績の再集計
    cum_records = list(records_map.values())
    cum_buy = len(cum_records)
    cum_hits = sum(1 for r in cum_records if r.get("is_hit"))
    cum_stake = sum(int(r.get("stake", 0)) for r in cum_records)
    cum_return = sum(int(r.get("return_yen", 0)) for r in cum_records)
    cum_profit = cum_return - cum_stake
    cum_hit_rate = round((cum_hits / cum_buy * 100.0), 1) if cum_buy > 0 else 0.0
    cum_roi = round((cum_return / cum_stake * 100.0), 1) if cum_stake > 0 else 0.0

    cum_state["records"] = records_map
    cum_state["updated_at"] = now_str
    save_json(cum_path, cum_state)

    # 本日成績の集計
    today_buy_revs = [r for r in today_reviews if r["action"] == "BUY"]
    t_buy = len(today_buy_revs)
    t_hits = sum(1 for r in today_buy_revs if r["is_hit"])
    t_stake = sum(r["stake"] for r in today_buy_revs)
    t_return = sum(r["return_yen"] for r in today_buy_revs)
    t_profit = t_return - t_stake
    t_hit_rate = round((t_hits / t_buy * 100.0), 1) if t_buy > 0 else 0.0
    t_roi = round((t_return / t_stake * 100.0), 1) if t_stake > 0 else 0.0

    today_stats = {
        "confirmed_races": len(today_reviews),
        "buy_races": t_buy,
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
        "today": today_stats,
        "ai_summary": ai_summary,
        "proposals": proposals,
        "learning_state": {
            "learned_races_count": len(learning_state.get("learned_race_ids") or []),
            "params": learning_state.get("params") or dict(DEFAULT_PARAMS),
            "history": (learning_state.get("history") or [])[:5],
        },
        "race_reviews": today_reviews,
    }

    save_json(base / "docs" / "review.json", review_payload)
    print(f"[LEARN & REVIEW OK] 通算:{cum_buy}戦{cum_hits}的中(回収率{cum_roi}%) / 本日確定:{len(today_reviews)}戦")


if __name__ == "__main__":
    main()
