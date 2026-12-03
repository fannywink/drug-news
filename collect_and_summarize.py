"""
마약류 뉴스 수집·요약 (1단계)

- 네이버 클라우드 NAVER API HUB의 뉴스 검색 API로 기사를 수집함 (수·금 48시간, 월요일은 주말 포함 72시간)
- 지정한 10개 매체 기사만 남기고 중복을 제거함
- Claude API로 관련성 판별 → 사건별 묶기 → 단체 활동 소식 제외 → 사건·사고 1~2건 + 청소년·예방·치료재활 정보로 최대 6건 선정 → 요약함
- 결과는 docs/날짜/ 폴더에 summary.json, briefing.txt, 카드뉴스 PNG, 링크 모음, 웹페이지(index.html)로 저장함

실행 전 환경변수 설정 필요:
  NAVER_CLIENT_ID, NAVER_CLIENT_SECRET, ANTHROPIC_API_KEY
"""

import html
import json
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import anthropic
import requests

# ─────────────────────────────────────────
# 설정
# ─────────────────────────────────────────
KST = timezone(timedelta(hours=9))
# 발행 일정: 월·수·금. 월요일은 금요일 아침 이후 72시간, 수·금요일은 직전 발행 이후 48시간
WEEKDAY_HOURS, MONDAY_HOURS = 48, 72
WEEKDAY_MAX, MONDAY_MAX = 6, 10

# 이 단어가 제목·요약에 들어간 기사는 처음부터 제외함 (필요하면 추가)
EXCLUDE_TERMS = ["코스포", "코리아스타트업포럼"]
MODEL = "claude-sonnet-5-5"  # 사용할 Claude 모델 (docs.claude.com에서 최신 이름 확인)
OUTPUT_DIR = "docs"  # GitHub Pages로 공개되는 폴더 (날짜별 하위 폴더에 저장)

# 대상 매체: 도메인 → 매체명
PRESS = {
    "donga.com": "동아일보",
    "joongang.co.kr": "중앙일보",
    "khan.co.kr": "경향신문",
    "hani.co.kr": "한겨레",
    "yna.co.kr": "연합뉴스",
    "jtbc.co.kr": "JTBC",
    "ytn.co.kr": "YTN",
    "dailypharm.com": "데일리팜",
    "kpanews.co.kr": "약사공론",
    "yakup.com": "약업신문",
}

# 검색 키워드 (필요하면 추가·삭제)
KEYWORDS = [
    "마약", "마약류", "마약사범", "필로폰", "대마", "펜타닐", "케타민",
    "프로포폴", "졸피뎀", "향정신성", "의료용 마약류", "메틸페니데이트", "약물 오남용",
    # 청소년·예방·치료재활 기사를 놓치지 않기 위한 키워드
    "청소년 마약", "청소년 약물", "오버도즈", "과다복용", "마약 예방교육",
    "마약 중독 치료", "마약 재활", "치료보호", "중독 회복",
]

# 네이버 검색 API는 2026년 하반기부터 네이버 클라우드 "NAVER API HUB"에서 발급·제공됨
NAVER_URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"


# ─────────────────────────────────────────
# 1. 수집
# ─────────────────────────────────────────
def clean(text: str) -> str:
    """네이버 응답의 <b> 태그와 HTML 엔티티를 제거함"""
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def press_of(url: str):
    """기사 URL의 도메인으로 매체명을 찾음 (대상 매체가 아니면 None)"""
    host = urlparse(url).netloc.lower()
    for domain, name in PRESS.items():
        if host == domain or host.endswith("." + domain):
            return name
    return None


