"""
웹소설 에피소드 발굴 및 정통무협장르 치환/변환 파이프라인 (v2.0)
- 수정요청 3 반영: 에피소드 분석 파편화 해소 (스토리 요약본 형태, Fact vs Inference 제거)
- 수정요청 4 반영: 에피소드/사건 단위 독립 치환, 전체 세계관/인물 매핑 제거, 실전 무협 치환 아이디어 제시 중심
"""

import os
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional
from google import genai
from google.genai import types

DISCOVERY_MODEL = "gemini-3.5-flash-lite"
ADAPTATION_MODEL = "gemini-4-helium"
# 정통무협 치환: Gemini 4 Helium 우선 -> 실패/한도 시 Gemini 4 Hydrogen으로 폴백 (3.8 Flash 이하 미적용)
FALLBACK_ADAPTATION_MODELS = ["gemini-4-hydrogen"]
FALLBACK_DISCOVERY_MODELS = ["gemini-3.1-flash-lite", "gemini-2.5-flash-lite"]


class DailyQuotaExhaustedError(RuntimeError):
    """허용된 치환 모델(Hydrogen 및 3.8 Flash)의 일일 한도(RPD)가 모두 소진되었을 때 발생"""
    pass


class AdaptationRefusalError(RuntimeError):
    """치환 모델이 JSON 대신 '확인 불가' 등의 설명문으로 작업을 거절했을 때 발생 (다른 작품으로 재발굴 대상)"""
    pass


def is_non_json_response(text: Optional[str]) -> bool:
    """응답이 JSON 객체/배열(또는 코드블록)로 시작하지 않으면 거절성/설명문 응답으로 판단"""
    t = (text or "").strip()
    return (not t) or (t[0] not in "{[`")


def _is_daily_quota_error(err_msg: str) -> bool:
    """구글 429 오류의 quotaId로 '하루 한도' 여부 판별 (예: GenerateRequestsPerDayPerProjectPerModel-FreeTier)"""
    m = err_msg.lower()
    return "perday" in m or "per day" in m or "requests per day" in m


def _retry_delay_seconds(err_msg: str, default: int = 60) -> int:
    """구글이 알려주는 retryDelay(예: 'retryDelay': '34s')가 있으면 그 시간 + 여유 5초만 대기"""
    m = re.search(r"retrydelay['\"]?\s*:\s*['\"]?(\d+)", err_msg.lower())
    if m:
        return min(int(m.group(1)) + 5, 120)
    return default


def _extract_title_parts(title: str) -> List[str]:
    """제목에서 한국어/영어/원제 등 비교 가능한 핵심 조각을 추출 (정규화)"""
    if not title:
        return []
    raw_parts = re.split(r"[()/|·•:\[\]]+", title)
    parts = []
    for p in raw_parts:
        norm = re.sub(r"[^a-z0-9가-힣ぁ-んァ-ヶ一-龥]", "", p.lower())
        if len(norm) >= 3:
            parts.append(norm)
    full_norm = re.sub(r"[^a-z0-9가-힣ぁ-んァ-ヶ一-龥]", "", title.lower())
    if len(full_norm) >= 3 and full_norm not in parts:
        parts.append(full_norm)
    return parts


def is_duplicate_work(cand_title: str, existing_titles: List[str]) -> Optional[str]:
    """후보 작품이 기존 목록과 중복이면 매칭된 기존 제목을 반환, 아니면 None 반환"""
    cand_parts = _extract_title_parts(cand_title)
    if not cand_parts:
        return None
    for exist in existing_titles:
        exist_parts = _extract_title_parts(exist)
        for cp in cand_parts:
            for ep in exist_parts:
                if cp == ep:
                    return exist
                if len(cp) >= 5 and len(ep) >= 5 and (cp in ep or ep in cp):
                    return exist
    return None


POLLUTED_TITLE_PATTERNS = [
    "가 아닌", "이 아닌", "대신", "제외", "또는 이와 유사한", "확정된 실존", "대체 추천"
]

