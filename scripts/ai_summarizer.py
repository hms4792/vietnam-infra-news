"""
ai_summarizer.py  ── v3.1 (2026-12-16)
===================================================
역할: 수집된 기사 번역/요약 처리

변경 이력:
  v3.1: 번역 전면 실패(런 #49721893411, 0/39건) 보완
    - 병렬 워커 8 → 2 (동시 요청 폭주로 인한 Google 429 완화)
    - 기사별 지터(0.2~0.5초)로 요청 분산
    - 엔진별 실패를 log.warning 으로 남겨 다음 런에서 원인 추적 가능
    - Google 이 429 로 계속 막히면 보조 호스트(clients5) 시도 후,
      이번 실행 동안 Google 을 건너뛰는 서킷브레이커 추가
    - 모든 엔진 실패 시 Gemini(v1beta, gemini-2.5-flash) REST 폴백 추가
      (GEMINI_API_KEY 가 있을 때만 동작 — requests 만 사용, 패키지 추가 없음)
    - 통계에 gemini 항목 추가

  v3.0: 번역 성공률 대폭 개선
    - Google Translate: 지수 백오프(Exponential Backoff) 재시도 3회
    - User-Agent 로테이션으로 차단 우회
    - LibreTranslate (무료 공개 API) fallback 추가
    - MyMemory API 재정비 (문장 분할 + 병합)
    - 번역 캐시 (session 내 중복 번역 방지)
    - DeepL 의존성 완전 제거 (차단됨)
    - 영문 기사: 영→한 번역만 수행 (EN 원본 보존)
    - 통계 로그: 번역 엔진별 성공 건수 출력

영구 제약:
  - Anthropic API 번역 금지 (GitHub Actions 연결 오류)
  - EMAIL_USERNAME / EMAIL_PASSWORD 시크릿 유지
"""

import logging
import os
import random
import re
import time
from typing import Optional

import requests

# ── 로깅 ──────────────────────────────────────────────────────────────────
log = logging.getLogger('ai_summarizer')
if not log.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        datefmt='%H:%M:%S'
    )

# ══════════════════════════════════════════════════════════════════════════
#  번역 엔진 설정
# ══════════════════════════════════════════════════════════════════════════

# Google Translate 비공식 API (무료, rate limit 있음)
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

# Google Translate 대체 호스트 (translate_a/single 이 429 일 때만 사용)
GOOGLE_TRANSLATE_MIRROR_URL = "https://clients5.google.com/translate_a/t"

# MyMemory API (무료, 1000 words/day per IP)
MYMEMORY_URL = "https://api.mymemory.translated.net/get"

# Gemini REST 폴백 (GitHub Actions Step 7 env 에 GEMINI_API_KEY 전달됨)
GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_TRANSLATE_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)

# 번역 엔진 이름 → 프롬프트에 쓸 언어명
LANG_NAMES = {
    "ko": "Korean", "en": "English", "vi": "Vietnamese",
    "auto": "the source",
}

# 베트남어 고유 문자 (성조·특수문자) — 언어 감지 보조
_VI_MARKERS = set(
    'ăâđêôơưĂÂĐÊÔƠƯ'
    'áàảãạắằẳẵặấầẩẫậéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ'
)

# LibreTranslate 공개 인스턴스 목록 (백업용)
# 참조: https://github.com/LibreTranslate/LibreTranslate
LIBRETRANSLATE_INSTANCES = [
    "https://libretranslate.com",          # 공식 (무료 플랜 제한적)
    "https://translate.fedilab.app",        # 커뮤니티 인스턴스
    "https://lt.vern.cc",                   # 커뮤니티 인스턴스
]

# User-Agent 풀 (로테이션으로 차단 우회)
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) Gecko/20100101 Firefox/124.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
]

# 번역 결과 캐시 (session 내 중복 방지)
_TRANSLATION_CACHE: dict[str, str] = {}

# ── 이번 실행에서 이미 실패가 확인된 엔진 (서킷브레이커) ─────────────────
#   429/쿼터 소진/접속 불가가 확인된 엔진은 기사마다 재시도하지 않는다.
#   (런 #49721893411 처럼 전 기사가 같은 이유로 실패할 때 소요 시간을 줄이고
#    정상 동작하는 폴백(Gemini)으로 즉시 넘어가기 위한 장치)
_ENGINE_DOWN: set[str] = set()
_WARNED: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    """같은 원인은 실행당 1회만 WARNING, 이후는 DEBUG."""
    if key in _WARNED:
        log.debug(message)
        return
    _WARNED.add(key)
    log.warning(message)


