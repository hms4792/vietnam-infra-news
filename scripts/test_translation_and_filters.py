#!/usr/bin/env python3
"""
test_translation_and_filters.py — 2026-12-16 수정 검증 테스트
===============================================================
대상
  A. 번역 폴백 (scripts/ai_summarizer.py v3.1)
     - Google 성공 / 전 엔진 실패 시 Gemini 폴백 분기
     - GEMINI_API_KEY 없을 때의 동작 (원문 유지, 통계 failed)
     - summarize_articles() 동시 작업 수 <= 2 (429 완화 확인)
     - 통계 딕셔너리에 gemini 항목 존재 + 로그 출력

  B. 무관 외신·비인프라 기사 필터 (scripts/news_collector.py v8.9,
     scripts/excel_updater.py v4.2, scripts/article_quality.py v1.1)
     - 12/16 DB 유입 4건이 should_collect() / _filter_and_enrich() 에서 모두 차단
     - 12/15~16 정상 베트남 인프라 기사 14건이 오탐 없이 통과
     - 베트남 지명 + 해외 국가가 함께 나오는 정상 기사는 통과 (오탐 방지)

사용법
  python3 scripts/test_translation_and_filters.py
  python3 scripts/test_translation_and_filters.py --live   # 실제 번역 엔진 호출 포함
"""

import argparse
import inspect
import sys
import time
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / 'scripts'))

import ai_summarizer                                   # noqa: E402
import news_collector                                  # noqa: E402
from article_quality import (                          # noqa: E402
    noninfra_reason, foreign_without_vietnam, has_vietnam_signal,
)
from ai_summarizer import AISummarizer                 # noqa: E402
from excel_updater import ExcelUpdater, _is_infra_article  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = ''):
    (PASS if cond else FAIL).append(name)
    mark = 'PASS' if cond else 'FAIL'
    print(f'  [{mark}] {name}' + (f'  — {detail}' if detail else ''))


# ══════════════════════════════════════════════════════════════════════════
#  테스트 데이터 — 2026-12-16 DB 실제 행 그대로
# ══════════════════════════════════════════════════════════════════════════

# 12/16 DB 에 유입된 무관 기사 4건 + 12/17 유입 2건
PROBLEM_ARTICLES = [
    {
        'label': '두바이 에어택시 (VnExpress International, 12/17 유입)',
        'title': "Dubai airport's electric air taxi makes 32-km trip to Marina in 10 minutes",
        'summary': ('An all-electric air taxi completed its first operational test flight between '
                    'Dubai International Airport and Dubai Marina on Monday.'),
        'source': 'VnExpress International',
        'url': ('https://e.vnexpress.net/news/news/traffic/'
                'dubai-airport-s-electric-air-taxi-makes-32-km-trip-to-marina-in-10-minutes-5156743.html'),
        'plan_id': '',
        'province': '',
    },
    {
        'label': 'EU 폐기물 관리 (Moi truong & Cuoc song, 12/17 유입)',
        'title': 'The EU tightens waste management, promoting recycling and resource recovery',
        'summary': ('The European Commission has just passed the proposal for the Circular Economy '
                    'Act with a series of mechanisms to promote recycling and reduce landfill waste.'),
        'source': 'Moi truong & Cuoc song',
        'url': ('https://moitruong.net.vn/'
                'eu-siet-quan-ly-chat-thai-thuc-day-tai-che-va-thu-hoi-tai-nguyen-105399.html'),
        'plan_id': 'VN-SWM-NATIONAL-2030',
        'province': '',
    },
    {
        'label': 'Gatorade (스포츠·스폰서십)',
        'title': 'Gatorade® Returns to FC Barcelona as Official Hydration Partner',
        'summary': ('The new agreement marks a return by Gatorade to FC Barcelona, bringing '
                    'decades of sports science expertise to a new global partnership. BARCELONA, '
                    'Spain, Dec. 16, 2026 /PRNewswire/ -- FC Barcelona and Gatorade have announced '
                    'a new global partnership, reuniting two iconic names in sport.'),
        'source': 'en_prnasisa',
        'url': 'https://en.prnasia.com/story/560730-0.shtml',
        'plan_id': '',
        'province': 'Bac Ninh',
    },
    {
        'label': 'Trung Quốc 350MW (해외 단독 프로젝트)',
        'title': 'Trung Quốc vận hành dự án lưu trữ năng lượng khí nén 350 MW đầu tiên thế giới',
        'summary': ('Trung Quốc đưa vào vận hành dự án lưu trữ năng lượng khí nén trong hang muối '
                    'công suất 350 MW đầu tiên thế giới, góp phần nâng cao khả năng điều tiết hệ '
                    'thống điện, hấp thụ năng lượng tái tạo và giảm phát thải CO₂.'),
        'source': 'Moi truong & Cuoc song',
        'url': ('https://moitruong.net.vn/trung-quoc-van-hanh-du-an-luu-tru-nang-luong-khi-nen-'
                '350-mw-dau-tien-the-gioi-105403.html'),
        'plan_id': 'VN-PWR-PDP8',
        'province': '',
    },
    {
        'label': 'Hội nghị G20 (해외 국제회의)',
        'title': 'Hội nghị G20 bế mạc, thông qua tuyên bố chung Doral',
        'summary': ('Hội nghị G20 bế mạc, Tuyên bố chung Doral về tăng trưởng kinh tế, an ninh năng '
                    'lượng, đổi mới công nghệ và thương mại chính thức được các thành viên G20 '
                    'thông qua.'),
        'source': 'Moi truong & Cuoc song',
        'url': ('https://moitruong.net.vn/hoi-nghi-g20-be-mac-thong-qua-tuyen-bo-chung-doral-'
                '105392.html'),
        'plan_id': '',
        'province': '',
    },
    {
        'label': 'Fruit, vegetable imports (농산물 무역)',
        'title': 'Fruit, vegetable imports from US top $1B for first time',
        'summary': ('Vietnam spent more than $1 billion importing fruits and vegetables from the '
                    'US in the first 11 months of 2026, up 45% year-on-year.'),
        'source': 'VnExpress Business',
        'url': ('https://e.vnexpress.net/news/business/economy/'
                'fruit-vegetable-imports-from-us-top-1b-for-first-time-5156657.html'),
        'plan_id': '',
        'province': '',
    },
]

