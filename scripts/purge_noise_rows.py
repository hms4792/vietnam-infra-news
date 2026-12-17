#!/usr/bin/env python3
"""
purge_noise_rows.py — DB에 이미 들어간 노이즈 기사 정리 (기본: 미리보기)
================================================================================
2026-12 품질 저하 대응 (v1.0, 2026-12-13 / v1.1, 2026-12-17)

[역할]
  News Database 에서 아래 두 종류의 노이즈 행을 찾아 정리한다.
    1) HTTP 오류 페이지(403/404/차단) 본문·요약, 신문 지면 인덱스
       (예: "Tiền Phong số 346-347/2026") — article_quality.noise_reason
    2) 무관 외신·비인프라 기사 — article_quality.foreign_without_vietnam /
       noninfra_reason  (--include-foreign 사용 시)
       예: 두바이 에어택시, EU 폐기물 관리, 중국 350MW, G20, Gatorade,
           미국산 과일·채소 수입, 싱가포르 부동산 …

  새 파이프라인 코드(news_collector.should_collect / excel_updater._filter_and_enrich)와
  동일한 기준을 사용하므로, 정리 후에는 "현재 필터가 막을 행"이 DB에 남지 않는다.

[왜 필요한가]
  article_quality 필터는 "앞으로 들어올" 기사를 막는다.
  이미 들어간 행(2026-11 30건, 2026-12 15건 등)은 대시보드·MI 보고서에 계속
  "기사에 접근할 수 없습니다(403 Forbidden)" 로 노출되므로 한 번 정리가 필요하다.

[안전장치]
  - 기본은 미리보기(dry-run): 아무것도 바꾸지 않는다.
  - --apply 시 같은 폴더에 타임스탬프 백업본을 먼저 만든다.
  - News Database 행을 지운 뒤, 같은 기사를 가리키는 Matched_Plan / Keywords History
    행도 함께 지워 시트 간 건수를 맞춘다 (--no-sync 로 끌 수 있다).
  - 삭제 후 남은 행에서 같은 필터를 다시 돌려 0건인지 자체 검증한다.

사용법:
    python3 scripts/purge_noise_rows.py                        # 미리보기 (오류·지면 노이즈)
    python3 scripts/purge_noise_rows.py --month 2026-12        # 특정 월만
    python3 scripts/purge_noise_rows.py --foreign --month 2026-12   # 무관 외신까지 포함
    python3 scripts/purge_noise_rows.py --month 2026-12 --apply    # 실제 삭제
"""

import argparse
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / 'scripts'))

import openpyxl                                     # noqa: E402

from article_quality import (                       # noqa: E402
    noise_reason, foreign_without_vietnam, noninfra_reason,
)

DEFAULT_EXCEL = BASE_DIR / 'data' / 'database' / 'Vietnam_Infra_News_Database_Final.xlsx'
SHEET = 'News Database'


def _row_to_article(row, idx) -> dict:
    def v(key):
        i = idx.get(key)
        return str(row[i] or '').strip() if i is not None and i < len(row) else ''

    return {
        'title':      v('Title_EN') or v('Title_VI'),
        'title_en':   v('Title_EN'),
        'title_vi':   v('Title_VI'),
        'title_ko':   v('Tit_ko'),
        'tit_ko':     v('Tit_ko'),
        'summary':    v('sum_en') or v('sum_vi'),
        'summary_en': v('sum_en'),
        'summary_ko': v('sum_ko'),
        'sum_en':     v('sum_en'),
        'sum_ko':     v('sum_ko'),
        'sum_vi':     v('sum_vi'),
        'url':        v('URL'),
        'source':     v('Source'),
    }


