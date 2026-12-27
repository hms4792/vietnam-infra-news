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

  noninfra_reason()              — 스포츠·농산물 무역 등 비인프라 기사
  foreign_without_vietnam()      — 베트남 신호 없는 해외 국가/국제회의 기사
    (위 두 함수는 v1.1, 2026-12-16 추가 — news_collector / excel_updater 공용)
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


# ══════════════════════════════════════════════════════════════════════════
# 3. 무관 외신 / 비인프라 기사 시그널 (v1.1, 2026-12-16 / v1.2, 2026-12-17)
#
# [배경 — 12/16 DB 유입 4건]
#   · Gatorade® Returns to FC Barcelona ...           (스포츠·스폰서십)
#   · Fruit, vegetable imports from US top $1B ...     (농산물 무역)
#   · Hội nghị G20 bế mạc ...                          (해외 국제회의)
#   · Trung Quốc vận hành dự án lưu trữ ... 350 MW     (해외 단독 프로젝트)
#
# [원인]
#   · 수집 단계: NewsData 일반 외신(en_prnasisa 등)에 베트남 필터가 없었음
#   · DB 단계  : INFRA_KEYWORDS 가 부분 문자열 매칭이라 'port' 가 'partner/imports'
#               에 걸려 스포츠·과일 기사가 통과했음
#
# [사용처]
#   news_collector.should_collect()      — 수집 단계 차단
#   excel_updater._filter_and_enrich()   — DB 삽입 직전 교차 방어
# ══════════════════════════════════════════════════════════════════════════

# 베트남 신호 (지명 이외의 범국가 표현) — 지명은 province_keywords.detect_province 가 담당
VIETNAM_TEXT_KEYWORDS = (
    'vietnam', 'viet nam', 'việt nam', 'vietnamese', 'việt',
    'nationwide', 'toàn quốc', '전국',
)

# 해외 국가·국제회의 중심 기사 시그널
#   ※ 베트남 지명/국가명이 하나라도 있으면 적용하지 않는다(오탐 방지)
FOREIGN_FOCUS_PATTERNS = [
    r'\btrung\s*quốc\b', r'\btrung\s*quoc\b', r'\bchina\b', r'\bchinese\b',
    r'\bấn\s*độ\b', r'\bindia\b',
    r'\bhoa\s*kỳ\b', r'\bunited\s+states\b', r'\bu\.s\.\b',
    r'\bnhật\s*bản\b', r'\bjapan\b',
    r'\bhàn\s*quốc\b', r'\bsouth\s+korea\b',
    r'\bthái\s*lan\b', r'\bthailand\b',
    r'\bindonesia\b', r'\bcampuchia\b', r'\bcambodia\b',
    r'\blào\b', r'\bmalaysia\b', r'\bsingapore\b',
    r'\bg20\b', r'\bg7\b', r'\bopec\b',
    r'\bthế\s*giới\b', r'\btoàn\s*cầu\b',
    # 12/14 DB 유입 외신 보강 (사우디 원유, COP31 터키, Hapag-Lloyd 등)
    r'\bsaudi', r'\bqatar\b', r'\bemirates\b', r'\buae\b',
    r'\bturkey\b', r'\bturkish\b', r'\brussia', r'\bukraine\b',
    r'\bisrael', r'\biran\b', r'\bpakistan\b', r'\bbangladesh\b',
    r'\begypt\b', r'\bbrazil\b', r'\bmexico\b', r'\bcanada\b',
    r'\baustralia\b', r'\bunited\s+kingdom\b', r'\bbritain\b',
    # 12/17 DB 유입 외신 보강 (VnExpress International 두바이 에어택시,
    # Moi truong & Cuoc song 의 EU 폐기물 관리)
    #   · 'Dubai' 는 UAE 도시라 기존 \buae\b 로는 걸리지 않았다
    #   · 'EU' 는 'EUA(미국 약어)' · 'Europe/Euro' 와 구분해야 하므로 앞뒤 영문자 금지
    #     (한국어 조사가 붙은 'EU는' 도 잡히도록 \b 대신 lookaround 사용)
    r'(?<![a-z])dubai(?![a-z])', r'\babu\s*dhabi\b',
    r'(?<![a-z])eu(?![a-z])', r'\beuropean\b', r'\beurope\b',
    r'\bchâu\s*âu\b',
    # 12/27 DB 유입 외신 보강 (아제르바이잔 상가찰 발전소, 홍콩 공항 계약자 기각)
    r'\bazerbaijan\b', r'\bsangachal\b', r'\bhong\s*kong\b',
]

