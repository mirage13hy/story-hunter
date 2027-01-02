"""
스토리 헌터 주기적 실패 로그 자가 진단 & 개선 제안 워커 (Recursive Self-Audit)
- Firebase(story_hunter/run_logs)에서 최근 24시간 / 72시간 실행 로그를 수집해 성공률과 실패 원인을 분류
- 원인별 추정 진단 및 구체적인 개선 방향 생성 (GEMINI_API_KEY가 있으면 경량 모델로 심층 제안 보강)
- 최신 진단 결과를 Firebase(story_hunter/self_audit/latest)에 저장해 웹앱 [📋 로그] 상단에 자동 표시
- 최근 24시간 실패율이 임계치(30% 이상 & 실패 2건 이상)를 넘으면 GitHub Issue를 자동 생성/갱신
"""

import os
import json
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

load_dotenv()

KST = timezone(timedelta(hours=9))
FIREBASE_DATABASE_URL = "https://kids-location-check-default-rtdb.firebaseio.com"
AUDIT_MODEL = "gemini-3.5-flash-lite"
ISSUE_TITLE = "[자동 진단] 스토리헌터 최근 실패 패턴 분석 및 개선 제안"


def _get_firebase_auth():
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
            print(f"!! Firebase 서비스 계정 토큰 생성 실패: {e}")
    return "", {}


def _firebase_request(path: str, method: str = "GET", payload=None, timeout: int = 20):
    query, auth_headers = _get_firebase_auth()
    url = f"{FIREBASE_DATABASE_URL}/{path.lstrip('/')}{query}"
    headers = {"Content-Type": "application/json", **auth_headers}
    data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data_bytes, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        body = res.read().decode("utf-8")
        return res.status, (json.loads(body) if body else None)


def classify_failure(log: dict) -> str:
    err = f"{log.get('stage', '')} {log.get('finalError', '')} {log.get('detail', '')}".lower()
    attempts = log.get("attempts") or []
    attempt_blob = " ".join(
        f"{a.get('stage', '')} {a.get('outcome', '')} {a.get('httpStatus', '')} {a.get('detail', '')}"
        for a in attempts if isinstance(a, dict)
    ).lower()
    combined = f"{err} {attempt_blob}"
    stats = log.get("discoveryStats") or {}

    if log.get("status") == "quota_paused" or "일일 한도" in combined or "perday" in combined or "per day" in combined:
        return "quota_daily"
    if "429" in combined or "resource_exhausted" in combined:
        return "quota_rpm"
    if "유효한 실존 작품 후보 확보 실패" in combined or "1단계/1.5단계" in combined:
        if stats.get("verifRejected", 0) > stats.get("dupBlocked", 0):
            return "discovery_hallucination"
        return "discovery_duplicate_exhausted"
    if "거절성 응답" in combined or "refusal" in combined:
        return "adaptation_refusal"
    if "json" in combined or "parse" in combined or "파싱" in combined:
        return "json_parse_error"
    if any(k in combined for k in ["503", "504", "502", "500", "unavailable", "overloaded", "timeout"]):
        return "server_overload"
    if "firebase" in combined or "permission_denied" in combined:
        return "firebase_error"
    return "other"