def reset_engine_state() -> None:
    """테스트/재시도용 — 엔진 상태 초기화."""
    _ENGINE_DOWN.clear()
    _WARNED.clear()
    _TRANSLATION_CACHE.clear()


# ══════════════════════════════════════════════════════════════════════════
#  핵심 번역 함수
# ══════════════════════════════════════════════════════════════════════════

def _google_translate(text: str, src: str, tgt: str, retry: int = 3) -> Optional[str]:
    """
    Google Translate 비공식 API 호출.
    
    지수 백오프(Exponential Backoff):
      - 1회 실패: 2초 대기 후 재시도
      - 2회 실패: 4초 대기 후 재시도
      - 3회 모두 실패: None 반환
    
    User-Agent 로테이션: 매 호출마다 다른 UA 사용
    """
    if not text or not text.strip():
        return None
    if 'google' in _ENGINE_DOWN:
        return None

    cache_key = f"google|{src}|{tgt}|{text[:100]}"
    if cache_key in _TRANSLATION_CACHE:
        return _TRANSLATION_CACHE[cache_key]

    params = {
        "client": "gtx",       # gtx = 비공식 클라이언트 식별자
        "sl": src,             # source language
        "tl": tgt,             # target language
        "dt": "t",             # 번역 결과만 요청
        "q": text[:4500],      # 최대 5000자 제한 (여유 두기)
    }

    rate_limited = 0   # 연속 429 횟수 (2회면 이번 실행 동안 Google 중단)

    for attempt in range(retry):
        # 1차: 정식 엔드포인트, 429 면 2차: 보조 호스트
        endpoints = [(GOOGLE_TRANSLATE_URL, params)]
        if attempt == 0:
            endpoints.append((GOOGLE_TRANSLATE_MIRROR_URL, {
                "client": "dict-chrome-ex", "sl": src, "tl": tgt,
                "q": text[:1500],
            }))

        all_429 = True
        for url, req_params in endpoints:
            try:
                ua = random.choice(USER_AGENTS)
                headers = {
                    "User-Agent": ua,
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                    "Referer": "https://translate.google.com/",
                }
                resp = requests.get(url, params=req_params, headers=headers, timeout=15)

                if resp.status_code == 429:
                    _warn_once(
                        'google_429',
                        "Google Translate 429 (rate limit) — 요청을 줄이고 보조 엔진으로 진행"
                    )
                    continue

                all_429 = False

                if resp.status_code != 200:
                    _warn_once(
                        f'google_http_{resp.status_code}',
                        f"Google Translate HTTP {resp.status_code} — {url.split('/')[2]}"
                    )
                    continue

                result = _parse_google_response(resp.json())
                if result:
                    _TRANSLATION_CACHE[cache_key] = result
                    return result

            except requests.exceptions.Timeout:
                all_429 = False
                _warn_once('google_timeout', "Google Translate 타임아웃 (15초)")
            except Exception as e:
                all_429 = False
                _warn_once('google_exc', f"Google Translate 오류: {type(e).__name__}: {e}")

        if all_429:
            rate_limited += 1
            if rate_limited >= 2:
                _ENGINE_DOWN.add('google')
                _warn_once(
                    'google_down',
                    "Google Translate 429 지속 — 이번 실행에서는 Google 을 건너뜁니다"
                )
                return None
            time.sleep((2 ** attempt) * 3 + random.uniform(0.2, 0.5))  # 3, 6, 12초 + 지터
        else:
            time.sleep(2 ** attempt + random.uniform(0.2, 0.5))

    return None


def _parse_google_response(data) -> Optional[str]:
    """Google 응답 2형식 파싱.

    - translate_a/single: [[["번역문", "원문", ...], ...], ...]
    - translate_a/t(dict-chrome-ex): ["번역문"] 또는 [["번역문", ...]]
    """
    if not isinstance(data, list) or not data:
        return None

    # 형식 1: 구간 리스트
    first = data[0]
    if isinstance(first, list):
        parts = [seg[0] for seg in first
                 if isinstance(seg, list) and seg and isinstance(seg[0], str)]
        if parts:
            return "".join(parts).strip() or None

    # 형식 2: 문자열 리스트
    if isinstance(first, str):
        return "".join(s for s in data if isinstance(s, str)).strip() or None

    return None