# 제목이 '해외 국가/도시 단독' 또는 상식 퀴즈인지 판별하는 시그널 (v1.3, 2026-12-27)
#   · 베트남 지명이 본문/메타데이터에 잘못 붙어도(예: 아제르바이잔 기사 → Khanh Hoa)
#     제목 자체에 베트남 신호가 없고 해외가 중심이면 차단한다.
QUIZ_TITLE_PATTERNS = [
    r'^\s*which\s+(?:[a-z]+\s+){0,2}(?:country|nation|city|place)\b',
    r'^\s*(?:quiz|brainteaser|trivia)\b',
    r'\bworld\'?s\s+(?:tallest|largest|longest|biggest|highest|most)\b[^.]{0,60}\?\s*$',
]

_TITLE_KEYS = ('title', 'title_en', 'title_vi', 'title_ko', 'tit_ko')
_QUIZ_TITLE_RE = re.compile('|'.join(f'(?:{p})' for p in QUIZ_TITLE_PATTERNS), re.IGNORECASE)
_VND_RE = re.compile(r'\bvnd\b|\bđồng\b', re.IGNORECASE)

# 비인프라 주제 (스포츠·스폰서십·농산물 무역)
#   (패턴, 라벨) — 라벨은 로그/통계에 그대로 표시된다
NON_INFRA_PATTERNS = [
    # 스포츠·스폰서십
    (r'\bfc\s+barcelona\b', 'sports'),
    (r'\bhydration\s+partner\b', 'sports'),
    (r'\bgatorade\b', 'sports'),
    (r'\b(?:sponsorship|official\s+sponsor)\b', 'sports'),
    (r'\b(?:world\s+cup|premier\s+league|champions\s+league)\b', 'sports'),
    # 농산물·과일·커피·쌀 수출입 (무역 통계 기사)
    (r'\bfruits?\b[^.]{0,60}\b(?:export|import|trade|price|surpass|top)s?\b', 'agri-trade'),
    (r'\b(?:export|import)s?\b[^.]{0,60}\bfruits?\b', 'agri-trade'),
    (r'\bvegetables?\b[^.]{0,60}\b(?:export|import|trade|price|surpass|top)s?\b', 'agri-trade'),
    (r'\b(?:export|import)s?\b[^.]{0,60}\bvegetables?\b', 'agri-trade'),
    (r'\b(?:coffee|rice|pepper|cashew|durian)\b[^.]{0,40}\b(?:export|import)s?\b', 'agri-trade'),
    (r'\b(?:export|import)s?\b[^.]{0,40}\b(?:coffee|rice|pepper|cashew|durian)\b', 'agri-trade'),
    (r'(?:trái\s*cây|nông\s*sản|thủy\s*sản)[^.]{0,40}(?:xuất\s*khẩu|nhập\s*khẩu)', 'agri-trade'),
    (r'(?:xuất\s*khẩu|nhập\s*khẩu)[^.]{0,40}(?:trái\s*cây|nông\s*sản|thủy\s*sản|gạo)', 'agri-trade'),
    (r'\b(?:fruit|vegetable)\s+(?:export|import)', 'agri-trade'),
]

