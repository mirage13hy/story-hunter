"""
클라우드 정기 자동 실행 워커 (Scheduled Job v3.0)
- 일 6회, 회당 1작품씩 자동 실행
- 1작품 발굴(3.5-flash-lite) -> 곧바로 정통무협 에피소드 치환(3.5-flash) -> Firebase 클라우드 DB 및 로컬에 자동 누적!
- 실패 시 지수 백오프 재시도 및 모델 자동 전환(폴백) 메커니즘 탑재
"""

import os
import sys
import json
import time
import random
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()

KST = timezone(timedelta(hours=9))

MAX_RUN_LOGS = 200          # Firebase 실행 로그 보관 한도
MAX_ARCHIVE_ITEMS = 500     # Firebase 전체 무협 아카이브 보관 한도 (채택작은 초과 시에도 영구 보존)
MAX_TRACE_ATTEMPTS = 80     # 1회 실행당 기록할 모델 호출 시도 수 상한
MAX_DISCOVERY_ATTEMPTS = 8  # 1단계/1.5단계 발굴·검증 시도 횟수 (경량 모델, Hydrogen 쿼터 0회)
MAX_ADAPT_ROUNDS = 2        # 거절성 응답 시 다른 작품으로 재발굴하는 최대 라운드

RUN_TRACE = None
RUN_START = time.time()

from pipeline import (
    StoryHunterPipeline,
    DISCOVERY_MODEL,
    ADAPTATION_MODEL,
    WUXIA_STRICT_SYSTEM_INSTRUCTION,
    is_duplicate_work,
    is_polluted_title,
    find_franchise_overlap,
    DailyQuotaExhaustedError,
    AdaptationRefusalError,
)

FIREBASE_DATABASE_URL = "https://kids-location-check-default-rtdb.firebaseio.com"

# 각 테마에 (테마 문구, 매체/장르 축 태그)를 부여해 최근 발굴된 축을 회피하는 균형 로테이션에 활용
THEME_ITEMS = [
    ("상업적 성공은 못했으나 스토리가 경이로운 숨은 하이스트/케이퍼 걸작", {"범죄", "영화"}),
    ("서부극 또는 개척 시대 배경의 치열한 복수극 및 인간 군상 명작", {"서부극", "복수"}),
    ("비정한 지하 범죄 조직과 공권력의 결탁을 다룬 하드보일드 누아르", {"범죄", "누아르"}),
    ("세계 각국의 신화/전설을 현대적으로 재해석한 기괴하고 매력적인 스토리", {"판타지", "신화"}),
    ("레딧(Reddit) 미스터리 스레드나 컬트 작품 중 플롯이 파격적인 이야기", {"웹연재", "호러"}),
    ("법정 공방과 치열한 심리 공방을 다룬 명품 법정 드라마", {"드라마", "법정"}),
    ("방대하고 치밀한 세계관과 압도적 몰입감을 자랑하는 대작 스토리 게임", {"게임", "판타지"}),
    ("탄탄한 각본과 입체적 인물 군상이 돋보이는 명품 미드/영드 시리즈", {"드라마", "스릴러"}),
    ("교묘한 트릭과 숨 막히는 두뇌 싸움이 펼쳐지는 본격 추리물", {"추리", "소설"}),
    ("원작을 뛰어넘는 기발한 재해석과 치밀한 전개를 보여주는 하이퀄리티 팬픽 및 웹연재작 (단, 이미 발굴된 원작의 파생작 반복 제외)", {"웹연재", "팬픽"}),
    ("고뇌와 신념의 충돌, 다크한 이면이 돋보이는 입체적인 히어로물 및 안티히어로 서사", {"액션", "만화"}),
    ("마지막 순간까지 예측을 뒤엎으며 전율을 안기는 기막힌 반전 서사 명작", {"스릴러", "영화"}),
    ("독창적 컨셉과 기발한 내러티브 아이디어가 돋보이는 인디 게임 스토리", {"게임", "SF"}),
    ("치밀한 복선과 장대한 서사 구조를 지닌 대작 스토리 애니메이션 및 만화", {"만화", "애니"}),
    # --- 신규 다각화 테마 6종 ---
    ("치열한 전술과 사투가 오가는 전쟁, 군략, 용병단, 포위전 명작", {"전쟁", "역사"}),
    ("스승과 제자의 성장, 혹독한 수련, 치열한 라이벌 승부를 다룬 작품 (스포츠, 바둑, 요리, 장인 대결물 포함)", {"성장", "승부"}),
    ("상단, 교역, 기업·조직의 이권과 주도권을 두고 벌이는 경영 쟁탈전 서사", {"경영", "상업"}),
    ("미지의 세계를 향한 탐험, 극한 생존, 로드무비 또는 유쾌한 버디 활극 명작", {"모험", "활극"}),
    ("1990년대 이전의 시대를 초월한 고전 문학, 희곡, 연극 또는 고전 명작 영화", {"고전", "소설"}),
    ("영미·일본 외 유럽, 중남미, 한국, 홍콩, 중국, 대만 등 비영미권 걸작 서사", {"비영미권", "영화"}),
]
THEME_POOL = [t for t, _ in THEME_ITEMS]