def _mymemory_translate(text: str, src: str, tgt: str) -> Optional[str]:
    """
    MyMemory API 번역.
    
    제한: 1000 words/day (IP당)
    긴 텍스트는 문장으로 분할 후 번역하여 합산.
    
    언어 코드:
      - ko = 한국어
      - en = 영어
      - vi = 베트남어
    """
    if not text or not text.strip():
        return None

    cache_key = f"mymemory|{src}|{tgt}|{text[:100]}"
    if cache_key in _TRANSLATION_CACHE:
        return _TRANSLATION_CACHE[cache_key]

    if 'mymemory' in _ENGINE_DOWN:
        return None

    # 500자 초과 시 문장 단위 분할
    chunks = _split_text(text, max_len=500)
    results = []
    quota_hit = False

    for chunk in chunks:
        if not chunk.strip():
            continue
        try:
            params = {
                "q": chunk,
                "langpair": f"{src}|{tgt}",
                "de": "pipeline@infra-news.com",  # 등록 이메일로 한도 상향
            }
            resp = requests.get(MYMEMORY_URL, params=params, timeout=12)
            if resp.status_code == 200:
                data = resp.json()
                translated = data.get("responseData", {}).get("translatedText", "")
                # 일 한도 소진 응답은 번역문이 아니라 경고문이다
                if 'MYMEMORY WARNING' in str(translated).upper() or 'QUOTA' in str(translated).upper():
                    quota_hit = True
                    results.append(chunk)
                    break
                if translated and translated != chunk:
                    results.append(translated)
                else:
                    results.append(chunk)  # 번역 실패 시 원문 유지
            elif resp.status_code == 429:
                quota_hit = True
                results.append(chunk)
                break
            time.sleep(0.3)  # rate limit 방지
        except Exception as e:
            _warn_once('mymemory_exc', f"MyMemory 오류: {type(e).__name__}: {e}")
            results.append(chunk)

    if quota_hit:
        _ENGINE_DOWN.add('mymemory')
        _warn_once(
            'mymemory_quota',
            "MyMemory 일 한도 소진(429/quota) — 이번 실행에서는 MyMemory 를 건너뜁니다"
        )

    result = " ".join(results).strip()
    if result and result != text:
        _TRANSLATION_CACHE[cache_key] = result
        return result
    return None


def _libretranslate(text: str, src: str, tgt: str) -> Optional[str]:
    """
    LibreTranslate 오픈소스 번역 API (최후 백업).
    
    여러 공개 인스턴스를 순서대로 시도.
    API key 불필요 (무료 공개 인스턴스).
    
    참고: 일부 인스턴스는 vi(베트남어) 미지원
    → 미지원 시 en→ko만 처리 가능
    """
    if not text or not text.strip():
        return None

    # LibreTranslate 언어 코드 매핑
    lang_map = {"ko": "ko", "en": "en", "vi": "vi", "auto": "auto"}
    lt_src = lang_map.get(src, "auto")
    lt_tgt = lang_map.get(tgt, "en")

    if 'libretranslate' in _ENGINE_DOWN:
        return None

    reachable = False
    for instance_url in LIBRETRANSLATE_INSTANCES:
        try:
            payload = {
                "q": text[:3000],
                "source": lt_src,
                "target": lt_tgt,
                "format": "text",
            }
            resp = requests.post(
                f"{instance_url}/translate",
                json=payload, timeout=12
            )
            if resp.status_code == 200:
                reachable = True
                data = resp.json()
                translated = data.get("translatedText", "")
                if translated and translated != text:
                    return translated
            else:
                _warn_once(
                    f'lt_http_{resp.status_code}',
                    f"LibreTranslate HTTP {resp.status_code} — {instance_url}"
                )
        except Exception as e:
            _warn_once(
                f'lt_exc_{instance_url}',
                f"LibreTranslate 접속 실패 [{instance_url}]: {type(e).__name__}"
            )
            continue

    if not reachable:
        _ENGINE_DOWN.add('libretranslate')
        _warn_once(
            'lt_down',
            "LibreTranslate 공개 인스턴스 전부 응답 없음 — 이번 실행에서는 건너뜁니다"
        )

    return None