# ══════════════════════════════════════════════════════════════════════════
# v1.3 (2026-12-27): 2026-12-21~25 DB 유입 비인프라 실사례 기반 보강
#   [원칙] 인프라 기사에도 흔한 단어(project/fire/energy 등) 단독 매칭 금지 —
#          사건·사고 / 소비자 제품 / 광고 / 문화·복지 구문(compound phrase)만 잡는다.
#   [제목 전용] VnExpress 요약(sum_en)에는 '관련 기사' 꼬리 문단이 덧붙어
#          (예: 가스전 기사 요약 끝에 "Da Nang bustles with festive atmosphere...")
#          요약까지 검사하면 정상 인프라 기사를 오탐할 수 있다. 그래서 아래 패턴은
#          제목 계열(title/title_en/title_vi/title_ko/tit_ko)에서만 매칭한다.
#          (문자열 입력은 호출부가 제목으로 넘긴 것으로 보고 전체 검사)
# ══════════════════════════════════════════════════════════════════════════
NON_INFRA_TITLE_PATTERNS = [
    # (1) 사건·사고 — 주택 화재
    #     예: "Fire in a 4-storey house on Christmas Eve left 4 people injured"
    (r'\bfire\b[^.]{0,60}\b(?:house|home|apartment|residential|storeys?|stories)\b', 'accident-fire'),
    (r'\b(?:house|home|apartment|residential)\b[^.]{0,40}\bfire\b', 'accident-fire'),
    (r'\bcháy\s+(?:nhà|nhà\s+ở|nhà\s+dân)\b', 'accident-fire'),
    (r'(?:주택|아파트|가옥|단독주택)[^.]{0,15}화재|화재[^.]{0,15}(?:주택|아파트|가옥)', 'accident-fire'),
    # (2) 여객 분실물/현금·금 회수 사건
    #     예: "airport recovers $190,000 in cash and gold left behind by passenger"
    (r'\bcash\b[^.]{0,60}\bleft behind\b', 'crime-lost-property'),
    (r'\bleft behind\b[^.]{0,40}\b(?:passenger|flight)\b', 'crime-lost-property'),
    (r'(?:현금과?\s*금|금과?\s*현금)[^.]{0,30}(?:회수|남긴|두고|습득)', 'crime-lost-property'),
    # (3) 전사자 유해 수색·보관기록
    #     예: "Over 4,000 archival records support search for fallen soldiers' remains"
    (r'\bfallen soldiers?\b', 'war-remains'),
    (r'\bsoldiers[\'’]?\s+remains\b', 'war-remains'),
    (r'\bremains\b[^.]{0,40}\bsoldiers?\b', 'war-remains'),
    (r'\barchival records\b[^.]{0,60}\b(?:remains|soldiers|graves)\b', 'war-remains'),
    (r'(?:전사자|군인)[^.]{0,10}유해|유해[^.]{0,10}(?:수색|발굴)', 'war-remains'),
    (r'hài cốt liệt sĩ|tìm kiếm hài cốt', 'war-remains'),
    # (4) 크리스마스·연말 인사/화합 기사
    #     예: "Christmas brings warmth and unity to communities building a better future"
    (r'\bchristmas\b[^.]{0,80}\b(?:warmth|unity|communities|community|celebrat\w*|greetings)\b', 'holiday-greeting'),
    (r'\b(?:warmth|unity)\b[^.]{0,60}\bchristmas\b', 'holiday-greeting'),
    (r'크리스마스[^.]{0,40}(?:따뜻|화합)', 'holiday-greeting'),
    (r'giáng sinh[^.]{0,40}(?:ấm áp|đoàn kết|sum họp)', 'holiday-greeting'),
    # (5) 기념비·동상 제막식
    #     예: "Inaugurating the monument 'Uncle Ho with Border Guard soldiers'"
    (r'\b(?:inaugurat|unveil)\w*\b[^.]{0,60}\bmonument\b', 'monument'),
    (r'\bmonument\b[^.]{0,60}\b(?:inaugurat|unveil)\w*\b', 'monument'),
    (r'\btượng\s+đài\b', 'monument'),
    (r'기념비[^.]{0,10}(?:제막|건립)|(?:제막|건립)[^.]{0,10}기념비', 'monument'),
    # (6) 전자상거래의 농촌·공동체 보급
    #     예: "Bringing e-commerce to the commune"
    (r'\be-?commerce\b[^.]{0,80}\b(?:commune|xã|rural|community)\b', 'ecommerce-commune'),
    (r'\b(?:bringing|bring|đưa)\b[^.]{0,30}\be-?commerce\b', 'ecommerce-commune'),
    (r'전자상거래[^.]{0,20}(?:공동체|마을|농촌|도입)', 'ecommerce-commune'),
    (r'thương mại điện tử[^.]{0,30}(?:xã|nông thôn)', 'ecommerce-commune'),
    # (7) 문화·스포츠(관광) 개발 — 인프라 사업 아님
    #     예: "Hanoi offers incentives to support grassroots cultural and sports facility development"
    (r'\bcultural[, ]+(?:and\s+)?sports?\b', 'culture-sports'),
    (r'\bsports?\s+and\s+cultural\b', 'culture-sports'),
    (r'문화[·,\s]+(?:및\s*)?스포츠|스포츠[·,\s]+(?:및\s*)?문화', 'culture-sports'),
    (r'văn hóa[,\s]+(?:và\s+)?thể thao', 'culture-sports'),
    # (8) 안보·시민 보호 외교 협력 (인프라 아닌 일반 외교)
    #     예: "Vietnam, Hungary step up cooperation on security, citizen protection"
    #     ※ 'cooperation across ... security'(안보 전반 협력) 같은 일반 외교 표현은 제외
    (r'\bcooperation\s+(?:on|in)\s+(?:security|citizen protection)\b', 'diplomacy-general'),
    (r'\bsecurity,?\s+(?:and\s+)?citizen protection\b', 'diplomacy-general'),
    (r'안보[^.]{0,10}시민\s*보호', 'diplomacy-general'),
    # (9) 축제 분위기·연말 행사 기사
    #     예: "Da Nang bustles with festive atmosphere as New Year 2027 approaches"
    (r'\bfestive\s+atmosphere\b', 'festival'),
    (r'\bfestive\b[^.]{0,60}\b(?:new year|tet|christmas|holiday|season)\b', 'festival'),
    (r'\b(?:new year|tet|christmas)\b[^.]{0,40}\bfestive\b', 'festival'),
    (r'축제\s*분위기', 'festival'),
    (r'không khí\s+(?:lễ hội|Tết)', 'festival'),
    # (10) 소비자 브랜드·유통 (도시 소비자 겨냥)
    #      예: "Chinese brands target urban consumers as they expand in Vietnam"
    (r'\bconsumer\s+brands?\b', 'consumer-retail'),
    (r'\b(?:brands?|retailers?)\b[^.]{0,40}\b(?:target|eye|woo)\w*\b[^.]{0,30}\bconsumers?\b', 'consumer-retail'),
    (r'브랜드[^.]{0,20}소비자|소비자[^.]{0,20}브랜드', 'consumer-retail'),
    (r'thương hiệu[^.]{0,30}người tiêu dùng', 'consumer-retail'),
    # (11) 식품·소시지 광고
    #      예: "Get energy and nutrition anytime with TH true FOOD sterilized sausages"
    (r'\bth\s+true\s+(?:food|milk)\b', 'advertorial-food'),
    (r'\bsausage', 'advertorial-food'),
    (r'소시지', 'advertorial-food'),
    (r'xúc xích', 'advertorial-food'),
    # (12) 마약·모닝 다이제스트 류 사건 소식
    #      예: "...3 arrested with over 7,800 synthetic drug pills"
    (r'\bsynthetic\s+drugs?\b', 'crime-drugs'),
    (r'\bdrug\s+pills?\b', 'crime-drugs'),
    (r'\bmorning\s+monitor\b', 'news-digest'),
    (r'모닝\s*모니터|합성\s*약물|마약\s*알약', 'crime-drugs'),
    (r'ma túy', 'crime-drugs'),
    # (13) 민족·종교 행정
    #      예: "Replication of effective digital transformation models in ethnic and religious affairs"
    (r'\bethnic\s+and\s+religious\b', 'ethnic-religion'),
    (r'\breligious\s+affairs\b', 'ethnic-religion'),
    (r'민족[·,\s]*(?:및\s*)?종교|종교[·,\s]*(?:및\s*)?민족', 'ethnic-religion'),
    (r'dân tộc và tôn giáo', 'ethnic-religion'),
    # (14) 인간미·일상 영웅 스토리
    #      예: "Vietnam's everyday heroes: Ordinary people who risked everything to save others"
    (r'\beveryday\s+heroes\b', 'human-interest'),
    (r'\bordinary\s+people\b[^.]{0,40}\b(?:save|risk)\b', 'human-interest'),
    (r'일상\s*영웅|평범한\s+(?:사람들|영웅)', 'human-interest'),
    # (15) 무역협정·경제통합 일반 (인프라 사업 아님)
    #      예: "Vietnam-EFTA trade deal expands integration opportunities ahead of 2027"
    (r'\btrade\s+(?:deal|agreement|pact)\b', 'trade-policy'),
    (r'\bfree\s+trade\s+agreement\b', 'trade-policy'),
    (r'\bintegration\s+opportunities\b', 'trade-policy'),
    (r'무역\s*협정|자유무역', 'trade-policy'),
    (r'hiệp định thương mại', 'trade-policy'),
    # (16) 고아·취약 청소년 복지
    #      예: "New support programme launched for orphans, disadvantaged young people"
    (r'\borphans?\b', 'welfare'),
    (r'\bdisadvantaged\s+(?:youth|young\s+people|children)\b', 'welfare'),
    (r'\bvulnerable\s+(?:youth|young\s+people|children)\b', 'welfare'),
    (r'고아|취약\s*청소년', 'welfare'),
    (r'trẻ em mồ côi|mồ côi', 'welfare'),
    # (17) 저출산·출산 인센티브
    #      예: "Five localities offer higher incentives for women having two children before 35"
    (r'\btwo\s+children\b', 'fertility-policy'),
    (r'\bbefore\s+35\b', 'fertility-policy'),
    (r'\bfertility\b', 'fertility-policy'),
    (r'두\s*(?:명의\s*)?자녀|둘째|출산\s*인센티브|저출산', 'fertility-policy'),
    (r'sinh hai con|con thứ hai|mức sinh', 'fertility-policy'),
    # (18) 무역 통계 (수출입 실적)
    #      예: "Vietnam trade projected to hit record $1.25 trillion this year"
    (r'\bimport-?export\s+(?:turnover|value|revenue)\b', 'trade-stats'),
    (r'\btrade\s+(?:turnover|volume|value|projected)\b', 'trade-stats'),
    (r'\b(?:export|import)\s+turnover\b', 'trade-stats'),
    (r'\btrade\s+(?:surplus|deficit)\b', 'trade-stats'),
    (r'무역액|수출입액', 'trade-stats'),
    (r'kim ngạch (?:xuất nhập khẩu|thương mại|ngoại thương)', 'trade-stats'),
    # (19) 소비자 IT 기기 리뷰·구매 가이드 (아이폰 등)
    #      예: "The iPhone is worth buying even more than the iPhone Duo"
    (r'\biphone\b[^.]{0,60}\b(?:worth|review|buying|price|pro\s*max|duo|chip)\b', 'consumer-tech'),
    (r'\b(?:worth buying|hands-on review|review:)\b[^.]{0,60}\b(?:iphone|smartphone|phone|tablet|laptop)\b', 'consumer-tech'),
    (r'\b(?:smartphone|laptop|tablet)\b[^.]{0,40}\b(?:review|worth buying|price from)\b', 'consumer-tech'),
    (r'아이폰[^.]{0,40}(?:살 가치|가격|리뷰|구매)', 'consumer-tech'),
]

