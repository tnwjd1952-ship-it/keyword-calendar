"""키워드 뉴스 캘린더 - 전체 모드 시험용 정리기

브랜드·캐릭터 사전 없이, 모든 뉴스에서 '같은 소식을 다룬 기사'를 제목이 비슷한 것끼리 묶는다.
정치 기사만 빼고(수집 단계에서 이미 제외), 기사 수가 많은 소식일수록 높게 친다.
결과는 docs/events_test.json에 따로 저장하므로 실제 캘린더(docs/events.json)에는 영향이 없다.

실행: python collect.py --all
      python build_all.py
보기: cd docs → python -m http.server 8000 → http://localhost:8000/?test=1
"""

import hashlib
import math
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect import KST, load_config, setup_console
from build import (contains_any, extract_dates, find_event_type, find_round,
                   read_json, to_dt, write_json)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ARTICLES_PATH = os.path.join(BASE_DIR, "data", "articles_all.json")
EVENTS_PATH = os.path.join(BASE_DIR, "docs", "events_test.json")

WORD_RE = re.compile(r"[0-9A-Za-z가-힣]+")
PARTICLES = ("으로", "에서", "까지", "부터", "에게", "이다", "했다", "한다", "된다",
             "은", "는", "이", "가", "을", "를", "의", "에", "와", "과", "도", "로", "만")
STOPWORDS = {"출시", "공개", "개최", "진행", "발표", "오늘", "내일", "올해", "최초", "단독", "속보",
             "종합", "사진", "영상", "포토", "기자", "뉴스", "이벤트", "행사", "신제품", "선보", "선봬"}
GAP_DAYS = 3
MIN_SHARED = 2
MIN_JACCARD = 0.25


def tokens(title):
    out = set()
    for w in WORD_RE.findall(title):
        for p in PARTICLES:
            if len(w) > len(p) + 1 and w.endswith(p):
                w = w[: -len(p)]
                break
        if len(w) >= 2 and w not in STOPWORDS and not w.isdigit():
            out.add(w)
    return out