def _gemini_translate(text: str, src: str, tgt: str) -> Optional[str]:
    """Gemini REST API(v1beta) 번역 폴백.

    Google/MyMemory/LibreTranslate 가 모두 막힌 뒤의 마지막 엔진.
    GEMINI_API_KEY 가 없으면 동작하지 않는다(패키지 추가 없이 requests 만 사용).
    """
    if not text or not text.strip():
        return None
    if 'gemini' in _ENGINE_DOWN:
        return None

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None

    cache_key = f"gemini|{src}|{tgt}|{text[:100]}"
    if cache_key in _TRANSLATION_CACHE:
        return _TRANSLATION_CACHE[cache_key]

    src_name = LANG_NAMES.get(src, src)
    tgt_name = LANG_NAMES.get(tgt, tgt)
    prompt = (
        f"You are a professional news translator. Translate the following "
        f"{src_name} news text into {tgt_name}.\n"
        "Rules: keep names, numbers, units and organisation names accurate; "
        "do not add or omit facts; output only the translation "
        "(no explanation, no quotes, no notes).\n\n"
        f"{text[:4000]}"
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2048},
    }

    try:
        resp = requests.post(
            GEMINI_TRANSLATE_URL,
            params={"key": api_key},
            json=payload,
            timeout=60,
        )

        if resp.status_code in (429, 403):
            _ENGINE_DOWN.add('gemini')
            _warn_once(
                f'gemini_{resp.status_code}',
                f"Gemini 번역 HTTP {resp.status_code} (쿼터/키 문제) — 이번 실행에서는 건너뜁니다"
            )
            return None

        if resp.status_code != 200:
            _warn_once(
                f'gemini_http_{resp.status_code}',
                f"Gemini 번역 HTTP {resp.status_code}: {resp.text[:120]}"
            )
            return None

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            _warn_once(
                'gemini_blocked',
                f"Gemini 번역 응답 없음(차단/필터): {str(data.get('promptFeedback'))[:120]}"
            )
            return None

        parts = ((candidates[0].get("content") or {}).get("parts") or [])
        out = "".join(p.get("text", "") for p in parts).strip()
        if out:
            _TRANSLATION_CACHE[cache_key] = out
            return out

    except Exception as e:
        _warn_once('gemini_exc', f"Gemini 번역 오류: {type(e).__name__}: {e}")

    return None


def _split_text(text: str, max_len: int = 500) -> list[str]:
    """
    텍스트를 max_len 이하로 분할.
    문장 경계(마침표/줄바꿈)를 존중하여 분할.
    """
    if len(text) <= max_len:
        return [text]

    # 문장 분리 패턴: 마침표/느낌표/물음표 뒤 공백
    sentences = re.split(r'(?<=[.!?])\s+', text)
    chunks = []
    current = ""

    for sentence in sentences:
        if len(current) + len(sentence) + 1 <= max_len:
            current = (current + " " + sentence).strip() if current else sentence
        else:
            if current:
                chunks.append(current)
            # 단일 문장이 max_len 초과 시 강제 분할
            if len(sentence) > max_len:
                for i in range(0, len(sentence), max_len):
                    chunks.append(sentence[i:i+max_len])
            else:
                current = sentence

    if current:
        chunks.append(current)

    return chunks if chunks else [text]


def translate_text(text: str, src_lang: str = "auto", tgt_lang: str = "ko") -> Optional[str]:
    """
    다중 엔진 폴백 번역 (주 함수).
    
    번역 시도 순서:
      1. Google Translate (3회 재시도, 지수 백오프)
      2. MyMemory API
      3. LibreTranslate 공개 인스턴스
      4. Gemini REST (GEMINI_API_KEY 있을 때만)
    
    Args:
        text: 번역할 텍스트
        src_lang: 소스 언어 코드 ("auto", "vi", "en")
        tgt_lang: 목표 언어 코드 ("ko", "en")
    
    Returns:
        번역된 텍스트 또는 None (모든 엔진 실패 시)
    """
    if not text or not text.strip():
        return None

    # 1순위: Google Translate
    result = _google_translate(text, src_lang, tgt_lang)
    if result:
        return result

    # 2순위: MyMemory
    log.debug(f"Google Translate 실패 — MyMemory 시도")
    result = _mymemory_translate(text, src_lang, tgt_lang)
    if result:
        return result

    # 3순위: LibreTranslate
    log.debug(f"MyMemory 실패 — LibreTranslate 시도")
    result = _libretranslate(text, src_lang, tgt_lang)
    if result:
        return result

    # 4순위: Gemini (GEMINI_API_KEY 있을 때만)
    log.debug(f"LibreTranslate 실패 — Gemini 폴백 시도")
    result = _gemini_translate(text, src_lang, tgt_lang)
    if result:
        return result

    return None