CAUSE_META = {
    "discovery_duplicate_exhausted": {
        "label": "1단계 중복 작품 반복 소진",
        "cause": "아카이브 작품이 누적되면서 경량 발굴 모델이 이미 발굴된 대표작을 반복 추천해 시도 횟수를 소진함",
        "suggestion": "1회 발굴당 후보 개수(count) 확대, 시대·지역·매체 탐색 관점 다각화, 발굴 temperature 상향 또는 테마 풀 확장이 필요합니다.",
    },
    "discovery_hallucination": {
        "label": "1.5단계 실존성 검증 탈락",
        "cause": "발굴 후보 중 실존 불명/환각 작품 또는 서사 정보 부족 작품이 다수 추천됨",
        "suggestion": "발굴 프롬프트에 공식 원제·제작연도·출시 플랫폼 명시 조건을 강화하고, 지나치게 마이너한 테마 비중을 조정하세요.",
    },
    "server_overload": {
        "label": "Gemini 서버 혼잡/타임아웃 (503/504)",
        "cause": "특정 시간대에 Gemini API 응답 지연 또는 일시 과부하 발생",
        "suggestion": "cron 실행 시각을 정시/혼잡 시간대에서 분산하거나 2단계 재시도 대기/폴백 전략을 유지하세요.",
    },
    "quota_daily": {
        "label": "일일 API 할당량(RPD) 소진",
        "cause": "당일 허용된 고위 치환 모델 일일 호출 한도에 도달함",
        "suggestion": "하루 cron 실행 횟수를 일일 한도 이내로 조절하거나, 웹 수동 실행과 자동 워커 실행 빈도를 분배하세요.",
    },
    "quota_rpm": {
        "label": "분당 할당량(RPM/TPM) 제한 (429)",
        "cause": "짧은 시간 내 연속 호출로 분당 요청 제한에 걸림",
        "suggestion": "연속 실행 간격(interval_minutes)을 늘리거나 1단계 발굴 배치 호출 수를 조정하세요.",
    },
    "json_parse_error": {
        "label": "2단계 JSON 파싱 오류",
        "cause": "치환 모델 응답에 이스케이프되지 않은 따옴표/줄바꿈 또는 잘림(MAX_TOKENS)이 발생함",
        "suggestion": "응답 JSON 수선 로직을 점검하고, 에피소드 개수 상한(3~5개) 및 max_output_tokens 여유를 확인하세요.",
    },
    "adaptation_refusal": {
        "label": "2단계 거절성 응답",
        "cause": "모델이 원작 정보를 모른다고 답하거나 정책/거절 문구를 반환함",
        "suggestion": "1.5단계 검증에서 구체적 줄거리·출처 좌표가 확보된 작품만 통과시키도록 필터를 강화하세요.",
    },
    "firebase_error": {
        "label": "Firebase 저장/인증 오류",
        "cause": "Firebase DB 쓰기 실패 또는 인증 토큰/시크릿 만료",
        "suggestion": "GitHub Secrets(FIREBASE_DB_SECRET / FIREBASE_SERVICE_ACCOUNT)와 Firebase RTDB 규칙을 점검하세요.",
    },
    "other": {
        "label": "기타/네트워크 오류",
        "cause": "일시적 네트워크 오류 또는 미분류 예외 발생",
        "suggestion": "웹앱 [📋 로그]에서 해당 회차의 상세 에러 메시지를 확인해 주세요.",
    },
}


def analyze_logs(logs: list, window_hours: int) -> dict:
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - window_hours * 3600 * 1000
    subset = [l for l in logs if (l.get("timestamp") or 0) >= cutoff]
    total = len(subset)
    success = sum(1 for l in subset if l.get("status") == "success")
    quota_paused = sum(1 for l in subset if l.get("status") == "quota_paused")
    errors = [l for l in subset if l.get("status") not in ("success", "quota_paused")]
    fail_count = len(errors)
    effective_total = total - quota_paused
    success_rate = round((success / effective_total) * 100, 1) if effective_total > 0 else 100.0

    cause_counts = {}
    samples = []
    for err_log in errors:
        cat = classify_failure(err_log)
        cause_counts[cat] = cause_counts.get(cat, 0) + 1
        if len(samples) < 5:
            samples.append({
                "time": err_log.get("time", ""),
                "source": err_log.get("source", ""),
                "category": cat,
                "error": str(err_log.get("finalError") or err_log.get("detail") or "")[:220],
                "discoveryStats": err_log.get("discoveryStats"),
            })

    ranked_causes = sorted(cause_counts.items(), key=lambda kv: kv[1], reverse=True)
    findings = []
    for cat, cnt in ranked_causes:
        meta = CAUSE_META.get(cat, CAUSE_META["other"])
        findings.append({
            "category": cat,
            "label": meta["label"],
            "count": cnt,
            "cause": meta["cause"],
            "suggestion": meta["suggestion"],
        })

    return {
        "windowHours": window_hours,
        "total": total,
        "success": success,
        "failed": fail_count,
        "quotaPaused": quota_paused,
        "successRate": success_rate,
        "findings": findings,
        "samples": samples,
    }


def generate_ai_advice(summary_24h: dict, summary_72h: dict) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or (summary_24h["failed"] == 0 and summary_72h["failed"] == 0):
        return ""
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        prompt = f"""
당신은 자동화 웹앱 '스토리 헌터(Story Hunter)'의 신뢰성 엔지니어입니다.
아래 최근 실행 실패 통계를 보고, 한국어로 간결하고 실용적인 '재귀적 개선 제안'을 작성해 주세요.

[최근 24시간 통계]
{json.dumps(summary_24h, ensure_ascii=False, indent=2)}

[최근 72시간 통계]
{json.dumps(summary_72h, ensure_ascii=False, indent=2)}

[작성 형식]
1. 핵심 원인 요약 (2~3줄)
2. 바로 적용할 우선순위 개선안 2~3가지 (코드/프롬프트/스케줄 중 구체적으로)
3. 다음 24시간 관찰 포인트 (1줄)
"""
        resp = client.models.generate_content(
            model=AUDIT_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.3, max_output_tokens=700),
        )
        return (resp.text or "").strip()
    except Exception as e:
        print(f"!! AI 심층 진단 생성 생략(규칙 기반 진단만 유지): {e}")
        return ""