def cluster_by_title(arts):
    """제목 단어가 2개 이상 겹치고 비슷하면 같은 소식으로 본다 (3일 이내)."""
    clusters = []  # 각 항목: {"items": [...], "words": Counter, "last": datetime}
    for a in sorted(arts, key=lambda a: a["pub"]):
        best, best_sim = None, 0.0
        for c in clusters:
            if (a["pub"] - c["last"]).days > GAP_DAYS:
                continue
            core = {w for w, n in c["words"].items() if n >= max(1, len(c["items"]) // 3)}
            shared = a["words"] & core
            if len(shared) < MIN_SHARED:
                continue
            sim = len(shared) / len(a["words"] | core)
            if sim >= MIN_JACCARD and sim > best_sim:
                best, best_sim = c, sim
        if best is None:
            best = {"items": [], "words": Counter(), "last": a["pub"]}
            clusters.append(best)
        best["items"].append(a)
        best["words"].update(a["words"])
        best["last"] = max(best["last"], a["pub"])
    return [c for c in clusters]


def representative(items, words):
    """다른 기사와 단어가 가장 많이 겹치는 제목을 대표로 쓴다."""
    def overlap(a):
        # 평균으로 계산해서 언론사 이름 같은 군더더기 단어가 붙은 제목은 덜 고른다
        return sum(words[w] for w in a["words"]) / len(a["words"])
    rep = max(items, key=lambda a: (overlap(a), -len(a["article"]["title"])))
    title = re.sub(r"^(\s*[\[【(<][^\]】)>]{1,10}[\]】)>]\s*)+", "", rep["article"]["title"]).strip(" …")
    return rep, (title if len(title) <= 30 else title[:30] + "…")


def main():
    setup_console()
    cfg = load_config()
    now = datetime.now(KST)
    today = now.date()

    data = read_json(ARTICLES_PATH, {"articles": []})
    raw = data.get("articles", []) if isinstance(data, dict) else data
    if not raw:
        print("data/articles_all.json이 비어 있습니다. 먼저 'python collect.py --all'을 실행하세요.")
        return 1

    noise_words = cfg.get("noise_words", [])
    arts, noise = [], 0
    for a in raw:
        if contains_any(a["title"], noise_words):
            noise += 1  # 주가·실적·사고·스포츠처럼 행사와 상관없는 기사 (build.py와 같은 기준)
            continue
        pub = to_dt(a.get("published_at")) or to_dt(a.get("collected_at"))
        if pub is None:
            continue
        w = tokens(a["title"])
        if len(w) < 2:
            continue
        arts.append({"article": a, "pub": pub, "words": w})

    s = cfg["score"]
    min_score = cfg.get("min_score", 30)
    imp_articles = cfg.get("important_min_articles", 10)
    list_articles = cfg.get("list_min_articles", 5)
    per_day = cfg.get("best_per_day", 3)
    ahead = cfg.get("calendar_days_ahead", 30)
    recent = today - timedelta(days=cfg.get("ongoing_recent_days", 3))

    list_min = cfg.get("list_min_score", 10)
    min_signal = cfg.get("important_min_signal", 10)
    events, dropped = [], 0
    for c in cluster_by_title(arts):
        items = c["items"]
        links = {i["article"]["link"] for i in items}
        if len(links) < list_articles:
            continue
        joined = " ".join(i["article"]["title"] for i in items)
        rep, title = representative(items, c["words"])

        starts, ends = [], []
        for i in items:
            st, en = extract_dates(i["article"]["title"], i["pub"].date())
            if st:
                starts.append(st)
            if en:
                ends.append(en)
        first = items[0]["pub"].date()
        start = Counter(starts).most_common(1)[0][0] if starts else first
        end = Counter(ends).most_common(1)[0][0] if ends else None

        # 행사 종류(출시·팝업·증정·발표 등)를 먼저 확인한다
        et = find_event_type(joined, cfg["event_types"])
        is_spread = bool(et) and contains_any(joined, s["spread"]["words"])

        score, reasons = 0, []
        for name in ("spread", "event", "collab", "limited"):
            rule = s.get(name)
            if name == "spread" and not is_spread:
                continue  # '예산 역대 최대'처럼 행사가 아닌 소식의 확산 단어는 인정하지 않는다
            if rule and contains_any(joined, rule["words"]):
                score += rule["points"]
                reasons.append(rule["label"])
        if starts:
            score += s.get("dated", {}).get("points", 10)
            reasons.append("일정 확정")
        art = min(round(s["articles"].get("scale", 10) * math.log2(len(links) + 1)), s["articles"].get("max", 40))
        signal = score  # 기사 수를 뺀 나머지 근거 점수
        score += art
        reasons.append(f"기사 {len(links)}건")

        # 🔥는 기사 수만으로는 안 된다: 확산·이벤트·콜라보·한정·일정 같은 근거가 min_signal 이상 있어야 한다
        important = score >= min_score and len(links) >= imp_articles and signal >= min_signal
        # build.py와 같은 기준: 🔥가 아니면 행사 종류가 확인되고 기준 점수 이상일 때만 올린다
        if not important and not (et and score >= list_min):
            dropped += 1
            continue
        events.append({
            "id": "t" + hashlib.sha1((title + first.isoformat()).encode("utf-8")).hexdigest()[:10],
            "title": title,
            "link": rep["article"]["link"],
            "date": start.isoformat(),
            "end": end.isoformat() if end else None,
            "last_seen": items[-1]["pub"].date().isoformat(),
            "category": et["label"] if et else None,
            "limited": "상시",
            "round": find_round(joined),
            "article_count": len(links),
            "score": score,
            "reasons": reasons,
            "important": important,
            "signal": signal,
            "spread": is_spread,
        })

    def top(items, n):
        return sorted(items, key=lambda e: (e["important"], e["score"], e["article_count"]), reverse=True)[:n]

    by_day, ongoing = {}, []
    for e in events:
        d = date.fromisoformat(e["date"])
        if today <= d <= today + timedelta(days=ahead):
            by_day.setdefault(e["date"], []).append(e)
        elif d < today:
            end = date.fromisoformat(e["end"]) if e["end"] else None
            if (end and end >= today) or (not end and date.fromisoformat(e["last_seen"]) >= recent):
                ongoing.append(e)
    upcoming = [e for day in sorted(by_day) for e in top(by_day[day], per_day)]
    ongoing = top(ongoing, cfg.get("ongoing_max", 12))

    write_json(EVENTS_PATH, {
        "updated_at": now.isoformat(timespec="seconds"),
        "days_ahead": ahead,
        "mode": "test-all",
        "ongoing": ongoing,
        "events": upcoming,
    })

    print(f"[전체 모드] 기사 {len(raw)}개 (행사 무관 {noise}개 제외) → 기사 {list_articles}건 이상 소식 "
          f"{len(events) + dropped}개 중 행사로 확인된 {len(events)}개 (행사 아닌 일반 뉴스 {dropped}개 제외)")
    print(f"지금 진행 중 {len(ongoing)}개 / 앞으로 {ahead}일 {len(upcoming)}개 "
          f"(🔥 = {min_score}점 이상 + 기사 {imp_articles}건 이상 + 기사 수 외 근거 {min_signal}점 이상)")
    for label, items in (("진행 중", ongoing), ("예정", upcoming)):
        for e in items:
            mark = "🔥" if e["important"] else "  "
            print(f"  {mark}[{label}] {e['date']}  기사 {e['article_count']:>3}건  {e['score']:>3}점  {e['title']}")
    print("\n보기: cd docs → python -m http.server 8000 → http://localhost:8000/?test=1")
    return 0


if __name__ == "__main__":
    sys.exit(main())