def search_news(query: str, cutoff: datetime) -> list:
    headers = {
        "X-NCP-APIGW-API-KEY-ID": os.environ["NAVER_CLIENT_ID"],   # API HUB의 Client ID
        "X-NCP-APIGW-API-KEY": os.environ["NAVER_CLIENT_SECRET"],  # API HUB의 Client Secret
    }
    found = []
    for start in range(1, 1001, 100):  # 네이버 API는 최대 1000건까지 조회 가능
        r = requests.get(
            NAVER_URL,
            headers=headers,
            params={"query": query, "display": 100, "start": start, "sort": "date", "format": "json"},
            timeout=10,
        )
        r.raise_for_status()
        items = r.json().get("items", [])
        if not items:
            break

        reached_old = False
        for it in items:
            pub = parsedate_to_datetime(it["pubDate"])
            if pub < cutoff:
                reached_old = True
                continue
            url = it.get("originallink") or it.get("link")
            press = press_of(url)
            if not press:
                continue
            found.append({
                "press": press,
                "title": clean(it["title"]),
                "description": clean(it["description"]),
                "url": url,
                "published": pub.astimezone(KST).strftime("%Y-%m-%d %H:%M"),
            })
        if reached_old or len(items) < 100:
            break
        time.sleep(0.1)
    return found



# 여러 소식을 한데 모은 기사(뉴스 브리핑·주요 뉴스 모음 등)는 제목만 보고 처음부터 제외함
ROUNDUP_PATTERNS = ["주요뉴스", "주요 뉴스", "뉴스브리핑", "뉴스 브리핑", "이 시각", "헤드라인", "아침신문",
                    "아침 신문", "오늘의 뉴스", "뉴스 모음", "간추린", "주요기사", "주요 기사", "한눈에",
                    "포토뉴스", "사진기사", "오늘의 운세"]


def drop_roundups(articles: list) -> list:
    kept = [a for a in articles if not any(p in a["title"] for p in ROUNDUP_PATTERNS)]
    if len(kept) != len(articles):
        print(f"[뉴스 모음 제외] {len(articles) - len(kept)}건")
    return kept


def article_length(url: str) -> int:
    """기사 페이지의 본문 글자 수(대략). 열지 못하면 0"""
    try:
        r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        r.encoding = r.apparent_encoding or r.encoding
        t = re.sub(r"(?is)<(script|style|noscript|header|footer|nav)[^>]*>.*?</\1>", " ", r.text)
        t = re.sub(r"<[^>]+>", " ", t)
        return len(re.sub(r"\s+", "", html.unescape(t)))
    except requests.RequestException:
        return 0


def one_per_press(srcs: list) -> list:
    """같은 사안을 한 언론사가 여러 건 냈으면 분량이 가장 많은 기사 하나만 남김"""
    by_press = {}
    for x in srcs:
        by_press.setdefault(x["press"], []).append(x)
    out = []
    for press, items in by_press.items():
        if len(items) == 1:
            out.append(items[0])
        else:
            best = max(items, key=lambda x: article_length(x["url"]))
            print(f"[언론사별 1건] {press} {len(items)}건 중 1건 선택")
            out.append(best)
    return out


def collect(hours: int) -> list:
    cutoff = datetime.now(KST) - timedelta(hours=hours)
    by_url, seen_titles = {}, set()

    for kw in KEYWORDS:
        for a in search_news(kw, cutoff):
            title_key = (a["press"], re.sub(r"\W", "", a["title"]))
            if a["url"] in by_url or title_key in seen_titles:
                continue
            by_url[a["url"]] = a
            seen_titles.add(title_key)

    articles = sorted(by_url.values(), key=lambda x: x["published"], reverse=True)
    before = len(articles)
    articles = [a for a in articles
                if not any(t in a["title"] + a["description"] for t in EXCLUDE_TERMS)]
    if before != len(articles):
        print(f"[제외어] {before - len(articles)}건 제외 ({', '.join(EXCLUDE_TERMS)})")

    articles = drop_roundups(articles)

    # 매체별 수집 건수 확인 (0건 매체는 RSS 보완 검토)
    counts = Counter(a["press"] for a in articles)
    print(f"\n[수집] 총 {len(articles)}건")
    for name in PRESS.values():
        print(f"  - {name}: {counts.get(name, 0)}건")
    return articles