def _extract_tags_from_report(item: dict) -> set:
    """리포트의 원작 정보 줄에서 매체/장르 축 태그 추출 (최근 발굴 편향 회피용)"""
    text = ((item.get("title") or "") + " " + (item.get("markdown") or "")[:450]).lower()
    tags = set()
    rules = {
        "게임": ["게임", "game", "비주얼 노벨", "rpg", "인디"],
        "드라마": ["드라마", "시리즈", "tv", "미드", "영드", "일드", "hbo", "bbc"],
        "영화": ["영화", "film"],
        "소설": ["소설", "문학", "희곡", "연극", "novel"],
        "만화": ["만화", "코믹", "그래픽 노블", "애니", "ova", "manga"],
        "웹연재": ["팬픽", "웹연재", "웹소설", "레딧", "nosleep", "fanfiction"],
        "범죄": ["범죄", "누아르", "느와르", "하이스트", "케이퍼"],
        "추리": ["추리", "미스터리", "법정", "탐정"],
        "스릴러": ["스릴러", "서스펜스", "호러", "공포"],
        "서부극": ["서부", "웨스턴"],
        "전쟁": ["전쟁", "군략", "용병", "밀리터리", "포위"],
        "성장": ["스포츠", "바둑", "요리", "수련", "성장", "라이벌"],
        "경영": ["경영", "상단", "기업", "교역", "경제"],
        "모험": ["탐험", "생존", "로드무비", "버디", "모험", "활극"],
        "판타지": ["판타지", "신화", "오컬트"],
        "SF": ["sf", "타임루프", "디스토피아", "사이버"],
    }
    for tag, kws in rules.items():
        if any(kw in text for kw in kws):
            tags.add(tag)
    return tags


def pick_balanced_theme(recent_tag_counts: dict, used_themes: set) -> str:
    """최근 아카이브에 적게 등장한 매체/장르 축의 테마를 우선 선택 (로테이션)"""
    candidates = [(t, tags) for t, tags in THEME_ITEMS if t not in used_themes]
    if not candidates:
        candidates = list(THEME_ITEMS)
    scored = []
    for t, tags in candidates:
        score = sum(recent_tag_counts.get(tag, 0) for tag in tags)
        scored.append((score, t))
    min_score = min(s for s, _ in scored)
    # 최소 점수 구간(여유 +1) 내에서 랜덤 선택해 다양성과 균형 동시 확보
    top_pool = [t for s, t in scored if s <= min_score + 1]
    return random.choice(top_pool)

def _get_firebase_auth():
    """Firebase 비공개 규칙 통과용 인증 (FIREBASE_DB_SECRET 또는 FIREBASE_SERVICE_ACCOUNT)"""
    db_secret = os.environ.get("FIREBASE_DB_SECRET", "").strip()
    if db_secret:
        return f"?auth={db_secret}", {}
    sa_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if sa_json:
        try:
            from google.oauth2 import service_account
            import google.auth.transport.requests
            info = json.loads(sa_json)
            creds = service_account.Credentials.from_service_account_info(
                info,
                scopes=[
                    "https://www.googleapis.com/auth/userinfo.email",
                    "https://www.googleapis.com/auth/firebase.database",
                ],
            )
            creds.refresh(google.auth.transport.requests.Request())
            return "", {"Authorization": f"Bearer {creds.token}"}
        except Exception as e:
            print(f"!! Firebase 서비스 계정 인증 토큰 생성 실패: {e}")
    return "", {}


def _firebase_request(path: str, method: str = "GET", payload=None, timeout: int = 15):
    query, auth_headers = _get_firebase_auth()
    url = f"{FIREBASE_DATABASE_URL}/{path.lstrip('/')}{query}"
    headers = {"Content-Type": "application/json", **auth_headers}
    data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data_bytes, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        body = res.read().decode("utf-8")
        return res.status, (json.loads(body) if body else None)


def _new_run_trace() -> dict:
    now = int(time.time() * 1000)
    return {
        "id": f"worker_{now}_{random.randint(100, 999)}",
        "source": "worker",
        "mode": "schedule",
        "device": "github-actions",
        "time": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
        "timestamp": now,
        "status": "running",
        "workTitle": "",
        "usedModel": "",
        "apiMode": "generateContent",
        "totalSec": 0,
        "finalError": "",
        "attempts": [],
    }