_FOREIGN_RE   = re.compile('|'.join(f'(?:{p})' for p in FOREIGN_FOCUS_PATTERNS), re.IGNORECASE)
_NON_INFRA_RE = [(re.compile(p, re.IGNORECASE), label) for p, label in NON_INFRA_PATTERNS]
_NON_INFRA_TITLE_RE = [(re.compile(p, re.IGNORECASE), label) for p, label in NON_INFRA_TITLE_PATTERNS]


def _article_text(article: dict) -> str:
    """제목·요약 계열 키를 하나의 문자열로 합친다 (없는 키는 건너뜀)."""
    if not isinstance(article, dict):
        return ''
    keys = ('title', 'title_en', 'title_vi', 'title_ko', 'tit_ko',
            'summary', 'summary_en', 'summary_ko', 'summary_vi',
            'sum_en', 'sum_ko', 'sum_vi')
    seen, parts = set(), []
    for k in keys:
        v = _as_text(article.get(k)).strip()
        if v and v not in seen:
            seen.add(v)
            parts.append(v)
    return '  '.join(parts)


def has_vietnam_signal(text: str) -> bool:
    """텍스트에 베트남 신호(국가명·주요 도시·성/시명)가 있는지.

    베트남어 기사는 'Việt Nam' 을 쓰지 않고 지명만 쓰는 경우가 많다
    ('Hà Tĩnh: Nhà máy xử lý rác ...'). 그래서 성/시 사전(province_keywords)을
    함께 본다 — 베트남어·영어·한국어 표기를 모두 인식한다.
    """
    t = _as_text(text).lower()
    if not t:
        return False
    if any(kw in t for kw in VIETNAM_TEXT_KEYWORDS):
        return True
    try:
        from province_keywords import detect_province
        return bool(detect_province(t))
    except Exception:
        return False


