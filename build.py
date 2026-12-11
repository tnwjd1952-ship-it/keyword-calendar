"""키워드 뉴스 캘린더 - 행사 정리기

data/articles.json의 기사를 행사 단위로 묶고, 제목을 조립하고, 점수를 매겨
날짜별 Best 3를 docs/events.json에 저장한다.
하루 한 번은 네이버 데이터랩 검색어 트렌드로 검색량 급등을 확인해 점수를 보정한다.

AI 요약은 쓰지 않는다. 제목은 사전 단어를 조립하거나 원래 기사 제목을 잘라 쓴다.

실행: python build.py            (트렌드 확인은 하루 한 번만 자동으로)
      python build.py --no-trend (트렌드 확인 건너뛰기)
      python build.py --force-trend (오늘 이미 확인했어도 다시 확인)
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter
from urllib.parse import quote
from datetime import date, datetime, timedelta

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect import KST, load_config, load_env_file, setup_console
import precise

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ARTICLES_PATH = os.path.join(BASE_DIR, "data", "articles.json")
TRENDS_PATH = os.path.join(BASE_DIR, "data", "trends.json")
EVENTS_PATH = os.path.join(BASE_DIR, "docs", "events.json")
TREND_URL = "https://naverapihub.apigw.ntruss.com/search-trend/v1/search"

ROUND_RE = re.compile(r"(\d)\s*차")
MONTH_DAY_RE = re.compile(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일")
DAY_MARK_RE = re.compile(r"(?<![\d.])(\d{1,2})\s*일\s*(부터|까지|출시|오픈|개막|시작|진행|판매|공개|개최|공연|예매|티켓|발매|오후|오전|정오|자정)")
RANGE_RE = re.compile(r"(?<![\d.])(\d{1,2})\s*[~∼\-]\s*(\d{1,2})\s*일")


# ---------------------------------------------------------------- 공통

def read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def to_dt(stamp):
    try:
        return datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None


def contains_any(text, words):
    return any(w and w in text for w in words)


# ---------------------------------------------------------------- 단어 찾기

def find_first(title, entries):
    """사전(이름 + 다른 표기)에서 제목에 가장 먼저 나오는 항목의 이름을 돌려준다."""
    best = None
    for entry in entries:
        if contains_any(title, entry.get("skip_if", [])):
            continue  # '애플시나몬'처럼 이름이 다른 뜻으로 쓰인 경우
        for word in [entry["name"]] + entry.get("aliases", []):
            pos = title.find(word)
            if pos >= 0 and (best is None or pos < best[0]):
                best = (pos, entry["name"])
    return best[1] if best else None


def find_event_type(title, event_types):
    for et in event_types:
        if contains_any(title, et["words"]):
            return et
    return None


def find_round(title):
    m = ROUND_RE.search(title)
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------- 날짜 찾기

def resolve_day(day, base):
    """'19일'처럼 일만 있으면 기사 날짜 기준으로 가장 가까운 달로 정한다."""
    candidates = []
    for shift in (-1, 0, 1):
        y, m = base.year, base.month + shift
        if m == 0:
            y, m = y - 1, 12
        elif m == 13:
            y, m = y + 1, 1
        try:
            candidates.append(date(y, m, day))
        except ValueError:
            continue
    if not candidates:
        return None
    # 발표 기사는 보통 앞으로의 날짜를 말하므로, 기사보다 3일 넘게 과거인 날짜는 피한다
    future_bias = [c for c in candidates if (c - base).days >= -3]
    pool = future_bias or candidates
    return min(pool, key=lambda c: abs((c - base).days))


def resolve_month_day(month, day, base):
    best = None
    for y in (base.year - 1, base.year, base.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - base).days) < abs((best - base).days):
            best = d
    return best


def extract_dates(title, base):
    """제목에서 (시작일, 종료일)을 찾는다. 못 찾으면 None."""
    start = end = None
    # '내달 1일', '다음 달 5일'은 기사 날짜의 다음 달로 본다
    if re.search(r"(내달|다음\s*달|익월)", title):
        nm = date(base.year + (base.month == 12), base.month % 12 + 1, 1)
        base = nm

    for m in MONTH_DAY_RE.finditer(title):
        d = resolve_month_day(int(m.group(1)), int(m.group(2)), base)
        tail = title[m.end():m.end() + 3]
        if d is None:
            continue
        if "까지" in tail:
            end = end or d
        else:
            start = start or d

    m = RANGE_RE.search(title)
    if m:
        s, e = resolve_day(int(m.group(1)), base), resolve_day(int(m.group(2)), base)
        if s and e:
            start = start or s
            end = end or (e if e >= s else e)

    for m in DAY_MARK_RE.finditer(title):
        d = resolve_day(int(m.group(1)), base)
        if d is None:
            continue
        if m.group(2) == "까지":
            end = end or d
        else:
            start = start or d

    if "오늘" in title and start is None:
        start = base
    if "내일" in title and start is None:
        start = base + timedelta(days=1)

    if start and end and end < start:
        end = None
    return start, end


# ---------------------------------------------------------------- 행사로 묶기

def entry_of(name, entries):
    return next((e for e in entries if e["name"] == name), {}) if name else {}


def tag_article(article, cfg):
    title = article["title"]
    if contains_any(title, cfg.get("noise_words", [])):
        return None  # 주가·실적·소송 같은 행사와 상관없는 기사
    brand = find_first(title, cfg["brands"])
    ip = find_first(title, cfg["ips"])
    if not brand and not ip:
        # 공연·티켓팅은 가수 이름 사전이 없으므로, 행사 종류만 맞으면 일단 받아서 제목 유사도로 묶는다
        et0 = find_event_type(title, cfg["event_types"])
        if not et0 or et0["group"] not in cfg.get("brandless_groups", []):
            return None
    if brand == ip:
        ip = None
    # 갤럭시→삼성, 로드스터→테슬라처럼 제품 라인이면 브랜드를 채운다
    ip_brand = entry_of(ip, cfg["ips"]).get("brand")
    if ip_brand and not brand:
        brand = ip_brand
    pub = to_dt(article.get("published_at")) or to_dt(article.get("collected_at"))
    if pub is None:
        return None
    et = find_event_type(title, cfg["event_types"])
    start, end = extract_dates(title, pub.date())
    # 제목에 날짜가 없으면 수집할 때 요약문에서 뽑아 둔 날짜를 쓴다
    if not start and article.get("event_start"):
        start = date.fromisoformat(article["event_start"])
    if not end and article.get("event_end"):
        end = date.fromisoformat(article["event_end"])
    if start and end and end < start:
        end = None
    return {
        "article": article,
        "brand": brand,
        "ip": ip,
        "group": et["group"] if et else "기타",
        "label": et["label"] if et else None,
        "round": find_round(title),
        "pub": pub,
        "start": start,
        "end": end,
    }


MAX_SPAN_DAYS = 14


def _split_by_gap(key, items, gap_days):
    """기사 간격이 gap_days를 넘거나, 한 행사가 14일 넘게 이어지면 나눈다
    (스타벅스처럼 기사가 매일 나오는 브랜드가 한 덩어리로 뭉치는 것을 막는다)."""
    items.sort(key=lambda t: t["pub"])
    out, current = [], [items[0]]
    for t in items[1:]:
        too_far = (t["pub"] - current[-1]["pub"]).days > gap_days
        too_long = (t["pub"] - current[0]["pub"]).days > MAX_SPAN_DAYS
        if too_far or too_long:
            out.append((key, current))
            current = [t]
        else:
            current.append(t)
    out.append((key, current))
    return out


def _nearest_cluster(t, clusters, gap_days):
    best, best_dist = None, None
    for key, items in clusters:
        if (key[0], key[1]) != (t["brand"] or "", t["ip"] or ""):
            continue
        if t.get("need_group") and key[3] != t["need_group"]:
            continue
        if t["round"] and key[2] and t["round"] != key[2]:
            continue
        lo = items[0]["pub"] - timedelta(days=gap_days)
        hi = items[-1]["pub"] + timedelta(days=gap_days)
        if not (lo <= t["pub"] <= hi):
            continue
        # 후속 기사는 보통 이미 시작된 행사 이야기라서, 기사보다 먼저 시작한 행사를 우선한다
        started_before = items[0]["pub"] <= t["pub"]
        dist = (0 if started_before else 1,
                min(abs((t["pub"] - i["pub"]).total_seconds()) for i in items))
        if best is None or dist < best_dist:
            best, best_dist = items, dist
    return best


def cluster(tagged, gap_days):
    """같은 (브랜드, IP, 차수, 행사 묶음)이고 기사 간격이 gap_days 이내면 하나의 행사.
    행사 종류를 못 찾은 후속 기사('품절 대란…')는 같은 브랜드·IP의 가까운 행사에 붙인다."""
    groups, loose = {}, []
    for t in tagged:
        if t["group"] == "기타":
            loose.append(t)
            continue
        key = (t["brand"] or "", t["ip"] or "", t["round"] or 0, t["group"])
        groups.setdefault(key, []).append(t)

    # 차수 없이 쓴 기사('리유저블컵 오픈런')는 같은 종류의 차수 있는 행사가 있으면 그쪽에 붙인다
    with_round = {(k[0], k[1], k[3]) for k in groups if k[2]}
    for key in [k for k in groups if not k[2] and (k[0], k[1], k[3]) in with_round]:
        for t in groups.pop(key):
            t["need_group"] = key[3]
            loose.append(t)

    clusters = []
    for key, items in groups.items():
        clusters.extend(_split_by_gap(key, items, gap_days))

    # 1차: 차수 없는 같은 종류 기사 → 2차: 종류를 못 찾은 후속 기사 순서로 붙인다
    typed_loose = [t for t in loose if t.get("need_group")]
    plain_loose = [t for t in loose if not t.get("need_group")]
    for batch in (typed_loose, plain_loose):
        leftover = {}
        for t in batch:
            best = _nearest_cluster(t, clusters, gap_days)
            if best is not None:
                t["loose"] = True
                best.append(t)
                best.sort(key=lambda i: i["pub"])
            else:
                key = (t["brand"] or "", t["ip"] or "", t["round"] or 0, t.get("need_group") or "기타")
                leftover.setdefault(key, []).append(t)
            t.pop("need_group", None)
        for key, items in leftover.items():
            clusters.extend(_split_by_gap(key, items, gap_days))
    return clusters


def most_common(values):
    values = [v for v in values if v]
    return Counter(values).most_common(1)[0][0] if values else None


def event_name(brand, ip, cfg):
    """콜라보면 '스타벅스×헬로키티', 자기 제품 라인이면 '삼성 갤럭시'."""
    if brand and ip and entry_of(ip, cfg["ips"]).get("brand") == brand:
        return f"{brand} {ip}"
    return "×".join([x for x in (brand, ip) if x])


def category_of(brand, ip, cfg):
    return (entry_of(ip, cfg["ips"]).get("category")
            or entry_of(brand, cfg["brands"]).get("category")
            or "기타")


def build_event(key, items, cfg):
    brand, ip, rnd, group = key
    titles = [t["article"]["title"] for t in items]
    joined = " ".join(titles)

    label = most_common([t["label"] for t in items])
    core = [t for t in items if not t.get("loose")] or items
    starts = [t["start"] for t in core if t["start"]]
    ends = [t["end"] for t in core if t["end"]]
    first_pub = core[0]["pub"].date()
    has_date = bool(starts)
    start = most_common(starts) or first_pub
    end = most_common(ends)

    # 제목 조립
    head = event_name(brand, ip, cfg)
    if label:
        body = f"{rnd}차 {label}" if rnd else label
        title = f"[{head}] {body}"
    else:
        raw = items[-1]["article"]["title"]
        title = raw if len(raw) <= 25 else raw[:25] + "…"

    # 한정판 구분
    lim = cfg["limited_types"]
    if contains_any(joined, lim["수량한정"]):
        limited = "수량한정"
    elif contains_any(joined, lim["기간한정"]) or end:
        limited = "기간한정"
    elif contains_any(joined, lim["시즌반복"]):
        limited = "시즌반복"
    else:
        limited = "상시"

    # 대표 기사: 확산 신호가 있으면 그 기사, 아니면 가장 먼저 나온 기사
    spread_words = cfg["score"]["spread"]["words"]
    rep = next((t for t in items if contains_any(t["article"]["title"], spread_words)), items[0])

    ident = "|".join([brand, ip, str(rnd), group, first_pub.isoformat()])
    return {
        "id": hashlib.sha1(ident.encode("utf-8")).hexdigest()[:10],
        "brand": brand or None,
        "ip": ip or None,
        "round": rnd or None,
        "group": group,
        "category": cfg.get("group_categories", {}).get(group) or category_of(brand, ip, cfg),
        "title": title,
        "date": start.isoformat(),
        "end": end.isoformat() if end else None,
        "first_seen": first_pub.isoformat(),
        "last_seen": items[-1]["pub"].date().isoformat(),
        "limited": limited,
        "has_date": has_date,
        "article_count": len({t["article"]["link"] for t in items}),
        "link": rep["article"]["link"],
        "articles": [
            {"title": t["article"]["title"], "link": t["article"]["link"]}
            for t in sorted(items, key=lambda t: t["pub"], reverse=True)[:5]
        ],
        "_joined": joined,
    }


# ---------------------------------------------------------------- 점수

def base_score(event, cfg):
    s = cfg["score"]
    joined = event["_joined"]
    reasons = []
    score = 0
    for name in ("spread", "event", "collab", "limited"):
        rule = s.get(name)
        if rule and contains_any(joined, rule["words"]):
            score += rule["points"]
            reasons.append(rule["label"])
    is_major = event["brand"] in s["major"]["names"] or event["ip"] in s["major"]["names"]
    if is_major:
        score += s["major"]["points"]
        reasons.append(s["major"]["label"])
    keynote = s.get("major_launch")
    if keynote and is_major and event["group"] == "발표":
        score += keynote["points"]
        reasons.append(keynote["label"])
    interest = s.get("interest")
    interest_pts = 0
    if interest and event.get("category") in interest["categories"]:
        interest_pts = interest["points"]
        score += interest_pts
        reasons.append(f"{event['category']}")
    dated = s.get("dated")
    if dated and event.get("has_date"):
        score += dated["points"]
        reasons.append(dated["label"])
    # 화제성의 중심은 기사 수: 1건 10점, 3건 20점, 7건 30점, 15건 이상 40점 (로그 비율)
    ar = s["articles"]
    art = min(round(ar.get("scale", 10) * math.log2(event["article_count"] + 1)), ar.get("max", 40))
    # 🔥 판단용 근거 점수: 기사 수와 관심 카테고리(뷰티·테크·캐릭터) 점수는 뺀다
    # (카테고리는 행사 내용이 아니라 분야일 뿐이라, 기사만 많은 테크 소식이 🔥가 되는 것을 막는다)
    event["signal"] = score - interest_pts
    if art:
        score += art
        reasons.append(f"기사 {event['article_count']}건")
    event["spread"] = contains_any(joined, s["spread"]["words"])
    event["score"] = score
    event["reasons"] = reasons


def follow_up_bonus(events, cfg):
    """1차에 확산 신호가 있던 행사의 2차 이후 일정에 가산점."""
    rule = cfg["score"]["follow_up"]
    hot = {(e["brand"], e["ip"]) for e in events if e["spread"] and (e["round"] or 1) == 1}
    for e in events:
        if (e["round"] or 1) >= 2 and (e["brand"], e["ip"]) in hot:
            e["score"] += rule["points"]
            e["reasons"].append(rule["label"])


# ---------------------------------------------------------------- 검색어 트렌드

def trend_keywords(event, cfg):
    brand, ip = event["brand"], event["ip"]
    if brand and ip and entry_of(ip, cfg["ips"]).get("brand") == brand:
        return [ip, f"{brand} {ip}"]          # 갤럭시, 삼성 갤럭시
    if brand and ip:
        return [f"{brand} {ip}", f"{ip} {brand}"]
    return [brand or ip]


def fetch_trend(groups, start, end, tcfg, client_id, client_secret):
    body = {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "timeUnit": "date",
        "keywordGroups": groups,
    }
    if tcfg.get("gender"):
        body["gender"] = tcfg["gender"]
    if tcfg.get("ages"):
        body["ages"] = [str(a) for a in tcfg["ages"]]
    if tcfg.get("device"):
        body["device"] = tcfg["device"]
    headers = {
        "X-NCP-APIGW-API-KEY-ID": client_id,
        "X-NCP-APIGW-API-KEY": client_secret,
        "Content-Type": "application/json",
    }
    resp = requests.post(TREND_URL, headers=headers, data=json.dumps(body).encode("utf-8"), timeout=20)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    payload = resp.json()
    results = payload.get("results") if isinstance(payload, dict) else None
    if not results:
        raise RuntimeError(f"응답에 results가 없습니다: {resp.text[:300]}")
    return results


def spike_of(series, start, end):
    """마지막 날 값 / 그 전 기간 평균. 데이터가 없는 날은 0으로 본다."""
    by_day = {p["period"]: float(p["ratio"]) for p in series}
    days = []
    d = start
    while d <= end:
        days.append(by_day.get(d.isoformat(), 0.0))
        d += timedelta(days=1)
    if len(days) < 2:
        return None
    latest = max(days[-2:])  # 어제 값이 아직 덜 쌓였을 수 있어 최근 2일 중 큰 값
    baseline = sum(days[:-2]) / max(len(days) - 2, 1)
    return {"latest": round(latest, 2), "baseline": round(baseline, 2),
            "ratio": round(latest / max(baseline, 0.5), 2)}


def update_trends(events, cfg, now, force=False):
    """하루 한 번 점수 상위 행사의 검색량 급등을 확인해 data/trends.json에 저장한다."""
    tcfg = cfg["trend"]
    cache = read_json(TRENDS_PATH, {"checked_on": None, "results": {}})
    today = now.date().isoformat()
    if not tcfg.get("enabled", True):
        return cache
    if cache.get("checked_on") == today and not force:
        return cache
    if now.hour < tcfg.get("check_after_hour", 9) and not force:
        return cache

    client_id = os.environ.get("NAVER_CLIENT_ID", "").strip()
    client_secret = os.environ.get("NAVER_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        print("트렌드: 네이버 키가 없어 건너뜁니다.")
        return cache

    recent_from = now.date() - timedelta(days=7)
    candidates = [e for e in events if date.fromisoformat(e["last_seen"]) >= recent_from]
    candidates.sort(key=lambda e: e["score"], reverse=True)

    # 같은 검색어 묶음은 한 번만 조회
    keyed = {}
    for e in candidates:
        name = event_name(e["brand"], e["ip"], cfg)
        if name not in keyed:
            keyed[name] = trend_keywords(e, cfg)
        if len(keyed) >= tcfg.get("max_keywords", 25):
            break

    end = now.date() - timedelta(days=1)
    start = end - timedelta(days=tcfg.get("baseline_days", 28) + 1)
    results = {}
    names = list(keyed)
    for i in range(0, len(names), 5):  # 한 번에 최대 5묶음
        chunk = names[i:i + 5]
        groups = [{"groupName": n, "keywords": keyed[n]} for n in chunk]
        try:
            for r in fetch_trend(groups, start, end, tcfg, client_id, client_secret):
                s = spike_of(r.get("data", []), start, end)
                if s:
                    results[r.get("title")] = s
                else:
                    print(f"트렌드: '{r.get('title')}' 데이터가 비어 있습니다")
        except (requests.RequestException, RuntimeError, ValueError) as err:
            print(f"트렌드: 조회 실패 ({', '.join(chunk)}): {err}")

    if not names:
        print("트렌드: 최근 7일 안에 기사가 나온 행사가 없어 건너뜁니다.")
        return cache
    if not results:
        print("트렌드: 결과를 하나도 받지 못해 오늘 확인 완료로 표시하지 않습니다(다음 실행 때 다시 시도).")
        return cache
    cache = {"checked_on": today, "period": [start.isoformat(), end.isoformat()], "results": results}
    write_json(TRENDS_PATH, cache)
    print(f"트렌드: {len(results)}개 키워드 확인 완료 (대상 {len(names)}개)")
    return cache


def apply_trends(events, cache, cfg, now):
    """검색량 급등은 '지금' 이야기라서 최근 7일 안에 기사가 나온 행사에만 반영한다."""
    tcfg = cfg["trend"]
    recent_from = now.date() - timedelta(days=7)
    for e in events:
        if date.fromisoformat(e["last_seen"]) < recent_from:
            continue
        name = event_name(e["brand"], e["ip"], cfg)
        r = cache.get("results", {}).get(name)
        if not r:
            continue
        e["trend"] = r
        if r["ratio"] >= tcfg.get("spike_ratio", 3.0) and r["latest"] >= tcfg.get("min_latest", 5):
            e["score"] += tcfg.get("bonus", 20)
            e["reasons"].append(f"검색 {r['ratio']}배")


# ---------------------------------------------------------------- Best 3

def pick_best(events, cfg, now):
    """오늘부터 앞으로 N일(기본 30일) 안의 행사만 날짜별 Best 3로 고르고,
    이미 시작했지만 아직 진행 중인 행사는 따로 Best 3로 고른다. 지난 행사는 내보내지 않는다."""
    today = now.date()
    hi = today + timedelta(days=cfg.get("calendar_days_ahead", 30))
    hidden = set(cfg.get("hidden_events", []))
    min_score = cfg.get("min_score", 50)
    per_day = cfg.get("best_per_day", 3)
    recent = today - timedelta(days=cfg.get("ongoing_recent_days", 3))

    list_min = cfg.get("list_min_score", 10)

    imp_articles = cfg.get("important_min_articles", 10)
    list_articles = cfg.get("list_min_articles", 5)
    collab_articles = cfg.get("collab_min_articles", 2)
    brand_cap = cfg.get("max_per_brand", 2)
    min_signal = cfg.get("important_min_signal", 10)

    def ok(e):
        """기사가 적은 소식은 화제성이 없다고 보고 뺀다.
        🔥 중요: 기준 점수 이상 + 기사 10건 이상 + 기사 수 외 근거 10점 이상
        일반: 행사가 확인되고 기사 5건 이상 (숫자는 config.json 값을 따름)."""
        # 브랜드×캐릭터 콜라보는 그 자체로 소식이 분명해서 기사 수 기준을 낮게 둔다
        need = collab_articles if (e["brand"] and e["ip"] and "×" in e["title"]) else list_articles
        if e["id"] in hidden or e["article_count"] < need:
            return False
        e["important"] = (e["score"] >= min_score and e["article_count"] >= imp_articles
                          and e.get("signal", 0) >= min_signal)
        return e["important"] or (e["group"] != "기타" and e["score"] >= list_min)

    def ranked(items, limit):
        items = sorted(items, key=lambda e: (e["score"], e["article_count"]), reverse=True)
        out, seen, per_brand = [], set(), Counter()
        for e in items:
            if e["title"] in seen:
                continue
            who = e["brand"] or e["ip"] or e["title"]
            if per_brand[who] >= brand_cap:
                continue  # 한 브랜드가 목록을 다 차지하지 않게
            seen.add(e["title"])
            per_brand[who] += 1
            out.append(e)
            if len(out) >= limit:
                break
        return out

    lo = today - timedelta(days=cfg.get("calendar_days_back", 7))
    allowed = set(cfg.get("calendar_groups", ["출시", "증정", "팝업", "발표"]))
    by_day = {}
    for e in events:
        if not ok(e):
            continue
        # 콜라보·이벤트·신메뉴/신제품·발표회 일정만 (행사 종류를 알 수 없는 소식은 뺀다)
        if e["group"] not in allowed:
            continue
        if not (e.get("collab") or e.get("label_ok")):
            continue
        d = date.fromisoformat(e["date"])
        if lo <= d <= hi:
            by_day.setdefault(e["date"], []).append(e)
        elif d < lo and e["end"] and date.fromisoformat(e["end"]) >= today:
            e["ongoing"] = True  # 오래전에 시작해서 아직 진행 중이면 오늘 칸에
            by_day.setdefault(today.isoformat(), []).append(e)

    upcoming = []
    for day in sorted(by_day):
        upcoming.extend(ranked(by_day[day], per_day))
    return upcoming, []


# ---------------------------------------------------------------- 이슈 예감

def predict_issues(events, cfg, now):
    """아직 🔥는 아니지만, 같은 브랜드·IP의 지난 행사가 화제(확산 신호 또는 기사 많음)였던
    진행 중·예정 행사를 고른다. 지난 이력이 많을수록 앞에 둔다."""
    icfg = cfg.get("issue", {})
    if not icfg.get("enabled", True):
        return []
    today = now.date()
    hi = today + timedelta(days=cfg.get("calendar_days_ahead", 30))
    recent = today - timedelta(days=cfg.get("ongoing_recent_days", 3))
    hidden = set(cfg.get("hidden_events", []))
    hit_articles = icfg.get("hit_min_articles", 10)
    min_hits = icfg.get("min_past_hits", 2)
    min_articles = icfg.get("min_articles", 2)

    def is_hit(p):
        return p["spread"] or p["article_count"] >= hit_articles

    def names(e):
        return {e["brand"], e["ip"]} - {None}

    hits = [p for p in events if is_hit(p)]
    picked = []
    for e in events:
        if e.get("important") or e["id"] in hidden or e["group"] == "기타":
            continue
        if e["article_count"] < min_articles:
            continue
        d = date.fromisoformat(e["date"])
        end = date.fromisoformat(e["end"]) if e["end"] else None
        live = (today <= d <= hi) or (d < today and ((end and end >= today) or
                                                     (not end and date.fromisoformat(e["last_seen"]) >= recent)))
        if not live:
            continue
        # 이 행사가 시작되기 전에 끝난, 같은 브랜드·IP의 화제 행사
        past = [p for p in hits if p is not e and p["last_seen"] < e["first_seen"] and names(p) & names(e)]
        if len(past) < min_hits:
            continue
        # 예시는 브랜드·IP가 똑같은 행사 → 확산 신호 → 기사 수 순서로 고른다
        past.sort(key=lambda p: (names(p) == names(e), p["spread"], p["article_count"]), reverse=True)
        e["history"] = {
            "hits": len(past),
            "spread": sum(1 for p in past if p["spread"]),
            "examples": [{"title": p["title"], "date": p["first_seen"], "article_count": p["article_count"],
                          "spread": p["spread"], "link": p["link"]} for p in past[:2]],
        }
        picked.append(e)

    picked.sort(key=lambda e: (e["history"]["hits"], e["history"]["spread"], e["score"]), reverse=True)
    out, seen = [], set()
    for e in picked:  # 같은 브랜드·IP 조합은 하나만
        name = event_name(e["brand"], e["ip"], cfg)
        if name in seen:
            continue
        seen.add(name)
        out.append(e)
        if len(out) >= icfg.get("max", 6):
            break
    return out


# ---------------------------------------------------------------- 인기 키워드

def trend_keyword(e, cfg):
    """순위 목록에 보일 짧은 키워드: 콜라보는 '스타벅스×헬로키티', 그 밖에는 '브랜드 + 핵심 문구'."""
    name = event_name(e["brand"] or "", e["ip"] or "", cfg)
    if e.get("collab") or not name:
        return name or e["title"]
    phrase = precise.short_keyword([a["title"] for a in e.get("articles", [])], cfg)
    if not phrase:
        phrase = e["title"].split("] ", 1)[-1]
        phrase = re.sub(r"^\W+", "", phrase)
    if len(phrase) > 12:
        phrase = phrase[:12].rstrip() + "…"
    return f"{name} {phrase}"


def build_trending(events, cfg, previous):
    """최근 48시간 기사 수가 많은 소식 순으로 인기 키워드 10개. 지난 순위와 비교해 오름·내림·NEW 표시."""
    tcfg = cfg.get("trending", {})
    hidden = set(cfg.get("hidden_events", []))
    allowed = set(cfg.get("calendar_groups", ["출시", "증정", "팝업", "발표"]))
    pool = [e for e in events
            if e["id"] not in hidden and e.get("recent_articles", 0) >= tcfg.get("min_articles", 2)
            and e["group"] in allowed and (e.get("collab") or e.get("label_ok"))]
    pool.sort(key=lambda e: (e["recent_articles"] + (20 if e.get("trend", {}).get("ratio", 0) >= 3 else 0),
                             e["score"]), reverse=True)
    prev_rank = {p["keyword"]: p["rank"] for p in previous if isinstance(p, dict)}
    out, seen = [], set()
    for e in pool:
        kw = trend_keyword(e, cfg)
        # '애플 홈뷰'처럼 앞에 나온 키워드에 이미 포함된 것은 건너뛴다
        if kw in seen or any(set(kw.split()) <= set(k.split()) for k in seen):
            continue
        seen.add(kw)
        rank = len(out) + 1
        before = prev_rank.get(kw)
        change = "new" if before is None else ("up" if before > rank else "down" if before < rank else "same")
        out.append({"rank": rank, "keyword": kw, "change": change,
                    "diff": abs(before - rank) if before else 0,
                    "articles": e["recent_articles"], "link": e["link"],
                    "search": "https://search.naver.com/search.naver?where=news&query=" + quote(kw.replace("×", " "))})
        if len(out) >= tcfg.get("size", 10):
            break
    return out


# ---------------------------------------------------------------- 실행

def main():
    setup_console()
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-trend", action="store_true")
    parser.add_argument("--force-trend", action="store_true")
    args = parser.parse_args()

    load_env_file()
    cfg = load_config()
    now = datetime.now(KST)

    data = read_json(ARTICLES_PATH, {"articles": []})
    articles = data.get("articles", []) if isinstance(data, dict) else data
    tagged_all = [t for t in (tag_article(a, cfg) for a in articles) if t]
    # 기사 정밀검사: 모음·리뷰·실적 기사 거르기 → 소식별로 나누기 → 안 맞는 기사 빼고 제목 다시 만들기
    tagged = [t for t in tagged_all if precise.is_event_article(t, cfg)]
    clusters = cluster(tagged, cfg.get("cluster_gap_days", 7))
    events = []
    for k, items, phrase in precise.refine(clusters, cfg):
        e = build_event(k, items, cfg)
        precise.fix_title(e, k, items, phrase, cfg)
        if phrase:  # 같은 브랜드의 다른 소식끼리 id가 겹치지 않게
            e["id"] = hashlib.sha1((e["id"] + phrase).encode("utf-8")).hexdigest()[:10]
        recent_from = now - timedelta(hours=cfg.get("trending", {}).get("hours", 48))
        e["recent_articles"] = len({t["article"]["link"] for t in items if t["pub"] >= recent_from})
        for t in items:
            t.pop("_words", None)
        events.append(e)
    events = precise.merge_duplicates(events)

    for e in events:
        base_score(e, cfg)
    follow_up_bonus(events, cfg)

    if not args.no_trend:
        cache = update_trends(events, cfg, now, force=args.force_trend)
    else:
        cache = read_json(TRENDS_PATH, {"results": {}})
    apply_trends(events, cache, cfg, now)

    upcoming, ongoing = pick_best(events, cfg, now)
    watch = []  # 이슈 예감은 쓰지 않음 (모든 소식을 캘린더 한 곳에)
    for e in events:
        e.pop("_joined", None)

    trending = build_trending(events, cfg, read_json(EVENTS_PATH, {}).get("trending", []))

    write_json(EVENTS_PATH, {
        "updated_at": now.isoformat(timespec="seconds"),
        "days_ahead": cfg.get("calendar_days_ahead", 30),
        "days_back": cfg.get("calendar_days_back", 7),
        "min_score": cfg.get("min_score", 50),
        "ongoing": ongoing,
        "watch": watch,
        "trending": trending,
        "events": upcoming,
    })

    print("인기 키워드: " + " / ".join(f"{t['rank']}.{t['keyword']}({t['articles']})" for t in trending))
    print(f"기사 {len(articles)}개 중 {len(tagged_all)}개가 브랜드·캐릭터에 걸림 → 정밀검사 통과 {len(tagged)}개 → 행사 {len(events)}개")
    imp = sum(1 for e in ongoing + upcoming if e.get("important"))
    print(f"캘린더 일정 {len(upcoming)}개 (최근 {cfg.get('calendar_days_back', 7)}일 ~ 앞으로 {cfg.get('calendar_days_ahead', 30)}일) "
          f"(그중 🔥 중요 {imp}개: {cfg.get('min_score', 50)}점 이상, 날짜별 최대 {cfg.get('best_per_day', 3)}개)")
    for label, items in (("일정", upcoming),):
        for e in items:
            mark = "🔥" if e.get("important") else "  "
            print(f"  {mark}[{label}] {e['date']}  {e['score']:>3}점  {e['title']}  ({', '.join(e['reasons'])})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