def scan(excel_path: Path, month: str = '', include_foreign: bool = False) -> list:
    """[{row, date, source, title, url, reason}, ...] 목록."""
    wb = openpyxl.load_workbook(str(excel_path), read_only=True, data_only=True)
    ws = wb[SHEET]
    headers = [str(c or '') for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    idx = {h: i for i, h in enumerate(headers)}
    date_i = idx.get('Date', 3)
    src_i = idx.get('Source', 7)
    title_i = idx.get('Title_EN', 4)
    url_i = idx.get('URL', 12)

    hits = []
    for row_no, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
        if not row or not any(row):
            continue
        date_v = str(row[date_i] or '').strip()[:10] if date_i < len(row) else ''
        if month and not date_v.startswith(month):
            continue
        article = _row_to_article(row, idx)
        reason = noise_reason(article)
        if not reason and include_foreign:
            # ★ v1.1: 무관 외신(FOREIGN_NO_VIETNAM) · 비인프라(NON_INFRA) — 현재 수집/DB 필터와 동일 기준
            reason = foreign_without_vietnam(article) or noninfra_reason(article)
        if reason:
            hits.append({
                'row':    row_no,
                'date':   date_v,
                'source': str(row[src_i] or '').strip() if src_i < len(row) else '',
                'title':  str(row[title_i] or '').strip() if title_i < len(row) else '',
                'url':    str(row[url_i] or '').strip() if url_i < len(row) else '',
                'reason': reason,
            })
    wb.close()
    return hits


def _norm_url(u: str) -> str:
    return str(u or '').strip().rstrip('/').lower()


def _sync_sheets(wb, hits: list) -> dict:
    """News Database 에서 지운 기사와 같은 기사의 Matched_Plan / Keywords History 행 삭제."""
    urls = {_norm_url(h['url']) for h in hits if h['url']}
    title_dates = {(h['title'][:60], h['date']) for h in hits if h['title']}

    removed = {'matched': 0, 'keywords': 0}

    # ── Matched_Plan: Link(17열) 또는 (Title_EN 60자, Date) 로 대조
    if 'Matched_Plan' in wb.sheetnames:
        ws_mp = wb['Matched_Plan']
        targets = []
        for r in range(3, ws_mp.max_row + 1):
            link  = _norm_url(ws_mp.cell(r, 17).value)
            title = str(ws_mp.cell(r, 5).value or '').strip()[:60]
            date_v = str(ws_mp.cell(r, 6).value or '')[:10]
            if (link and link in urls) or (title and (title, date_v) in title_dates):
                targets.append(r)
        for r in sorted(targets, reverse=True):
            ws_mp.delete_rows(r, 1)
        removed['matched'] = len(targets)

        # Row1 메타(총 건수/등급 분포) 갱신 — 파이프라인과 같은 문구 형식
        total = max(ws_mp.max_row - 2, 0)
        high_c = sum(1 for r in range(3, ws_mp.max_row + 1)
                     if str(ws_mp.cell(r, 3).value or '').upper() == 'HIGH')
        med_c  = sum(1 for r in range(3, ws_mp.max_row + 1)
                     if str(ws_mp.cell(r, 3).value or '').upper() == 'MEDIUM')
        pol_c  = sum(1 for r in range(3, ws_mp.max_row + 1)
                     if str(ws_mp.cell(r, 3).value or '').upper() == 'POLICY')
        meta = (f"★ SA-7 맥락 확정 기사 {total}건 | "
                f"HIGH(노란)={high_c} MEDIUM(연파랑)={med_c} POLICY(연녹)={pol_c}")
        try:
            ws_mp.cell(1, 1).value = meta
        except Exception:
            pass

    # ── Keywords History: News Database 에서 전량 재생성 (파이프라인과 동일 함수)
    #    행 단위 대조는 같은 제목·날짜의 다른 기사를 함께 지울 수 있어 사용하지 않는다.
    removed['keywords'] = 0

    return removed


def _refresh_summary(wb) -> None:
    """Summary/Stats 배너 숫자와 Keywords History 를 남은 행 기준으로 재생성 (excel_updater 와 동일 로직)."""
    try:
        from excel_updater import ExcelUpdater
        updater = ExcelUpdater(DEFAULT_EXCEL)
        updater._update_summary(wb, 0)
        updater._update_stats(wb)
        if 'Keywords History' in wb.sheetnames:
            updater._rebuild_keywords_history(wb)
    except Exception as e:                                  # pragma: no cover
        print(f'  [경고] Summary/Stats/Keywords History 갱신 실패: {str(e)[:80]}')


def purge(excel_path: Path, hits: list, backup: bool = True, sync: bool = True) -> Path:
    if backup:
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        backup_path = excel_path.with_name(f'{excel_path.stem}.backup_{stamp}{excel_path.suffix}')
        shutil.copy2(excel_path, backup_path)
        print(f'  백업 생성: {backup_path.name}')
    else:
        backup_path = None

    wb = openpyxl.load_workbook(str(excel_path))
    ws = wb[SHEET]

    # 아래에서부터 삭제해야 행 번호가 밀리지 않는다
    for row_no in sorted((h['row'] for h in hits), reverse=True):
        ws.delete_rows(row_no, amount=1)

    # No 컬럼 재번호 (3번째 컬럼)
    no_col = 3
    if str(ws.cell(1, no_col).value or '').strip().lower() in ('no', 'no.', '번호'):
        for n, r in enumerate(range(2, ws.max_row + 1), 1):
            ws.cell(r, no_col).value = n

    if sync:
        removed = _sync_sheets(wb, hits)
        print(f'  함께 정리: Matched_Plan {removed["matched"]}건 / Keywords History 재생성')
        _refresh_summary(wb)

    wb.save(str(excel_path))
    wb.close()
    print(f'  {len(hits)}건 삭제 후 저장: {excel_path.name} (남은 기사 {ws.max_row - 1}건)')
    return backup_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--excel', default=str(DEFAULT_EXCEL))
    ap.add_argument('--month', default='', help='YYYY-MM (비우면 전체 기간)')
    ap.add_argument('--foreign', action='store_true',
                    help='무관 외신·비인프라 기사도 대상에 포함 (foreign_without_vietnam / noninfra_reason)')
    ap.add_argument('--apply', action='store_true', help='실제로 삭제 (기본은 미리보기)')
    ap.add_argument('--no-backup', action='store_true', help='백업 파일을 만들지 않음')
    ap.add_argument('--no-sync', action='store_true', help='Matched_Plan/Keywords History 동기화 생략')
    args = ap.parse_args()

    excel_path = Path(args.excel)
    if not excel_path.exists():
        print(f'[ERROR] Excel DB 없음: {excel_path}')
        return 2

    hits = scan(excel_path, args.month, include_foreign=args.foreign)
    print('=' * 72)
    print(f'노이즈 기사 검사 — {excel_path.name}'
          + (f' (월: {args.month})' if args.month else '')
          + (' [무관 외신 포함]' if args.foreign else ''))
    print('=' * 72)

    if not hits:
        print('노이즈 기사 없음 — 정리할 것이 없습니다.')
        return 0

    by_month = Counter(h['date'][:7] for h in hits)
    by_reason = Counter(h['reason'].split(':')[0] for h in hits)
    print(f'발견: {len(hits)}건')
    for m, n in sorted(by_month.items()):
        print(f'  {m}: {n}건')
    for r, n in by_reason.most_common():
        print(f'  사유 {r}: {n}건')
    print('-' * 72)
    for h in hits:
        print(f"  [{h['reason'][:28]:28s}] {h['date']} | {h['source'][:22]:22s} | {h['title'][:60]}")

    if not args.apply:
        print('-' * 72)
        print('미리보기 모드입니다. 실제 삭제는 --apply 를 붙여 실행하세요.')
        return 0

    event_backup = purge(excel_path, hits, backup=not args.no_backup, sync=not args.no_sync)
    print('정리 완료.' + (f' (백업: {event_backup})' if event_backup else ''))

    # 자체 검증: 같은 조건으로 다시 스캔해 0건인지 확인
    left = scan(excel_path, args.month, include_foreign=args.foreign)
    print(f'  재검사: 남은 노이즈 {len(left)}건' + ('  ✅' if not left else '  ⚠ 확인 필요'))
    return 0 if not left else 1


if __name__ == '__main__':
    sys.exit(main())