# ══════════════════════════════════════════════════════════════════════════
#  AISummarizer 클래스 (main.py에서 호출)
# ══════════════════════════════════════════════════════════════════════════

class AISummarizer:
    """
    기사 번역/요약 처리 클래스.
    
    v3.0 변경사항:
    - Google Translate 재시도 로직 (지수 백오프)
    - User-Agent 로테이션
    - MyMemory + LibreTranslate 폴백
    - 번역 캐시로 중복 번역 방지
    - 엔진별 성공 통계 출력
    """

    def __init__(self):
        log.info("[AISummarizer] Google Translate v3.1 초기화 (다중 폴백 + Gemini)")
        self._stats = {"google": 0, "mymemory": 0, "libretranslate": 0,
                       "gemini": 0, "failed": 0}
        self._gemini_ready = bool((os.getenv("GEMINI_API_KEY") or "").strip())
        log.info(f"[AISummarizer] Gemini 폴백: {'사용 가능' if self._gemini_ready else '키 없음 — 비활성'}")

        # deep-translator 존재 여부 확인 (호환성 유지)
        try:
            from deep_translator import GoogleTranslator
            self._deep_translator_available = True
            log.info("[AISummarizer] deep-translator 확인 완료 (보조 가용)")
        except ImportError:
            self._deep_translator_available = False
            log.info("[AISummarizer] deep-translator 미설치 — 내장 엔진만 사용")

    def _detect_lang(self, text: str) -> str:
        """간단한 언어 감지.

        ★ v3.1: 베트남어 고유 문자(성조 부호·ăâđêôơư)가 2개 이상이면 vi 로 판정한다.
        기존 ASCII 비율(>0.85→en)만으로는 'Hội nghị G20 bế mạc, ...' 처럼 짧은
        베트남어 제목을 en 으로 오판해 번역이 원문 그대로 돌아오는 경우가 있었다.
        """
        if not text:
            return "en"
        if sum(1 for c in text if c in _VI_MARKERS) >= 2:
            return "vi"
        ascii_ratio = sum(1 for c in text if ord(c) < 128) / len(text)
        return "en" if ascii_ratio > 0.85 else "vi"

    def _translate_one(self, text: str, src: str, tgt: str) -> str:
        """
        단일 텍스트 번역 (엔진 폴백 포함).
        성공 엔진을 통계에 기록.
        """
        if not text or not text.strip():
            return ""

        # 1순위: Google Translate (내장 구현, 재시도 포함)
        result = _google_translate(text, src, tgt, retry=3)
        if result:
            self._stats["google"] += 1
            return result

        # 2순위: deep-translator (설치된 경우 — 같은 Google 이라 429 면 바로 포기)
        if self._deep_translator_available and 'google' not in _ENGINE_DOWN:
            try:
                from deep_translator import GoogleTranslator
                dt_src = "auto" if src == "auto" else src
                dt_result = GoogleTranslator(source=dt_src, target=tgt).translate(text[:4500])
                if dt_result and dt_result != text:
                    self._stats["google"] += 1  # deep-translator도 Google 카운트
                    return dt_result
            except Exception as e:
                _warn_once('deep_translator', f"deep-translator 실패: {type(e).__name__}: {e}")

        # 3순위: MyMemory
        result = _mymemory_translate(text, src, tgt)
        if result:
            self._stats["mymemory"] += 1
            return result

        # 4순위: LibreTranslate
        result = _libretranslate(text, src, tgt)
        if result:
            self._stats["libretranslate"] += 1
            return result

        # 5순위: Gemini REST 폴백 (GEMINI_API_KEY 있을 때만)
        result = _gemini_translate(text, src, tgt)
        if result:
            self._stats["gemini"] += 1
            return result

        _warn_once(
            'all_engines_failed',
            f"모든 번역 엔진 실패 예시: {text[:60]!r}"
            f" (down={sorted(_ENGINE_DOWN)})"
        )
        self._stats["failed"] += 1
        return ""  # 모든 엔진 실패

    def summarize_articles(self, articles: list[dict]) -> list[dict]:
        """
        기사 목록 번역/요약 처리 (main.py Step 2에서 호출).
        * ThreadPoolExecutor를 이용한 병렬(비동기) 처리로 속도 대폭 개선 *
        """
        import concurrent.futures
        
        total = len(articles)
        log.info(f"[AISummarizer] {total}건 번역 시작 (병렬 처리 적용, 다중 폴백)")

        processed = []
        success_count = 0

        # 개별 기사 처리를 위한 내부 함수 (오류 발생 시 안전하게 원본 반환)
        def _process_single(args):
            idx, article = args
            try:
                title_orig = article.get("title", "") or article.get("title_en", "") or ""
                title_vi   = article.get("title_vi", "")
                summary    = article.get("summary", "") or article.get("summary_en", "") or ""

                src_lang = self._detect_lang(title_orig) if title_orig else "en"
                log.info(f"  [{idx}/{total}] {src_lang.upper()} → EN/KO: {title_orig[:60]}...")

                # ★ v3.1: 요청 몰림 방지용 지터 (0.2~0.5초)
                time.sleep(random.uniform(0.2, 0.5))

                title_ko  = ""
                title_en  = ""
                summary_ko = ""
                summary_en = ""

                if src_lang == "vi":
                    title_en   = self._translate_one(title_orig,  "vi", "en") or title_orig
                    title_ko   = self._translate_one(title_orig,  "vi", "ko") or title_en
                    summary_en = self._translate_one(summary,     "vi", "en") if summary else ""
                    summary_ko = self._translate_one(summary,     "vi", "ko") if summary else ""
                    if not summary_en:
                        summary_en = summary
                else:
                    title_en   = title_orig
                    title_ko   = self._translate_one(title_orig, "en", "ko") or title_orig
                    summary_en = summary
                    summary_ko = self._translate_one(summary, "en", "ko") if summary else ""

                has_ko = any('\uAC00' <= c <= '\uD7A3' for c in title_ko)
                
                updated = article.copy()
                updated.update({
                    "title_en":   title_en  or title_orig,
                    "title_ko":   title_ko  or title_en or title_orig,
                    "title_vi":   title_vi  or (title_orig if src_lang == "vi" else ""),
                    "summary_en": summary_en or summary or "",
                    "summary_ko": summary_ko or "",
                    "summary_vi": article.get("summary_vi", "") or (summary if src_lang == "vi" else ""),
                })
                return updated, has_ko
            except Exception as e:
                log.error(f"  [{idx}/{total}] 번역 중 오류 발생 (건너뜀): {e}")
                return article, False

        # 인덱스와 기사를 짝지어서 리스트로 준비
        args_list = [(i, article) for i, article in enumerate(articles, 1)]

        # ★ v3.1: max_workers 8 → 2
        #   [근거] 런 #49721893411 에서 8개 동시 요청이 GitHub Actions 공용 IP 에서
        #          Google Translate 429 를 유발하고 MyMemory/LibreTranslate 까지 연쇄 실패했다.
        #          동시성만 낮추면 폴백이 실제로 동작한다 (기사 순서는 map 이 그대로 유지).
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            for updated_article, is_success in executor.map(_process_single, args_list):
                processed.append(updated_article)
                if is_success:
                    success_count += 1

        # ── 번역 통계 출력 ──────────────────────────────────────────────
        log.info(f"[AISummarizer] 번역 완료: {success_count}/{total}건 성공")
        log.info(f"  엔진별: Google={self._stats.get('google', 0)} | "
                 f"MyMemory={self._stats.get('mymemory', 0)} | "
                 f"LibreTranslate={self._stats.get('libretranslate', 0)} | "
                 f"Gemini={self._stats.get('gemini', 0)} | "
                 f"실패={self._stats.get('failed', 0)}")
        if _ENGINE_DOWN:
            log.warning(f"  이번 실행에서 중단된 엔진: {sorted(_ENGINE_DOWN)}")

        return processed

    # ── 하위 호환: 단일 번역 함수 (레거시 호출 지원) ─────────────────────
    def translate(self, text: str, src: str = "auto", tgt: str = "ko") -> str:
        """레거시 호환용 단일 번역 함수."""
        return self._translate_one(text, src, tgt)

    # ── main.py 호환성 별칭 ────────────────────────────────────────────────
    # main.py가 process_articles()로 호출 → summarize_articles()로 연결
    # 두 이름 모두 동일하게 작동 (절대 제거 금지)
    def process_articles(self, articles: list) -> list:
        """main.py 호환용 별칭 — summarize_articles()와 동일."""
        return self.summarize_articles(articles)
