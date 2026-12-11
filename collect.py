"""키워드 뉴스 캘린더 - 뉴스 수집기

config.json의 검색어마다 네이버 뉴스 검색 API(NAVER API HUB)를 최신순 100개씩 호출하고,
기사 제목·링크·발행시간·걸린 검색어만 data/articles.json에 저장한다.
기사 본문은 저장하지 않고, AI 요약도 쓰지 않는다.

실행: python collect.py
      python collect.py --all   (시험용: 분야 제한 없이 넓게 수집 → data/articles_all.json)
"""

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
ENV_PATH = BASE_DIR / ".env"
ARTICLES_PATH = BASE_DIR / "data" / "articles.json"

API_URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"
KST = timezone(timedelta(hours=9))
TAG_RE = re.compile(r"<[^>]+>")


def setup_console():
    """윈도우 터미널에서 한글이 깨지지 않게 출력 인코딩을 UTF-8로 맞춘다."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def load_env_file(path=ENV_PATH):
    """.env 파일의 KEY=VALUE를 환경변수로 읽는다. 이미 있는 환경변수(GitHub Secrets 등)는 덮어쓰지 않는다."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_config():
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def clean_title(raw):
    """API 제목에 섞여 오는 <b> 태그와 &quot; 같은 기호를 정리한다."""
    text = TAG_RE.sub("", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_pub_date(raw):
    """'Thu, 03 Dec 2026 20:10:00 +0900' 형식을 한국 시간 ISO 문자열로 바꾼다."""
    try:
        return parsedate_to_datetime(raw).astimezone(KST).isoformat(timespec="seconds")
    except (TypeError, ValueError, IndexError):
        return None


def is_excluded(title, exclude_words):
    return any(word and word in title for word in exclude_words)


def fetch_news(query, client_id, client_secret, display=100, retries=2):
    """뉴스 검색 API 한 번 호출. 429(호출 과다)면 잠깐 쉬고 다시 시도한다."""
    headers = {
        "X-NCP-APIGW-API-KEY-ID": client_id,
        "X-NCP-APIGW-API-KEY": client_secret,
    }
    params = {"query": query, "display": display, "start": 1, "sort": "date", "format": "json"}

    for attempt in range(retries + 1):
        resp = requests.get(API_URL, headers=headers, params=params, timeout=15)
        if resp.status_code == 429 and attempt < retries:
            time.sleep(1.5 * (attempt + 1))
            continue
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json().get("items", [])
    return []


def load_articles():
    if not ARTICLES_PATH.exists():
        return []
    try:
        with ARTICLES_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
        return data.get("articles", []) if isinstance(data, dict) else data
    except (json.JSONDecodeError, OSError):
        print("경고: data/articles.json을 읽지 못해 새로 시작합니다.")
        return []


def save_articles(articles, now):
    ARTICLES_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": now.isoformat(timespec="seconds"),
        "count": len(articles),
        "articles": articles,
    }
    tmp = ARTICLES_PATH.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
        f.write("\n")
    tmp.replace(ARTICLES_PATH)


def desc_dates(description, pub):
    """기사 요약문에서 행사 시작일·종료일만 뽑는다. 요약문 자체는 저장하지 않는다."""
    if not description or not pub:
        return {"event_start": None, "event_end": None}
    from build import extract_dates  # build.py가 collect.py를 불러오므로 여기서 늦게 불러온다
    try:
        base = datetime.fromisoformat(pub).date()
        start, end = extract_dates(clean_title(description), base)
    except (ValueError, TypeError):
        return {"event_start": None, "event_end": None}
    return {"event_start": start.isoformat() if start else None,
            "event_end": end.isoformat() if end else None}


