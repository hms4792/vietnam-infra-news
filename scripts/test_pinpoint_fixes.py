#!/usr/bin/env python3
"""
test_pinpoint_fixes.py — 2026-12-27 4대 핀포인트 수정 검증 테스트
====================================================================
대상 (수집 품질 누수 25.9% · Plan_ID 오매핑 46.4% · Jina 무음 실패)

  1. 수집·적재 단계 plan_id 우회 제거
     - news_collector.NEWSDATA_MASTER_QUERIES 에 plan_id 강제 태깅이 없음
     - excel_updater._is_infra_article() 이 plan_id 만으로 통과시키지 않음
     - _filter_and_enrich() 이 plan_id 가 붙은 비인프라 기사도 제거

  2. Plan_ID 재검증 + 지역 가드 (quality_context_agent)
     - 하노이/호치민/북부 전용 플랜에 타 지역 기사 → 차단
     - score_article() 지역 가드 (같은 기사라도 지역에 따라 점수 0)
     - _invalid_plan_reason(): NON_INFRA / FOREIGN / PROVINCE_MISMATCH / OFF_TOPIC
     - run_matching() 이 DB 사본에서 오매핑 Plan_ID 는 비우고 정상 Plan_ID 는 유지

  3. 비인프라·해외 필터 보강 (article_quality)
     - 2026-12-21~25 DB 유입 비인프라 20건 + 해외 3건 차단
     - 정상 인프라 기사 오탐 0건 (제목 전용 v1.3 패턴 · 요약 꼬리문단 면역)
     - 제목 기준 해외 단독 기사(아제르바이잔/홍콩/퀴즈) 선차단

  4. Jina 무음 실패 수정 (quality_context_agent.fetch_jina_text)
     - 비-200(403 CF challenge, 429) 로그 경고 + 상태 계상
     - 200 이어도 오류 페이지면 blocked_page 계상 후 폐기
     - JINA_API_KEY 가 있으면 Authorization: Bearer 헤더

사용법:
    python3 scripts/test_pinpoint_fixes.py
"""

import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / 'scripts'))

import openpyxl                                           # noqa: E402

import article_quality as aq                              # noqa: E402
import excel_updater as eu                                # noqa: E402
import news_collector as nc                               # noqa: E402
import quality_context_agent as qca                       # noqa: E402

RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append((name, bool(cond), detail))
    mark = 'PASS' if cond else 'FAIL'
    print(f'  [{mark}] {name}' + (f'  — {detail}' if detail else ''))


def art(title, summary='', title_ko='', title_vi='', url=''):
    return {'title': title, 'title_en': title, 'title_vi': title_vi, 'title_ko': title_ko,
            'summary': summary, 'summary_en': summary, 'summary_ko': '', 'sum_en': summary,
            'sum_ko': '', 'url': url}


# ══════════════════════════════════════════════════════════════════════════
# 1. 수집·적재 단계 plan_id 우회 제거
# ══════════════════════════════════════════════════════════════════════════
def test_fix1_plan_id_bypass():
    print('\n[1] 수집·적재 plan_id 우회 제거')

    stamped = [q for q in nc.NEWSDATA_MASTER_QUERIES if q.get('plan_id')]
    check('NEWSDATA_MASTER_QUERIES 에 plan_id 강제 태깅 없음',
          len(stamped) == 0,
          f'{len(nc.NEWSDATA_MASTER_QUERIES)}개 쿼리 중 plan_id 보유 {len(stamped)}개')
    check('NEWSDATA_MASTER_QUERIES sector 정보는 유지',
          all(q.get('sector') for q in nc.NEWSDATA_MASTER_QUERIES))

    check('_is_infra_article: plan_id 있어도 비인프라(환율·iPhone) 통과 못 함',
          not eu._is_infra_article('The iPhone is worth buying even more than the iPhone Duo',
                                   '', 'VN-PWR-PDP8',
                                   'With a price from 41.49 million VND, iPhone 18 Pro Max owns an A20 Pro chip.',
                                   '아이폰은 아이폰 듀오보다 더 살 가치가 있다'))
    check('_is_infra_article: plan_id 있어도 주제 무관 기사 통과 못 함',
          not eu._is_infra_article('Bringing science and technology into mainstream economic growth',
                                   '', 'VN-TRAN-2055',
                                   "Vietnam's digital technology industry recorded strong growth, generating 215 billion USD in revenue.",
                                   ''))
    check('_is_infra_article: 정상 인프라 기사는 plan_id 없이 통과',
          eu._is_infra_article('Green transition of port infrastructure', '', ''))
    check('_is_infra_article: Long Thanh 공항 기사 통과',
          eu._is_infra_article('Simulated international flight with 200 passengers at Long Thanh airport',
                               '', '', 'Airbus A321 aircraft landed at Long Thanh airport.', ''))

    updater = eu.ExcelUpdater(Path('/tmp/_unused_pinpoint_test.xlsx'))
    leaked = updater._filter_and_enrich([{
        'title': 'Bringing science and technology into mainstream economic growth',
        'title_en': 'Bringing science and technology into mainstream economic growth',
        'summary_en': "Vietnam's digital technology industry recorded strong growth.",
        'summary_ko': '',
        'plan_id': 'VN-TRAN-2055',
        'date': '2026-12-27',
    }])
    check('_filter_and_enrich: plan_id 붙은 무관 기사 제거', len(leaked) == 0)


