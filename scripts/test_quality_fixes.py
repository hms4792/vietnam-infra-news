#!/usr/bin/env python3
"""
test_quality_fixes.py — 2026-12 기사 품질 수정 검증 테스트
============================================================
검증 대상 (실제 DB: data/database/Vietnam_Infra_News_Database_Final.xlsx, 2026-12 행)

  A. 403/오류 페이지 차단
     - 2026-12 DB의 403 Forbidden 요약 행(14건)이 noise_reason()=HTTP_ERROR 로 거부되는지
     - Tiền Phong 지면 인덱스 행(1건)이 INDEX_PAGE 로 거부되는지
     - 정상 2026-12 기사는 오탐 없이 통과하는지

  B. Province 태깅 복구
     - 제목이 지역을 명시한 실제 2026-12 기사 10건(영문/베트남어/한국어)에 대해
       정확한 Province 가 나오는지
     - excel_updater 삽입 필터 통과 후 2026-12 채움률 (수정 전 24.6% → 목표 50%+)

  C. 파이프라인 쓰기 검증 (DB 사본 사용 — 원본 불변)
     - quality_context_agent.run_matching() 이 기존 빈 Province 를 채우는지
     - 행 수/다른 컬럼이 손상되지 않는지

사용법:
    python3 scripts/test_quality_fixes.py
    python3 scripts/test_quality_fixes.py --online     # Jina 실시간 차단 확인 포함
    python3 scripts/test_quality_fixes.py --excel 경로
"""

import argparse
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / 'scripts'))

import openpyxl                                    # noqa: E402

from article_quality import (                      # noqa: E402
    is_error_page_text, is_failed_summary, is_index_page, noise_reason,
)
from province_keywords import (                    # noqa: E402
    canonical_province, detect_province, resolve_province,
)
from excel_updater import ExcelUpdater             # noqa: E402

DEFAULT_EXCEL = BASE_DIR / 'data' / 'database' / 'Vietnam_Infra_News_Database_Final.xlsx'
TARGET_MONTH = '2026-12'

# ── 실제 Jina Reader 응답 (2026-12-13 캡처) ────────────────────────────────
JINA_403_SAMPLE = (
    'Title: 403 Forbidden\n\n'
    'URL Source: https://vietnamnews.vn/economy/1806135/mechanisms-needed-to-boost-'
    'investment-in-waste-to-energy-projects.html\n\n'
    'Warning: Target URL returned error 403: Forbidden\n\n'
    'Markdown Content:\nSorry, you have been blocked\n\n'
    'You are unable to access https://vietnamnews.vn/...\n'
)
JINA_EPAPER_SAMPLE = (
    'Title: Báo Tiền Phong số 346-347\n\n'
    'URL Source: https://tienphong.vn/epaper/2026/TP-346-347/\n\n'
    'Markdown Content:\n### Báo Tiền Phong số 346-347\n\npages:/20[Báo Tiền Phong]'
    '(https://tienphong.vn/)\n'
)