def merge_items(articles, items, query, exclude_words, now):
    """새 기사를 합친다. 같은 링크면 검색어만 추가한다. (추가 수, 제외 수)를 돌려준다."""
    by_link = {a["link"]: a for a in articles}
    added = excluded = 0

    for item in items:
        title = clean_title(item.get("title"))
        link = (item.get("originallink") or item.get("link") or "").strip()
        if not title or not link:
            continue
        if is_excluded(title, exclude_words):
            excluded += 1
            continue

        pub = parse_pub_date(item.get("pubDate"))
        existing = by_link.get(link)
        if existing:
            if query not in existing["queries"]:
                existing["queries"].append(query)
            if "event_start" not in existing:
                existing.update(desc_dates(item.get("description"), pub))
            continue

        article = {
            "title": title,
            "link": link,
            "published_at": pub,
            "queries": [query],
            "collected_at": now.isoformat(timespec="seconds"),
        }
        article.update(desc_dates(item.get("description"), pub))
        articles.append(article)
        by_link[link] = article
        added += 1

    return added, excluded


def prune_old(articles, retention_days, now):
    """발행(없으면 수집) 시각이 보관 기간을 넘긴 기사를 지운다."""
    cutoff = now - timedelta(days=retention_days)
    kept = []
    for a in articles:
        stamp = a.get("published_at") or a.get("collected_at")
        try:
            when = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            kept.append(a)
            continue
        if when >= cutoff:
            kept.append(a)
    return kept, len(articles) - len(kept)


def sort_key(a):
    return a.get("published_at") or a.get("collected_at") or ""


def main():
    global ARTICLES_PATH
    setup_console()
    load_env_file()
    all_mode = "--all" in sys.argv[1:]

    client_id = os.environ.get("NAVER_CLIENT_ID", "").strip()
    client_secret = os.environ.get("NAVER_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        print("오류: 네이버 키가 없습니다.")
        print("  내 PC: 프로젝트 폴더의 .env 파일에 NAVER_CLIENT_ID, NAVER_CLIENT_SECRET을 적어 주세요.")
        print("  GitHub: 저장소 Settings > Secrets and variables > Actions에 같은 이름으로 등록해 주세요.")
        return 1
    if not (client_id.isascii() and client_secret.isascii()):
        print("오류: .env의 키 자리에 아직 예시 문구(한글)가 들어 있습니다. 실제 키로 바꿔 주세요.")
        return 1

    config = load_config()
    if all_mode:
        # 시험용 전체 모드: 넓은 검색어로 모으고, 정치만 뺀다. 결과는 따로 저장한다.
        ARTICLES_PATH = BASE_DIR / "data" / "articles_all.json"
        queries = [q.strip() for q in config.get("all_queries", []) if q.strip()]
        config = dict(config, retention_days=config.get("all_retention_days", 30))
        print("[전체 모드] 분야 제한 없이 수집합니다 (정치만 제외)")
    else:
        queries = [q.strip() for q in config.get("queries", []) if q.strip()]
    exclude_words = config.get("exclude_words", [])
    pause = float(config.get("request_pause_seconds", 0.2))
    display = int(config.get("results_per_query", 100))
    retention_days = int(config.get("retention_days", 90))

    now = datetime.now(KST)
    articles = load_articles()
    before = len(articles)
    total_added = total_excluded = failed = 0

    print(f"[{now:%Y-%m-%d %H:%M}] 검색어 {len(queries)}개 수집 시작 (기존 기사 {before}개)")

    for i, query in enumerate(queries):
        if i:
            time.sleep(pause)
        try:
            items = fetch_news(query, client_id, client_secret, display=display)
        except (requests.RequestException, RuntimeError, ValueError) as e:
            failed += 1
            print(f"  실패  {query}: {e}")
            continue
        added, excluded = merge_items(articles, items, query, exclude_words, now)
        total_added += added
        total_excluded += excluded
        print(f"  {query}: 받은 기사 {len(items)}, 새 기사 {added}" + (f", 정치 제외 {excluded}" if excluded else ""))

    articles, removed = prune_old(articles, retention_days, now)
    articles.sort(key=sort_key, reverse=True)
    save_articles(articles, now)

    print(f"완료: 새 기사 {total_added}개, 정치 제외 {total_excluded}개, "
          f"{retention_days}일 지나 삭제 {removed}개, 저장된 기사 {len(articles)}개")

    if failed == len(queries) and queries:
        print("오류: 모든 검색어 호출이 실패했습니다. 키와 API 이용 신청 상태를 확인해 주세요.")
        return 1
    if failed:
        print(f"참고: 검색어 {failed}개는 실패했습니다. 위 '실패' 줄을 확인해 주세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