def noninfra_reason(article) -> str:
    """비인프라 주제 사유 반환. 정상/판단불가면 ''.

    article 은 dict 또는 문자열(제목)을 받는다.
      · v1.1 패턴(스포츠·농산물 무역): 제목+요약 전체 검사
      · v1.3 패턴(사건·사고/소비자 IT/광고/문화·복지/무역통계 등): 제목 계열에서만 검사
        (VnExpress 요약 꼬리 문단 오탐 방지)
    """
    if isinstance(article, str):
        text = title = article
    elif isinstance(article, dict):
        title = _title_text(article)
        text = _article_text(article)
    else:
        return ''
    if not text:
        return ''
    for rx, label in _NON_INFRA_RE:
        m = rx.search(text)
        if m:
            return f'NON_INFRA:{label}:{m.group(0).strip()[:30]}'
    for rx, label in _NON_INFRA_TITLE_RE:
        m = rx.search(title)
        if m:
            return f'NON_INFRA:{label}:{m.group(0).strip()[:30]}'
    return ''


def _title_text(article: dict) -> str:
    """제목 계열 키(요약 제외)만 합친다 — 제목 기준 해외 단독 기사 판정용."""
    seen, parts = set(), []
    for k in _TITLE_KEYS:
        v = _as_text(article.get(k)).strip()
        if v and v not in seen:
            seen.add(v)
            parts.append(v)
    return '  '.join(parts)


