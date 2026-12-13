"""
main.py — v7.3 (Gemini Collector 연동 버전)
파이프라인 실행 순서 (변경 금지):
  Step1: collect_news() + collect_gemini_articles() ← news_collector.py & gemini_collector.py
  Step2: AISummarizer().process_articles()          ← scripts/ai_summarizer.py
  Step3: ExcelUpdater.update_all()                 ← scripts/excel_updater.py
  Step4: build_dashboard()                         ← scripts/build_dashboard.py
"""

import os
import sys
import logging
import argparse
import signal # [추가] 운영체제 시그널 감지용
from datetime import datetime

# ==========================================
# [추가] 강제 종료 방어막 (Graceful Shutdown)
# 시스템이 타임아웃 등으로 강제 종료 시그널(SIGTERM)을 보냈을 때,
# 즉사하지 않고 열려있는 파일들을 안전하게 정리하기 위한 장치
# ==========================================
def graceful_exit_handler(signum, frame):
    logging.warning(f"\n🚨 시스템 강제 종료 시그널({signum}) 수신! 즉시 작업을 중단하고 안전하게 종료합니다.")
    logging.warning("데이터 손상을 막기 위해 프로세스를 강제 중지합니다.")
    sys.exit(1)

# GitHub Actions 등이 보내는 강제 종료 신호(SIGTERM, SIGINT)를 감지하여 위 함수를 실행
try:
    signal.signal(signal.SIGINT, graceful_exit_handler)
    signal.signal(signal.SIGTERM, graceful_exit_handler)
except ValueError:
    pass # 메인 스레드가 아닌 곳에서 실행될 때의 오류 무시
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
)
logger = logging.getLogger('main')

# ── 경로 설정 ─────────────────────────────────────────────
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR    = os.path.dirname(SCRIPTS_DIR)   

EXCEL_PATH    = os.path.join(ROOT_DIR, 'data', 'database',
                              'Vietnam_Infra_News_Database_Final.xlsx')
TEMPLATE_PATH = os.path.join(ROOT_DIR, 'templates', 'dashboard_template.html')
OUTPUT_PATH   = os.path.join(ROOT_DIR, 'docs', 'index.html')

# scripts/ 폴더를 import 경로에 추가
sys.path.insert(0, SCRIPTS_DIR)

from news_collector   import collect_news
from gemini_collector import collect_gemini_articles  # [추가] Gemini 수집기 연동
from ai_summarizer    import AISummarizer
from excel_updater    import ExcelUpdater
from build_dashboard  import build_dashboard
from article_quality  import noise_reason  # ★ v7.4: 오류 페이지·지면 인덱스 차단


def main(hours_back: int = 24):
    start = datetime.utcnow()
    logger.info('=' * 60)
    logger.info(f'Vietnam Infra News Pipeline v7.3 시작 (최근 {hours_back}시간)')
    logger.info(f'EXCEL_PATH: {EXCEL_PATH}')
    logger.info('=' * 60)

    # ── Step 1: 뉴스 수집 (RSS/NewsData + Gemini 통합) ─────────
    logger.info('[Step 1/4] 뉴스 수집 (News + Gemini)...')
    try:
        articles = collect_news(hours_back=hours_back)
        
        # Gemini API 키가 존재하는 경우 보완 수집 병합 실행
        gemini_key = os.environ.get('GEMINI_API_KEY', '').strip()
        if gemini_key:
            gemini_articles = collect_gemini_articles(gemini_key)
            logger.info(f'  Gemini 보완 수집 완료: {len(gemini_articles)}건')
            articles.extend(gemini_articles)
        else:
            logger.warning('GEMINI_API_KEY 미설정으로 Gemini 수집 생략')
            
        logger.info(f'  통합 수집 완료: 총 {len(articles)}건')
    except Exception as e:
        logger.error(f'Step 1 실패: {e}')
        sys.exit(1)

    if not articles:
        logger.warning('수집 기사 없음 — 종료')
        return

    # ── Step 2: 번역/요약 (Google Translate) 및 자가 정화 ─────────
    logger.info('[Step 2/4] 번역/요약 (Google Translate) 및 자가 정화...')
    try:
        summarizer = AISummarizer()
        articles   = summarizer.process_articles(articles)
        
        # --- [추가] Sum_ko 기반 자가 정화 루프 (DB 삽입 전 노이즈 제거) ---
        rejection_signals = [
            "무관함", "부적합합니다", "연관성이 명확하지 않습니다", 
            "직접적 연관성 확인 불가", "진행 상황 파악 불가"
        ]
        
        cleaned_articles = []
        for art in articles:
            sum_ko_text = art.get('sum_ko', '')

            # ★ v7.4 (2026-12-13): 403/404 오류 페이지·신문 지면 인덱스 기사 차단
            #   (본문 스크레이프 실패분이 "기사에 접근할 수 없습니다" 요약으로 DB에 들어오는 것 방지)
            noise = noise_reason(art)
            if noise:
                logger.info(f"  [자가 정화] 노이즈 기사 제거({noise}): {art.get('title', '')[:40]}...")
                continue

            # 요약문에 부정적 시그널이 포함되어 있는지 확인
            if any(signal in sum_ko_text for signal in rejection_signals):
                logger.info(f"  [자가 정화] 무관 기사 필터링됨: {art.get('title', '')[:30]}...")
                continue  # 엑셀에 저장하지 않고 버림
                
            cleaned_articles.append(art)
            
        articles = cleaned_articles
        # -----------------------------------------------------------
        
        logger.info(f'  번역 및 자가 정화 완료 (최종 {len(articles)}건 통과)')
    except Exception as e:
        logger.warning(f'번역 및 정화 일부 실패 (원문 유지): {e}')

    # ── Step 3: Excel 업데이트 ───────────────────────────────
    logger.info('[Step 3/4] Excel DB 업데이트...')
    if not os.path.exists(EXCEL_PATH):
        logger.error(f'Excel 없음: {EXCEL_PATH}')
        sys.exit(1)

    try:
        updater = ExcelUpdater(EXCEL_PATH)
        updater.update_all(articles)
        logger.info('  Excel 업데이트 완료')
    except Exception as e:
        logger.warning(f"[Step 3 경고] Excel 업데이트 실패했으나 계속 진행: {e}")

    # ── Step 4: Dashboard 재생성 ─────────────────────────────
    logger.info('[Step 4/4] Dashboard 재생성...')
    try:
        build_dashboard(
            excel_path    = EXCEL_PATH,
            template_path = TEMPLATE_PATH,
            output_path   = OUTPUT_PATH,
        )
        logger.info('  Dashboard 완료')
    except Exception as e:
        logger.error(f'Step 4 실패 (Dashboard): {e}')

    elapsed = (datetime.utcnow() - start).total_seconds()
    logger.info(f'완료: {elapsed:.1f}초 | 통합 수집 {len(articles)}건')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--hours', type=int, default=24)
    args = parser.parse_args()
    main(hours_back=args.hours)