# ─────────────────────────────────────────
# 2. 필터링·요약 (Claude)
# ─────────────────────────────────────────
SYSTEM_PROMPT = """너는 경기도약사회 마약퇴치사업본부의 일일 마약류 뉴스 브리핑을 작성한다.
독자는 마약류 중독 예방교육과 치료·재활 지원 활동을 하는 사람들이다.
이들의 활동에 도움이 되는 뉴스를 골라 정확하고 간결하게 전달하는 것이 목적이다.
반드시 JSON만 출력하고, 설명이나 코드블록 표시(```)는 붙이지 않는다."""

USER_PROMPT = """아래는 {period} 수집한 기사 목록(제목·요약문)이다. 각 기사에는 번호(id)가 있다.

[작성 규칙]
1. 실제 마약류와 관련된 기사만 대상으로 한다. 불법 마약, 의료용 마약류·향정신성의약품 오남용, 관련 정책·단속·예방·치료·재활이 해당한다.
   '마약김밥', '마약 같은 매력'처럼 비유적으로 쓰인 기사는 제외한다.
   마약류가 기사의 중심 주제인 기사만 고른다. 제목이 마약류와 직접 관련 없는 다른 사건·이슈를 다루고
   요약문에서 마약류가 곁가지로만 언급되는 기사, 여러 민생·사회 이슈를 한데 묶어 짧게 다룬 기사,
   다른 사건(폭행·피습·사고 등) 보도 중 마약 투약 여부만 덧붙여 언급한 기사는 제외한다.
2. 같은 사건·사안을 다룬 여러 기사는 하나로 묶고, 그 기사들의 id를 모두 sources에 숫자로 넣는다.
   sources에는 실제로 그 사안을 다룬 기사의 id만 넣는다.
3. 다음 기사는 교육·재활 현장에 쓸 정보가 없으므로 제외한다.
   - 기관·단체·지자체·기업이 캠페인, 행사, 예방교육, 기부, 업무협약(MOU), 발대식, 수상 등을 했다는 활동 소식
   - 위와 비슷한 홍보성·실적 보도 (누가 무엇을 했다는 내용뿐이고 새로운 사실·수치·변화가 없는 기사)
   - 코리아스타트업포럼(코스포) 등 비대면진료·의약품 배송 플랫폼 업계의 주장이나 입장을 전하는 기사
     (같은 사안을 묶을 때도 이런 기사는 sources에 넣지 않는다)
4. 남은 사안 중 최대 {max_items}건을 아래 기준으로 고른다.
   - 사건·사고를 반드시 1~2건 넣는다. 마약류 투약·유통·밀반입 적발, 과다복용(OD) 사고, 마약류 관련 범죄·사고처럼
     예방교육에서 실제 사례로 쓸 수 있는 것이다. 청소년이 관련된 사건을 먼저 고르고, 화제성만 크고 교육적 의미가 없는 것은 뒤로 미룬다.
     해당 기간에 사건·사고 기사가 아예 없으면 넣지 않는다.
   - 나머지는 청소년 관련 사안(청소년 마약류 사용·중독, 과다복용, 청소년 대상 유통 등)을 1순위로,
     예방·치료·재활에 쓸 수 있는 새로운 정보(실태조사·통계·연구 결과, 새로 유행하는 약물·수법, 치료·재활 제도나 정책의 변화)를 2순위로 고른다.
   - 위 기준에 맞는 사안이 부족하면 {max_items}건이 될 때까지 아래로 채운다. 단, 3번의 단체 활동 소식은 끝까지 넣지 않는다.
     3순위: 마약류 관련 정책·제도·법 개정, 의료용 마약류 오남용, 1~2건 외의 다른 사건·사고 중 교육 사례로 쓸 만한 것
     4순위: 그 밖에 마약류 실태를 보여 주는 기사 (해외 동향, 유명인 사건 등도 사실 위주로)
   - 관련 기사가 충분하면 반드시 {max_items}건을 채운다. 대상 기사가 정말 부족한 날에만 그보다 적게 낸다.
   분류는 "청소년", "사건·사고", "예방·교육", "치료·재활", "정책·제도", "기타" 중에서 고르고, 이 순서대로 나열한다.
   청소년이 관련된 사건·사고는 "사건·사고"로 분류하고 youth를 true로 한다. 해당 기사가 없는 분류는 생략한다.
5. summary는 제공된 제목·요약문에 있는 사실만 사용하고 추측하지 않는다. 2문장, 120자 이내로, 기사 문장을 그대로 옮기지 말고 새로 구성한다.
6. 청소년과 관련된 사안은 분류와 관계없이 youth를 true로 한다.
7. headline에는 표지에 올릴 핵심 이슈를 한 문장(30자 이내)으로 쓴다. 고르는 순서는 다음과 같다.
   1순위: 사건·사고(투약·유통·밀반입 적발, 과다복용 사고 등). 여러 건이면 청소년이 관련된 사건을 먼저 고른다.
   2순위: 사건·사고가 없을 때만 청소년 관련 사안이나 실태조사·통계 같은 새로운 정보.
   정부·지자체·국회의 정책·제도·발표는 다른 사안이 하나도 없을 때만 헤드라인으로 쓴다.
8. daily_comment에는 오늘 뉴스를 바탕으로 예방교육·치료재활 현장에 주는 메시지를 2문장, 120자 이내로 쓴다.
   기사에 없는 법 조항·수치·제도명을 지어내지 않고, 공포를 조장하지 않는 차분한 어조로 쓴다.
9. excluded_count에는 관련 없거나, 단체 활동 소식이거나, 우선순위에서 밀려 제외한 기사 수를 쓴다.

[출력 형식]
{{
  "headline": "오늘의 핵심 한 줄",
  "categories": [
    {{
      "name": "분류명",
      "items": [
        {{
          "title": "사안 제목(직접 작성, 25자 이내)",
          "summary": "2문장 요약",
          "youth": false,
          "sources": [기사 id 숫자, ...]
        }}
      ]
    }}
  ],
  "daily_comment": "오늘의 한마디",
  "excluded_count": 제외한_기사_수
}}

[기사 목록]
{articles}
"""