FRANCHISE_KEYWORDS = {
    "해리 포터": ["harry potter", "hogwarts", "해리 포터", "해리포터", "호그와트", "slytherin", "슬리데린", "marauder", "hpmor"],
    "나루토": ["naruto", "나루토"],
    "레드 데드": ["red dead", "레드 데드", "레드데드"],
    "역전재판": ["역전재판", "역전검사", "ace attorney", "gyakuten"],
    "셜록 홈즈": ["sherlock", "셜록"],
    "마블": ["marvel", "마블", "punisher", "퍼니셔", "avengers", "어벤져스"],
    "DC/배트맨": ["batman", "배트맨", "gotham", "고담"],
    "스타워즈": ["star wars", "스타워즈"],
    "반지의 제왕": ["lord of the rings", "반지의 제왕", "톨킨", "tolkien"],
    "왕좌의 게임": ["game of thrones", "왕좌의 게임", "asoiaf"],
}


def is_polluted_title(title: str) -> Optional[str]:
    """제목에 '~가 아닌', '~대신', '~제외' 같은 메타 오염 문구가 섞여 있으면 해당 패턴을 반환"""
    if not title:
        return "빈 제목"
    for pat in POLLUTED_TITLE_PATTERNS:
        if pat in title:
            return pat
    if len(title) > 120:
        return "비정상적으로 긴 제목"
    return None


def find_franchise_overlap(cand_title: str, cand_summary: str, existing_titles: List[str]) -> Optional[str]:
    """기존 발굴작과 동일 원작/프랜차이즈의 파생작·팬픽·시리즈가 반복되면 매칭 사유를 반환"""
    haystack = f"{cand_title or ''} {cand_summary or ''}".lower()
    for fname, kws in FRANCHISE_KEYWORDS.items():
        if any(kw in haystack for kw in kws):
            for exist in existing_titles:
                el = (exist or "").lower()
                if any(kw in el for kw in kws):
                    return f"{fname} 파생/시리즈 중복 (기존: {exist})"
    return None

WUXIA_STRICT_SYSTEM_INSTRUCTION = """
당신은 정통무협(正統武俠) 웹소설 집필을 위한 에피소드 기획 수석 작가입니다.

[절대 규칙 - 仙俠(선협) 및 도교 판타지 전면 금지]:
1. 선협, 신선, 도술, 선술, 법보, 영약 환단 복용을 통한 우화등선/불로불사, 부적, 강시(시체 조종), 환혼술(영혼 이동/빙의/환생), 기문진법 결계, 요괴 등 도교 판타지 요소를 100% 엄격히 배제하십시오.
2. 오직 [정통무협(전통 무협)] 세계관의 문법만을 적용하십시오:
   - 세력: 구파일방, 오대세가, 사파연맹/흑도, 녹림칠십이채, 장강수로채, 표국, 살수문파, 관부(포청천, 금의위, 순검, 동창).
   - 수단: 내공 심법(기경팔맥, 삼초, 주천, 점혈), 정통 권각수/검법/도법, 암기, 당문 독공, 변장술/역용술.
   - 갈등: 강호의 의(俠), 은원(恩怨), 혈연과 복수, 문파의 체면과 이권 다툼, 비급 쟁탈, 배신과 충성, 인간 군상의 심리전.
3. [에피소드 단위 독립 치환 원칙]:
   - 작품 전체를 하나의 이야기로 엮으려 하지 마십시오.
   - 오직 '해당 에피소드/사건' 자체를 정통무협 장르로 어떻게 기막히게 치환할 수 있는지, 작가가 바로 집필에 영감을 얻을 수 있는 다채로운 [치환/변환 아이디어]를 구체적인 상황과 함께 제시하십시오.
   - 각 에피소드의 치환 아이디어들은 서로 이어지지 않아도 무방합니다.
"""