def upsert_github_issue(report: dict):
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        print(">> GITHUB_TOKEN/GITHUB_REPOSITORY 없음 → GitHub Issue 동기화 생략")
        return

    s24 = report["last24h"]
    s72 = report["last72h"]
    if s24["failed"] < 2 or s24["successRate"] > 70.0:
        print(f">> 최근 24시간 상태 양호 (성공률 {s24['successRate']}%, 실패 {s24['failed']}건) → Issue 생성 생략")
        return

    lines = [
        f"### 🤖 스토리헌터 자동 실패 진단 리포트 ({report['generatedAt']})",
        "",
        f"- **최근 24시간**: 총 {s24['total']}건 (성공 {s24['success']}건 / 실패 {s24['failed']}건 / 한도대기 {s24['quotaPaused']}건) — **성공률 {s24['successRate']}%**",
        f"- **최근 72시간**: 총 {s72['total']}건 (성공 {s72['success']}건 / 실패 {s72['failed']}건) — **성공률 {s72['successRate']}%**",
        "",
        "### 🔍 주요 실패 원인 분류 (최근 24시간)",
    ]
    for f in s24["findings"]:
        lines.append(f"- **{f['label']}** ({f['count']}건): {f['cause']}")
        lines.append(f"  - 👉 권장 개선안: {f['suggestion']}")

    if report.get("aiAdvice"):
        lines.extend(["", "### 💡 AI 심층 개선 제안", report["aiAdvice"]])

    lines.extend([
        "",
        "---",
        "💬 안티그래비티(웹/로컬)에서 `이 자동 진단 이슈를 확인하고 개선해줘`라고 요청하시면 바로 반영할 수 있습니다.",
    ])
    body = "\n".join(lines)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }

    try:
        # 기존 열려 있는 동일 제목 이슈 검색
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/issues?state=open&per_page=30",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=15) as res:
            open_issues = json.loads(res.read().decode("utf-8"))

        existing = next((it for it in open_issues if it.get("title") == ISSUE_TITLE), None)
        if existing:
            issue_num = existing["number"]
            patch_req = urllib.request.Request(
                f"https://api.github.com/repos/{repo}/issues/{issue_num}",
                data=json.dumps({"body": body}, ensure_ascii=False).encode("utf-8"),
                method="PATCH",
                headers=headers,
            )
            with urllib.request.urlopen(patch_req, timeout=15):
                print(f">> 기존 자동 진단 GitHub Issue #{issue_num} 갱신 완료")
        else:
            post_req = urllib.request.Request(
                f"https://api.github.com/repos/{repo}/issues",
                data=json.dumps({"title": ISSUE_TITLE, "body": body}, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            with urllib.request.urlopen(post_req, timeout=15) as res:
                created = json.loads(res.read().decode("utf-8"))
                print(f">> 신규 자동 진단 GitHub Issue #{created.get('number')} 생성 완료")
    except Exception as e:
        print(f"!! GitHub Issue 생성/갱신 실패: {e}")


def main():
    print("=" * 60)
    print(f"[{datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S KST')}] 스토리헌터 자가 진단 워커 시작")
    print("=" * 60)

    _, raw_logs = _firebase_request("story_hunter/run_logs.json", method="GET", timeout=25)
    logs = []
    if isinstance(raw_logs, dict):
        logs = [v for v in raw_logs.values() if isinstance(v, dict)]
    logs.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

    summary_24h = analyze_logs(logs, 24)
    summary_72h = analyze_logs(logs, 72)
    ai_advice = generate_ai_advice(summary_24h, summary_72h)

    report = {
        "generatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
        "timestamp": int(time.time() * 1000),
        "totalLogsInspected": len(logs),
        "last24h": summary_24h,
        "last72h": summary_72h,
        "aiAdvice": ai_advice,
    }

    _firebase_request("story_hunter/self_audit/latest.json", method="PUT", payload=report, timeout=20)
    print(f">> Firebase(story_hunter/self_audit/latest) 저장 완료 | 24h 성공률: {summary_24h['successRate']}% ({summary_24h['success']}/{summary_24h['total']})")

    upsert_github_issue(report)
    print("=" * 60)


if __name__ == "__main__":
    main()