def summarize(articles: list, max_items: int, period: str) -> dict:
    if not articles:
        return {"headline": "오늘은 대상 매체의 마약류 관련 기사가 없습니다.",
                "categories": [], "daily_comment": "", "excluded_count": 0}

    # 주소는 AI에게 맡기지 않음: AI는 기사 번호만 고르고, 주소는 아래에서 원래 기사에서 그대로 가져옴
    payload = [
        {"id": i, "press": a["press"], "title": a["title"], "description": a["description"]}
        for i, a in enumerate(articles)
    ]
    client = anthropic.Anthropic()
    msg = client.messages.create(
        model=MODEL,
        max_tokens=8000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": USER_PROMPT.format(
            max_items=max_items, period=period,
            articles=json.dumps(payload, ensure_ascii=False, indent=1))}],
    )
    text = "".join(b.text for b in msg.content if b.type == "text")
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    result = json.loads(text)

    # 기사 번호 → 실제 매체명·주소로 바꿈 (잘못된 번호는 버리고, 출처가 하나도 없으면 그 사안을 뺌)
    for cat in result.get("categories", []):
        kept = []
        for item in cat.get("items", []):
            srcs, seen = [], set()
            for sid in item.get("sources", []):
                try:
                    a = articles[int(sid)]
                except (ValueError, TypeError, IndexError):
                    continue
                if a["url"] not in seen:
                    seen.add(a["url"])
                    srcs.append({"press": a["press"], "url": a["url"]})
            if srcs:
                item["sources"] = one_per_press(srcs)
                kept.append(item)
        cat["items"] = kept

    # 안전장치: 최대 건수를 넘기면 뒤쪽 분류부터 덜어내되, 사건·사고는 최소 1건 남김
    cats = result.get("categories", [])
    while sum(len(c["items"]) for c in cats) > max_items:
        for cat in reversed(cats):
            if cat["items"] and not (cat["name"] == "사건·사고" and len(cat["items"]) == 1):
                cat["items"].pop()
                break
        else:
            break
    result["categories"] = [c for c in cats if c["items"]]
    return result


