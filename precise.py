"""기사 정밀검사

build.py가 브랜드·캐릭터 단어로 기사를 모은 뒤, 아래 세 단계로 '진짜 그 행사 기사'만 남긴다.

1. 거르기: 여러 회사를 나열한 모음 기사, 리뷰·칼럼·분석, 인사·실적·반도체 같은 기사를 뺀다.
2. 나누기: 같은 브랜드라도 서로 다른 소식(예: 스타벅스 케이크 / 스타벅스 QR 결제)은
   제목에 겹치는 핵심 단어로 따로 묶는다.
3. 검사: 묶음 안에서 핵심 단어를 공유하지 않는 기사는 빼고, 남은 기사로 제목을 다시 만든다.
"""

import re
from collections import Counter
from datetime import date

WORD_RE = re.compile(r"[0-9A-Za-z가-힣]+")
QUOTE_RE = re.compile(r"['‘\"“]([^'’\"”]{2,24})['’\"”]")
BRACKET_RE = re.compile(r"^\s*[\[【<(]([^\]】>)]{1,20})[\]】>)]")
SEPARATORS = ("·", "ㆍ", ",", "/")
NUMERIC_RE = re.compile(r"^\d+[가-힣A-Za-z%]{0,2}$")
PARTICLES = ("으로", "에서", "까지", "부터", "에게", "이다", "했다", "한다", "된다", "했던",
             "은", "는", "이", "가", "을", "를", "의", "에", "와", "과", "도", "로", "만")
GENERIC = {
    "출시", "신제품", "신상", "공개", "오픈", "개최", "진행", "선보", "선봬", "선보여", "선보인다",
    "한정", "한정판", "기념", "업계", "유통", "유통가", "국내", "첫", "새", "신규", "나서", "강화",
    "확대", "인기", "화제", "행사", "이벤트", "고객", "소비자", "올해", "내년", "연말", "시즌",
    "기획", "판매", "제품", "상품", "브랜드", "협업", "콜라보", "컬래버", "단독", "종합", "속보",
    "사진", "영상", "포토", "뉴스", "기자", "오늘", "내일", "이번", "다양한", "특별", "맞아",
    "콘서트", "공연", "티켓", "티켓팅", "예매", "선예매", "팬미팅", "투어", "월드투어", "내한", "서울",
    "전국", "앙코르", "단독", "개막", "세일", "할인", "특가", "최대", "블랙프라이데이", "쇼핑", "축제",
    "오후", "오전", "시작", "확정", "예정", "개최한다", "연다",
}


def _tokens(title, drop=()):
    out = set()
    for w in WORD_RE.findall(title):
        if w in drop:
            continue
        for p in PARTICLES:
            if len(w) > len(p) + 1 and w.endswith(p):
                w = w[: -len(p)]
                break
        if NUMERIC_RE.match(w):
            continue  # '4시', '10일', '350%' 같은 숫자 단어는 핵심 단어가 아님
        if len(w) >= 2 and not w.isdigit() and w not in GENERIC and w not in drop:
            out.add(w)
    return out


def _names(cfg):
    """브랜드·캐릭터 이름과 다른 표기 (핵심 단어 비교에서 뺄 것)."""
    names = set()
    for e in cfg["brands"] + cfg["ips"]:
        for w in [e["name"]] + e.get("aliases", []):
            names.update(WORD_RE.findall(w))
    return names


def is_event_article(t, cfg):
    """행사 소식이 아닌 기사를 걸러낸다."""
    title = t["article"]["title"]
    pcfg = cfg.get("precision", {})

    # 모음 기사: '쿠팡ㆍ배민ㆍGS리테일ㆍ…' 처럼 여러 곳을 나열
    if sum(title.count(s) for s in SEPARATORS) >= pcfg.get("max_separators", 3):
        return False
    # 꼭지 이름으로 알 수 있는 모음·리뷰·칼럼·분석 기사
    m = BRACKET_RE.match(title)
    if m and any(w in m.group(1) for w in pcfg.get("bad_brackets", [])):
        return False
    # 인사·실적·반도체·분쟁 등 행사와 상관없는 내용
    if any(w in title for w in pcfg.get("bad_words", [])):
        return False
    # 행사 종류도 없고 품절·오픈런 같은 신호도 없으면, 브랜드와 캐릭터가 함께 나올 때만 남긴다
    spread = cfg["score"]["spread"]["words"]
    if t["group"] == "기타" and not any(w in title for w in spread):
        return bool(t["brand"] and t["ip"] and not _is_product_line(t["brand"], t["ip"], cfg))
    return True


def _is_product_line(brand, ip, cfg):
    return any(e["name"] == ip and e.get("brand") == brand for e in cfg["ips"])


def is_collab(key, cfg):
    brand, ip = key[0], key[1]
    return bool(brand and ip and not _is_product_line(brand, ip, cfg))