def save_run_trace(trace: dict, prune: bool = False):
    """실행 진단 로그를 Firebase(story_hunter/run_logs)에 저장 (웹앱 [📋 로그]에서 열람). 실패해도 본 작업엔 영향 없음"""
    try:
        trace["updatedAt"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        _firebase_request(f"story_hunter/run_logs/{trace['id']}.json", method="PUT", payload=trace, timeout=15)
        if prune:
            _, data = _firebase_request("story_hunter/run_logs.json", method="GET", timeout=20)
            if isinstance(data, dict) and len(data) > MAX_RUN_LOGS:
                ordered = sorted(data.items(), key=lambda kv: (kv[1] or {}).get("timestamp", 0) if isinstance(kv[1], dict) else 0)
                for key, _ in ordered[:len(data) - MAX_RUN_LOGS]:
                    _firebase_request(f"story_hunter/run_logs/{key}.json", method="DELETE", timeout=10)
    except Exception as e:
        print(f"!! 실행 로그 저장 실패(본 작업엔 영향 없음): {e}")


def log_run_failure(stage: str, detail: str):
    """실패 사유를 Firebase(story_hunter/run_logs)에 남기고, 깃허브에 '실패(빨간 X)'로 표시되도록 종료"""
    global RUN_TRACE
    try:
        if RUN_TRACE is None:
            RUN_TRACE = _new_run_trace()
        RUN_TRACE.update({
            "status": "error",
            "stage": stage,
            "finalError": f"[{stage}] {str(detail)[:1500]}",
            "totalSec": round(time.time() - RUN_START, 1),
        })
        save_run_trace(RUN_TRACE, prune=True)
    except Exception as e:
        print(f"!! 실패 로그 기록조차 실패: {e}")
    print(f"!! [{stage}] 실패로 종료: {detail}")
    sys.exit(1)


def push_to_firebase(report: dict):
    """Firebase Realtime Database에 변환 리포트를 저장 (저장 실패 시 예외 발생 → 회차 실패 처리)"""
    report_id = report.get("id")
    status, _ = _firebase_request(f"story_hunter/archive/{report_id}.json", method="PUT", payload=report, timeout=20)
    if status not in (200, 204):
        raise RuntimeError(f"Firebase 저장 응답 코드 {status}")
    print(f">> [Firebase 클라우드 DB 저장 완료]: {report_id}")

    try:
        # 최대 보관 한도 초과 시 가장 오래된 항목 정리 (채택 안 된 항목 우선 정리)
        _, all_data = _firebase_request("story_hunter/archive.json", method="GET", timeout=15)
        all_data = all_data or {}

        if len(all_data) > MAX_ARCHIVE_ITEMS:
            print(f">> 현재 보관량 {len(all_data)}개 (상한 {MAX_ARCHIVE_ITEMS}개 초과 감지). 오래된 비채택 리포트를 정리합니다...")
            sorted_items = sorted(all_data.items(), key=lambda x: x[1].get("timestamp", 0))
            excess_count = len(all_data) - MAX_ARCHIVE_ITEMS
            deleted = 0
            for item_id, item_val in sorted_items:
                if not item_val.get("isAdopted", False):  # 채택된 중요 리포트는 보존
                    _firebase_request(f"story_hunter/archive/{item_id}.json", method="DELETE", timeout=10)
                    deleted += 1
                    if deleted >= excess_count:
                        break
            print(f">> 총 {deleted}개의 이전 보관 항목이 정리되었습니다.")
    except Exception as e:
        print(f"!! [{MAX_ARCHIVE_ITEMS}개 보관 정리 중 예외 (저장 자체는 완료)]: {e}")


def fetch_archive_context_from_firebase() -> tuple:
    """Firebase 클라우드 아카이브에서 전체 제목 목록과 최근 8작품의 매체/장르 빈도를 1회 요청으로 조회"""
    try:
        _, data = _firebase_request("story_hunter/archive.json", method="GET", timeout=15)
        data = data or {}
        items = [v for v in data.values() if isinstance(v, dict) and v.get("title")]
        titles = [v.get("title", "") for v in items]
        recent_items = sorted(items, key=lambda x: x.get("timestamp", 0), reverse=True)[:8]
        tag_counts = {}
        for it in recent_items:
            for tg in _extract_tags_from_report(it):
                tag_counts[tg] = tag_counts.get(tg, 0) + 1
        return titles, tag_counts
    except Exception as e:
        print(f"!! Firebase 기존 작품 목록 조회 실패 (로컬 이력으로 대체): {e}")
        return [], {}


def fetch_existing_titles_from_firebase() -> list:
    """Firebase 클라우드 아카이브에 이미 존재하는 모든 작품 제목을 실시간 조회 (중복 발굴 100% 방지용)"""
    titles, _ = fetch_archive_context_from_firebase()
    return titles


def get_next_pacific_reset_info() -> dict:
    """구글 Gemini 일일 한도 초기화 시각(미국 태평양 자정 + 여유 5분 → 겨울 17:05 / 여름 16:05 KST) 계산"""
    try:
        pt_now = datetime.now(ZoneInfo("America/Los_Angeles"))
        next_midnight = (pt_now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        kst_reset = next_midnight.astimezone(KST)
    except Exception:
        kst_now = datetime.now(KST)
        target = kst_now.replace(hour=17, minute=5, second=0, microsecond=0)
        kst_reset = target if kst_now < target else (target + timedelta(days=1))
    return {
        "until_ms": int(kst_reset.timestamp() * 1000),
        "until_kst": kst_reset.strftime("%Y-%m-%d %H:%M:%S KST"),
    }


def check_quota_pause_until() -> str:
    """일일 한도 소진으로 인한 자동 대기 상태 여부 확인 (대기 중이면 해제 시각 문자열 반환, 아니면 빈 문자열)"""
    try:
        _, data = _firebase_request("story_hunter_private/pause_until.json", method="GET", timeout=10)
        if isinstance(data, dict) and data.get("until_ms", 0) > int(time.time() * 1000):
            return data.get("until_kst", "다음 리셋 시각")
    except Exception:
        pass
    return ""


def set_quota_pause_until(reason: str):
    """Gemini 4 Hydrogen 일일 한도 소진 시 다음 태평양 자정(오후 4~5시 KST)까지 자동 대기 기록"""
    reset_info = get_next_pacific_reset_info()
    payload = {
        **reset_info,
        "reason": str(reason)[:500],
        "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
    }
    try:
        _firebase_request("story_hunter_private/pause_until.json", method="PUT", payload=payload, timeout=10)
        print(f">> [자동 대기 등록 완료] {reset_info['until_kst']}까지 나머지 회차는 API 호출 없이 건너뜁니다.")
    except Exception as e:
        print(f"!! 자동 대기 기록 실패: {e}")


def drain_pipeline_attempts(pipeline, stage: str):
    """pipeline이 쌓은 모델 호출 시도 기록을 실행 로그(RUN_TRACE)로 옮기고 Firebase에 중간 저장"""
    entries = list(pipeline.attempt_log)
    pipeline.attempt_log.clear()
    if RUN_TRACE is None or not entries:
        return
    for a in entries:
        item = dict(a)
        item["stage"] = stage
        if len(RUN_TRACE["attempts"]) < MAX_TRACE_ATTEMPTS:
            RUN_TRACE["attempts"].append(item)
    RUN_TRACE["totalSec"] = round(time.time() - RUN_START, 1)
    save_run_trace(RUN_TRACE)


DISCOVERY_ANGLES = [
    "1960~1980년대 고전/레트로 시대의 덜 알려진 실존 수작 우선",
    "1990년대~2000년대 초반 비평가 호평작 또는 컬트 매니아작 우선",
    "유럽(프랑스·이탈리아·스페인·북유럽·동유럽) 또는 중남미 실존 작품 우선",
    "한국·홍콩·대만·일본·동남아의 숨은 명작(단, 너무 흔한 대표작 제외) 우선",
    "고전 희곡·단편집·중편 소설·그래픽 노블·라디오 드라마·TV 단막극 등 비주류 매체 우선",
    "2010년대 이후 인디 게임·비주얼 노벨·TRPG 시나리오·독립 영화 실존 수작 우선",
    "역사 실화 기반 드라마·첩보 실화·해양/항해·산악/탐험 실존 서사 우선",
    "영국 BBC/ITV 미니시리즈, 캐나다·호주·뉴질랜드 실존 영화·드라마·소설 우선",
]

DISCOVERY_BATCH_COUNT = 5  # 1회 경량 호출당 후보 5편 일괄 탐색 (중복 소진 방지, Hydrogen 쿼터 0회)


def discover_candidate(pipeline, all_existing_titles: list, recent_tag_counts: dict = None):
    """1단계 발굴(회당 5후보) + 1.5단계 검증 (경량 모델, Hydrogen 쿼터 0회). 성공 시 (work, verification), 실패 시 (None, None)"""
    recent_tag_counts = recent_tag_counts or {}
    used_themes = set()
    angles = list(DISCOVERY_ANGLES)
    random.shuffle(angles)
    stats = {
        "attempts": 0,
        "candidatesTotal": 0,
        "dupBlocked": 0,
        "franchiseBlocked": 0,
        "pollutedBlocked": 0,
        "verifRejected": 0,
        "apiErrors": 0,
    }

    for attempt in range(MAX_DISCOVERY_ATTEMPTS):
        stats["attempts"] += 1
        selected_theme = pick_balanced_theme(recent_tag_counts, used_themes)
        used_themes.add(selected_theme)
        angle_hint = angles[attempt % len(angles)]
        themed_query = f"{selected_theme} | 탐색 관점: {angle_hint} (서로 다른 국가·시대·매체의 비중복 후보 {DISCOVERY_BATCH_COUNT}편 제시)"
        temp = min(1.05, 0.92 + attempt * 0.02)
        print(f"\n>> [발굴/검증 시도 {attempt + 1}/{MAX_DISCOVERY_ATTEMPTS}] 테마: [{selected_theme}] | 관점: [{angle_hint}]")
        try:
            try:
                candidates = pipeline.discover_works(
                    theme_or_genre=themed_query,
                    count=DISCOVERY_BATCH_COUNT,
                    extra_exclude=all_existing_titles,
                    temperature=temp,
                )
            finally:
                drain_pipeline_attempts(pipeline, "step1")
            if not candidates:
                continue

            for idx, candidate in enumerate(candidates, 1):
                if not isinstance(candidate, dict):
                    continue
                stats["candidatesTotal"] += 1
                cand_title = candidate.get("title", "")
                cand_summary = candidate.get("summary", "")
                print(f">> 발굴 후보 ({idx}/{len(candidates)}): {cand_title} ({candidate.get('media', '')})")

                # 0차 코드 레벨 제목 오염 차단 ('~가 아닌', '~대신', '~제외' 등)
                polluted = is_polluted_title(cand_title)
                if polluted:
                    stats["pollutedBlocked"] += 1
                    print(f"!! [1단계 오염 제목 차단]: '{cand_title}' (사유: {polluted}) → 다음 후보 확인")
                    continue

                # 1차 코드 레벨 중복 및 동일 프랜차이즈 파생작 차단
                dup_match = is_duplicate_work(cand_title, all_existing_titles)
                if dup_match:
                    stats["dupBlocked"] += 1
                    print(f"!! [1단계 중복 작품 차단]: '{cand_title}' ↔ 기존 '{dup_match}' 중복 감지!")
                    print(f"   -> [Gemini 4 Hydrogen 쿼터 보존(0회 소모)] 즉시 폐기하고 다음 후보 확인")
                    all_existing_titles.append(cand_title)
                    continue

                fran_match = find_franchise_overlap(cand_title, cand_summary, all_existing_titles)
                if fran_match:
                    stats["franchiseBlocked"] += 1
                    print(f"!! [1단계 동일 원작 파생작 차단]: '{cand_title}' — {fran_match} → 다음 후보 확인")
                    all_existing_titles.append(cand_title)
                    continue

                # 1.5단계 경량 팩트체크 및 출처/자료 좌표 확보 (경량 모델 - 고위 모델 쿼터 소모 0회)
                print(f">> [1.5단계 팩트체크 & 서사 분석 가능여부 검증 중...] (모델: {DISCOVERY_MODEL})")
                try:
                    verif = pipeline.verify_work_candidate(candidate)
                finally:
                    drain_pipeline_attempts(pipeline, "step1.5")
                if verif.get("is_valid", False):
                    canonical_cand = verif.get("canonical_title", cand_title)
                    polluted2 = is_polluted_title(canonical_cand)
                    if polluted2:
                        stats["pollutedBlocked"] += 1
                        print(f"!! [1.5단계 오염 제목 차단]: '{canonical_cand}' (사유: {polluted2}) → 다음 후보 확인")
                        continue
                    # 2차 코드 레벨 중복 및 동일 프랜차이즈 차단 (공식 원제 정규화 후 재검사)
                    dup_match2 = is_duplicate_work(canonical_cand, all_existing_titles)
                    if dup_match2:
                        stats["dupBlocked"] += 1
                        print(f"!! [1.5단계 중복 작품 차단]: '{canonical_cand}' ↔ 기존 '{dup_match2}' 중복 감지!")
                        print(f"   -> [Gemini 4 Hydrogen 쿼터 보존(0회 소모)] 즉시 폐기하고 다음 후보 확인")
                        all_existing_titles.append(canonical_cand)
                        continue
                    fran_match2 = find_franchise_overlap(canonical_cand, cand_summary, all_existing_titles)
                    if fran_match2:
                        stats["franchiseBlocked"] += 1
                        print(f"!! [1.5단계 동일 원작 파생작 차단]: '{canonical_cand}' — {fran_match2} → 다음 후보 확인")
                        all_existing_titles.append(canonical_cand)
                        continue

                    if RUN_TRACE is not None:
                        RUN_TRACE["discoveryStats"] = stats
                    print(f">> [1.5단계 검증 통과! 실존 작품 및 서사 확인]: {canonical_cand}")
                    print(f"   - 창작자/원작: {verif.get('creator_or_author', '확인됨')}")
                    return candidate, verif
                else:
                    stats["verifRejected"] += 1
                    reason = verif.get("rejection_reason", "실존 불명 또는 서사 자료 불충분")
                    print(f"!! [1.5단계 검증 탈락]: {cand_title} - 사유: {reason}")
                    print(f"   -> [Gemini 4 Hydrogen 쿼터 보존(0회 소모)] 즉시 폐기하고 다음 숨은 명작을 탐색합니다.")
        except Exception as e:
            stats["apiErrors"] += 1
            print(f"!! 발굴/검증 시도 {attempt + 1} 중 일시 오류: {e}")
            time.sleep(10)

    if RUN_TRACE is not None:
        RUN_TRACE["discoveryStats"] = stats
    return None, None


def build_adaptation_prompt(canonical_title: str, creator: str, target_work: dict, ref_sources_str: str) -> str:
    return f"""
당신은 전 세계의 서사 매체(영화, 드라마, 소설, 만화, 게임 등)를 정통무협(正統武俠) 웹소설로 재창조하는 최고의 스토리 디렉터입니다.

작품 [{canonical_title}] (제작/원작자: {creator}, 매체: {target_work.get('media', '')}, 연도: {target_work.get('year', '')})을 바탕으로,
1) 원작의 핵심 사건/에피소드를 생생한 서사형 스토리로 심층 분석하고,
2) 각 에피소드를 [정통무협(正統武俠)] 장르로 완벽히 치환하십시오.

[작품 출처 및 참고 문서 좌표]:
{ref_sources_str}

[원작 기본 줄거리/설정 개요]:
{target_work.get('summary', '')}

[작성 및 치환 지침 - 절대 준수]:
1. [실제 서사 종합]: 위 작품의 공식 줄거리, 위키, TV Tropes, 레딧 스레드, 대본, 팬포럼 등에 기록된 실제 사건 전개와 갈등을 종합 활용하십시오.
2. [서사형 스토리텔링]: 에피소드를 항목별로 딱딱하게 파편화하지 말고, 발단부터 갈등 심화, 반전, 해결까지 한 편의 완성된 이야기처럼 자연스럽게 풀어낸 '스토리 요약본(2~4단락)'으로 작성하십시오. (Fact vs Inference 등 분석 꼬리표 금지)
3. [에피소드 단위 독립 치환]: 전체 세계관이나 인물 명단을 통째로 바꾸지 말고, 오직 [각 사건/에피소드 단위]로 정통무협 치환 아이디어를 다각도에서 제시하십시오.
4. [仙俠(선협) 절대 금지]: 도술, 선술, 영약 신선화, 강시, 환혼술, 기문진법 결계 등 선협 판타지는 100% 배제하고, 순수 정통무협(구파일방, 세가, 표국, 관부, 사파, 기경팔맥, 암기, 독공, 점혈, 협과 은원)의 문법만을 사용하십시오.
5. [에피소드 개수 제한]: 원작에서 가장 임팩트 있는 핵심 사건/에피소드는 반드시 3~5개(최대 5개 이하)로 엄선하여 작성하십시오.
6. [거절 금지]: 외부 검색이 불가능하더라도 위에 제공된 개요와 출처 좌표, 알고 있는 지식을 바탕으로 작성하십시오. '확인할 수 없다'는 이유로 작업을 거절하거나 설명문을 출력하지 마십시오.
7. [JSON 문법 엄수]: 응답은 JSON 객체 하나만 출력하십시오. 문자열 값 안에 큰따옴표(")를 쓸 때는 반드시 \\" 로 이스케이프하거나 작은따옴표로 대체하고, 문자열 안의 줄바꿈은 \\n 으로 표기하십시오.

반드시 아래 JSON 형식으로 반환하십시오:
{{
  "work_title": "{canonical_title}",
  "overall_premise": "작품 전체의 배경 및 핵심 전제 (2~3줄)",
  "episodes": [
    {{
      "episode_title": "에피소드 소제목",
      "story_summary": "발단부터 갈등 심화, 반전, 해결까지 한 편의 완성된 이야기처럼 자연스럽게 풀어낸 스토리 요약본 (2~4단락)",
      "key_attraction": "이 에피소드의 핵심 재미/몰입 포인트",
      "wuxia_adaptation": {{
        "wuxia_situation_concept": "무협으로 변환할 핵심 상황 컨셉 (1~2줄)",
        "adaptation_ideas": [
          {{
            "direction_name": "치환 방향",
            "idea_description": "구체적인 치환 아이디어 설명",
            "novel_writing_hook": "웹소설에 실제 집필할 때 독자의 반응을 이끌어낼 핵심 사이다/클라이맥스 포인트"
          }}
        ],
        "orthodox_martial_elements": "이 에피소드에 어울리는 정통무협 기믹"
      }}
    }}
  ]
}}
"""


def adapt_candidate(pipeline, target_work: dict, canonical_title: str, creator: str, ref_sources_str: str):
    """2단계: Hydrogen 우선 → 3.8 Flash 폴백 호출 후 JSON 파싱(필요 시 경량 모델로 수선). (combined_data, used_model) 반환"""
    unified_prompt = build_adaptation_prompt(canonical_title, creator, target_work, ref_sources_str)
    used_model = ""
    try:
        response_text = pipeline._generate_with_retry(
            prompt=unified_prompt,
            system_instruction=WUXIA_STRICT_SYSTEM_INSTRUCTION,
            model=ADAPTATION_MODEL,
            temperature=0.75
        )
        used_model = pipeline.last_used_model
        try:
            combined_data = pipeline.parse_adaptation_response(response_text)
        except Exception as parse_err:
            # 파싱 실패 시 원문 앞부분을 기록해 원인 분석에 활용
            if RUN_TRACE is not None:
                RUN_TRACE["attempts"].append({
                    "time": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
                    "stage": "step2-parse",
                    "model": used_model,
                    "apiMode": "generateContent",
                    "attempt": 1,
                    "outcome": "json_parse_error",
                    "httpStatus": None,
                    "elapsedSec": 0,
                    "detail": f"{parse_err} || 원문: {(response_text or '')[:500]}"[:800],
                    "usage": None,
                })
            raise
        return combined_data, used_model
    finally:
        drain_pipeline_attempts(pipeline, "step2")


def run_single_auto_pipeline():
    global RUN_TRACE, RUN_START
    RUN_START = time.time()
    RUN_TRACE = _new_run_trace()

    print("=" * 65)
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 정기 자동 발굴 & 무협 치환 워커 시작 (1작품 완결형)")
    print("=" * 65)

    paused_until = check_quota_pause_until()
    if paused_until:
        print(f">> [일일 한도 리셋 대기 중] {paused_until}까지 일시 정지 설정됨 → Gemini API 호출 없이 정상 종료합니다.")
        print("=" * 65)
        return "quota_paused"

    pipeline = StoryHunterPipeline(storage_dir="storage")

    # 클라우드(Firebase) + 로컬 아카이브 전체 제목 및 최근 8작품 매체/장르 분포 동기화
    cloud_titles, recent_tag_counts = fetch_archive_context_from_firebase()
    all_existing_titles = list(set(pipeline.get_history() + cloud_titles))
    print(f">> [중복 방지 동기화] 클라우드+로컬 기존 작품 {len(all_existing_titles)}개 제외 목록 확보")
    if recent_tag_counts:
        print(f">> [편향 회피 로테이션] 최근 8작품 분포: {recent_tag_counts}")

    combined_data = None
    target_work = None
    verification = None
    canonical_title = ""
    creator = ""
    used_model = ""

    for adapt_round in range(1, MAX_ADAPT_ROUNDS + 1):
        # 1. 숨은 명작 발굴 및 1.5단계 경량 팩트체크 검증 (Gemini 4 Hydrogen 쿼터 낭비 100% 방지)
        target_work, verification = discover_candidate(pipeline, all_existing_titles, recent_tag_counts)
        if not target_work or not verification:
            log_run_failure("1단계/1.5단계 발굴 및 검증", "유효한 실존 작품 후보 확보 실패")

        canonical_title = verification.get("canonical_title") or target_work.get("title", "")
        creator = verification.get("creator_or_author", "")
        ref_sources = verification.get("reference_sources", [])
        ref_sources_str = "\n".join([f"- {s}" for s in ref_sources]) if ref_sources else "- 위키피디아, TVTropes 및 관련 커뮤니티 데이터"
        RUN_TRACE["workTitle"] = canonical_title

        print(f"\n>> [최종 선정 작품 확정]: {canonical_title} ({target_work.get('year', '')}) | 제작: {creator}")
        print(f">> 출처 및 참고 좌표:\n{ref_sources_str}")

        # 2단계 & 3단계 통합: 에피소드 서사 분석 + 정통무협 치환 (Gemini 4 Hydrogen 단 1회 호출로 쿼터 극대화!)
        print(f"\n>> 2단계: 에피소드 서사 분석 & 정통무협 치환 일체형 실행 (우선 모델: {ADAPTATION_MODEL}) [라운드 {adapt_round}/{MAX_ADAPT_ROUNDS}]...")
        print(f">> [Gemini 4 Helium 1회 호출(폴백: Hydrogen)로 분석과 치환을 완결하여 쿼터를 50% 절약합니다.]")
        try:
            combined_data, used_model = adapt_candidate(pipeline, target_work, canonical_title, creator, ref_sources_str)
            break
        except DailyQuotaExhaustedError as qe:
            print(f"\n>> [Gemini 4 Helium & Hydrogen 일일 한도 소진]: {qe}")
            set_quota_pause_until(str(qe))
            print(">> 하위 모델로 전환하지 않고 다음 리셋 시각까지 이번 회차를 정상 종료합니다.")
            RUN_TRACE.update({"status": "quota_paused", "finalError": str(qe)[:600],
                              "totalSec": round(time.time() - RUN_START, 1)})
            save_run_trace(RUN_TRACE, prune=True)
            print("=" * 65)
            return "quota_paused"
        except AdaptationRefusalError as refusal:
            print(f"!! [거절성 응답 감지] {refusal}")
            all_existing_titles.append(canonical_title)
            all_existing_titles.append(target_work.get("title", ""))
            combined_data = None
            if adapt_round >= MAX_ADAPT_ROUNDS:
                log_run_failure("2단계 서사 분석 & 무협 치환 (거절성 응답 반복)", str(refusal))
            print(">> 해당 작품을 제외하고 다른 작품으로 재발굴합니다.")
            continue
        except Exception as e:
            log_run_failure("2단계 서사 분석 & 무협 치환", e)

    if not combined_data or not combined_data.get("episodes"):
        log_run_failure("2단계 서사 분석 & 무협 치환", "빈 응답 또는 에피소드 누락")

    print(f">> [성공] 에피소드 {len(combined_data.get('episodes', []))}개 서사 분석 및 정통무협 치환 완결.")

    # 4. 로컬 Markdown 저장
    filepath = pipeline.export_to_markdown(target_work, combined_data, verification=verification)
    with open(filepath, "r", encoding="utf-8") as f:
        md_content = f.read()

    # 5. Firebase 클라우드 DB에 직접 저장 (대시보드 3번/4번 탭에 실시간 등장!)
    report_id = f"rep_{int(time.time())}_{random.randint(100, 999)}"
    kst_now = datetime.now(KST)
    report_data = {
        "id": report_id,
        "title": canonical_title,
        "date": kst_now.strftime("%Y-%m-%d %H:%M:%S"),
        "markdown": md_content,
        "isAdopted": False,
        "timestamp": int(time.time() * 1000)
    }
    try:
        push_to_firebase(report_data)
    except Exception as e:
        log_run_failure("4단계 Firebase 저장", e)

    RUN_TRACE.update({
        "status": "success",
        "workTitle": canonical_title,
        "usedModel": used_model,
        "episodeCount": len(combined_data.get("episodes", [])),
        "finalError": "",
        "totalSec": round(time.time() - RUN_START, 1),
    })
    save_run_trace(RUN_TRACE, prune=True)

    print(f">> [성공 완료!]: {canonical_title}")
    print(f">> 로컬 저장 경로: {filepath.resolve()}")
    print("=" * 65)
    return "success"


def run_batch_pipeline(repeat_count: int = 1, interval_minutes: int = 20):
    """단발(1회) 또는 간격을 둔 연속(3회/5회) 자동 실행 래퍼"""
    repeat_count = max(1, min(int(repeat_count), 5))
    interval_minutes = max(1, min(int(interval_minutes), 60))

    if repeat_count == 1:
        run_single_auto_pipeline()
        return

    print(f"\n>>> [연속 발굴 모드 시작] 총 {repeat_count}회 실행 · 회차 간격 {interval_minutes}분")
    succeeded = 0
    failed = 0
    paused = False

    for idx in range(1, repeat_count + 1):
        print(f"\n>>> ========== [연속 실행 {idx}/{repeat_count}회차] ==========")
        try:
            outcome = run_single_auto_pipeline()
            if outcome == "quota_paused":
                paused = True
                print(f">>> [연속 실행 조기 종료] 일일 한도 대기 상태 진입 → 남은 회차({repeat_count - idx}회)를 중단합니다.")
                break
            succeeded += 1
        except SystemExit as se:
            if se.code in (None, 0):
                succeeded += 1
            else:
                failed += 1
                print(f">>> [{idx}/{repeat_count}회차 실패] 다음 회차 진행을 위해 대기합니다.")
        except Exception as exc:
            failed += 1
            print(f">>> [{idx}/{repeat_count}회차 예외]: {exc}")

        if idx < repeat_count:
            print(f">>> [{idx}/{repeat_count}회차 종료] {interval_minutes}분 대기 후 {idx + 1}회차를 시작합니다...")
            time.sleep(interval_minutes * 60)

    print(f"\n>>> [연속 발굴 모드 종료] 성공 {succeeded}건 / 실패 {failed}건" + (" (일일 한도 대기로 조기 종료)" if paused else ""))
    if succeeded == 0 and not paused:
        sys.exit(1)


if __name__ == "__main__":
    try:
        _repeat = int(os.environ.get("REPEAT_COUNT", "1").strip() or "1")
    except ValueError:
        _repeat = 1
    try:
        _interval = int(os.environ.get("INTERVAL_MINUTES", "20").strip() or "20")
    except ValueError:
        _interval = 20
    run_batch_pipeline(_repeat, _interval)