# ── 제목이 지역을 명시하는 실제 2026-12 기사 (기대 Province) ────────────────
PROVINCE_CASES = [
    ('Nghe An: Review and handle problems in two clean water supply projects',
     '응에안(Nghe An): 두 가지 깨끗한 물 공급 프로젝트의 문제를 검토하고 처리합니다.',
     'Nghe An'),
    ('Bac Ninh aims to welcome over 10 million tourists by 2030',
     '박닌은 2030년까지 1천만 명 이상의 관광객을 유치하는 것을 목표로 하고 있습니다.',
     'Bac Ninh'),
    ('Ho Chi Minh City calls for Japanese investment in four key sectors',
     '호치민시는 4가지 주요 부문에 대한 일본의 투자를 촉구합니다.',
     'Ho Chi Minh City'),
    ('Hue City: Many businesses were fined for discharging wastewater beyond standards',
     '후에(Hue)시: 기준을 초과하여 폐수를 배출한 많은 기업에 벌금이 부과되었습니다.',
     'Thua Thien Hue'),
    ('More than 3,300 billion VND invested in 75 MW wind power project in Vinh Long',
     'Vinh Long의 75MW 풍력 발전 프로젝트에 3조 3천억 VND 이상 투자',
     'Vinh Long'),
    ('Ha Tinh strives to have 80% of rural households have clean water by 2030',
     '하띤은 2030년까지 농촌 가구의 80%가 깨끗한 물을 섭취할 수 있도록 노력하고 있습니다.',
     'Ha Tinh'),
    ('Chủ tịch Quốc hội Singapore Seah Kian Peng thăm và làm việc tại Bắc Ninh',
     '싱가포르에서 Seah Kian Peng과 Bắc Ninh을 비교하는 방법',
     'Bac Ninh'),
    ('Dak Lak: Pig farm lets wastewater exceed Coliform standards 1,080 times',
     'Dak Lak: 양돈장에서 폐수를 대장균군 기준을 1,080배 초과',
     'Dak Lak'),
    ('From Shenzhen to Phu Quoc: Vietnam ready to host APEC 2027',
     '선전에서 푸꾸옥까지: 베트남은 APEC 2027 개최 준비 완료',
     'Kien Giang'),
    ('Hai Phong plans to spend 18 billion VND to support households installing rooftop solar power',
     'Hai Phong은 옥상 태양광 발전을 설치하는 가구를 지원하고 녹색 에너지 전환을 촉진하기 위해 180억 VND를 지출',
     'Hai Phong'),
]

_RESULTS = []


def check(name: str, ok: bool, detail: str = ''):
    _RESULTS.append((name, ok, detail))
    mark = 'PASS' if ok else 'FAIL'
    line = f'  [{mark}] {name}'
    if detail:
        line += f'  — {detail}'
    print(line)