# ─────────────────────────────────────────
# 3. 확인용 텍스트
# ─────────────────────────────────────────
def to_text(summary: dict, date_str: str) -> str:
    lines = [f"■ 마약류 뉴스 브리핑 ({date_str})", "", f"▶ {summary['headline']}", ""]
    for cat in summary.get("categories", []):
        lines.append(f"[{cat['name']}]")
        for item in cat["items"]:
            mark = " (청소년)" if item.get("youth") else ""
            lines.append(f"· {item['title']}{mark}")
            lines.append(f"  {item['summary']}")
            for src in item["sources"]:
                lines.append(f"  {src['press']} {src['url']}")
        lines.append("")
    if summary.get("daily_comment"):
        lines.append(f"■ 오늘의 한마디\n{summary['daily_comment']}")
        lines.append("")
    lines.append(f"※ 제외한 기사 {summary.get('excluded_count', 0)}건")
    return "\n".join(lines)


# ─────────────────────────────────────────
# 실행
# ─────────────────────────────────────────
def update_archive_index():
    """docs/index.html에 날짜별 브리핑 목록을 만듦"""
    days = sorted((d for d in os.listdir(OUTPUT_DIR)
                   if d.isdigit() and os.path.exists(os.path.join(OUTPUT_DIR, d, "index.html"))), reverse=True)
    rows = "".join(f'<li><a href="{d}/">{d[:4]}.{d[4:6]}.{d[6:]}</a></li>' for d in days)
    with open(os.path.join(OUTPUT_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write('<!doctype html><html lang="ko"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<meta name="robots" content="noindex"><title>마약류 뉴스 브리핑</title>'
                '<style>body{font-family:sans-serif;max-width:640px;margin:40px auto;padding:0 20px;line-height:1.8}'
                'a{color:#123C36}</style></head><body><h1>마약류 뉴스 브리핑</h1>'
                f'<ul>{rows}</ul></body></html>')


def main():
    today = datetime.now(KST)
    date_str = today.strftime("%Y.%m.%d")
    day_dir = os.path.join(OUTPUT_DIR, today.strftime("%Y%m%d"))
    os.makedirs(day_dir, exist_ok=True)
    for f in os.listdir(day_dir):  # 같은 날 다시 실행하면 예전 카드 이미지는 지움
        if f.startswith("card_") and f.endswith(".png"):
            os.remove(os.path.join(day_dir, f))

    if today.weekday() == 0:  # 월요일: 주말 포함
        hours, max_items, period = MONDAY_HOURS, MONDAY_MAX, "지난 금요일 아침부터 오늘 아침까지(주말 포함, 약 72시간)"
    else:
        hours, max_items, period = WEEKDAY_HOURS, WEEKDAY_MAX, "최근 48시간 동안"
    print(f"[기간] 최근 {hours}시간, 최대 {max_items}건")

    articles = collect(hours)
    summary = summarize(articles, max_items, period)
    summary["date"] = date_str
    summary["weekend"] = today.weekday() == 0
    if today.weekday() != 0:
        summary["period_label"] = "최근 이틀 소식"

    text = to_text(summary, date_str)
    with open(os.path.join(day_dir, "briefing.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    print("\n" + text)

    # 카드뉴스·링크 모음·웹페이지 생성
    from make_cardnews import render
    render(summary, day_dir)

    with open(os.path.join(day_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    update_archive_index()
    print(f"\n[저장] {day_dir}")


if __name__ == "__main__":
    main()
