"""
article_quality.py — 수집 기사 노이즈(HTTP 오류 페이지·신문 지면 인덱스) 판별
================================================================================
2026-12 품질 저하 대응 (v1.0, 2026-12-13)

[배경 — 실제 확인된 원인]
  (1) 403 Forbidden / 오류 페이지가 요약(sum_ko)으로 유입
      · vietnamnews.vn 등이 GitHub Actions 미국 IP를 봇으로 차단(403)하면
        Jina Reader(r.jina.ai)가 HTTP 200 + 아래와 같은 "오류 페이지 본문"을 반환한다.
            Title: 403 Forbidden
            Warning: Target URL returned error 403: Forbidden
            Markdown Content:
            Sorry, you have been blocked
      · quality_context_agent.fetch_jina_text()가 status_code==200 만 확인하고
        이를 정상 본문으로 Haiku에 넘겨, 요약이
        "기사에 접근할 수 없습니다. 403 Forbidden 오류로 ..." 로 채워져 DB/보고서에 남았다.

  (2) 신문 지면(목차) 인덱스 페이지가 기사로 유입
      · NewsData.io 가 tienphong.vn 전자신문 지면 URL(예:
        https://tienphong.vn/epaper/2026/TP-346-347/)을 기사로 반환
      · 제목 "Tiền Phong số 346-347/2026", 요약은 지면 목차 텍스트뿐 →
        실제 기사 내용이 없는 행이 DB에 삽입되었다.

[역할]
  is_error_page_text(text)  : 본문/요약이 HTTP 오류 페이지 텍스트인지
  is_failed_summary(text)   : 본문 취득 실패를 서술한 요약인지 ("접근할 수 없습니다" 등)
  is_index_page(title, url) : 신문 지면/목차 인덱스 페이지인지
  noise_reason(article)     : 기사 dict 전체에서 노이즈 사유 반환 (정상이면 '')

[사용처]
  news_collector.should_collect()      — 수집 단계에서 차단
  main.py (Step 2 자가 정화)            — 번역/요약 직후 차단
  excel_updater._filter_and_enrich()   — DB 삽입 직전 최종 차단
  quality_context_agent.fetch_jina_text() — 실패한 스크레이프 본문 폐기
"""

import re

# ══════════════════════════════════════════════════════════════════════════
# 1. HTTP 오류 페이지 시그널
#    · 영문 오류 페이지 + Jina Reader가 붙이는 안내문 + 한국어 실패 요약
# ══════════════════════════════════════════════════════════════════════════
ERROR_PAGE_PATTERNS = [
    # 상태 코드 + 사유 (403 Forbidden / 404 Not Found ...)
    r'\b40[1346]\s*[-–]?\s*(?:forbidden|not\s+found|unauthorized|gone)\b',
    r'\b(?:http\s*)?(?:error|status)\s*[:#]?\s*40[1346]\b',
    r'\bhttp\s+(?:403|404|401)\b',
    # 차단/보안 페이지
    r'\baccess\s+denied\b',
    r'\byou\s+(?:do\s+not|don\'t)\s+have\s+permission\s+to\s+access\b',
    r'\byou\s+have\s+been\s+blocked\b',
    r'\bsorry,?\s+you\s+have\s+been\s+blocked\b',
    r'\bjust\s+a\s+moment\b',
    r'\battention\s+required\b',
    r'\benable\s+javascript\s+and\s+cookies\b',
    r'\bverify\s+you\s+are\s+(?:a\s+)?human\b',
    r'\bchecking\s+your\s+browser\b',
    r'\bsecurity\s*compromise\s*error\b',
    r'\bupstream\s+connect\s+error\b',
    r'\bunable\s+to\s+access\s+https?://',
    # Jina Reader 자체 안내문 (상태 200으로 오류 페이지를 감싸 반환할 때)
    r'target\s+url\s+returned\s+error',
    # 한국어 실패 서술 (Haiku가 본문 없이 만든 요약)
    r'기사에\s*접근할\s*수\s*없',
    r'기사\s*접근\s*불가',
    r'본문(?:을|이)?\s*(?:내용을\s*)?확인할\s*수\s*없',
    r'본문이\s*제공되지\s*않',
    r'기사\s*전문(?:을|이)?\s*확인할\s*수\s*없',
    r'원문\s*재제공',
    r'요약\s*(?:작성|생성)이\s*불가능',
    r'제공된\s*기사\s*전문에는',
]

_ERROR_RE = re.compile('|'.join(f'(?:{p})' for p in ERROR_PAGE_PATTERNS), re.IGNORECASE)

# Cloudflare 챌린지 페이지는 문맥 단어와 함께 나올 때만 노이즈로 본다
# (예: "Cloudflare, 베트남 데이터센터 투자" 같은 정상 기사 보호)
_CLOUDFLARE_RE = re.compile(
    r'cloudflare.{0,80}(?:ray\s+id|error\s+1\d{3}|blocked|challenge|checking)'
    r'|(?:ray\s+id|error\s+1\d{3}).{0,80}cloudflare',
    re.IGNORECASE | re.DOTALL,
)

# ══════════════════════════════════════════════════════════════════════════
# 2. 신문 지면/목차 인덱스 페이지 시그널
# ══════════════════════════════════════════════════════════════════════════
INDEX_URL_PATTERNS = [
    r'/epaper/', r'/e-paper/', r'/epaper$', r'/print-edition',
    r'/pdf-edition', r'/issue/\d{4}', r'\.pdf(?:$|\?)',
]