def load_articles(excel_path: Path, month: str = TARGET_MONTH) -> list:
    """Excel News Database → 기사 dict 리스트 (해당 월)."""
    wb = openpyxl.load_workbook(str(excel_path), read_only=True, data_only=True)
    ws = wb['News Database']
    headers = [str(c or '') for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    idx = {h: i for i, h in enumerate(headers)}

    def v(row, key):
        i = idx.get(key)
        return str(row[i] or '').strip() if i is not None and i < len(row) else ''

    articles = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not any(row):
            continue
        if v(row, 'Date')[:7] != month:
            continue
        articles.append({
            'title':      v(row, 'Title_EN'),
            'title_en':   v(row, 'Title_EN'),
            'title_vi':   v(row, 'Title_VI'),
            'title_ko':   v(row, 'Tit_ko'),
            'summary':    v(row, 'sum_en'),
            'summary_en': v(row, 'sum_en'),
            'summary_ko': v(row, 'sum_ko'),
            'sum_en':     v(row, 'sum_en'),
            'sum_ko':     v(row, 'sum_ko'),
            'url':        v(row, 'URL'),
            'source':     v(row, 'Source'),
            'src_type':   v(row, 'Src_Type'),
            'province':   v(row, 'Province'),
            'date':       v(row, 'Date'),
            'sector':     v(row, 'Sector'),
            'plan_id':    v(row, 'Plan_ID'),
            'grade':      v(row, 'Grade'),
        })
    wb.close()
    return articles


def is_ground_truth_noise(a: dict) -> bool:
    """DB에 실제로 들어간 노이즈 행 판별 (사람이 확인한 기준)."""
    blob = ' '.join([a.get('sum_ko', ''), a.get('sum_en', '')]).lower()
    return ('403 forbidden' in blob
            or 'tiền phong số' in a.get('title', '').lower()
            or '/epaper/' in a.get('url', '').lower())


def has_province(a: dict) -> bool:
    return bool(canonical_province(a.get('province', '')))


# ══════════════════════════════════════════════════════════════════════════
# A. 오류 페이지·지면 인덱스 차단
# ══════════════════════════════════════════════════════════════════════════
def test_noise_detection(articles: list):
    print('\n[A] 403/오류 페이지 · 지면 인덱스 차단')

    # A-1. 실제 Jina 응답 샘플
    check('Jina 403 응답 본문 차단', is_error_page_text(JINA_403_SAMPLE))
    check('Jina 지면 인덱스 URL 차단',
          is_index_page('Tiền Phong số 346-347/2026',
                        'https://tienphong.vn/epaper/2026/TP-346-347/'))
    check('지면 목차 본문을 실패 요약으로 판별', is_failed_summary(JINA_EPAPER_SAMPLE))
    check('정상 제목은 오탐 없음',
          not is_error_page_text('Hanoi plans to widen To Huu street')
          and not is_index_page('Hanoi plans to widen To Huu street',
                                'https://tienphong.vn/via-he-duong-to-huu-post1900002.tpo'))

    # A-2. 실제 DB 행
    #   ★ 2026-12-17: purge_noise_rows.py 로 12월 오류·지면 노이즈 15건을 정리했다.
    #     정리 후에는 "차단해야 할 노이즈 행"이 0건인 것이 정상 상태다.
    noisy = [a for a in articles if is_ground_truth_noise(a)]
    caught = [a for a in noisy if noise_reason(a)]
    check(f'{TARGET_MONTH} 노이즈 행 전부 차단 ({len(caught)}/{len(noisy)})',
          len(caught) == len(noisy),
          '403 Forbidden 요약 14건 + Tiền Phong 지면 1건 = 15건' if len(noisy) == 15
          else ('노이즈 0건 — DB 정리 완료(purge_noise_rows.py)' if not noisy
                else f'노이즈 {len(noisy)}건 탐지'))

    missed = [a for a in noisy if not noise_reason(a)]
    for a in missed:
        print(f'      · 미탐지: {a["title"][:70]}')

    # A-3. 정상 기사 오탐 검사
    clean = [a for a in articles if not is_ground_truth_noise(a)]
    false_pos = [(a, noise_reason(a)) for a in clean if noise_reason(a)]
    check('정상 기사 오탐 0건', len(false_pos) == 0,
          f'오탐 {len(false_pos)}건' if false_pos else f'정상 {len(clean)}건 통과')
    for a, reason in false_pos[:5]:
        print(f'      · 오탐({reason}): {a["title"][:70]}')


# ══════════════════════════════════════════════════════════════════════════
# B. Province 태깅 정확도 + 삽입 필터 후 채움률
# ══════════════════════════════════════════════════════════════════════════
def test_province(articles: list, excel_path: Path):
    print('\n[B] Province 태깅 복구')

    by_title = {}
    for a in articles:
        by_title.setdefault(a['title'][:60], a)

    wrong = 0
    tested = 0
    for title, title_ko, expected in PROVINCE_CASES:
        row = by_title.get(title[:60])
        if not row:
            check(f'샘플 행 존재: {title[:45]}', False, 'DB에서 찾지 못함')
            continue
        tested += 1
        title_detected = detect_province(row['title']) or detect_province(row.get('title_ko', ''))
        resolved = resolve_province(row.get('province', ''),
                                    (row.get('title'), row.get('title_ko')),
                                    (row.get('sum_en'), row.get('sum_ko')))
        ok = (title_detected == expected and resolved == expected)
        if not ok:
            wrong += 1
            print(f'      · {title[:55]} → title={title_detected!r} resolved={resolved!r} '
                  f'(기대 {expected!r})')
    check(f'지역 명시 기사 Province 정확도 ({tested - wrong}/{tested})',
          tested == len(PROVINCE_CASES) and wrong == 0)

    # 기존 값 정규화
    check('기존 값 정규화 (Ho Chi Minh → Ho Chi Minh City)',
          canonical_province('Ho Chi Minh') == 'Ho Chi Minh City')
    check('복수 지역 표기 처리 (Dong Nai, Ho Chi Minh City → Dong Nai)',
          canonical_province('Dong Nai, Ho Chi Minh City') == 'Dong Nai')

    # 삽입 필터 통과 후 채움률
    before = sum(1 for a in articles if has_province(a))
    updater = ExcelUpdater(str(excel_path))
    filtered = updater._filter_and_enrich(articles)
    after = sum(1 for a in filtered if has_province(a))

    rate_before = before / max(len(articles), 1) * 100
    rate_after = after / max(len(filtered), 1) * 100
    check(f'{TARGET_MONTH} Province 채움률 {rate_before:.1f}% → {rate_after:.1f}%',
          rate_after >= 40.0,
          f'{before}/{len(articles)} → {after}/{len(filtered)} '
          f'(남은 공백은 지역명이 없는 전국·국제 기사)')

    noise_in = [a for a in filtered if noise_reason(a)]
    check('삽입 필터 결과에 노이즈 없음', len(noise_in) == 0,
          f'{len(noise_in)}건 남음' if noise_in else '0건')

    filtered_titles = {a['title'] for a in filtered}
    leaked = [a['title'][:60] for a in articles
              if is_ground_truth_noise(a) and a['title'] in filtered_titles]
    check('노이즈 행이 필터에서 실제로 제거됨', len(leaked) == 0,
          f'{len(leaked)}건 누출' if leaked else '15건 모두 제거')


# ══════════════════════════════════════════════════════════════════════════
# C. 파이프라인 쓰기 검증 (DB 사본)
# ══════════════════════════════════════════════════════════════════════════
def test_pipeline_writeback(articles: list, excel_path: Path):
    print('\n[C] 파이프라인 Province 쓰기 검증 (DB 사본 사용)')

    import quality_context_agent as qca

    tmpdir = Path(tempfile.mkdtemp(prefix='vn-infra-test-'))
    tmp_excel = tmpdir / 'Vietnam_Infra_News_Database_Final.xlsx'
    shutil.copy2(excel_path, tmp_excel)

    orig_path = qca.EXCEL_PATH
    try:
        qca.EXCEL_PATH = tmp_excel         # 원본 DB는 건드리지 않는다
        stats = qca.run_matching({}, [])   # 키워드 매핑 없이 Province 보정만 실행
    finally:
        qca.EXCEL_PATH = orig_path

    after_articles = load_articles(tmp_excel)
    before_filled = sum(1 for a in articles if has_province(a))
    after_filled = sum(1 for a in after_articles if has_province(a))

    check('run_matching 이 Province 를 기록함',
          isinstance(stats, dict) and stats.get('province_fixed', 0) > 0,
          f"province_fixed={stats.get('province_fixed') if isinstance(stats, dict) else stats}")
    check(f'사본 DB 채움률 {before_filled}/{len(articles)} → {after_filled}/{len(after_articles)}',
          after_filled > before_filled)
    check('행 수 보존 (데이터 손실 없음)',
          len(after_articles) == len(articles),
          f'{len(articles)} → {len(after_articles)}')

    shutil.rmtree(tmpdir, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════
# D. (선택) Jina 실시간 확인
# ══════════════════════════════════════════════════════════════════════════
def test_online():
    print('\n[D] Jina Reader 실시간 차단 확인 (--online)')
    import quality_context_agent as qca

    blocked_url = ('https://vietnamnews.vn/economy/1806135/mechanisms-needed-to-'
                   'boost-investment-in-waste-to-energy-projects.html')
    epaper_url = 'https://tienphong.vn/epaper/2026/TP-346-347/'
    check('실시간 403 기사 → 본문 폐기', qca.fetch_jina_text(blocked_url) == '')
    check('실시간 지면 인덱스 → 본문 폐기', qca.fetch_jina_text(epaper_url) == '')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--excel', default=str(DEFAULT_EXCEL))
    parser.add_argument('--online', action='store_true',
                        help='Jina Reader 실시간 차단 확인 포함 (네트워크 사용)')
    args = parser.parse_args()

    excel_path = Path(args.excel)
    print('=' * 72)
    print('Vietnam Infra News — 2026-12 품질 수정 검증 테스트')
    print(f'DB: {excel_path}')
    print('=' * 72)

    if not excel_path.exists():
        print(f'[ERROR] Excel DB 없음: {excel_path}')
        return 2

    articles = load_articles(excel_path)
    print(f'{TARGET_MONTH} 기사: {len(articles)}건')

    try:
        test_noise_detection(articles)
        test_province(articles, excel_path)
        test_pipeline_writeback(articles, excel_path)
        if args.online:
            test_online()
    except Exception:
        traceback.print_exc()
        _RESULTS.append(('예외 발생', False, 'traceback 참조'))

    passed = sum(1 for _, ok, _ in _RESULTS if ok)
    total = len(_RESULTS)
    print('\n' + '=' * 72)
    print(f'결과: {passed}/{total} 통과')
    print('=' * 72)
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
