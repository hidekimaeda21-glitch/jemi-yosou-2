import csv
import datetime
import json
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

CSV_FIELDNAMES = [
    "race_date", "race_id", "race_name", "venue", "race_no", "start_time",
    "surface", "distance", "going", "field_size", "is_handicap", "is_international",
    "gate", "number", "horse_name", "sex_age", "jockey", "trainer", "horse_weight",
    "weight", "running_style", "recent_runs", "ability_raw", "stability_raw",
    "physics_raw", "scenario_raw", "tetsuo_protected", "overseas_missing_gap",
    "early_1111_count", "distance_untested", "adjustment",
    "win_odds", "popularity", "prev_class_diff", "last3f_rank",
]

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


def load_existing_races_by_date(races_csv: Path) -> Dict[str, List[Dict[str, Any]]]:
    """既存の races_input.csv を開催日（YYYYMMDD）単位で読み込む"""
    by_date: Dict[str, List[Dict[str, Any]]] = {}
    if not races_csv.exists():
        return by_date
    try:
        with races_csv.open("r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                d_str = (row.get("race_date") or "").strip()
                if re.fullmatch(r"\d{8}", d_str):
                    normalized = {k: row.get(k, "") for k in CSV_FIELDNAMES}
                    by_date.setdefault(d_str, []).append(normalized)
    except Exception:
        return {}
    return by_date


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


def parse_class_level(text: str, icon_classes: Optional[List[str]] = None) -> Optional[float]:
    """レース名・RaceData02・Icon_GradeTypeから客観クラス水準（0.0〜7.0）を判定"""
    icons = icon_classes or []
    t = str(text or "")
    if "Icon_GradeType1" in icons:
        return 7.0
    if "Icon_GradeType2" in icons:
        return 6.0
    if "Icon_GradeType3" in icons:
        return 5.0
    # テキスト判定は III → II → I の順かつ英字境界で照合（JpnII/JpnIII の GI 誤判定を防止）
    if re.search(r"(?<![A-Za-z])(?:G|Jpn)(?:III|3|Ⅲ)(?![A-Za-z0-9I])", t):
        return 5.0
    if re.search(r"(?<![A-Za-z])(?:G|Jpn)(?:II|2|Ⅱ)(?![A-Za-z0-9I])", t):
        return 6.0
    if re.search(r"(?<![A-Za-z])(?:G|Jpn)(?:I|1|Ⅰ)(?![A-Za-z0-9I])", t):
        return 7.0
    if "Icon_GradeType15" in icons or "(L)" in t or "リステッド" in t:
        return 4.3
    if "Icon_GradeType5" in icons or "オープン" in t or re.search(r"(?<![A-Za-z])OP(?![A-Za-z])", t):
        return 4.0
    if "Icon_GradeType16" in icons or "3勝" in t or "３勝" in t or "1600万" in t:
        return 3.0
    if "Icon_GradeType17" in icons or "2勝" in t or "２勝" in t or "1000万" in t:
        return 2.0
    if "Icon_GradeType18" in icons or "1勝" in t or "１勝" in t or "500万" in t:
        return 1.0
    if "未勝利" in t or "新馬" in t:
        return 0.0
    return None


def baseline_last3f_sec(surface: str, dist: int, going: str) -> float:
    """馬場・距離帯・馬場状態ごとのJRA標準上がり3Fタイム（秒）"""
    if surface == "turf":
        base = 34.4 if dist <= 1200 else (34.7 if dist <= 1600 else (35.1 if dist <= 2000 else 35.5))
    else:
        base = 36.8 if dist <= 1200 else (37.4 if dist <= 1600 else (38.2 if dist <= 2000 else 38.8))
    going_add = {"良": 0.0, "稍": 0.2, "稍重": 0.2, "重": 0.5, "不": 0.8, "不良": 0.8}.get(going, 0.0)
    return base + going_add


def _fetch_jra_leading_table(path: str, init_cname: str, max_pages: int = 8) -> Dict[str, Dict[str, Any]]:
    """JRA公式リーディング表から {氏名: {runs, win_rate, place_rate}} を安全取得"""
    out: Dict[str, Dict[str, Any]] = {}
    cname: Optional[str] = init_cname
    seen_c: Set[str] = set()
    for _ in range(max_pages):
        if not cname or cname in seen_c:
            break
        seen_c.add(cname)
        try:
            r = requests.post(
                f"https://www.jra.go.jp{path}",
                data={"cname": cname},
                headers=HEADERS,
                timeout=10,
            )
            if r.status_code != 200:
                break
            html = r.content.decode("cp932", errors="replace")
            soup = BeautifulSoup(html, "html.parser")
            for tr in soup.select("table tr")[1:]:
                tds = [td.get_text(" ", strip=True) for td in tr.select("th, td")]
                if len(tds) < 13:
                    continue
                name = tds[1]
                try:
                    runs = int(tds[9].replace(",", ""))
                    win_rate = float(tds[10])
                    place_rate = float(tds[12])
                except ValueError:
                    continue
                out[name] = {
                    "runs": runs,
                    "win_rate": round(win_rate, 3),
                    "place_rate": round(place_rate, 3),
                }
            next_c = None
            for a in soup.select("a[onclick*='doAction']"):
                if "次の" in a.get_text():
                    m = re.search(r"doAction\(\s*'[^']+'\s*,\s*'([^']+)'\s*\)", a.get("onclick", ""))
                    if m:
                        next_c = m.group(1)
                        break
            cname = next_c
            time.sleep(0.15)
        except Exception:
            break
    return out


def load_or_refresh_jra_stats(base: Path, now_jst: datetime.datetime) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """JRA公式の騎手・調教師複勝率キャッシュを読み込み、日次で安全更新（失敗時は既存キャッシュまたは空を返却）"""
    cache_path = base / "data" / "jockey_trainer_stats.json"
    today_str = now_jst.strftime("%Y%m%d")
    cached: Dict[str, Any] = {}
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cached = loaded
        except Exception:
            cached = {}

    if (
        cached.get("updated_date") == today_str
        and isinstance(cached.get("jockeys"), dict)
        and isinstance(cached.get("trainers"), dict)
        and len(cached["jockeys"]) >= 20
        and len(cached["trainers"]) >= 20
    ):
        return {"jockeys": cached["jockeys"], "trainers": cached["trainers"]}

    jockeys = _fetch_jra_leading_table("/JRADB/accessK.html", "pt01kld00999999993101/48", max_pages=8)
    trainers = _fetch_jra_leading_table("/JRADB/accessC.html", "pt02cld00999999993101/8B", max_pages=10)

    if len(jockeys) >= 20 and len(trainers) >= 20:
        payload = {
            "updated_date": today_str,
            "updated_at": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
            "source": "JRA公式リーディング（補助用・低ウェイト）",
            "jockeys": jockeys,
            "trainers": trainers,
        }
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        print(f"[JRA STATS OK] 騎手:{len(jockeys)}名 / 調教師:{len(trainers)}名を更新")
        return {"jockeys": jockeys, "trainers": trainers}

    # 取得失敗時は既存キャッシュを安全再利用（未存在なら空）
    fallback_j = cached.get("jockeys") if isinstance(cached.get("jockeys"), dict) else {}
    fallback_t = cached.get("trainers") if isinstance(cached.get("trainers"), dict) else {}
    return {"jockeys": fallback_j, "trainers": fallback_t}


_FW_ASCII_TRANS = str.maketrans(
    "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ．・",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ..",
)


def build_jra_name_index(raw_dict: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for full_name, st in (raw_dict or {}).items():
        if not isinstance(st, dict):
            continue
        raw_str = str(full_name)
        is_annotated = "注釈" in raw_str
        base_name = re.sub(r"\s*[（(]注釈[)）]\s*$", "", raw_str).strip()
        base_norm = base_name.translate(_FW_ASCII_TRANS)
        clean = re.sub(r"\s+", "", base_norm)
        clean_nodot = clean.replace(".", "")
        no_init = re.sub(r"^[A-Za-z]+\.", "", clean)
        parts = base_norm.split()
        surname = parts[0] if parts else clean
        abbrev_last = (parts[0] + parts[-1][-1]) if len(parts) >= 2 and parts[-1] else ""
        entries.append({
            "clean": clean,
            "clean_nodot": clean_nodot,
            "no_init": no_init,
            "surname": surname,
            "abbrev_last": abbrev_last,
            "is_annotated": is_annotated,
            "st": st,
        })
    return entries


def lookup_jra_place_rate(
    short_name: str,
    index: List[Dict[str, Any]],
    strip_stable: bool = False,
    min_runs: int = 20,
) -> Optional[float]:
    """netkeiba略称（例: 岩田望 / 鮫島駿 / モレイラ / Ｍデムーロ / 栗東杉山晴）をJRA公式リーディングと安全照合し複勝率を返す"""
    if not index:
        return None
    s = re.sub(r"\s+", "", str(short_name or ""))
    if strip_stable:
        s = re.sub(r"^(美浦|栗東|地方|海外)", "", s)
    if not s or s in ("—", "未定"):
        return None
    s_norm = s.translate(_FW_ASCII_TRANS)
    s_nodot = s_norm.replace(".", "")
    s_no_init = re.sub(r"^[A-Z]+\.?", "", s_norm)

    matched_st: Optional[Dict[str, Any]] = None
    # 1. 完全一致 / ドット除去完全一致 / イニシャル除去一致（モレイラ・ルメール・Ｍデムーロ等）
    exact_matches = [
        e for e in index
        if s_norm == e["clean"]
        or s_nodot == e["clean_nodot"]
        or s_norm == e["no_init"]
        or (s_no_init and len(s_no_init) >= 3 and s_no_init == e["no_init"])
    ]
    if len(exact_matches) == 1:
        matched_st = exact_matches[0]["st"]
    elif len(exact_matches) > 1:
        # 同名衝突時はイニシャル付き完全一致またはJRA通年所属を優先
        strict = [e for e in exact_matches if s_norm == e["clean"] or s_nodot == e["clean_nodot"]]
        if len(strict) == 1:
            matched_st = strict[0]["st"]
        else:
            regulars = [e for e in exact_matches if not e["is_annotated"]]
            if len(regulars) == 1:
                matched_st = regulars[0]["st"]

    # 2. 前方一致（岩田望・横山武・Ｃ．ルメ・Ｍ．デム等）
    if matched_st is None:
        prefix_matches = [
            e for e in index
            if e["clean"].startswith(s_norm) or e["clean_nodot"].startswith(s_nodot)
        ]
        if len(prefix_matches) == 1:
            matched_st = prefix_matches[0]["st"]

    # 3. netkeiba略称（姓＋名末尾1字：鮫島駿←鮫島克駿、角田和←角田大和、手塚久←手塚貴久 等）
    if matched_st is None and len(s_norm) >= 3:
        abbrev_matches = [e for e in index if e["abbrev_last"] and e["abbrev_last"] == s_norm]
        if len(abbrev_matches) == 1:
            matched_st = abbrev_matches[0]["st"]

    # 4. 姓一致（川田・石川 等。同姓に短期/地方の注釈騎手が混ざる場合はJRA通年所属を優先）
    if matched_st is None:
        surname_matches = [e for e in index if e["surname"] == s_norm]
        if len(surname_matches) == 1:
            matched_st = surname_matches[0]["st"]
        elif len(surname_matches) > 1:
            regulars = [e for e in surname_matches if not e["is_annotated"]]
            if len(regulars) == 1:
                matched_st = regulars[0]["st"]

    if matched_st and int(matched_st.get("runs") or 0) >= min_runs:
        try:
            return float(matched_st["place_rate"])
        except (KeyError, TypeError, ValueError):
            return None
    return None


def summarize_past_runs(
    past_runs: List[Dict[str, Any]],
    corner_positions: List[int],
    race_date: datetime.datetime,
    target_surface: str,
    target_dist: int,
    current_class: Optional[float] = None,
) -> Dict[str, Any]:
    finishes: List[int] = []
    gaps: List[float] = []
    early_1111_count = 0
    same_dist_ok = False
    overseas_missing_gap = False
    days_since_last: Optional[int] = None
    recent_labels: List[str] = []
    l3f_advs: List[float] = []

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

        # 直近3走の同馬場・上がり3F基準短縮幅（大敗時の後方上がり最速は過大評価防止のため0.4掛け）
        if idx < 3 and dist_val > 0 and run_surface == target_surface:
            l3f = run.get("last3f")
            if isinstance(l3f, (int, float)) and 30.0 <= float(l3f) <= 46.0:
                run_going = str(run.get("going") or "良")
                adv = max(-1.5, min(1.5, baseline_last3f_sec(run_surface, dist_val, run_going) - float(l3f)))
                if rk >= 10 and adv > 0:
                    adv *= 0.4
                l3f_advs.append(adv)

        pass_str = str(run.get("passStr", "")).strip()
        if pass_str:
            parts = [int(x) for x in pass_str.split("-")]
            if parts and all(p == 1 for p in parts):
                early_1111_count += 1

        if bool(run.get("hasMargin", False)):
            gaps.append(float(run.get("margin", 0.0)))
        elif bool(run.get("isOverseas", False)):
            overseas_missing_gap = True

    # 前走クラス水準（格上戦経験・降級を評価、勝ち上がり昇級馬は減点せず非勝利格上挑戦のみ減点）
    class_bonus = 0.0
    prev_class_diff: Optional[float] = None
    if current_class is not None and past_runs:
        r0 = past_runs[0]
        c0 = r0.get("classLevel")
        rk0 = int(r0.get("rank", 9) or 9)
        if isinstance(c0, (int, float)):
            diff = round(float(c0) - float(current_class), 2)
            prev_class_diff = diff
            if diff >= 0.8:
                class_bonus = min(1.4, 0.65 * min(2.0, diff) + (0.25 if 0 < rk0 <= 5 else 0.0))
            elif diff <= -0.8:
                class_bonus = 0.2 if rk0 == 1 else max(-1.4, -0.7 * min(2.0, abs(diff)))
        if class_bonus == 0.0:
            hi_board = any(
                isinstance(x.get("classLevel"), (int, float))
                and float(x["classLevel"]) >= float(current_class) + 0.8
                and 0 < int(x.get("rank", 99) or 99) <= 5
                for x in past_runs[1:3]
            )
            if hi_board:
                class_bonus = 0.45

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
        "class_bonus": round(class_bonus, 3),
        "prev_class_diff": prev_class_diff,
        "last3f_adv": round(sum(l3f_advs) / len(l3f_advs), 3) if l3f_advs else None,
    }


def compute_ver21_raw_scores(
    past: Dict[str, Any],
    gate: int,
    field_size: int,
    surface: str,
    weight: float,
    pace_type: str,
    last3f_pct: float = 0.0,
    jockey_place_rate: Optional[float] = None,
    trainer_place_rate: Optional[float] = None,
) -> Tuple[float, float, float, float]:
    finishes = past["finishes"]
    gaps = past["gaps"]

    if finishes:
        top3_rate = sum(1 for f in finishes if f <= 3) / len(finishes)
        win_rate = sum(1 for f in finishes if f == 1) / len(finishes)
        avg_gap = sum(gaps) / len(gaps) if gaps else 0.7
        gap_bonus = max(-4.0, min(5.0, (0.6 - avg_gap) * 5.0))
        ability_base = 30.5 + top3_rate * 4.5 + win_rate * 2.5 + gap_bonus
    else:
        ability_base = 31.0
    ability_base = max(24.0, min(38.5, ability_base))

    # Ver.3.3 分散維持型ブレンド：着順・着差を0.90倍に整え、クラス水準・上がり3F順位・騎手/厩舎(低ウェイト補助)を加味
    ab_centered = 31.5 + (ability_base - 31.5) * 0.90
    class_add = float(past.get("class_bonus", 0.0) or 0.0) * 0.70
    l3f_add = max(-1.0, min(1.0, float(last3f_pct or 0.0))) * 0.50
    jockey_add = (
        max(-0.4, min(0.5, (float(jockey_place_rate) - 0.23) * 1.5))
        if jockey_place_rate is not None
        else 0.0
    )
    trainer_add = (
        max(-0.3, min(0.4, (float(trainer_place_rate) - 0.22) * 1.2))
        if trainer_place_rate is not None
        else 0.0
    )
    ability = round(max(24.0, min(38.5, ab_centered + class_add + l3f_add + jockey_add + trainer_add)), 1)

    if finishes:
        board_rate = sum(1 for f in finishes if f <= 5) / len(finishes)
        big_loss = sum(1 for f in finishes if f >= 10)
        stability = 16.0 + board_rate * 7.5 - big_loss * 1.2
    else:
        stability = 17.5
    stability = round(max(12.0, min(24.0, stability)), 1)

    # 初距離の固定+1.8格差を撤廃しニュートラル基準17.0へ統一
    physics = 17.0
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


def parse_jra_win_odds_json(payload: Any) -> Dict[int, Tuple[float, int]]:
    """netkeiba公式オッズAPI(type=1)のJSONから {馬番: (単勝オッズ, 人気)} を安全に抽出"""
    if not isinstance(payload, dict) or payload.get("status") != "result":
        return {}
    data = payload.get("data")
    if not isinstance(data, dict):
        return {}
    odds_root = data.get("odds")
    if not isinstance(odds_root, dict):
        return {}
    win_map = odds_root.get("1")
    if not isinstance(win_map, dict):
        return {}

    parsed: Dict[int, Tuple[float, int]] = {}
    for raw_k, raw_v in win_map.items():
        try:
            umaban = int(str(raw_k).strip())
        except (TypeError, ValueError):
            continue
        if not (1 <= umaban <= 18) or not isinstance(raw_v, list) or not raw_v:
            continue
        try:
            odds_val = float(str(raw_v[0]).replace(",", "").strip())
        except (TypeError, ValueError):
            continue
        if odds_val < 1.0:
            continue
        pop_val = 0
        if len(raw_v) >= 3:
            try:
                pop_val = int(str(raw_v[2]).strip())
            except (TypeError, ValueError):
                pop_val = 0
        parsed[umaban] = (round(odds_val, 1), pop_val)
    return parsed


def parse_jra_trio_odds_json(payload: Any) -> Dict[str, float]:
    """netkeiba公式オッズAPI(type=7: 3連複)のJSONから {'a-b-c': オッズ} を安全に抽出"""
    if not isinstance(payload, dict) or payload.get("status") != "result":
        return {}
    data = payload.get("data")
    if not isinstance(data, dict):
        return {}
    odds_root = data.get("odds")
    if not isinstance(odds_root, dict):
        return {}
    trio_map = odds_root.get("7")
    if not isinstance(trio_map, dict):
        return {}

    parsed: Dict[str, float] = {}
    for raw_k, raw_v in trio_map.items():
        k_str = str(raw_k).strip()
        nums: List[int] = []
        if re.fullmatch(r"\d{6}", k_str):
            nums = [int(k_str[0:2]), int(k_str[2:4]), int(k_str[4:6])]
        else:
            parts = re.findall(r"\d+", k_str)
            if len(parts) == 3:
                nums = [int(p) for p in parts]
        if len(nums) != 3 or len(set(nums)) != 3 or not all(1 <= n <= 18 for n in nums):
            continue
        if not isinstance(raw_v, list) or not raw_v:
            continue
        try:
            odds_val = float(str(raw_v[0]).replace(",", "").strip())
        except (TypeError, ValueError):
            continue
        if odds_val < 1.0:
            continue
        key = "-".join(str(n) for n in sorted(nums))
        parsed[key] = round(odds_val, 1)
    return parsed


def fetch_race_odds(race_id: str) -> Tuple[Dict[int, Tuple[float, int]], Dict[str, float]]:
    """
    発走前の単勝オッズ(type=1)・3連複オッズ(type=7)をベストエフォートで取得。
    前日予想（未発売）や通信失敗時は例外を出さず空辞書を返す。
    ※取得したオッズは能力評価・印には一切使用せず、BUY/SKIPのトリガミ回避フィルタ専用。
    """
    win_odds: Dict[int, Tuple[float, int]] = {}
    trio_odds: Dict[str, float] = {}

    base_api = "https://race.netkeiba.com/api/api_get_jra_odds.html"
    api_headers = dict(HEADERS)
    api_headers["Referer"] = f"https://race.netkeiba.com/odds/index.html?race_id={race_id}"

    try:
        res1 = requests.get(
            f"{base_api}?race_id={race_id}&type=1&action=init&compress=0",
            headers=api_headers,
            timeout=8,
        )
        if res1.status_code == 200:
            win_odds = parse_jra_win_odds_json(res1.json())
    except Exception:
        return {}, {}

    # 単勝オッズが発売済みの場合のみ3連複オッズ(type=7)も取得
    if win_odds:
        try:
            res7 = requests.get(
                f"{base_api}?race_id={race_id}&type=7&action=init&compress=0",
                headers=api_headers,
                timeout=8,
            )
            if res7.status_code == 200:
                trio_odds = parse_jra_trio_odds_json(res7.json())
        except Exception:
            trio_odds = {}

    return win_odds, trio_odds


def scrape_shutuba_race(
    race_id: str,
    date_str: str,
    race_date: datetime.datetime,
    odds_cache_out: Optional[Dict[str, Dict[str, float]]] = None,
    jockey_index: Optional[List[Dict[str, Any]]] = None,
    trainer_index: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], str]:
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

    r_grade_icons = [
        c for sp in soup.select(".RaceName span, .RaceList_Item02 span")
        for c in (sp.get("class") or [])
        if "GradeType" in c
    ]
    current_class = parse_class_level(f"{race_name} {data02_txt}", r_grade_icons)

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
        if current_class is None:
            p_d02 = soup_past.select_one(".RaceData02")
            p_icons = [
                c for sp in soup_past.select(".RaceName span, .RaceList_Item02 span")
                for c in (sp.get("class") or [])
                if "GradeType" in c
            ]
            current_class = parse_class_level(
                f"{race_name} {p_d02.get_text(' ', strip=True) if p_d02 else ''}",
                p_icons,
            )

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

                d2_el = p_td.select_one(".Data02")
                d2_txt = d2_el.get_text(" ", strip=True) if d2_el else ""
                d2_icons = [
                    c for sp in (d2_el.select("span") if d2_el else [])
                    for c in (sp.get("class") or [])
                    if "GradeType" in c
                ]
                run_class_level = parse_class_level(d2_txt, d2_icons)

                d5_el = p_td.select_one(".Data05")
                d5_txt = d5_el.get_text(" ", strip=True) if d5_el else p_txt
                run_going = "不良" if "不" in d5_txt else ("重" if "重" in d5_txt else ("稍" if "稍" in d5_txt else "良"))

                m_dist = re.search(r"(芝|ダ|障)\s*(\d{3,4})", p_txt)
                is_dirt_run = (m_dist.group(1) == "ダ") if m_dist else ("ダ" in p_txt)
                dist_val = int(m_dist.group(2)) if m_dist else 0

                d6_el = p_td.select_one(".Data06")
                d6_txt = d6_el.get_text(" ", strip=True) if d6_el else ""
                m_3f = re.search(r"\((\d{2}\.\d)\)", d6_txt)
                last3f_val = float(m_3f.group(1)) if m_3f else None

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
                    "going": run_going,
                    "classLevel": run_class_level,
                    "last3f": last3f_val,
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
            current_class=current_class,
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

    # メンバー内の上がり3F相対順位を算出（データあり3頭以上の場合のみ反映、欠損馬は0.0）
    l3f_ranked = [
        (h["past"]["last3f_adv"], h["number"])
        for h in temp_horses
        if h["past"].get("last3f_adv") is not None
    ]
    l3f_ranked.sort(key=lambda x: x[0], reverse=True)
    l3f_rank_map: Dict[int, int] = {}
    l3f_pct_map: Dict[int, float] = {}
    n_3f = len(l3f_ranked)
    if n_3f >= 3:
        for rk_idx, (_, num) in enumerate(l3f_ranked, 1):
            l3f_rank_map[num] = rk_idx
            l3f_pct_map[num] = 1.0 - 2.0 * ((rk_idx - 1) / float(n_3f - 1))

    field_size = len(temp_horses)
    escapers = sum(1 for h in temp_horses if h["past"]["style"] == "逃")
    fronts = sum(1 for h in temp_horses if h["past"]["style"] == "先")
    pressure = escapers * 1.5 + fronts * 0.6
    pace_type = "HIGH" if pressure >= 6.5 else ("SLOW" if pressure <= 3.5 else "AVG")

    # 発走前オッズ（トリガミ回避フィルタ専用・未発売やエラー時は空のまま安全継続）
    win_odds_map, trio_odds_map = fetch_race_odds(race_id)
    if trio_odds_map and odds_cache_out is not None:
        odds_cache_out[race_id] = trio_odds_map

    records: List[Dict[str, Any]] = []
    for h in temp_horses:
        past = h["past"]
        num = h["number"]
        j_pr = lookup_jra_place_rate(h["jockey"], jockey_index or [], strip_stable=False)
        t_pr = lookup_jra_place_rate(h["trainer"], trainer_index or [], strip_stable=True)
        ability, stability, physics, scenario = compute_ver21_raw_scores(
            past,
            h["gate"],
            field_size,
            surface,
            h["weight"],
            pace_type,
            last3f_pct=l3f_pct_map.get(num, 0.0),
            jockey_place_rate=j_pr,
            trainer_place_rate=t_pr,
        )
        o_info = win_odds_map.get(num)
        w_odds_str = f"{o_info[0]:.1f}" if o_info and o_info[0] >= 1.0 else ""
        pop_str = str(o_info[1]) if o_info and o_info[1] > 0 else ""
        cdiff = past.get("prev_class_diff")
        l3f_rk = l3f_rank_map.get(num)
        records.append({
            "race_date": date_str,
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
            "number": num,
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
            "win_odds": w_odds_str,
            "popularity": pop_str,
            "prev_class_diff": f"{cdiff:+.1f}" if cdiff is not None else "",
            "last3f_rank": str(l3f_rk) if l3f_rk is not None else "",
        })

    odds_tag = f" / オッズ:{len(win_odds_map)}頭(3連複{len(trio_odds_map)}組)" if win_odds_map else " / オッズ未発売"
    return records, f"{venue}{race_no}R {race_name} / 過去走紐づけ:{matched_past_cnt}/{field_size}頭{odds_tag}"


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
    seen = set()
    for rid in race_ids:
        if rid in seen:
            continue
        seen.add(rid)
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
    odds_cache_out: Optional[Dict[str, Dict[str, float]]] = None,
    jockey_index: Optional[List[Dict[str, Any]]] = None,
    trainer_index: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    race_date = datetime.datetime.strptime(date_str, "%Y%m%d")
    all_records: List[Dict[str, Any]] = []
    fetched_race_ids: List[str] = []

    for rid in race_ids:
        recs, detail = scrape_shutuba_race(
            rid,
            date_str,
            race_date,
            odds_cache_out=odds_cache_out,
            jockey_index=jockey_index,
            trainer_index=trainer_index,
        )
        if recs:
            all_records.extend(recs)
            fetched_race_ids.append(rid)
            print(f"[OK] {date_str} {rid}: {len(recs)}頭を取得 ({detail})")
        else:
            print(f"[SKIP] {date_str} {rid}: 取得スキップ ({detail})")
        time.sleep(0.40)

    if require_majority and race_ids:
        min_required = min(len(race_ids), max(4, (len(race_ids) + 1) // 2))
        if len(fetched_race_ids) < min_required:
            print(f"[WAIT] {date_str}: 確定レース {len(fetched_race_ids)}/{len(race_ids)}件（基準{min_required}件未満のため枠順確定待ち）")
            return [], []

    return all_records, fetched_race_ids


def sync_odds_cache(
    base: Path,
    active_race_ids: List[str],
    new_trio_odds: Optional[Dict[str, Dict[str, float]]] = None,
) -> None:
    """現在保持中の対象レース分について3連複オッズキャッシュを更新・保護"""
    cache_path = base / "data" / "odds_cache.json"
    existing_trio: Dict[str, Dict[str, float]] = {}
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("trio_odds"), dict):
                existing_trio = loaded["trio_odds"]
        except Exception:
            existing_trio = {}

    active_set = set(active_race_ids)
    merged: Dict[str, Dict[str, float]] = {
        rid: val for rid, val in existing_trio.items()
        if rid in active_set and isinstance(val, dict) and val
    }
    if new_trio_odds:
        for rid, val in new_trio_odds.items():
            if rid in active_set and isinstance(val, dict) and val:
                merged[rid] = val

    if merged or cache_path.exists():
        payload = {
            "updated_at": datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            "trio_odds": merged,
        }
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_outputs(
    base: Path,
    active_dates: List[str],
    all_records: List[Dict[str, Any]],
    trio_odds_by_race: Optional[Dict[str, Dict[str, float]]] = None,
) -> None:
    races_csv = base / "data" / "races_input.csv"
    with races_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for rec in all_records:
            writer.writerow({k: rec.get(k, "") for k in CSV_FIELDNAMES})

    ordered_race_ids: List[str] = []
    seen = set()
    for rec in all_records:
        rid = str(rec.get("race_id") or "").strip()
        if rid and rid not in seen:
            seen.add(rid)
            ordered_race_ids.append(rid)

    sync_results_input_csv(base / "data" / "results_input.csv", ordered_race_ids)
    sync_odds_cache(base, ordered_race_ids, trio_odds_by_race)

    active_date_file = base / "data" / "active_date.txt"
    latest_date = sorted(set(active_dates))[-1]
    active_date_file.write_text(f"{latest_date}\n", encoding="utf-8")
    print(f"[DONE] 開催日 {sorted(set(active_dates))}: 合計 {len(ordered_race_ids)}レース / {len(all_records)}頭を出力しました。")


def main() -> None:
    base = Path(__file__).resolve().parent.parent
    now_jst = datetime.datetime.now(JST)
    today_str = now_jst.strftime("%Y%m%d")
    races_csv = base / "data" / "races_input.csv"
    trio_odds_collected: Dict[str, Dict[str, float]] = {}

    # 補助用JRA公式リーディング（騎手・調教師の複勝率）を日次キャッシュから安全読み込み
    jra_stats = load_or_refresh_jra_stats(base, now_jst)
    jockey_index = build_jra_name_index(jra_stats.get("jockeys") or {})
    trainer_index = build_jra_name_index(jra_stats.get("trainers") or {})

    # 1. target_races.txt に手動レースID指定がある場合は最優先
    manual_ids = load_manual_race_ids(base / "data" / "target_races.txt")
    if manual_ids:
        env_date = os.environ.get("TARGET_DATE", "").strip()
        date_str = env_date if re.fullmatch(r"\d{8}", env_date) else today_str
        recs, _ = scrape_date_batch(
            date_str,
            manual_ids,
            require_majority=False,
            odds_cache_out=trio_odds_collected,
            jockey_index=jockey_index,
            trainer_index=trainer_index,
        )
        if recs:
            write_outputs(base, [date_str], recs, trio_odds_collected)
        else:
            print("[INFO] 手動指定レースの有効な出馬表が0件のため既存CSVを保持します。")
        return

    # 2. ワークフロー入力で TARGET_DATE が手動指定された場合（カンマ区切りで複数日指定にも対応）
    env_date_raw = os.environ.get("TARGET_DATE", "").strip()
    if env_date_raw:
        req_dates = [d.strip() for d in env_date_raw.split(",") if re.fullmatch(r"\d{8}", d.strip())]
        if req_dates:
            merged_recs: List[Dict[str, Any]] = []
            ok_dates: List[str] = []
            for d_str in sorted(set(req_dates)):
                rids = fetch_race_ids_for_date(d_str)
                if not rids:
                    print(f"[INFO] 指定日 {d_str}: 対象レースなし")
                    continue
                recs, _ = scrape_date_batch(
                    d_str,
                    rids,
                    require_majority=False,
                    odds_cache_out=trio_odds_collected,
                    jockey_index=jockey_index,
                    trainer_index=trainer_index,
                )
                if recs:
                    merged_recs.extend(recs)
                    ok_dates.append(d_str)
            if merged_recs:
                write_outputs(base, ok_dates, merged_recs, trio_odds_collected)
            else:
                print("[INFO] 指定日の有効な出馬表が0件のため既存CSVを保持します。")
            return

    # 3. 自動実行：今節の土日（3日間開催含む）の確定済み枠順をすべて同時保持する
    past_keep_dates = [(now_jst + datetime.timedelta(days=off)).strftime("%Y%m%d") for off in (-2, -1)]
    fetch_dates = [(now_jst + datetime.timedelta(days=off)).strftime("%Y%m%d") for off in (0, 1, 2)]
    all_window_dates = past_keep_dates + fetch_dates

    official_dates = fetch_official_kaisai_dates(all_window_dates)
    existing_by_date = load_existing_races_by_date(races_csv)
    print(f"[CHECK] 取得候補 {fetch_dates} / 保持候補 {past_keep_dates} / 公式開催日 {sorted(official_dates)}")

    collected_by_date: Dict[str, List[Dict[str, Any]]] = {}
    has_new_or_active_target = False

    # 3-A. 当日〜2日後の中で、枠順が確定している開催日をすべて収集（土曜＋日曜を同時取得）
    for d_str in fetch_dates:
        if official_dates and d_str not in official_dates:
            print(f"[SKIP] {d_str}: 非開催日のためスキップ")
            continue

        # 当日14時以降（レース時間帯）や、すでに取得済みの翌日分は既存データを再利用して安定・高速化
        existing_rows = existing_by_date.get(d_str) or []
        existing_race_cnt = len({r.get("race_id") for r in existing_rows if r.get("race_id")})
        if d_str == today_str and now_jst.hour >= 14 and existing_race_cnt >= 4:
            collected_by_date[d_str] = existing_rows
            has_new_or_active_target = True
            print(f"[KEEP] {d_str}: レース時間帯のため既存データ（{existing_race_cnt}R）を保護")
            continue

        rids = fetch_race_ids_for_date(d_str)
        if not rids:
            if existing_race_cnt >= 4:
                collected_by_date[d_str] = existing_rows
                has_new_or_active_target = True
            continue

        recs, _ = scrape_date_batch(
            d_str,
            rids,
            require_majority=True,
            odds_cache_out=trio_odds_collected,
            jockey_index=jockey_index,
            trainer_index=trainer_index,
        )
        if recs:
            collected_by_date[d_str] = recs
            has_new_or_active_target = True
        elif existing_race_cnt >= 4:
            collected_by_date[d_str] = existing_rows
            has_new_or_active_target = True

    # 当日〜2日後に有効な確定レースが1日もない場合（月〜木など）は既存CSV（前週末の土日）を保護
    if not has_new_or_active_target:
        print("[INFO] 枠順確定済みの次開催レースがまだないため、既存CSVを保持します。")
        return

    # 3-B. 今節の過去日（例：日曜日に見たときの土曜日分）が既存CSVにあれば一緒に保持する
    for d_str in past_keep_dates:
        if d_str in existing_by_date and len(existing_by_date[d_str]) > 0:
            if (not official_dates) or (d_str in official_dates):
                collected_by_date[d_str] = existing_by_date[d_str]
                print(f"[PRESERVE] {d_str}: 同開催週の既存出馬表を保持しました。")

    merged_records: List[Dict[str, Any]] = []
    sorted_dates = sorted(collected_by_date.keys())
    for d_str in sorted_dates:
        merged_records.extend(collected_by_date[d_str])

    write_outputs(base, sorted_dates, merged_records, trio_odds_collected)


if __name__ == "__main__":
    main()