# ══════════════════════════════════════════════════════════════════════════
# 2. Plan_ID 재검증 + 지역 가드
# ══════════════════════════════════════════════════════════════════════════
def test_fix2_revalidation():
    print('\n[2] Plan_ID 재검증 + 지역 가드 (quality_context_agent)')

    # 지역 가드
    check('지역 가드: 롱탄공항(동나이) → VN-HAN-URBAN-2045 차단',
          not qca._plan_region_ok(
              'VN-HAN-URBAN-2045', 'Dong Nai',
              'Vietnam Proposes Delaying Long Thanh Airport Opening to 2027 to Finalize Infrastructure',
              'Vietnam Proposes Delaying Long Thanh Airport Opening to 2027'))
    check('지역 가드: 하노이 기사 → VN-HAN-URBAN-2045 허용',
          qca._plan_region_ok('VN-HAN-URBAN-2045', 'Hanoi',
                              'Hanoi has implemented many specific solutions to reduce urban flooding',
                              'Hanoi has implemented many specific solutions to reduce urban flooding'))
    check('지역 가드: 다낭 교차로 → VN-URB-METRO-2030 차단',
          not qca._plan_region_ok(
              'VN-URB-METRO-2030', 'Da Nang',
              'The most livable city in Vietnam plans to build 2 intersections at different levels',
              'The most livable city in Vietnam plans to build 2 intersections'))
    check('지역 가드: 호치민 메트로 → VN-URB-METRO-2030 허용',
          qca._plan_region_ok('VN-URB-METRO-2030', 'Ho Chi Minh City',
                              'Ho Chi Minh City metro line 2 tunnel breakthrough',
                              'Ho Chi Minh City metro line 2 tunnel breakthrough'))
    check('지역 가드: 다낭 기사 → VN-IP-NORTH-2030 차단',
          not qca._plan_region_ok('VN-IP-NORTH-2030', 'Da Nang',
                                  'Security chips, AI infrastructure, undersea fiber optic cables',
                                  'Security chips, AI infrastructure'))
    check('지역 가드: 꽝닌(북부) → VN-IP-NORTH-2030 허용',
          qca._plan_region_ok('VN-IP-NORTH-2030', 'Quang Ninh',
                              'Van Don is aiming for a new generation special economic zone',
                              'Van Don special economic zone'))
    check('지역 가드: Province 비면 판단불가 → 허용(오탐 방지)',
          qca._plan_region_ok('VN-HAN-URBAN-2045', '',
                              'Some general urban development article', 'Some general article'))

    # score_article 지역 가드
    plans = qca.load_ki()
    kd = qca.build_keyword_dict(plans)
    smart = next(p for p in kd if p['plan_id'] == 'VN-SMART-2025')
    s_ok = qca.score_article('IoT platform launched for smart city',
                             'thành phố thông minh ra mắt nền tảng IoT', '', '',
                             smart, province='Hanoi')
    s_bad = qca.score_article('IoT platform launched for smart city',
                              'thành phố thông minh ra mắt nền tảng IoT', '', '',
                              smart, province='Da Nang')
    han = next(p for p in kd if p['plan_id'] == 'VN-HAN-URBAN-2045')
    h_hanoi = qca.score_article('Đông Anh smart city', '', 'đô thị thông minh Đông Anh', '', han,
                                province='Hanoi')
    h_danang = qca.score_article('Đông Anh smart city', '', 'đô thị thông minh Đông Anh', '', han,
                                 province='Da Nang')
    check('score_article 지역 가드: 하노이 기사 점수 유지 · 다낭 표기 시 0',
          h_hanoi > 0 and h_danang == 0.0,
          f'Hanoi={h_hanoi} / DaNang={h_danang}')

    # _invalid_plan_reason
    valid = {p['plan_id'] for p in kd}
    check('무효 사유: 주택 화재 + METRO → NON_INFRA',
          qca._invalid_plan_reason('VN-URB-METRO-2030',
                                   'Fire in a 4-storey house on Christmas Eve left 4 people injured',
                                   '', '', '', '', '', 'fire house', valid) == 'NON_INFRA')
    check('무효 사유: 아제르바이잔 발전소 → FOREIGN',
          qca._invalid_plan_reason("VN-PWR-PDP8",
                                   "Azerbaijan's Sangachal Power Plant Reaches 18.5 Billion Kwh Milestone",
                                   '', '', '', '', 'Khanh Hoa',
                                   "Azerbaijan's Sangachal Power Plant", valid) == 'FOREIGN')
    check('무효 사유: 동나이 롱탄공항 + HAN → PROVINCE_MISMATCH',
          qca._invalid_plan_reason('VN-HAN-URBAN-2045',
                                   'Vietnam Proposes Delaying Long Thanh Airport Opening to 2027',
                                   '', '', '', '', 'Dong Nai',
                                   'Vietnam Proposes Delaying Long Thanh Airport Opening', valid)
          == 'PROVINCE_MISMATCH')
    check('무효 사유: 재정정책 기사 + TRAN → OFF_TOPIC',
          qca._invalid_plan_reason('VN-TRAN-2055',
                                   "Proactive fiscal management supports Vietnam's 2026 growth",
                                   '', '',
                                   'According to the WB, state budget revenue rose 15% year on year in the first nine months of 2026.',
                                   '', '',
                                   "Proactive fiscal management supports Vietnam's 2026 growth", valid)
          == 'OFF_TOPIC')
    check('무효 사유: 크리스마스 인사 + TRAN → NON_INFRA',
          qca._invalid_plan_reason('VN-TRAN-2055',
                                   'Christmas brings warmth and unity to communities building a better future',
                                   '', '', '', '', '',
                                   'Christmas brings warmth and unity', valid) == 'NON_INFRA')
    check('정상 Plan_ID: 롱탄공항 시뮬레이션 + TRAN → 무효 아님',
          qca._invalid_plan_reason('VN-TRAN-2055',
                                   'Simulated international flight with 200 passengers at Long Thanh airport',
                                   '', '', 'Airbus A321 aircraft landed at Long Thanh airport.', '',
                                   'Dong Nai', 'Simulated international flight at Long Thanh airport',
                                   valid) == '')
    check('레거시 Plan_ID(사전에 없는 값)는 건드리지 않음',
          qca._invalid_plan_reason('VN-LEGACY-9999', 'anything', '', '', '', '', '',
                                   'anything', valid) == '')

    # run_matching() end-to-end (DB 사본)
    tmpdir = Path(tempfile.mkdtemp(prefix='vn-infra-pinpoint-'))
    tmp_xlsx = tmpdir / 'db.xlsx'
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'News Database'
    headers = ['Area', 'Sector', 'No', 'Date', 'Title_EN', 'Title_VI', 'Tit_ko', 'Source',
               'Src_Type', 'Province', 'Plan_ID', 'Grade', 'URL', 'sum_ko', 'sum_en', 'sum_vi', 'QC']
    ws.append(headers)
    rows = [
        # 1) 무관 기사 + 쿼리 오매핑 TRAN → 비워야 함
        ['Urban Develop.', 'Transport', 1, '2026-12-25',
         'Bringing science and technology into mainstream economic growth', '', '', 'x', 'News',
         '', 'VN-TRAN-2055', 'MEDIUM', 'https://e/1',
         "베트남의 디지털 기술 산업이 기록적인 성장을 기록했습니다.", "Vietnam's digital technology industry recorded strong growth.", '', ''],
        # 2) 정상 롱탄공항 기사 TRAN → 유지
        ['Urban Develop.', 'Transport', 2, '2026-12-25',
         'Simulated international flight with 200 passengers at Long Thanh airport', '', '', 'x', 'News',
         'Dong Nai', 'VN-TRAN-2055', 'MEDIUM', 'https://e/2',
         '롱탄 공항에서 200명 승객 시뮬레이션 국제선 운항을 시험했습니다.',
         'Airbus A321 aircraft landed at Long Thanh airport in the ORAT program.', '', ''],
        # 3) 동나이 롱탄공항 + HAN → 지역 가드로 비워야 함
        ['Urban Develop.', 'Transport', 3, '2026-12-23',
         'Vietnam Proposes Delaying Long Thanh Airport Opening to 2027 to Finalize Infrastructure', '', '', 'x', 'News',
         'Dong Nai', 'VN-HAN-URBAN-2045', 'HIGH', 'https://e/3',
         '롱탄 국제공항 개항이 2027년 10월로 연기 제안됐습니다.',
         'The opening of Long Thanh International Airport is proposed to be delayed to October 2027.', '', ''],
        # 4) 주택 화재 + METRO → 비인프라로 비워야 함
        ['Urban Develop.', 'Smart City', 4, '2026-12-25',
         'Fire in a 4-storey house on Christmas Eve left 4 people injured', '', '', 'x', 'News',
         '', 'VN-URB-METRO-2030', 'MEDIUM', 'https://e/4',
         '호치민시 4층 주택에서 화재가 발생해 4명이 부상당했습니다.',
         'A fire broke out on the second floor of a 4-story house in Ho Chi Minh City.', '', ''],
        # 5) Plan_ID 비어 있고 키워드 매칭 가능(루프탑 태양광) → 새로 부여
        ['Energy Develop.', 'Power', 5, '2026-12-22',
         'Ha Tinh expands rooftop solar power, reducing pressure on the power grid', '', '', 'x', 'News',
         'Ha Tinh', '', '', 'https://e/5',
         '하띤성이 옥상 태양광 발전을 확대합니다.',
         'Ha Tinh expands rooftop solar power, reducing pressure on the power grid.', '', ''],
        # 6) 90일 이전 기사 + 오매핑 → 건드리지 않음
        ['Urban Develop.', 'Transport', 6, '2026-08-01',
         'Christmas brings warmth and unity to communities building a better future', '', '', 'x', 'News',
         '', 'VN-TRAN-2055', 'MEDIUM', 'https://e/6',
         '크리스마스 인사 기사.', 'Christmas brings warmth and unity.', '', ''],
    ]
    for r in rows:
        ws.append(r)
    wb.save(tmp_xlsx)

    orig = qca.EXCEL_PATH
    try:
        qca.EXCEL_PATH = tmp_xlsx
        stats = qca.run_matching(plans, kd)
    finally:
        qca.EXCEL_PATH = orig

    wb2 = openpyxl.load_workbook(tmp_xlsx, read_only=True, data_only=True)
    ws2 = wb2['News Database']
    got = [str(r[10] or '').strip() for r in ws2.iter_rows(min_row=2, values_only=True)]
    wb2.close()

    check('run_matching: 오매핑 TRAN(무관 기사) → 비움', got[0] == '', f'Plan_ID={got[0]!r}')
    check('run_matching: 정상 롱탄공항 TRAN → 유지', got[1] == 'VN-TRAN-2055', f'Plan_ID={got[1]!r}')
    check('run_matching: 동나이 롱탄공항 HAN → 비움(지역 가드)', got[2] == '', f'Plan_ID={got[2]!r}')
    check('run_matching: 주택 화재 METRO → 비움(비인프라)', got[3] == '', f'Plan_ID={got[3]!r}')
    check('run_matching: 빈 Plan_ID + 루프탑 태양광 → 전력(PDP8) 플랜 부여',
          got[4].startswith('VN-PWR-PDP8'), f'Plan_ID={got[4]!r}')
    check('run_matching: 90일 이전 행은 건드리지 않음', got[5] == 'VN-TRAN-2055', f'Plan_ID={got[5]!r}')
    check('run_matching: 통계에 정리/재배정 카운트 기록',
          stats.get('plan_cleared', 0) >= 3 and 'plan_invalid_reasons' in stats,
          f"cleared={stats.get('plan_cleared')} reasons={stats.get('plan_invalid_reasons')}")

    shutil.rmtree(tmpdir, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════
# 3. 비인프라·해외 필터 보강
# ══════════════════════════════════════════════════════════════════════════
LEAK_NON_INFRA = [
    ('Fire in a 4-storey house on Christmas Eve left 4 people injured',
     'Cháy nhà 4 tầng trong đêm Giáng sinh khiến 4 người bị thương'),
    ('The iPhone is worth buying even more than the iPhone Duo',
     'Chiếc iPhone đáng mua hơn cả iPhone Duo'),
    ('HCMC airport recovers $190,000 in cash and gold left behind by Singapore-bound passenger', ''),
    ("Over 4,000 archival records support search for fallen soldiers' remains", ''),
    ('Christmas brings warmth and unity to communities building a better future', ''),
    ('Inaugurating the monument "Uncle Ho with Border Guard soldiers"',
     'Khánh thành tượng đài "Bác Hồ với chiến sĩ Biên phòng"'),
    ('Bringing e-commerce to the commune', 'Đưa thương mại điện tử về xã'),
    ('Hanoi offers incentives to support grassroots cultural and sports facility development', ''),
    ('Vietnam, Hungary step up cooperation on security, citizen protection', ''),
    ('Da Nang bustles with festive atmosphere as New Year 2027 approaches', ''),
    ('Chinese brands target urban consumers as they expand in Vietnam', ''),
    ('Get energy and nutrition anytime with TH true FOOD sterilized sausages',
     'Nạp năng lượng và dinh dưỡng mọi lúc với xúc xích tiệt trùng TH true FOOD'),
    ('Hanoi advances cultural, sports and tourism development', ''),
    ("Vietnam Morning Monitor: Man uses false information to declare foreigners' temporary residence, "
     '3 arrested with over 7,800 synthetic drug pills', ''),
    ('Replication of effective digital transformation models in ethnic and religious affairs', ''),
    ("Vietnam's everyday heroes: Ordinary people who risked everything to save others", ''),
    ('Vietnam-EFTA trade deal expands integration opportunities ahead of 2027', ''),
    ('New support programme launched for orphans, disadvantaged young people', ''),
    ('Five localities offer higher incentives for women having two children before 35', ''),
    ('Vietnam trade projected to hit record $1.25 trillion this year', ''),
]

LEAK_FOREIGN = [
    ("Azerbaijan's Sangachal Power Plant Reaches 18.5 Billion Kwh Milestone", 'Khanh Hoa'),
    ("Hong Kong airport drops contractor over alleged rigging of world's best airport survey", ''),
    ("Which Asian country has the world's tallest hydropower dam?", ''),
]

GENUINE_INFRA = [
    'Simulated international flight with 200 passengers at Long Thanh airport',
    'Approval of 36 urgent power grid projects, with priority given to ensuring energy security',
    'Ha Tinh supports a maximum of 4 million VND/household to install rooftop solar power',
    'WB approved a loan of 683.5 million USD to support Vietnam in developing renewable energy',
    'EVN plans to invest more than VND 146,600 billion to develop the power system in 2027',
    'Potential of 9,000 MW of solar power from factory roofs in Bac Ninh',
    'Hai Phong researches using ash at the bottom of garbage incinerators to replace backfilling materials',
    'Da Nang completed converting 105 urban buses to electric vehicles',
    'Inspect and urge the progress of the Southern Quang Nam Solid Waste Treatment Area Project',
    'Thanh Hoa handled 74 flooded points, proactively responding to the rainy season in 2027',
    'Buon Kuop Hydropower Plant proactively stores water to cope with the risk of water shortage in 2027',
    'Fire safety system for metro line approved by Hanoi authorities',
    'Hanoi breaks ground on $290 million AI data center and technology complex',
    'Vietnam, Korea sign nuclear power cooperation agreement',
    'Green energy transition roadmap for industrial zones approved',
    'Trung Quốc đầu tư nhà máy điện tại Bắc Ninh',
    'Da Nang revs up Blue Whale gas-electricity project',
]


def test_fix3_quality_filters():
    print('\n[3] 비인프라·해외 필터 보강 (article_quality)')

    missed = []
    for t, vi in LEAK_NON_INFRA:
        r = aq.noninfra_reason(art(t, title_vi=vi))
        if not r:
            missed.append(t[:50])
    check(f'12/21~25 비인프라 누수 20건 전부 차단', not missed,
          f'{20 - len(missed)}/20' + (f' 누락={missed}' if missed else ''))

    missed_f = []
    for t, prov in LEAK_FOREIGN:
        a = art(t)
        a['province'] = prov
        if not aq.foreign_without_vietnam(a):
            missed_f.append(t[:50])
    check('12/21~25 해외 단독 기사 3건 전부 차단', not missed_f,
          f'{3 - len(missed_f)}/3' + (f' 누락={missed_f}' if missed_f else ''))

    fps = []
    for t in GENUINE_INFRA:
        a = art(t)
        if aq.noninfra_reason(a) or aq.foreign_without_vietnam(a):
            fps.append((t[:45], aq.noninfra_reason(a) or aq.foreign_without_vietnam(a)))
    check('정상 인프라 기사 오탐 0건', not fps,
          f'오탐 {fps}' if fps else f'정상 {len(GENUINE_INFRA)}건 통과')

    # 제목 기준 해외 선차단: 본문/메타데이터에 베트남 지명이 오태깅돼 있어도 차단
    a = art("Azerbaijan's Sangachal Power Plant Reaches 18.5 Billion Kwh Milestone",
            'The plant is located near the Caspian Sea. Khanh Hoa province officials noted...')
    check('제목 해외 단독 + 본문 지명 오태깅 → 차단',
          aq.foreign_without_vietnam(a).startswith('FOREIGN_NO_VIETNAM'))
    a2 = art('Hong Kong airport drops contractor', 'Vietnam-linked airport consultancy was mentioned in the body.')
    check('제목이 Hong Kong 으로 시작하고 제목에 베트남 신호 없음 → 차단',
          aq.foreign_without_vietnam(a2).startswith('FOREIGN_NO_VIETNAM'))
    a3 = art('Chairman of the National Assembly Tran Thanh Man received the Chairman of the Korean National Assembly')
    check('제목 중간 외국명(한국 국회)만으로는 차단하지 않음(오탐 방지)',
          aq.foreign_without_vietnam(a3) == '')

    # v1.3 패턴은 제목 전용 — VnExpress 요약 꼬리 문단에 다른 기사 구절이 붙어도 오탐 없음
    a4 = art('Da Nang revs up Blue Whale gas-electricity project',
             'The Blue Whale gas field has estimated reserves of 248 billion cubic metres. '
             'Da Nang bustles with festive atmosphere as New Year 2027 approaches.')
    check('요약 꼬리문단(다른 기사 문구)으로 오탐 없음 — v1.3 제목 전용 매칭',
          aq.noninfra_reason(a4) == '')

    # 조사/지명 포함 기사 오탐 방지
    check('“Trung Quốc đầu tư nhà máy điện tại Bắc Ninh” 통과(베트남 지명)',
          aq.foreign_without_vietnam(art('Trung Quốc đầu tư nhà máy điện tại Bắc Ninh')) == '')
    check('“Vietnam, Korea sign nuclear power cooperation” 통과',
          aq.foreign_without_vietnam(art('Vietnam, Korea sign nuclear power cooperation agreement')) == '')


# ══════════════════════════════════════════════════════════════════════════
# 4. Jina 무음 실패 수정
# ══════════════════════════════════════════════════════════════════════════
class _FakeResp:
    def __init__(self, status_code, text='', headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


def test_fix4_jina():
    print('\n[4] Jina 무음 실패 수정 (fetch_jina_text)')

    qca.reset_jina_stats()
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({'url': url, 'headers': dict(headers or {}), 'timeout': timeout})
        if 'cf' in url:
            return _FakeResp(403, 'Just a moment...', {'cf-mitigated': 'challenge'})
        if 'rate' in url:
            return _FakeResp(429, 'Too Many Requests', {})
        if 'errpage' in url:
            return _FakeResp(200, 'Title: 403 Forbidden\n\nSorry, you have been blocked\n', {})
        return _FakeResp(200, 'Real article body. ' * 20, {})

    with mock.patch('requests.get', side_effect=fake_get):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('JINA_API_KEY', None)
            r_cf = qca.fetch_jina_text('https://example.com/cf-article')
            r_429 = qca.fetch_jina_text('https://example.com/rate-article')
            r_err = qca.fetch_jina_text('https://example.com/errpage-article')
            r_ok = qca.fetch_jina_text('https://example.com/ok-article')

    check('403 CF challenge → 빈 문자열 반환', r_cf == '')
    check('429 → 빈 문자열 반환', r_429 == '')
    check('200 오류 페이지 본문 → 폐기(빈 문자열)', r_err == '')
    check('200 정상 본문 → 그대로 반환', r_ok.startswith('Real article body'))

    check('JINA_STATUS: 403 계상', qca.JINA_STATUS.get('403') == 1, str(dict(qca.JINA_STATUS)))
    check('JINA_STATUS: cf_challenge 계상', qca.JINA_STATUS.get('cf_challenge') == 1)
    check('JINA_STATUS: 429 계상', qca.JINA_STATUS.get('429') == 1)
    check('JINA_STATUS: blocked_page 계상', qca.JINA_STATUS.get('blocked_page') == 1)
    check('JINA_STATUS: 200 계상', qca.JINA_STATUS.get('200') == 2)
    summary = qca.jina_status_summary()
    check('jina_status_summary 에 상태코드 집계 포함',
          '403=1' in summary and '429=1' in summary and 'cf_challenge=1' in summary, summary)

    # 로그 경고 확인
    logger = logging.getLogger('quality_context_agent')
    with mock.patch.object(logger, 'warning', wraps=logger.warning) as wlog:
        with mock.patch('requests.get', return_value=_FakeResp(403, 'x', {'cf-mitigated': 'challenge'})):
            qca.fetch_jina_text('https://example.com/cf-article2')
        msgs = ' | '.join(str(c.args[0]) for c in wlog.call_args_list)
    check('비-200 응답은 WARNING 로그로 기록', 'HTTP 403' in msgs and 'CF challenge' in msgs, msgs[:100])

    # JINA_API_KEY 헤더
    qca.reset_jina_stats()
    calls.clear()
    with mock.patch('requests.get', side_effect=fake_get):
        with mock.patch.dict(os.environ, {'JINA_API_KEY': 'jina_test_key_123'}):
            qca.fetch_jina_text('https://example.com/ok-article')
    auth = calls[-1]['headers'].get('Authorization')
    check('JINA_API_KEY 설정 시 Authorization: Bearer 헤더 전송',
          auth == 'Bearer jina_test_key_123', str(auth))

    calls.clear()
    with mock.patch('requests.get', side_effect=fake_get):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('JINA_API_KEY', None)
            qca.fetch_jina_text('https://example.com/ok-article')
    check('JINA_API_KEY 없으면 Authorization 헤더 없음',
          'Authorization' not in calls[-1]['headers'])

    # 예외도 계상
    qca.reset_jina_stats()
    with mock.patch('requests.get', side_effect=RuntimeError('boom')):
        r = qca.fetch_jina_text('https://example.com/boom')
    check('네트워크 예외 → error 계상 + 빈 문자열',
          r == '' and qca.JINA_STATUS.get('error') == 1)


def main():
    print('=' * 72)
    print('Vietnam Infra News — 2026-12-27 4대 핀포인트 수정 검증')
    print('=' * 72)

    for fn in (test_fix1_plan_id_bypass, test_fix2_revalidation,
               test_fix3_quality_filters, test_fix4_jina):
        try:
            fn()
        except Exception as e:
            import traceback
            traceback.print_exc()
            RESULTS.append((f'{fn.__name__} 예외', False, str(e)))

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print('\n' + '=' * 72)
    print(f'결과: {passed}/{total} 통과')
    print('=' * 72)
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
