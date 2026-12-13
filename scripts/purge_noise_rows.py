#!/usr/bin/env python3
"""
purge_noise_rows.py — DB에 이미 들어간 노이즈 기사 정리 (기본: 미리보기)
================================================================================
2026-12 품질 저하 대응 (v1.0, 2026-12-13)

[역할]
  News Database 에서 HTTP 오류 페이지(403/404/차단) 본문·요약을 가진 행과
  신문 지면 인덱스(예: "Tiền Phong số 346-347/2026") 행을 찾아 정리한다.
  새 파이프라인 코드(article_quality.noise_reason)와 동일한 기준을 사용한다.

[왜 필요한가]
  article_quality 필터는 "앞으로 들어올" 기사를 막는다.
  이미 들어간 행(2026-11 30건, 2026-12 15건 등)은 대시보드·MI 보고서에 계속
  "기사에 접근할 수 없습니다(403 Forbidden)" 로 노출되므로 한 번 정리가 필요하다.

[안전장치]
  - 기본은 미리보기(dry-run): 아무것도 바꾸지 않는다.
  - --apply 시 같은 폴더에 타임스탬프 백업본을 먼저 만든다.
  - Matched_Plan 등 다른 시트는 건드리지 않는다 (다음 파이프라인 실행 시 자동 재구성).

사용법:
    python3 scripts/purge_noise_rows.py                       # 미리보기 (전체)
    python3 scripts/purge_noise_rows.py --month 2026-12       # 특정 월만
    python3 scripts/purge_noise_rows.py --month 2026-12 --apply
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

from article_quality import noise_reason            # noqa: E402

DEFAULT_EXCEL = BASE_DIR / 'data' / 'database' / 'Vietnam_Infra_News_Database_Final.xlsx'
SHEET = 'News Database'


def _row_to_article(row, idx) -> dict:
    def v(key):
        i = idx.get(key)
        return str(row[i] or '').strip() if i is not None and i < len(row) else ''

    return {
        'title':      v('Title_EN'),
        'title_en':   v('Title_EN'),
        'title_vi':   v('Title_VI'),
        'title_ko':   v('Tit_ko'),
        'summary':    v('sum_en'),
        'summary_en': v('sum_en'),
        'summary_ko': v('sum_ko'),
        'sum_en':     v('sum_en'),
        'sum_ko':     v('sum_ko'),
        'url':        v('URL'),
        'source':     v('Source'),
    }


def scan(excel_path: Path, month: str = '') -> list:
    """(row_index, date, source, title, reason) 목록."""
    wb = openpyxl.load_workbook(str(excel_path), read_only=True, data_only=True)
    ws = wb[SHEET]
    headers = [str(c or '') for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    idx = {h: i for i, h in enumerate(headers)}
    date_i = idx.get('Date', 3)
    src_i = idx.get('Source', 7)

    hits = []
    for row_no, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
        if not row or not any(row):
            continue
        date_v = str(row[date_i] or '').strip()[:10] if date_i < len(row) else ''
        if month and not date_v.startswith(month):
            continue
        reason = noise_reason(_row_to_article(row, idx))
        if reason:
            title = str(row[idx.get('Title_EN', 4)] or '').strip()
            src = str(row[src_i] or '').strip() if src_i < len(row) else ''
            hits.append((row_no, date_v, src, title, reason))
    wb.close()
    return hits


def purge(excel_path: Path, hits: list, backup: bool = True) -> Path:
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
    for row_no, *_ in sorted(hits, key=lambda x: -x[0]):
        ws.delete_rows(row_no, amount=1)

    # No 컬럼 재번호 (3번째 컬럼)
    no_col = 3
    if str(ws.cell(1, no_col).value or '').strip().lower() in ('no', 'no.', '번호'):
        for n, r in enumerate(range(2, ws.max_row + 1), 1):
            ws.cell(r, no_col).value = n

    wb.save(str(excel_path))
    wb.close()
    print(f'  {len(hits)}건 삭제 후 저장: {excel_path.name}')
    return backup_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--excel', default=str(DEFAULT_EXCEL))
    ap.add_argument('--month', default='', help='YYYY-MM (비우면 전체 기간)')
    ap.add_argument('--apply', action='store_true', help='실제로 삭제 (기본은 미리보기)')
    ap.add_argument('--no-backup', action='store_true', help='백업 파일을 만들지 않음')
    args = ap.parse_args()

    excel_path = Path(args.excel)
    if not excel_path.exists():
        print(f'[ERROR] Excel DB 없음: {excel_path}')
        return 2

    hits = scan(excel_path, args.month)
    print('=' * 72)
    print(f'노이즈 기사 검사 — {excel_path.name}' + (f' (월: {args.month})' if args.month else ''))
    print('=' * 72)

    if not hits:
        print('노이즈 기사 없음 — 정리할 것이 없습니다.')
        return 0

    by_month = Counter(h[1][:7] for h in hits)
    by_reason = Counter(h[4] for h in hits)
    print(f'발견: {len(hits)}건')
    for m, n in sorted(by_month.items()):
        print(f'  {m}: {n}건')
    for r, n in by_reason.most_common():
        print(f'  사유 {r}: {n}건')
    print('-' * 72)
    for row_no, date_v, src, title, reason in hits:
        print(f'  [{reason:10s}] {date_v} | {src[:22]:22s} | {title[:60]}')

    if not args.apply:
        print('-' * 72)
        print('미리보기 모드입니다. 실제 삭제는 --apply 를 붙여 실행하세요.')
        return 0

    event_backup = purge(excel_path, hits, backup=not args.no_backup)
    print('정리 완료.' + (f' (백업: {event_backup})' if event_backup else ''))
    return 0


if __name__ == '__main__':
    sys.exit(main())