INDEX_TITLE_PATTERNS = [
    r'\btiền\s+phong\s+số\b',            # "Tiền Phong số 346-347/2026"
    r'^\s*(?:báo\s+)?[a-zà-ỹ ]+\s+số\s+\d+(?:\s*-\s*\d+)?\s*/\s*\d{4}\s*$',
    r'\bepaper\b', r'\be-paper\b',
    r'\bsố\s+\d+\s*-\s*\d+\s*/\s*\d{4}\b',  # "Số 346-347/2026" (지면 표기)
    r'\btable\s+of\s+contents\b', r'\bmục\s+lục\b', r'목차\s*페이지',
]

INDEX_BODY_PATTERNS = [
    r'목차\s*페이지만',                    # "지면 목차 페이지만 제시되어"
    r'실제\s*기사\s*본문\s*텍스트가\s*없',
    r'^\s*pages?\s*:\s*/?\s*\d+',          # Jina가 지면 뷰어를 읽은 흔적 "pages:/20"
    r'\bpage-html5-substrates\b',           # 지면 뷰어 이미지 경로
]

_INDEX_URL_RE   = re.compile('|'.join(INDEX_URL_PATTERNS), re.IGNORECASE)
_INDEX_TITLE_RE = re.compile('|'.join(INDEX_TITLE_PATTERNS), re.IGNORECASE)
_INDEX_BODY_RE  = re.compile('|'.join(INDEX_BODY_PATTERNS), re.IGNORECASE | re.MULTILINE)

# 요약 필드로 검사할 기사 키 (수집기/단계별 이름이 다름)
_TEXT_KEYS = ('title', 'title_en', 'title_vi', 'title_ko', 'tit_ko',
              'summary', 'summary_en', 'summary_ko', 'summary_vi',
              'sum_en', 'sum_ko', 'sum_vi')


def _as_text(value) -> str:
    return '' if value is None else str(value)


def find_error_page_signal(text: str) -> str:
    """오류 페이지 시그널에 매칭된 문자열 반환 (없으면 '')."""
    t = _as_text(text)
    if not t:
        return ''
    m = _ERROR_RE.search(t)
    if m:
        return m.group(0).strip()[:60]
    m = _CLOUDFLARE_RE.search(t)
    if m:
        return 'cloudflare-challenge'
    return ''


def is_error_page_text(text: str) -> bool:
    """텍스트가 HTTP 오류/차단 페이지 본문(또는 그에 대한 실패 서술)인지."""
    return bool(find_error_page_signal(text))


def is_failed_summary(text: str) -> bool:
    """
    본문 취득 실패를 서술하는 요약인지.
    (오류 페이지 시그널 + 지면 목차 시그널을 함께 검사)
    """
    t = _as_text(text)
    if not t:
        return False
    return is_error_page_text(t) or bool(_INDEX_BODY_RE.search(t))


def is_index_page(title: str = '', url: str = '') -> bool:
    """신문 지면/목차 인덱스 페이지인지 (URL 우선, 제목 보조)."""
    u = _as_text(url).strip()
    if u and _INDEX_URL_RE.search(u):
        return True
    t = _as_text(title).strip()
    if t and _INDEX_TITLE_RE.search(t):
        return True
    return False


def noise_reason(article: dict) -> str:
    """
    기사 dict에서 노이즈 사유를 반환한다. 정상 기사면 ''.

    반환값:
      'INDEX_PAGE'  — 신문 지면/목차 인덱스 페이지
      'HTTP_ERROR'  — 오류/차단 페이지 본문 또는 실패 요약
    """
    if not isinstance(article, dict):
        return ''

    title = _as_text(article.get('title') or article.get('title_en')).strip()
    url   = _as_text(article.get('url')).strip()

    if is_index_page(title, url):
        return 'INDEX_PAGE'

    for key in _TEXT_KEYS:
        text = _as_text(article.get(key))
        if not text:
            continue
        if is_error_page_text(text):
            return 'HTTP_ERROR'
        if _INDEX_BODY_RE.search(text) or (key.startswith('sum') or 'summary' in key) and _INDEX_TITLE_RE.search(text):
            return 'INDEX_PAGE'
    return ''


if __name__ == '__main__':
    # 간단 자가 점검 (실제 Jina 응답 예시)
    sample_403 = (
        'Title: 403 Forbidden\n\nURL Source: https://vietnamnews.vn/x.html\n\n'
        'Warning: Target URL returned error 403: Forbidden\n\nMarkdown Content:\n'
        'Sorry, you have been blocked\n'
    )
    sample_epaper = 'pages:/20[Báo Tiền Phong](https://tienphong.vn/)'
    assert is_error_page_text(sample_403)
    assert is_index_page('Tiền Phong số 346-347/2026',
                         'https://tienphong.vn/epaper/2026/TP-346-347/')
    assert is_failed_summary(sample_epaper)
    assert not is_error_page_text('Vietnam opens its largest international defence expo')
    assert not is_index_page('Hanoi plans to widen To Huu street',
                             'https://tienphong.vn/via-he-duong-to-huu-post1900002.tpo')
    print('article_quality self-check OK')