def _split_by_story(items, names):
    """제목 핵심 단어가 겹치는 기사끼리 묶는다."""
    stories = []
    for t in sorted(items, key=lambda t: t["pub"]):
        words = _tokens(t["article"]["title"], names)
        t["_words"] = words
        best, best_sim = None, 0.0
        for s in stories:
            core = {w for w, n in s["count"].items() if n >= max(1, len(s["items"]) // 3)}
            shared = words & core
            if not shared:
                continue
            sim = len(shared) / max(len(words | core), 1)
            if (len(shared) >= 2 or sim >= 0.3) and sim > best_sim:
                best, best_sim = s, sim
        if best is None:
            best = {"items": [], "count": Counter()}
            stories.append(best)
        best["items"].append(t)
        best["count"].update(words)
    return stories


def refine(clusters, cfg):
    """콜라보(브랜드×캐릭터)는 그대로 두고, 브랜드 하나짜리 묶음은 소식별로 나눈 뒤 검사한다.
    돌려주는 값: [(key, items, phrase)] — phrase는 제목에 쓸 핵심 문구(없으면 None)."""
    names = _names(cfg)
    min_items = cfg.get("precision", {}).get("min_story_articles", 2)
    out = []
    brandless_min = cfg.get("precision", {}).get("brandless_min_articles", 3)
    for key, items in clusters:
        if is_collab(key, cfg):
            out.append((key, items, None))
            continue
        brandless = not key[0] and not key[1]
        for s in _split_by_story(items, names):
            if brandless:
                # 공연·티켓팅: 묶음 기사 60% 이상에 나오는 이름(가수·공연명)을 주인공으로, 기사 3건 이상만
                subject = next((w for w, n in s["count"].most_common(3) if n >= max(2, len(s["items"]) * 0.6)), None)
                if not subject or len({t["article"]["link"] for t in s["items"]}) < brandless_min:
                    continue
                key = (_original_word(subject, s["items"]), "", key[2], key[3])
            core = {w for w, n in s["count"].items() if n >= max(2, round(len(s["items"]) * 0.3))}
            # 핵심 단어를 하나도 공유하지 않는 기사는 뺀다 (기사 하나짜리 묶음은 그대로 판단)
            kept = [t for t in s["items"] if not core or t["_words"] & core]
            if len({t["article"]["link"] for t in kept}) < min_items:
                continue
            out.append((key, kept, story_phrase(kept, core, names)))
    return out


def _quotes(items, names):
    """제목에서 따옴표로 인용된 문구 (브랜드·캐릭터 이름만 있는 인용은 제외)."""
    quotes = Counter()
    for t in items:
        for q in QUOTE_RE.findall(t["article"]["title"]):
            q = q.strip()
            if set(WORD_RE.findall(q)) - names - GENERIC:
                quotes[q] += 1
    return quotes


def story_phrase(items, core, names=frozenset()):
    """제목에 쓸 핵심 문구: 따옴표로 자주 인용된 이름 → 대표 기사 제목 순으로 고른다."""
    quotes = _quotes(items, names)
    if quotes:
        q, n = quotes.most_common(1)[0]
        if n >= 2:
            return q
    # 핵심 단어를 가장 많이 담은 짧은 제목
    rep = max(items, key=lambda t: (len(t["_words"] & core), -len(t["article"]["title"])))
    return clean_title(rep["article"]["title"])


def clean_title(title, limit=26):
    title = re.sub(r"^(\s*[\[【<(][^\]】>)]{1,20}[\]】>)]\s*)+", "", title)
    title = re.sub(r"\s+", " ", title).strip(" …·,")
    return title if len(title) <= limit else title[:limit].rstrip() + "…"


def fix_title(event, key, items, phrase, cfg):
    """조립한 제목이 실제 기사와 맞는지 확인하고, 안 맞으면 기사에서 뽑은 문구로 바꾼다."""
    labels = [t["label"] for t in items if t["label"]]
    head = event["title"].split("] ", 1)[0] + "]" if "] " in event["title"] else None
    top_label, top_n = (Counter(labels).most_common(1)[0] if labels else (None, 0))
    label_ok = bool(top_label) and top_n >= max(2, len(items) * 0.4)

    if phrase:  # 브랜드 하나짜리 묶음: 항상 기사에서 뽑은 문구
        if head:
            name = head.strip("[]").split("×")[0].split(" ")[0]
            phrase = re.sub(rf"^{re.escape(name)}\s*[,·:]?\s*", "", phrase) or phrase
            event["title"] = f"{head} {phrase}"
        else:
            event["title"] = phrase
    elif not label_ok and head:  # 콜라보인데 행사 종류가 기사마다 제각각 → 기사에 가장 많이 나온 단어로
        names = _names(cfg)
        quotes = _quotes(items, names)
        q = quotes.most_common(1)[0][0] if quotes and quotes.most_common(1)[0][1] >= 2 else None
        if not q:
            words = Counter(w for t in items for w in _tokens(t["article"]["title"], names))
            common = words.most_common(2)
            top = [w for i, (w, n) in enumerate(common) if n >= max(2, len(items) * (0.4 if i == 0 else 0.6))]
            q = " ".join(top) if top else None
        if q:
            event["title"] = f"{head} {q}"
    event["verified"] = True
    event["collab"] = is_collab(key, cfg)
    # 행사 종류(출시·증정·팝업·발표회)가 묶음 기사 대부분에서 같은지
    event["label_ok"] = label_ok
    return event


def merge_duplicates(events):
    """띄어쓰기만 다른 같은 소식('더 퍼스트 룩' / '더 퍼스트룩')은 기사가 많은 쪽 하나만 남긴다."""
    # 브랜드만 다르고 같은 소식('[젠틀몬스터] AI 안경' / '[삼성전자] AI 안경')도 하나로 합친다
    by_phrase = {}
    for e in sorted(events, key=lambda e: -e["article_count"]):
        phrase = re.sub(r"\s+", "", e["title"].split("] ", 1)[-1])
        if len(phrase) < 4 or e.get("collab"):
            continue
        twin = by_phrase.get(phrase)
        near = lambda a, b: abs((date.fromisoformat(a) - date.fromisoformat(b)).days) <= 3
        if twin and (near(e["first_seen"], twin["first_seen"]) or near(e["date"], twin["date"])):
            twin["article_count"] += e["article_count"]
            e["_merged"] = True
        else:
            by_phrase[phrase] = e
    events = [e for e in events if not e.pop("_merged", False)]

    # 같은 브랜드·비슷한 날짜에 핵심 단어가 많이 겹치는 소식('아모레 세일 페스타' / '아세페')도 하나로
    words = {}
    for e in events:
        w = Counter()
        for a in e.get("articles", []):
            w.update(_tokens(a["title"]))
        words[e["id"]] = {k for k, n in w.items() if n >= 2}
    kept = []
    for e in sorted(events, key=lambda e: -e["article_count"]):
        twin = next((k for k in kept if k.get("brand") == e.get("brand") and not e.get("collab") and not k.get("collab")
                     and abs((date.fromisoformat(k["first_seen"]) - date.fromisoformat(e["first_seen"])).days) <= 2
                     and len(words[k["id"]] & words[e["id"]]) >= 3), None)
        if twin is None:
            kept.append(e)
        else:
            twin["article_count"] += e["article_count"]
            if not twin.get("end") and e.get("end"):
                twin["end"] = e["end"]
    events = kept

    best = {}
    for e in events:
        k = (e.get("brand"), e.get("ip"), re.sub(r"\s+", "", e["title"]))
        cur = best.get(k)
        # 같은 제목이라도 날짜가 일주일 넘게 떨어져 있으면 다른 행사(1차·2차 등)로 본다
        if cur is not None and abs((date.fromisoformat(e["first_seen"]) - date.fromisoformat(cur["first_seen"])).days) > 7:
            k = k + (e["first_seen"],)
            cur = best.get(k)
        if cur is None:
            best[k] = e
            continue
        keep, drop = (e, cur) if e["article_count"] > cur["article_count"] else (cur, e)
        if not keep.get("has_date") and drop.get("has_date"):
            keep["date"], keep["end"], keep["has_date"] = drop["date"], drop["end"], True
        keep["article_count"] += drop["article_count"]
        best[k] = keep
    return list(best.values())


def short_keyword(titles, cfg, limit=2):
    """인기 키워드용 짧은 문구: 인용된 이름 → 여러 기사에 반복된 핵심 단어 순."""
    names = _names(cfg)
    items = [{"article": {"title": t}} for t in titles]
    quotes = _quotes(items, names)
    if quotes and quotes.most_common(1)[0][1] >= 2:
        return quotes.most_common(1)[0][0]
    order, counts = [], Counter()
    for t in titles:
        for w in _tokens(t, names):
            counts[w] += 1
    first = titles[0] if titles else ""
    top = [w for w, n in counts.most_common(6) if n >= 2][:limit]
    # 대표 기사 제목에 나오는 순서대로
    top.sort(key=lambda w: first.find(w) if w in first else 999)
    # 조사 떼기로 잘린 단어('네이버페')는 기사에 실제로 쓰인 모양('네이버페이')으로 되돌린다
    words = [w for t in titles for w in WORD_RE.findall(t)]
    def original(tok):
        cands = [w for w in words if w.startswith(tok) and len(w) <= len(tok) + 1]
        exact = [w for w in cands if w == tok]
        if exact:
            return tok
        return Counter(cands).most_common(1)[0][0] if cands else tok
    top = [original(w) for w in top]
    return " ".join(top) if top else None


def _original_word(tok, items):
    """조사 떼기로 잘린 이름을 기사에 실제로 쓰인 모양으로 되돌린다."""
    words = [w for t in items for w in WORD_RE.findall(t["article"]["title"]) if w.startswith(tok)]
    if tok in words or not words:
        return tok
    return Counter(w for w in words if len(w) <= len(tok) + 1).most_common(1)[0][0] if any(len(w) <= len(tok) + 1 for w in words) else tok
