import os
import sys
import json
from datetime import datetime
from google import genai
from google.genai import types

# --- 모델 자동 선택 (TTS/이미지/임베딩 등 비텍스트 모델 제외) ---
EXCLUDE_KEYWORDS = (
    'tts', 'image', 'embedding', 'live', 'transcribe', 'audio', 'lyria',
    'nano-banana', 'computer-use', 'robotics', 'deep-research', 'aqa',
    'genie', 'antigravity', 'omni',
)
PREFERRED_TEXT_MODELS = (
    os.environ.get('GEMINI_MODEL', '').strip(),
    'gemini-2.5-flash',
    'gemini-flash-latest',
    'gemini-2.5-pro',
    'gemini-pro-latest',
)

def pick_text_model(available_models):
    def is_text_model(name):
        low = name.lower()
        return not any(k in low for k in EXCLUDE_KEYWORDS)

    text_models = [m for m in available_models if is_text_model(m)]
    bare = {m.replace('models/', ''): m for m in text_models}
    for want in PREFERRED_TEXT_MODELS:
        if want and want in bare:
            return bare[want]
    return (
        next((m for m in text_models if 'flash' in m.lower()), None)
        or next((m for m in text_models if 'pro' in m.lower()), None)
        or (text_models[0] if text_models else None)
    )
# --- /모델 자동 선택 ---

def update_knowledge_index():
    print("[SA-10] Knowledge Updater Agent 시작...")
    
    json_path = 'docs/shared/knowledge_index.json'
    
    if not os.path.exists(json_path):
        print(f"[시스템 에러] {json_path} 파일을 찾을 수 없습니다.")
        sys.exit(1)
        
    with open(json_path, 'r', encoding='utf-8') as f:
        try:
            current_index = json.load(f)
        except json.JSONDecodeError:
            print("[시스템 에러] 기존 JSON 파일 형식이 손상되었습니다.")
            sys.exit(1)
    
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("[인증 에러] GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")
        sys.exit(1)
        
    # JSON 모드(response_mime_type="application/json")는 v1beta에서만 지원되므로 API 버전을 명시한다.
    client = genai.Client(api_key=api_key, http_options={'timeout': 600000, 'api_version': 'v1beta'})

    print("[SA-10] 구글 서버에서 접근 가능한 모델 목록을 조회 중입니다...")
    target_model = None
    try:
        available_models = [m.name for m in client.models.list()]
        print(f"-> 접근 가능한 전체 모델: {available_models}")
        
        target_model = pick_text_model(available_models)

        if not target_model:
            raise ValueError("사용 가능한 텍스트 모델이 없습니다.")

        target_model = target_model.replace('models/', '')
        print(f"[SA-10] 🚀 자동 선택 및 확정된 모델: {target_model}")
        
    except Exception as e:
        print(f"[API 조회 에러] 모델 목록을 불러오는 중 실패했습니다: {e}")
        sys.exit(1)
    
    today_date = datetime.now().strftime("%Y-%m-%d")
    
    prompt = f"""
    당신은 베트남 인프라 마켓 인텔리전스 시스템의 핵심인 'Knowledge Index Manager (SA-10)'입니다.
    현재 베트남 시장은 단순 토목/건설을 넘어 하이테크 FDI와 친환경/순환경제 인프라 중심으로 급변하고 있습니다.
    
    아래 제공된 현재의 knowledge_index.json을 분석하여 다음 작업을 수행하십시오:
    1. 기존 마스터플랜의 'keywords' 배열을 검토하십시오.
    2. 첨단 산업 키워드(Semiconductor, FC-BGA, Data Center, AI 등)를 관련 마스터플랜에 논리적으로 추가하십시오.
    3. [집중 추적 지시] 'VN-IP-NORTH-2030' (북부 산업단지 개발) 플랜과 'VN-ENV-IND-1894' (환경산업 육성) 플랜을 집중 분석하여, '자원재활용 산업단지(Resource Recycling Industrial Park)', '순환경제(Circular Economy)', '폐기물 에너지화(WtE)' 관련 최신 키워드가 누락되어 있다면 반드시 추가하십시오.
    4. 기존의 JSON 구조(플랜 ID, 메타데이터 등)와 트리 구조는 절대 훼손하지 마십시오.
    5. 반드시 완벽하고 유효한 JSON 형식으로만 응답해야 합니다. 마크다운 기호도 포함하지 마십시오.
    6. 키워드 추가가 발생했다면, _meta 객체의 version을 현재 버전에서 0.1 올려서 업데이트하고, last_updated 값을 반드시 정확히 "{today_date}"로 변경하십시오.
    
    [현재 knowledge_index.json 데이터]:
    {json.dumps(current_index, ensure_ascii=False)}
    """
    
    print(f"[SA-10] {target_model} 모델에 지식 사전 분석 및 업데이트 요청 중 (스트리밍 수신 시작)...")
    
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        temperature=0.2
    )
    
    output_text = ""
    try:
        response_stream = client.models.generate_content_stream(
            model=target_model,
            contents=prompt,
            config=config
        )
        
        for chunk in response_stream:
            if chunk.text:
                output_text += chunk.text
                print(".", end="", flush=True)
                
        print("\n[SA-10] 데이터 스트리밍 수신 및 병합 완료.")
        
    except Exception as e:
        print(f"\n[API 통신 에러] Gemini API 통신 중 문제가 발생했습니다: {e}")
        sys.exit(1)
    
    try:
        updated_json = json.loads(output_text)
        
        if not updated_json:
            print("[품질 에러] AI가 빈 데이터를 반환했습니다.")
            sys.exit(1)
            
        if type(current_index) != type(updated_json):
            print(f"[품질 에러] JSON 최상위 구조가 변형되었습니다. (기존: {type(current_index)}, 반환: {type(updated_json)})")
            sys.exit(1)
            
        if len(str(updated_json)) < len(str(current_index)) * 0.8:
            print("[품질 에러] 데이터 손실 감지됨. 업데이트된 데이터가 비정상적으로 짧습니다.")
            sys.exit(1)
            
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(updated_json, f, ensure_ascii=False, indent=4)
            
        print("[SA-10] 품질 검증 통과. knowledge_index.json 업데이트 완료.")
        
    except json.JSONDecodeError:
        print("[품질 에러] AI가 유효하지 않은 JSON 형식을 반환하여 파싱할 수 없습니다.")
        sys.exit(1)

if __name__ == "__main__":
    update_knowledge_index()