# 12/15~16 DB 의 정상 베트남 인프라 기사 14건 (오탐 0건이어야 함)
NORMAL_ARTICLES = [
    {
        'title': 'Ninh Bình tăng cường quản lý 121 công trình cấp nước sạch nông thôn',
        'summary': ('Trước yêu cầu bảo đảm nguồn nước sạch ổn định, an toàn và bền vững cho người '
                    'dân, tỉnh Ninh Bình đang tăng cường quản lý, giám sát hoạt động của 121 công '
                    'trình cấp nước sạch nông thôn.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': 'VN-WAT-RESOURCES',
        'url': 'https://moitruong.net.vn/ninh-binh-tang-cuong-quan-ly-121-cong-trinh-105381.html',
    },
    {
        'title': 'Hà Tĩnh: Nhà máy xử lý rác dừng hoạt động, hàng trăm tấn rác tồn đọng tại 8 xã',
        'summary': ('Nhà máy xử lý rác Thạch Lạc (Hà Tĩnh) ngừng hoạt động từ tháng 8/2026 để sửa '
                    'chữa, bảo trì, khiến hàng trăm tấn rác thải sinh hoạt tại 8 xã không được xử '
                    'lý kịp thời.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': 'VN-SWM-NATIONAL-2030',
        'url': 'https://moitruong.net.vn/ha-tinh-nha-may-xu-ly-rac-105391.html',
    },
    {
        'title': 'Đại học Công nghiệp Hà Nội đẩy mạnh sử dụng năng lượng tái tạo trong khuôn viên trường',
        'summary': ('Đầu tư hạ tầng năng lượng tái tạo đang trở thành một trong những giải pháp được '
                    'Đại học Công nghiệp Hà Nội (HaUI) triển khai nhằm nâng cao hiệu quả sử dụng '
                    'năng lượng.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': 'VN-PWR-PDP8',
        'url': 'https://moitruong.net.vn/dai-hoc-cong-nghiep-ha-noi-105407.html',
    },
    {
        'title': 'Hà Nội đề xuất mở rộng vùng phát thải thấp, tăng tốc chuyển đổi giao thông xanh',
        'summary': ('Sau 5 tháng thí điểm tại phường Hoàn Kiếm, Hà Nội đề xuất mở rộng vùng phát '
                    'thải thấp sang ba khu vực phường Hoàn Kiếm và Cửa Nam từ năm 2027.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': '',
        'url': 'https://moitruong.net.vn/ha-noi-de-xuat-mo-rong-vung-phat-thai-thap-105408.html',
        # Gemini 수집기 경유 기사 — should_collect 의 (기존) 섹터 키워드 규칙에는 안 걸린다
        'via_news_collector': False,
    },
    {
        'title': 'Thanh Hóa hỗ trợ đến 10 triệu đồng cho hộ dân lắp điện mặt trời mái nhà',
        'summary': ('HĐND tỉnh Thanh Hóa đã thông qua chính sách hỗ trợ tối đa 10 triệu đồng cho mỗi '
                    'hộ gia đình lắp đặt hệ thống điện mặt trời mái nhà tự sản xuất, tự tiêu thụ.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': 'VN-PWR-PDP8',
        'url': 'https://moitruong.net.vn/thanh-hoa-ho-tro-den-10-trieu-dong-105410.html',
    },
    {
        'title': 'Bốn phương thức khai thác hạ tầng cấp nước sạch',
        'summary': ('Chính phủ quy định 4 phương thức khai thác tài sản kết cấu hạ tầng cấp nước '
                    'sạch do Nhà nước đầu tư, quản lý. Trong đó, việc cho thuê và chuyển nhượng có '
                    'thời hạn được quy định cụ thể.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': 'VN-WAT-RESOURCES',
        'url': 'https://moitruong.net.vn/bon-phuong-thuc-khai-thac-ha-tang-cap-nuoc-sach-105333.html',
    },
    {
        'title': 'Gia Lai thu hút hơn 5.100 tỷ đồng đầu tư vào 4 dự án năng lượng tái tạo',
        'summary': ('Gia Lai vừa phê duyệt nhà đầu tư 4 dự án năng lượng tái tạo với tổng vốn hơn '
                    '5.100 tỷ đồng, gồm 3 nhà máy điện mặt trời và một dự án thủy điện mở rộng.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': '',
        'url': 'https://moitruong.net.vn/gia-lai-thu-hut-hon-5-100-ty-dong-105365.html',
    },
    {
        'title': 'Bac Ninh: 14 industrial clusters are land-locked, lacking wastewater treatment systems',
        'summary': ('The situation that many industrial clusters in Bac Ninh have filled their '
                    'production areas but have not yet completed centralized wastewater collection '
                    'and treatment is a challenge.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': '',
        'url': 'https://moitruong.net.vn/bac-ninh-14-cum-cong-nghiep-105337.html',
    },
    {
        'title': 'Bộ trưởng Bộ Xây dựng kiểm tra tiến độ cao tốc Quy Nhơn - Pleiku',
        'summary': ('Bộ trưởng Trần Hồng Minh kiểm tra cao tốc Quy Nhơn - Pleiku, đánh giá tiến độ '
                    'cơ bản bảo đảm nhưng yêu cầu Gia Lai siết chặt chất lượng, vật liệu và nhà '
                    'thầu.'),
        'source': 'cafef', 'plan_id': 'VN-WW-2030',
        'url': 'https://cafef.vn/bo-truong-bo-xay-dung-kiem-tra-tien-do-cao-toc-quy-nhon-pleiku-188261215223016838.chn',
    },
    {
        'title': "Vietjet's founding shareholder proposes $7.8B driverless metro across Ho Chi Minh City",
        'summary': ('A driverless metro line worth $7.8 billion has been proposed to connect Ho Chi '
                    'Minh City centre with its western districts.'),
        'source': 'VnExpress International', 'plan_id': 'VN-TRAN-2055',
        'url': 'https://e.vnexpress.net/news/news/traffic/vietjet-s-founding-shareholder-5156497.html',
    },
    {
        'title': 'Manufacturing FDI inflows fuel new idustrial real estate race',
        'summary': ('Experts said industrial park development should go beyond expanding '
                    'infrastructure or meeting green and smart standards. The priority is to build '
                    'integrated eco-industrial parks.'),
        'source': 'vietnamplus', 'plan_id': 'VN-IP-NORTH-2030',
        'url': 'https://en.vietnamplus.vn/manufacturing-fdi-inflows-fuel-new-idustrial-real-estate-race-post357210.vnp',
    },
    {
        'title': 'ADB, Viet Nam Sign $500 Million Loan to Boost Private Sector Growth and Competitiveness',
        'summary': ('The Asian Development Bank and Vietnam signed a $500 million policy-based loan '
                    'to drive private sector growth.'),
        'source': 'Asian Development Bank', 'plan_id': '',
        'url': 'https://www.adb.org/news/adb-viet-nam-sign-500-million-loan',
        # Gemini 수집기 경유 기사 — should_collect 의 (기존) 섹터 키워드 규칙에는 안 걸린다
        'via_news_collector': False,
    },
    {
        'title': 'Vietnam expands wind power ambitions for 2030 under revised PDP8',
        'summary': ('Vietnam targets significant wind and solar capacity growth by 2030 to support '
                    'net-zero goals and energy security.'),
        'source': 'NewsBase', 'plan_id': '',
        'url': 'https://newsbase.com/vietnam-wind-2030',
    },
    {
        'title': 'Từ sân bay đến trung tâm hội nghị, Phú Quốc tăng tốc đón APEC 2027',
        'summary': ('Hàng loạt công trình trọng điểm phục vụ APEC 2027 đang được đẩy nhanh tiến độ, '
                    'từng bước hoàn thiện hạ tầng và định hình diện mạo mới của Phú Quốc.'),
        'source': 'h24_vn', 'plan_id': 'VN-TRAN-2055',
        'url': 'https://www.24h.com.vn/tin-tuc-trong-ngay/tu-san-bay-den-trung-tam-hoi-nghi-c46a1819187.html',
    },
]

# 오탐 방지 확인용 — 베트남 지명 + 해외 국가가 함께 나오는 정상 기사
MIXED_ARTICLES = [
    {
        'title': 'Trung Quốc đầu tư nhà máy điện mặt trời tại Bắc Ninh',
        'summary': 'Nhà đầu tư Trung Quốc ký hợp tác đầu tư nhà máy điện mặt trời công suất 200 MW.',
        'source': 'Moi truong & Cuoc song', 'plan_id': 'VN-PWR-PDP8',
    },
    {
        'title': 'Hà Nội mở rộng hợp tác với doanh nghiệp Hoa Kỳ, thúc đẩy đầu tư vào chuyển đổi xanh',
        'summary': ('Hà Nội đang đẩy mạnh kết nối với các tập đoàn, doanh nghiệp Hoa Kỳ nhằm thu hút '
                    'nguồn vốn đầu tư chất lượng cao trong lĩnh vực năng lượng sạch.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': '',
    },
    # v1.2 (2026-12-17): EU 가 언급된 정상 베트남 기사 — 새 EU 패턴의 오탐이 없어야 한다
    {
        'title': 'Vietnam welcomes French parliament’s support for EVIPA ratification',
        'summary': ('Vietnam hopes the French parliament will soon ratify the EU-Vietnam Investment '
                    'Protection Agreement, opening more cooperation opportunities.'),
        'source': 'vietnamplus', 'plan_id': '',
    },
    {
        'title': 'Hà Nội mở rộng hợp tác với doanh nghiệp EU về chuyển đổi xanh',
        'summary': ('Hà Nội đang đẩy mạnh hợp tác với các doanh nghiệp EU trong lĩnh vực năng lượng '
                    'tái tạo và giao thông xanh.'),
        'source': 'Moi truong & Cuoc song', 'plan_id': 'VN-PWR-PDP8',
    },
    {
        'title': 'In Pictures: Promoting heritage values for sustainable development at Viet Nam-EU Day 2026',
        'summary': ('The Ministry of Foreign Affairs, in coordination with the Delegation of the '
                    'European Union (EU) to Viet Nam, held the “Viet Nam-EU Day 2026” programme in Ha Noi.'),
        'source': 'nhandan_vn', 'plan_id': '',
    },
]

# 12/17 유입 무관 외신 2건 — DB 스윕 테스트에서 "허용된 차단 대상" 으로 쓰인다
KNOWN_FOREIGN_NOISE_URLS = {
    ('https://e.vnexpress.net/news/news/traffic/'
     'dubai-airport-s-electric-air-taxi-makes-32-km-trip-to-marina-in-10-minutes-5156743.html'),
    ('https://moitruong.net.vn/'
     'eu-siet-quan-ly-chat-thai-thuc-day-tai-che-va-thu-hoi-tai-nguyen-105399.html'),
}


# ══════════════════════════════════════════════════════════════════════════
#  A. 번역 폴백
# ══════════════════════════════════════════════════════════════════════════

def test_translation():
    print('\n[A] 번역 폴백 (ai_summarizer.py v3.1)')

    def fresh_summarizer():
        ai_summarizer.reset_engine_state()
        return AISummarizer()

    # 엔진 함수 원본 (서브테스트마다 복원)
    orig_google = ai_summarizer._google_translate
    orig_mymemory = ai_summarizer._mymemory_translate
    orig_libre = ai_summarizer._libretranslate
    orig_gemini = ai_summarizer._gemini_translate
    orig_post = ai_summarizer.requests.post
    orig_getenv = ai_summarizer.os.getenv

    def restore():
        ai_summarizer._google_translate = orig_google
        ai_summarizer._mymemory_translate = orig_mymemory
        ai_summarizer._libretranslate = orig_libre
        ai_summarizer._gemini_translate = orig_gemini
        ai_summarizer.requests.post = orig_post
        ai_summarizer.os.getenv = orig_getenv
        ai_summarizer.reset_engine_state()

    try:
        # A-1. Google 성공 → google 통계
        s = fresh_summarizer()
        ai_summarizer._google_translate = lambda t, s_, g, retry=3: f'구글:{t}'
        ai_summarizer._gemini_translate = lambda t, s_, g: f'제미나이:{t}'
        out = s._translate_one('Hà Nội mở rộng', 'vi', 'ko')
        check('A-1 Google 성공 시 google 통계 증가',
              out == '구글:Hà Nội mở rộng' and s._stats['google'] == 1,
              f'out={out!r} stats={s._stats}')

        # A-2. Google 실패(429 등) → Gemini 폴백
        restore()
        s = fresh_summarizer()
        ai_summarizer._google_translate = lambda t, s_, g, retry=3: None
        ai_summarizer._mymemory_translate = lambda t, s_, g: None
        ai_summarizer._libretranslate = lambda t, s_, g: None
        ai_summarizer._gemini_translate = lambda t, s_, g: f'제미나이:{t}'
        out = s._translate_one('Trung Quốc vận hành dự án', 'vi', 'ko')
        check('A-2 전 엔진 실패 → Gemini 폴백 사용',
              out == '제미나이:Trung Quốc vận hành dự án' and s._stats['gemini'] == 1,
              f'out={out!r} stats={s._stats}')

        # A-3. GEMINI_API_KEY 없으면 폴백 없이 실패 통계 (원본 _gemini_translate + getenv stub)
        restore()
        s = fresh_summarizer()
        ai_summarizer._google_translate = lambda t, s_, g, retry=3: None
        ai_summarizer._mymemory_translate = lambda t, s_, g: None
        ai_summarizer._libretranslate = lambda t, s_, g: None
        ai_summarizer.os.getenv = lambda k, d=None: (
            d if k == 'GEMINI_API_KEY' else orig_getenv(k, d))
        out = s._translate_one('Hội nghị G20 bế mạc', 'vi', 'ko')
        check('A-3 Gemini 키 없을 때 원문 유지 + failed 통계',
              out == '' and s._stats['failed'] == 1,
              f'out={out!r} stats={s._stats}')

        # A-4. 통계 딕셔너리에 gemini 항목
        restore()
        check('A-4 통계에 gemini 항목 존재', 'gemini' in AISummarizer()._stats,
              str(AISummarizer()._stats))

        # A-5. 실제 Gemini REST 분기 (요청/응답 모의)
        restore()
        sent = {}

        class FakeResp:
            status_code = 200

            def json(self):
                return {'candidates': [{'content': {'parts': [{'text': '가짜 번역문'}]}}]}

        def fake_post(url, params=None, json=None, timeout=None):
            sent['url'] = url
            sent['params'] = params
            sent['prompt'] = json['contents'][0]['parts'][0]['text']
            return FakeResp()

        ai_summarizer.requests.post = fake_post
        ai_summarizer.os.getenv = lambda k, d=None: (
            'DUMMY_KEY' if k == 'GEMINI_API_KEY' else orig_getenv(k, d))
        out = ai_summarizer._gemini_translate('Xin chào', 'vi', 'ko')
        check('A-5 Gemini REST 호출 URL/프롬프트/응답 파싱',
              out == '가짜 번역문'
              and 'v1beta/models/gemini-2.5-flash:generateContent' in sent.get('url', '')
              and sent.get('params', {}).get('key') == 'DUMMY_KEY'
              and 'Vietnamese' in sent.get('prompt', '')
              and 'Korean' in sent.get('prompt', ''),
              f'url={sent.get("url")}')

        # A-6. Gemini 429 → 엔진 중단(서킷브레이커)
        restore()
        class Fake429:
            status_code = 429
            text = 'quota'

            def json(self):
                return {}

        ai_summarizer.requests.post = lambda *a, **k: Fake429()
        ai_summarizer.os.getenv = lambda k, d=None: (
            'DUMMY_KEY' if k == 'GEMINI_API_KEY' else orig_getenv(k, d))
        r1 = ai_summarizer._gemini_translate('a', 'vi', 'ko')
        r2 = ai_summarizer._gemini_translate('b', 'vi', 'ko')
        check('A-6 Gemini 429 시 None + 이번 실행 중단',
              r1 is None and r2 is None and 'gemini' in ai_summarizer._ENGINE_DOWN,
              f'down={sorted(ai_summarizer._ENGINE_DOWN)}')

        # A-7. summarize_articles 동시 작업 수 <= 2
        restore()
        s = fresh_summarizer()
        lock = threading.Lock()
        state = {'cur': 0, 'max': 0}

        def fake_google(t, s_, g, retry=3):
            with lock:
                state['cur'] += 1
                state['max'] = max(state['max'], state['cur'])
            time.sleep(0.05)
            with lock:
                state['cur'] -= 1
            return f'번역:{t}'

        ai_summarizer._google_translate = fake_google
        arts = [{'title': f'Tiêu đề {i}', 'summary': f'Tóm tắt {i}'} for i in range(8)]
        out = s.summarize_articles(arts)
        # 기사당 4회(제목·요약 × en·ko) 번역 → 8건 × 4 = 32회
        check('A-7 summarize_articles 동시 작업 수 <= 2',
              state['max'] <= 2 and len(out) == 8 and s._stats['google'] == 32,
              f"max_concurrent={state['max']} stats={s._stats}")
        check('A-7b 번역 결과 순서 유지 / title_ko 한글 채움',
              out[0]['title_ko'].startswith('번역:') and len(out) == 8)
    finally:
        restore()


# ══════════════════════════════════════════════════════════════════════════
#  B. 필터링
# ══════════════════════════════════════════════════════════════════════════

def _as_db_row(art, with_ko=False):
    """DB 필터(_filter_and_enrich) 입력 형태로 변환."""
    row = dict(art)
    row.setdefault('title_en', art.get('title', ''))
    row.setdefault('summary_en', art.get('summary', ''))
    if with_ko:
        row['title_ko'] = '자동번역: ' + art.get('title', '')
    row.setdefault('date', '2026-12-16')
    return row


def test_filters():
    print('\n[B] 무관 외신·비인프라 필터 (news_collector v8.9 / excel_updater v4.2)')

    updater = ExcelUpdater(Path('/tmp/_unused_test.xlsx'))

    for art in PROBLEM_ARTICLES:
        ok, reason = news_collector.should_collect(
            art['title'], art['summary'], art['source'], art['url'])
        check(f"B-1 should_collect 차단 — {art['label']}", not ok, f'사유={reason}')

        kept = updater._filter_and_enrich([_as_db_row(art)])
        check(f"B-2 _filter_and_enrich 차단 — {art['label']}", len(kept) == 0,
              f"통과={len(kept)}건")

    for art in NORMAL_ARTICLES:
        # Gemini 수집기 경유 기사(수집 단계 섹터규칙 부적합)는 DB 필터만 검사
        if not art.get('via_news_collector', True):
            continue
        ok, reason = news_collector.should_collect(
            art['title'], art['summary'], art['source'], art['url'])
        check(f'B-3 should_collect 통과 — {art["title"][:45]}', ok, f'사유={reason}')

    kept = updater._filter_and_enrich([_as_db_row(a) for a in NORMAL_ARTICLES])
    check(f'B-4 _filter_and_enrich 오탐 0건 (정상 {len(NORMAL_ARTICLES)}건 전부 유지)',
          len(kept) == len(NORMAL_ARTICLES),
          f'유지 {len(kept)}/{len(NORMAL_ARTICLES)}')

    for art in MIXED_ARTICLES:
        ok, reason = news_collector.should_collect(
            art['title'], art['summary'], art['source'], 'https://example.com/x')
        check(f'B-5 오탐 방지(지명+해외국가) 통과 — {art["title"][:40]}', ok, f'사유={reason}')
        kept = updater._filter_and_enrich([_as_db_row(art)])
        check(f'B-5b _filter_and_enrich 유지 — {art["title"][:40]}', len(kept) == 1)

    # B-6. 번역 후(한국어 제목) 상태에서도 문제 기사 차단 (교차 방어 확인)
    gatorade_ko = {'title': '게토레이, FC 바르셀로나 공식 수분 보충 파트너로 복귀',
                   'title_ko': '게토레이, FC 바르셀로나 공식 수분 보충 파트너로 복귀',
                   'summary_ko': '게토레이가 바르셀로나와 글로벌 파트너십을 체결했다.',
                   'source': 'en_prnasisa', 'url': 'https://en.prnasia.com/story/560730-0.shtml',
                   'date': '2026-12-16'}
    check('B-6 번역된 한국어 제목도 차단 (스포츠 패턴 — 영문 원제 없음)',
          len(updater._filter_and_enrich([gatorade_ko])) == 0)

    # B-7. _is_infra_article 단어 경계 수정 확인 ('port' ⊂ 'partner/imports')
    check("B-7 'port' 부분 문자열 오탐 제거 (partner/imports)",
          not _is_infra_article('Gatorade returns as hydration partner', '', ''),
          'partner 를 port 로 오인하지 않음')
    check('B-7b 정상 기사는 인프라로 인식 (port infrastructure)',
          _is_infra_article('Green transition of port infrastructure', '', ''))

    # B-8. 헬퍼 함수 직접 확인
    check('B-8 has_vietnam_signal — 베트남어 지명만 있는 기사',
          has_vietnam_signal('Hà Tĩnh: Nhà máy xử lý rác dừng hoạt động'))
    check('B-8b has_vietnam_signal — 외신(G20)은 신호 없음',
          not has_vietnam_signal('Hội nghị G20 bế mạc, thông qua tuyên bố chung Doral'))
    check('B-8c noninfra_reason / foreign_without_vietnam 공용 헬퍼 동작',
          bool(noninfra_reason('Fruit, vegetable exports rise 17.8% in H1'))
          and bool(foreign_without_vietnam('Saudi Arabia cuts oil production sharply in November'))
          and not foreign_without_vietnam('ADB, Viet Nam Sign $500 Million Loan'))

    # B-9. 12/17 유입 두바이·EU 외신 헬퍼 직접 확인
    check('B-9 두바이 에어택시 — FOREIGN_NO_VIETNAM',
          foreign_without_vietnam(PROBLEM_ARTICLES[0]['title']).startswith('FOREIGN_NO_VIETNAM'))
    check('B-9b EU 폐기물 관리 — FOREIGN_NO_VIETNAM',
          foreign_without_vietnam(PROBLEM_ARTICLES[1]['title']).startswith('FOREIGN_NO_VIETNAM'))
    check('B-9c EUA(미국 약어)·Euro 는 EU 로 오인하지 않음',
          not foreign_without_vietnam('EUA tăng cường hợp tác với Việt Nam')
          and not foreign_without_vietnam('Euro zone inflation slows in November'))

    test_december_no_false_positive()


def test_december_no_false_positive():
    """2026-12 전체 행을 새 외신 시그널(dubai·EU)로 다시 훑어 오탐이 0건인지 확인.

    판정 기준:
      · 차단 사유가 새 시그널(Dubai / EU / European / Europe / châu âu)에서 나왔는데
        베트남 신호가 없고 12/17 유입 무관 외신 2건(KNOWN_FOREIGN_NOISE_URLS)도 아니면 → 오탐
      · 기존 시그널(China·Turkey·G20 등)로 이미 차단되던 기사는 이번 변경과 무관하므로 제외
      · 새 시그널에 걸렸지만 베트남 신호가 있어 통과한 기사는 "보호된 정상 기사"로 집계
    """
    import re as _re
    print('\n[B-10] 2026-12 전체 오탐 0건 스윕 (두바이·EU 새 시그널)')

    excel = BASE_DIR / 'data' / 'database' / 'Vietnam_Infra_News_Database_Final.xlsx'
    if not excel.exists():
        print('  [SKIP] Excel DB 없음')
        return

    import openpyxl
    new_rx = _re.compile(
        r'(?<![a-z])dubai(?![a-z])|\babu\s*dhabi\b|(?<![a-z])eu(?![a-z])'
        r'|\beuropean\b|\beurope\b|\bchâu\s*âu\b', _re.IGNORECASE)
    NEW_LABELS = {'dubai', 'abu dhabi', 'eu', 'european', 'europe', 'châu âu'}

    wb = openpyxl.load_workbook(str(excel), read_only=True, data_only=True)
    ws = wb['News Database']
    rows = list(ws.iter_rows(values_only=True))
    hdr, data = rows[0], rows[1:]
    idx = {h: i for i, h in enumerate(hdr)}

    checked = matched = protected = 0
    fps, blocked_new = [], []
    for r in data:
        if not str(r[idx['Date']] or '').startswith('2026-12'):
            continue
        checked += 1
        art = {
            'title':    str(r[idx['Title_EN']] or ''),
            'title_vi': str(r[idx['Title_VI']] or ''),
            'tit_ko':   str(r[idx['Tit_ko']] or ''),
            'sum_en':   str(r[idx['sum_en']] or ''),
            'sum_ko':   str(r[idx['sum_ko']] or ''),
            'sum_vi':   str(r[idx['sum_vi']] or ''),
            'url':      str(r[idx['URL']] or ''),
        }
        text = '  '.join(art[k] for k in ('title', 'title_vi', 'tit_ko', 'sum_en', 'sum_ko', 'sum_vi'))

        reason = foreign_without_vietnam(art) or noninfra_reason(art)
        label = reason.split(':', 1)[1].strip().lower() if ':' in reason else ''

        if new_rx.search(text):
            matched += 1
            if has_vietnam_signal(text):
                protected += 1

        if label in NEW_LABELS:
            if art['url'].strip() in KNOWN_FOREIGN_NOISE_URLS:
                blocked_new.append(art['title'][:60])
                continue
            fps.append((art['url'], art['title'][:60]))
    wb.close()

    print(f'  12월 {checked}건 검사 · 새 시그널 매치 {matched}건(베트남 신호로 통과 {protected}건)')
    print(f'  새 시그널로 차단된 기사 {len(blocked_new)}건: ' + ', '.join(t[:40] for t in blocked_new))
    for url, title in fps[:10]:
        print(f'    [오탐?] {title} — {url[:70]}')
    check(f'B-10 12월 정상 기사 오탐 0건 (검사 {checked}건)', not fps, f'오탐 {len(fps)}건')


# ══════════════════════════════════════════════════════════════════════════
#  C. (선택) 실제 번역 엔진 호출
# ══════════════════════════════════════════════════════════════════════════

def test_live():
    print('\n[C] 실제 번역 엔진 1건 호출')
    ai_summarizer.reset_engine_state()
    out = ai_summarizer.AISummarizer()._translate_one(
        'Hà Nội đề xuất mở rộng vùng phát thải thấp, tăng tốc chuyển đổi giao thông xanh',
        'vi', 'ko')
    check('C-1 실제 번역 성공', bool(out), f'결과={out!r} down={sorted(ai_summarizer._ENGINE_DOWN)}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--live', action='store_true', help='실제 번역 엔진 호출 포함')
    args = ap.parse_args()

    test_translation()
    test_filters()
    if args.live:
        test_live()

    print(f'\n결과: {len(PASS)} PASS / {len(FAIL)} FAIL')
    if FAIL:
        for f in FAIL:
            print(f'  FAIL — {f}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