def _has_vietnam_title_signal(title: str) -> bool:
    """제목에 베트남 신호가 있는지 (베트남어/지명/국가명 + 'VND' 통화 표기)."""
    if has_vietnam_signal(title):
        return True
    return bool(_VND_RE.search(title))


def foreign_without_vietnam(article) -> str:
    """베트남 신호 없이 해외 국가·국제회의가 중심인 기사 사유. 아니면 ''.

    예) 'Hội nghị G20 bế mạc ...', 'Trung Quốc vận hành dự án ... 350 MW'
    베트남 지명·국가명이 하나라도 있으면 통과시킨다(정상 기사 오탐 방지).

    ★ v1.3 (2026-12-27): 제목 기준 선차단 추가
      제목이 해외 국가/도시명으로 '시작'하거나(예: Azerbaijan..., Hong Kong airport...)
      상식 퀴즈(Which ... country ...?)이면, 제목에 베트남 신호가 없을 때
      본문/메타데이터에 베트남 지명이 잘못 붙어 있어도 차단한다.
      (아제르바이잔 기사에 Province=Khanh Hoa 가 오태깅된 사례)
      ※ 제목 중간에 나오는 외국명(예: "...Korean National Assembly")만으로는 차단하지 않는다 —
        베트남 인사·기업이 외국을 언급하는 정상 기사 오탐 방지.
    """
    if isinstance(article, dict):
        title = _title_text(article)
        if title and not _has_vietnam_title_signal(title):
            m = _FOREIGN_RE.match(title)        # 제목 맨 앞이 해외 국가·도시명일 때만
            if m:
                return f'FOREIGN_NO_VIETNAM:{m.group(0).strip()[:30]}'
            q = _QUIZ_TITLE_RE.search(title)
            if q:
                return f'FOREIGN_QUIZ:{q.group(0).strip()[:30]}'
            if '/brainteaser/' in _as_text(article.get('url')).lower():
                return 'FOREIGN_QUIZ:brainteaser-url'

    text = article if isinstance(article, str) else _article_text(article)
    if not text:
        return ''
    if has_vietnam_signal(text):
        return ''
    m = _FOREIGN_RE.search(text)
    if not m:
        q = _QUIZ_TITLE_RE.search(text)
        if q:
            return f'FOREIGN_QUIZ:{q.group(0).strip()[:30]}'
        return ''
    return f'FOREIGN_NO_VIETNAM:{m.group(0).strip()[:30]}'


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

    # v1.1: 무관 외신/비인프라 시그널 자가 점검
    assert noninfra_reason('Gatorade® Returns to FC Barcelona as Official Hydration Partner')
    assert noninfra_reason('Fruit, vegetable imports from US top $1B for first time')
    assert not noninfra_reason('Hà Tĩnh: Nhà máy xử lý rác dừng hoạt động')
    assert foreign_without_vietnam('Hội nghị G20 bế mạc, thông qua tuyên bố chung Doral')
    assert foreign_without_vietnam('Trung Quốc vận hành dự án lưu trữ năng lượng khí nén 350 MW')
    assert not foreign_without_vietnam('Trung Quốc đầu tư nhà máy điện tại Bắc Ninh')

    # v1.2 (2026-12-17): 두바이·EU 외신 차단 + 정상 기사 통과
    assert foreign_without_vietnam(
        "Dubai airport's electric air taxi makes 32-km trip to Marina in 10 minutes")
    assert foreign_without_vietnam(
        'The EU tightens waste management, promoting recycling and resource recovery')
    assert foreign_without_vietnam('EU là 폐기물 관리를 강화합니다')              # 한국어 조사 붙은 EU
    assert not foreign_without_vietnam('EUA tăng cường hợp tác với Việt Nam')    # EUA(미국) 오인 금지
    assert not foreign_without_vietnam('Euro zone inflation slows')              # Euro 는 EU 아님
    assert not foreign_without_vietnam(
        'Vietnam welcomes French parliament’s support for EVIPA ratification')
    assert not foreign_without_vietnam(
        'Hà Nội mở rộng hợp tác với doanh nghiệp EU về chuyển đổi xanh')
    print('article_quality self-check OK')