class StoryHunterPipeline:
    def __init__(self, api_key: Optional[str] = None, storage_dir: str = "storage"):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")
        
        self.client = genai.Client(api_key=self.api_key)
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.history_file = self.storage_dir / "discovered_history.json"
        self._init_history()
        # 진단용: 모델 호출 시도 기록 (스케줄 워커가 Firebase run_logs로 전송)
        self.attempt_log: List[Dict[str, Any]] = []
        self.last_used_model: str = ""

    def _record_attempt(self, model: str, attempt: int, outcome: str, http_status: Optional[int],
                        elapsed_sec: float, detail: str = "", usage: Optional[Dict[str, Any]] = None):
        self.attempt_log.append({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "model": model,
            "apiMode": "generateContent",
            "attempt": attempt,
            "outcome": outcome,
            "httpStatus": http_status,
            "elapsedSec": elapsed_sec,
            "detail": str(detail)[:800],
            "usage": usage,
        })

    def parse_adaptation_response(self, text: Optional[str]) -> Any:
        """
        치환 결과 JSON 파싱:
        1) 일반 파싱 → 2) 설명문(거절)이면 AdaptationRefusalError → 3) 문법 오류면 경량 모델(Hydrogen 쿼터 0회)로 JSON 수선
        """
        try:
            return self._parse_json_from_response(text or "")
        except Exception as first_err:
            if is_non_json_response(text):
                raise AdaptationRefusalError(f"모델이 JSON 대신 설명문을 반환했습니다: {(text or '')[:300]}")
            print(f"!! [JSON 파싱 실패 → 경량 모델로 수선 시도] {first_err}")
            try:
                repair_prompt = (
                    "아래 텍스트는 문법 오류(이스케이프되지 않은 따옴표, 누락된 쉼표/괄호 등)가 있는 JSON입니다.\n"
                    "내용(문장, 키, 값)은 절대 요약하거나 바꾸지 말고 오직 JSON 문법 오류만 고쳐서, "
                    "유효한 JSON 하나만 출력하십시오. 설명문 금지.\n\n"
                    f"{(text or '')[:60000]}"
                )
                fixed = self._generate_with_retry(repair_prompt, temperature=0.0, model=DISCOVERY_MODEL)
                return self._parse_json_from_response(fixed)
            except Exception as repair_err:
                raise RuntimeError(
                    f"JSON 파싱 실패(수선도 실패): {first_err} | 수선 오류: {repair_err} | 원문 앞부분: {(text or '')[:300]}"
                )

    def _init_history(self):
        if not self.history_file.exists():
            with open(self.history_file, "w", encoding="utf-8") as f:
                json.dump([], f, ensure_ascii=False, indent=2)

    def get_history(self) -> List[str]:
        try:
            with open(self.history_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

    def add_to_history(self, title: str):
        history = self.get_history()
        if title not in history:
            history.append(title)
            with open(self.history_file, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)

    def _generate_with_retry(self, prompt: str, system_instruction: Optional[str] = None, temperature: float = 0.7, model: str = ADAPTATION_MODEL) -> str:
        """
        API 오류 및 할당량 제한 대응 함수:
        - 정통무협 치환(ADAPTATION_MODEL): 오직 Gemini 4 Hydrogen 단독 사용 (하위 모델 폴백 금지, 일일 한도 소진 시 즉시 중단)
        - 발굴/검증(DISCOVERY_MODEL): 경량 라인업 내에서만 폴백 (Hydrogen 쿼터 보호)
        """
        models_to_try = [model]
        if model == ADAPTATION_MODEL:
            for fallback in FALLBACK_ADAPTATION_MODELS:
                if fallback not in models_to_try:
                    models_to_try.append(fallback)
        elif model == DISCOVERY_MODEL:
            # 발굴용 경량 모델도 막히면 다른 경량 모델로 전환 (고위 모델 낭비 방지)
            for fallback in FALLBACK_DISCOVERY_MODELS:
                if fallback not in models_to_try:
                    models_to_try.append(fallback)
        elif DISCOVERY_MODEL not in models_to_try:
            models_to_try.append(DISCOVERY_MODEL)

        last_error = None
        all_daily_exhausted = False
        adaptation_set = {ADAPTATION_MODEL, *FALLBACK_ADAPTATION_MODELS}

        for current_model in models_to_try:
            print(f">> [호출 시도] 모델: {current_model}")
            is_adaptation = current_model in adaptation_set
            # 치환용 고위 모델(Hydrogen / 3.8 Flash)은 1차 시도 + 1분 대기 후 1회 재시도(최대 2회) 후 곧바로 폴백
            max_attempts = 2 if is_adaptation else 3
            for attempt in range(max_attempts):
                t_start = time.time()
                try:
                    config_args = {"temperature": temperature}
                    if system_instruction:
                        config_args["system_instruction"] = system_instruction
                    
                    response = self.client.models.generate_content(
                        model=current_model,
                        contents=prompt,
                        config=types.GenerateContentConfig(**config_args)
                    )
                    usage = None
                    um = getattr(response, "usage_metadata", None)
                    if um is not None:
                        usage = {
                            "input": getattr(um, "prompt_token_count", None),
                            "output": getattr(um, "candidates_token_count", None),
                            "thought": getattr(um, "thoughts_token_count", None),
                            "total": getattr(um, "total_token_count", None),
                        }
                    self.last_used_model = current_model
                    self._record_attempt(current_model, attempt + 1, "ok", 200,
                                         round(time.time() - t_start, 1), "", usage)
                    return response.text
                except Exception as e:
                    last_error = e
                    err_msg = str(e).lower()
                    code_match = re.search(r"\b([45]\d\d)\b", str(e))
                    self._record_attempt(current_model, attempt + 1, "error",
                                         int(code_match.group(1)) if code_match else None,
                                         round(time.time() - t_start, 1), str(e))
                    print(f"!! [API 경고 - 시도 {attempt + 1}/{max_attempts}] 모델({current_model}) 호출 실패: {e}")

                    # 1. 429 할당량 초과: '하루 한도'인지 '분당 한도'인지 정확히 구분
                    if "429" in err_msg or "resource_exhausted" in err_msg:
                        if _is_daily_quota_error(err_msg):
                            all_daily_exhausted = True
                            print(f">> [{current_model}] 일일 한도(RPD) 소진 감지 → 다음 허용 모델로 즉시 전환합니다.")
                            break
                        all_daily_exhausted = False
                        wait_sec = _retry_delay_seconds(err_msg, default=60)
                        print(f">> 분당 한도(RPM/TPM) 초과 → {wait_sec}초 기다린 뒤 재시도합니다...")
                        if attempt < max_attempts - 1:
                            time.sleep(wait_sec)
                            continue
                        break

                    all_daily_exhausted = False
                    # 2. 503 서버 혼잡, 504 타임아웃, 502/500 일시적 장애: 1분(60초) 대기 후 1회 재시도, 그래도 실패 시 폴백
                    if is_adaptation:
                        if attempt < max_attempts - 1:
                            print(">> [503/일시 장애] 1분(60초) 대기 후 1회 재시도합니다...")
                            time.sleep(60)
                            continue
                        print(f">> [{current_model}] 1분 대기 재시도 후에도 오류 발생 → 다음 허용 모델로 폴백합니다.")
                        break

                    if any(code in err_msg for code in ["503", "504", "502", "500", "overloaded", "unavailable", "timeout", "busy"]):
                        wait_sec = (attempt + 1) * 15
                        print(f">> 구글 API 서버 혼잡/타임아웃: {wait_sec}초 대기 후 재시도합니다...")
                        time.sleep(wait_sec)
                        continue

                    # 그 외 일반 에러도 경량 모델만 잠시 대기 후 재시도
                    if attempt < max_attempts - 1:
                        time.sleep(5 * (attempt + 1))

        if model == ADAPTATION_MODEL and all_daily_exhausted:
            raise DailyQuotaExhaustedError(
                f"허용된 치환 모델(Gemini 4 Helium & Hydrogen)의 일일 한도가 모두 소진되었습니다. ({last_error})"
            )

        # 모든 모델 및 재시도 실패 시 예외 발생
        raise RuntimeError(f"모든 모델 호출 및 재시도 실패. 마지막 에러: {last_error}")

    # 1. 작품 발굴 및 추천
    def discover_works(self, theme_or_genre: Optional[str] = None, count: int = 3, extra_exclude: Optional[List[str]] = None, temperature: float = 0.95) -> List[Dict[str, Any]]:
        history = self.get_history()
        combined = []
        for t in (history + (extra_exclude or [])):
            if t and t not in combined:
                combined.append(t)
        history_str = ", ".join(combined[-500:]) if combined else "없음"

        prompt = f"""
웹소설 에피소드 소스로 활용하기에 뛰어난 다양한 장르와 매체의 숨은 작품 {count}개를 발굴하고 추천해주세요.

[발굴 원칙]:
- 최신 유행작이나 뻔한 유명 대작에 편중되지 마십시오.
- 상업적으로 크게 흥행하지 못했거나 대중에게 잊힌 숨은 명작, 소수 매니아들의 컬트작, 인디 게임/콘솔 명작, 마이너한 해외 추리/스릴러 소설, 연극/희곡, 애니메이션/만화 등 숨은 원석을 적극 발굴하십시오.
- [실존 작품 필수]: 절대로 존재하지 않는 가상의 작품이나 거짓 타이틀을 지어내지(환각) 마십시오. 반드시 실제로 제작/출간/방영/출시 또는 온라인(AO3, Royal Road, 레딧 등)에 연재된 '실존 작품'이어야 합니다.
- [순수 제목만 기재]: "title" 필드에는 '~가 아닌', '~대신', '~제외' 같은 부연 설명이나 임의로 지어낸 가짜 한글 제목을 절대 넣지 말고, 오직 해당 실존 작품의 정확한 순수 제목(공식 원제/공인 한글명)만 적으십시오.
- [동일 원작 파생작/팬픽 반복 금지]: 기존 목록에 이미 있는 원작/프랜차이즈의 파생작·팬픽·속편(예: 해리 포터 팬픽 반복, 동일 시리즈 게임/소설 등)은 피하고 전혀 다른 원작·세계관의 작품을 발굴하십시오.
- 매체 제한 없음: 영화, 미드/영드, 대작 스토리 게임, 인디 게임, 만화, 애니메이션, 해외 소설, 하이퀄리티 팬픽/웹연재, 연극/희곡 등.
- 기존에 이미 발굴한 작품 목록은 제외하십시오: [{history_str}]
"""
        if theme_or_genre:
            prompt += f"\n- 요청 테마/장르/키워드: {theme_or_genre}\n"

        prompt += """
결과는 반드시 아래 JSON 형식의 배열로만 반환하십시오:
[
  {
    "title": "작품명 (원제 포함)",
    "year": "발표 연도",
    "country": "제작 국가",
    "media": "매체 (영화/게임/소설/드라마 등)",
    "genre": "원작 장르",
    "summary": "핵심 줄거리 및 독창적 설정",
    "recommendation_reason": "스토리/에피소드적 가치 및 추천 이유"
  }
]
"""
        text = self._generate_with_retry(prompt, temperature=temperature, model=DISCOVERY_MODEL)
        data = self._parse_json_from_response(text)
        return data if isinstance(data, list) else [data]

    # 1.5. 실존성 및 서사 풍부도 검증 필터 (경량 모델 전담 - Gemini 4 Hydrogen 쿼터 보호: 0회 소모)
    def verify_work_candidate(self, work_info: Dict[str, Any]) -> Dict[str, Any]:
        title = work_info.get("title", "")
        media = work_info.get("media", "")
        year = work_info.get("year", "")
        country = work_info.get("country", "")
        summary = work_info.get("summary", "")

        prompt = f"""
당신은 전 세계의 영화, 드라마, 소설, 만화, 애니메이션, 게임 등의 데이터베이스를 꿰고 있는 팩트 체커입니다.
다음 발굴 후보 작품에 대해 [실존 여부]와 [서사 풍부도/분석 가능 여부]를 냉정하게 검증하십시오:

[후보 작품 정보]:
- 제목: {title}
- 매체: {media}
- 발표연도: {year}
- 국가: {country}
- 알려진 개요: {summary}

[검증 기준]:
1. [실존성 검증]: 이 작품이 실제로 제작, 출간, 방영, 출시 또는 온라인 커뮤니티/팬픽 플랫폼에 연재된 실존 작품인가? (가공의 작품, 환각, 모호한 뜬소문 타이틀은 부적격 is_valid=false)
2. [서사 풍부도 검증]: 에피소드나 사건별로 쪼개어 서사 분석을 진행할 수 있을 만큼 구체적인 플롯, 반전, 인간관계 갈등이 존재하는 작품인가? (단순한 분위기 위주 단편이거나 줄거리 정보가 전혀 없다면 is_valid=false)
3. [출처/참고 자료 좌표 확보]: 이 작품의 상세 줄거리, 에피소드 가이드, 대본, 비하인드 등을 확인할 수 있는 구체적인 출처/문서 좌표(예: 정확한 공식 원제, 위키피디아 문서명, TV Tropes 페이지명, 레딧 스레드/서브레딧 키워드, IMDb/MAL/Fandom 위키 명칭, 대본/팬포럼 출처 등)를 명시하십시오.
4. [공식 제목 정제]: 후보 제목에 임의로 지어낸 가짜 한글 제목이나 '~가 아닌', '~제외' 같은 설명 문구가 섞여 있다면 모두 제거하고, 실제 작품의 정확한 공식 원제 및 공인 한글명만 canonical_title에 기재하십시오.

반드시 아래 JSON 형식으로 반환하십시오:
{{
  "is_valid": true 또는 false,
  "rejection_reason": "부적격인 경우 사유 (실존 불명, 단순 단편/플롯 부재, 정보 공백 등. 적격이면 빈 문자열)",
  "canonical_title": "가장 정확한 공식 원제 및 한글명 (예: 더 이글 / The Eagle Has Landed)",
  "creator_or_author": "감독, 작가, 개발사 또는 원작자",
  "reference_sources": [
    "상세 줄거리 및 에피소드를 추적할 수 있는 구체적 출처/문서/포럼명 3~5개 (예: 'Wikipedia: The Eagle Has Landed (film)', 'TV Tropes: Operation Eagle', 'IMDb: tt0074452')"
  ]
}}
"""
        text = self._generate_with_retry(prompt, temperature=0.2, model=DISCOVERY_MODEL)
        return self._parse_json_from_response(text)

    # 2. 작품 및 에피소드 분석 (수정요청 3 반영: 스토리 요약본 형태, Fact vs Inference 제거)
    def analyze_episodes(self, work_title: str, additional_info: Optional[str] = None) -> Dict[str, Any]:
        prompt = f"""
작품 [{work_title}]에서 웹소설에 차용할 만한 가장 흥미진진하고 독창적인 개별 사건/에피소드들을 추출하여 분석하십시오.

[작성 지침 - 매우 중요]:
1. 사건의 발단, 갈등 관계, 반전, 해결 메커니즘을 항목별로 딱딱하게 쪼개지(파편화하지) 마십시오!
2. 위 요소들을 자연스럽게 녹여내어, 마치 '흥미진진한 스토리 요약본'을 읽듯이 에피소드의 시작부터 긴장감 넘치는 전개, 기막힌 반전과 결말까지 술술 읽히는 서사형 스토리로 소개하십시오.
3. Fact vs Inference 같은 분석 꼬리표는 절대 쓰지 마십시오.
4. 웹소설 작가가 읽고 "이 사건 구조 정말 재밌다! 내 소설에 써먹어야겠다"라고 느낄 수 있도록 사건의 재미와 서스펜스 포인트를 생생하게 담아내십시오.
"""
        if additional_info:
            prompt += f"\n참고 정보: {additional_info}\n"

        prompt += """
결과는 반드시 아래 JSON 형식으로 반환하십시오:
{
  "work_title": "작품명",
  "overall_premise": "작품 전체의 배경 및 핵심 전제 (2~3줄 요약)",
  "episodes": [
    {
      "episode_title": "에피소드/사건 소제목 (예: 고립된 설산에서의 독살 사건과 죄수 호송대의 반란)",
      "story_summary": "발단부터 갈등의 심화, 의외의 트릭이나 반전, 해결까지 한 편의 완성된 이야기처럼 자연스럽고 몰입감 있게 풀어낸 스토리 요약본 (2~4단락 분량)",
      "key_attraction": "이 에피소드가 독자를 몰입시키는 핵심 재미 포인트 (예: 밀실 심리전, 쫓고 쫓기는 속도감, 예상 밖의 배신 등)"
    }
  ]
}
"""
        text = self._generate_with_retry(prompt, temperature=0.7)
        return self._parse_json_from_response(text)

    # 3. 정통무협 에피소드 단위 치환/변환 (수정요청 4 반영: 에피소드별 독립 치환, 인물/세계관 통짜 변환 제거, 치환 아이디어 제시 중심)
    def adapt_to_wuxia(self, episode_analysis: Dict[str, Any]) -> Dict[str, Any]:
        prompt = f"""
다음 분석된 원작의 에피소드들을 [정통무협(正統武俠)] 웹소설 장르로 치환/변환하십시오.

[원작 에피소드 분석 데이터]:
{json.dumps(episode_analysis, ensure_ascii=False, indent=2)}

[핵심 지침 - 반드시 준수]:
1. 전체 작품 단위로 세계관이나 등장인물 명단, 세력 관계를 통째로 치환하지 마십시오!
2. 오직 [각 에피소드/사건 단위]로 정통무협 치환 작업을 진행하십시오.
3. 자세한 캐릭터 이름, 구체적인 설정 등을 소설 집필하듯 길게 늘어놓지 마십시오.
4. 해당 에피소드의 매력적인 상황(예: 기막힌 추격전, 인질 맞교환 트릭, 밀실에서의 배신과 심리전 등)을 정통무협 장르에서 어떻게 기막히게 써먹을 수 있는지 [실전 치환 아이디어들]을 다양한 각도에서 제시하십시오!
   - 예: 추격전 에피소드라면:
     * 아이디어 1: "마교의 비밀 결사조를 추격하는 정파 명문세가 고수들의 암야 추격전으로 치환"
     * 아이디어 2: "마교 내부에 잠입한 정파 첩자가 비밀 장부를 탈취해 달아나고, 마교 십대추살조가 맹렬히 뒤쫓는 상황으로 치환"
     * 아이디어 3: "표국의 배신자를 쫓는 표사들과 그 뒤를 덮치는 녹림 수채의 3파전 매복 추격전으로 치환"
5. 각 에피소드별 치환 아이디어는 서로 이야기가 이어지지 않아도 상관없습니다. 각각 독립된 훌륭한 무협 에피소드 소재로 활용할 수 있어야 합니다.
6. [仙俠(선협) 절대 금지]: 도술, 선술, 영약 신선화, 강시, 환혼술, 기문진법 결계 등 선협 판타지는 100% 배제하고, 순수 정통무협(구파일방, 세가, 표국, 관부, 사파, 기경팔맥, 암기, 독공, 점혈, 협과 은원)의 문법만을 사용하십시오.

결과는 반드시 아래 JSON 형식으로 반환하십시오:
{{
  "work_title": "원작명",
  "adapted_episodes": [
    {{
      "original_episode_title": "원작 에피소드명",
      "wuxia_situation_concept": "무협으로 변환할 핵심 상황 컨셉 (1~2줄)",
      "adaptation_ideas": [
        {{
          "direction_name": "치환 방향 (예: 정파 vs 마교 첩보 추격전)",
          "idea_description": "어떤 세력과 인물들이 어떤 위기와 갈등 속에 놓이며, 사건이 어떻게 전개되고 반전이 일어나는지에 대한 구체적 치환 아이디어 설명",
          "novel_writing_hook": "웹소설에 실제 집필할 때 독자의 반응을 이끌어낼 핵심 사이다/클라이맥스 포인트"
        }}
      ],
      "orthodox_martial_elements": "이 에피소드에 어울리는 정통무협 기믹 (예: 특정 경공술, 사천당문 암기/독, 기경팔맥 점혈 트릭, 관부 금의위와의 묵계 등)"
    }}
  ]
}}
"""
        text = self._generate_with_retry(
            prompt,
            system_instruction=WUXIA_STRICT_SYSTEM_INSTRUCTION,
            temperature=0.8
        )
        return self._parse_json_from_response(text)

    # 4. 결과 Markdown 저장 (가독성 높은 기획 리포트 형식)
    def export_to_markdown(
        self,
        work_info: Dict[str, Any],
        analysis: Dict[str, Any],
        wuxia_data: Optional[Dict[str, Any]] = None,
        verification: Optional[Dict[str, Any]] = None
    ) -> Path:
        safe_title = re.sub(r'[\\/*?:"<>|]', "", work_info.get("title", "work")).strip().replace(" ", "_")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{timestamp}_{safe_title}.md"
        filepath = self.storage_dir / filename

        lines = []
        lines.append(f"# [정통무협 에피소드 발굴 리포트] {work_info.get('title')}")
        lines.append(f"- **생성 일시**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append(f"- **원작 정보**: {work_info.get('title')} ({work_info.get('year', '')}, {work_info.get('country', '')}) | {work_info.get('media', '')} ({work_info.get('genre', '')})")
        if verification:
            creator = verification.get("creator_or_author")
            if creator:
                lines.append(f"- **원작자/제작**: {creator}")
        lines.append("\n---\n")

        lines.append("## 1. 원작 및 추천 배경")
        lines.append(f"**전체 줄거리 요약**:\n{work_info.get('summary', '')}\n")
        lines.append(f"**추천 이유**:\n{work_info.get('recommendation_reason', '')}\n")
        lines.append("\n---\n")

        lines.append("## 2. 핵심 에피소드 분석 및 정통무협 치환 아이디어")
        lines.append(f"**작품 핵심 전제**: {analysis.get('overall_premise', '')}\n")
        
        episodes_analysis = analysis.get("episodes", [])

        for i, ep in enumerate(episodes_analysis, 1):
            ep_title = ep.get("episode_title", f"사건 {i}")
            lines.append(f"### ❖ [사건 {i}] {ep_title}")
            lines.append(f"**📖 원작 에피소드 스토리**:\n{ep.get('story_summary', '')}\n")
            lines.append(f"**✨ 핵심 재미 포인트**: {ep.get('key_attraction', '')}\n")

            # 일체형(unified) wuxia_adaptation 우선 탐색, 없으면 분리형 wuxia_data 매핑
            matching_adapted = ep.get("wuxia_adaptation")
            if not matching_adapted and wuxia_data:
                adapted_episodes = wuxia_data.get("adapted_episodes", [])
                if i - 1 < len(adapted_episodes):
                    matching_adapted = adapted_episodes[i - 1]

            if matching_adapted:
                lines.append(f"#### ⚔️ 정통무협 치환 아이디어 (선협 배제)")
                lines.append(f"**상황 컨셉**: {matching_adapted.get('wuxia_situation_concept', '')}\n")
                
                ideas = matching_adapted.get("adaptation_ideas", [])
                for j, idea in enumerate(ideas, 1):
                    lines.append(f"**[방향 {j}] {idea.get('direction_name', '')}**")
                    lines.append(f"- **치환 아이디어**: {idea.get('idea_description', '')}")
                    lines.append(f"- **사이다/클라이맥스 훅**: {idea.get('novel_writing_hook', '')}\n")
                
                if matching_adapted.get("orthodox_martial_elements"):
                    lines.append(f"**💡 추천 무협 기믹/요소**: {matching_adapted.get('orthodox_martial_elements')}\n")

            lines.append("\n---\n")

        content = "\n".join(lines)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)

        self.add_to_history(work_info.get("title", ""))
        return filepath

    def _parse_json_from_response(self, text: str) -> Any:
        try:
            cleaned = text.strip()
            if "```json" in cleaned:
                cleaned = cleaned.split("```json")[1].split("```")[0].strip()
            elif "```" in cleaned:
                cleaned = cleaned.split("```")[1].split("```")[0].strip()
            return json.loads(cleaned)
        except Exception as e:
            match = re.search(r"(\[.*\]|\{.*\})", text, re.DOTALL)
            if match:
                return json.loads(match.group(1))
            raise ValueError(f"AI 응답에서 JSON 파싱 실패: {e}\n{text[:300]}")
