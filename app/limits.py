"""무료 체험판(제한 버전) 설정과 사용량 제한.

환경변수 SAJU_EDITION=limited 일 때만 켜진다. 기본값(미설정)은 기존 버전 그대로.

제한 버전 규칙
- 답변 모델은 claude-opus-5-5 로 고정 (SAJU_MODEL 무시, 다른 모델로의 자동 대체도 끔)
- 한 IP당 하루(한국 시간 자정 기준) 사주 1회 + 질문 3회
- 한국(KR)에서 접속한 요청만 허용 (Vercel 의 x-vercel-ip-country 헤더 기준)

사용량은 서버리스에서도 유지되도록 Upstash Redis(REST API)에 저장한다.
Vercel 마켓플레이스에서 Upstash Redis 를 프로젝트에 연결하면 아래 환경변수가 자동으로 들어온다.
  KV_REST_API_URL / KV_REST_API_TOKEN   (또는 UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN)
저장소가 없으면 AI 비용이 새지 않도록 AI 기능을 막는다(fail closed).
로컬 테스트에서만 SAJU_ALLOW_MEMORY_STORE=1 로 메모리 저장소를 쓸 수 있다.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import threading
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

LIMITED = os.environ.get("SAJU_EDITION", "").strip().lower() == "limited"
LIMITED_MODEL = "claude-opus-5-5"
DAILY_READINGS = 1
DAILY_QUESTIONS = 3
# 리포트를 끝까지 못 받았을 때(창을 닫음 등) 다시 만들 수 있는 횟수 포함, 하루 최대 AI 리포트 생성 횟수.
# 창을 닫았다 열기를 반복해 토큰을 계속 쓰는 것을 막는다.
MAX_REPORT_ATTEMPTS = 2
ALLOWED_COUNTRIES = {"KR"}

SEOUL = ZoneInfo("Asia/Seoul")
KEY_TTL = 60 * 60 * 48  # 날짜가 키에 들어가므로 이틀 뒤 자동 삭제


log = logging.getLogger("saju.limits")
DEVICE_COOKIE = "saju_did"


class QuotaError(Exception):
    """사용량 초과 등 사용자에게 그대로 보여줄 안내."""

    def __init__(self, message: str, status: int = 429):
        super().__init__(message)
        self.message = message
        self.status = status


class StoreUnavailable(QuotaError):
    def __init__(self):
        super().__init__(
            "일시적으로 이용할 수 없어요. (사용량 저장소가 설정되지 않았어요: 운영자 확인 필요)", 503
        )


# ---------------------------------------------------------------- 저장소


class _UpstashStore:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token

    def pipeline(self, commands: list[list]) -> list:
        req = urllib.request.Request(
            self.url + "/pipeline",
            data=json.dumps(commands).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                out = json.loads(res.read())
        except Exception as exc:  # 네트워크/인증 오류
            raise QuotaError("사용량 확인에 실패했어요. 잠시 뒤 다시 시도해 주세요.", 503) from exc
        results = []
        for item in out:
            if "error" in item:
                raise QuotaError("사용량 확인에 실패했어요. 잠시 뒤 다시 시도해 주세요.", 503)
            results.append(item.get("result"))
        return results


class _MemoryStore:
    """로컬 테스트용. 서버리스에서는 인스턴스마다 따로라서 쓰면 안 된다."""

    def __init__(self):
        self.data: dict[str, dict[str, str]] = {}
        self.lock = threading.Lock()

    def pipeline(self, commands: list[list]) -> list:
        out = []
        with self.lock:
            for cmd, key, *args in commands:
                h = self.data.setdefault(key, {})
                if cmd == "HSETNX":
                    if args[0] in h:
                        out.append(0)
                    else:
                        h[args[0]] = str(args[1])
                        out.append(1)
                elif cmd == "HSET":
                    for f, v in zip(args[::2], args[1::2]):
                        h[f] = str(v)
                    out.append(len(args) // 2)
                elif cmd == "HINCRBY":
                    h[args[0]] = str(int(h.get(args[0], 0)) + int(args[1]))
                    out.append(int(h[args[0]]))
                elif cmd == "HGETALL":
                    flat = []
                    for f, v in h.items():
                        flat += [f, v]
                    out.append(flat)
                elif cmd == "EXPIRE":
                    out.append(1)
                else:
                    raise ValueError(cmd)
        return out


_store = None


def store():
    global _store
    if _store is None:
        url = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
        token = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
        if url and token:
            _store = _UpstashStore(url, token)
        elif os.environ.get("SAJU_ALLOW_MEMORY_STORE") == "1":
            _store = _MemoryStore()
        else:
            raise StoreUnavailable()
    return _store


# ---------------------------------------------------------------- 요청 정보


def client_ip(request) -> str:
    h = request.headers
    for name in ("x-real-ip", "x-vercel-forwarded-for"):
        if h.get(name):
            return h[name].split(",")[0].strip()
    if h.get("x-forwarded-for"):
        return h["x-forwarded-for"].split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def ip_bucket(ip: str) -> str:
    """IPv6는 기기가 주소 뒷부분을 수시로 바꾸므로(개인정보 보호 주소) 앞 /64 단위로 묶는다."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def identities(request) -> list[str]:
    """사용량을 묶는 기준: IP(대역) + 브라우저 쿠키. 둘 중 하나라도 오늘 쓴 적이 있으면 사용한 것으로 본다.
    Wi-Fi↔모바일 데이터 전환처럼 IP가 바뀌어도 같은 브라우저면 막히고, 쿠키를 지워도 같은 IP면 막힌다."""
    ids = ["ip:" + ip_bucket(client_ip(request))]
    did = getattr(request.state, "device_id", None)
    if did:
        ids.append("dev:" + did)
    return ids


def country_allowed(request) -> bool:
    country = request.headers.get("x-vercel-ip-country")
    if country:
        return country.upper() in ALLOWED_COUNTRIES
    # Vercel 위에서는 항상 붙는 헤더라, 없으면 막는다. 로컬 실행에서만 통과.
    return not os.environ.get("VERCEL")


def _today() -> str:
    return datetime.now(SEOUL).strftime("%Y%m%d")


def reset_at() -> str:
    tomorrow = (datetime.now(SEOUL) + timedelta(days=1)).date()
    return f"{tomorrow.month}월 {tomorrow.day}일 0시(한국 시간)"


def birth_hash(birth: dict) -> str:
    keep = {k: v for k, v in birth.items() if k != "name"}  # 이름만 바꾼 건 같은 사주
    return hashlib.sha256(json.dumps(keep, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _key(ident: str) -> str:
    h = hashlib.sha256(ident.encode()).hexdigest()[:20]  # IP 원문은 저장하지 않는다
    return f"saju:limited:{_today()}:{h}"


# ---------------------------------------------------------------- 사용량 규칙
# 아래 함수의 ids 는 identities(request) 결과. 모든 기준(IP, 쿠키)에 똑같이 기록하고,
# 판단은 가장 많이 쓴 기준을 따른다.


def _states(ids: list[str]) -> list[dict]:
    res = store().pipeline([["HGETALL", _key(i)] for i in ids])
    return [dict(zip(f[::2], f[1::2])) for f in (r or [] for r in res)]


def _all(ids: list[str], *cmd) -> list:
    cmds = []
    for i in ids:
        cmds.append([cmd[0], _key(i), *cmd[1:]])
        cmds.append(["EXPIRE", _key(i), KEY_TTL])
    return store().pipeline(cmds)[::2]


def status(ids: list[str]) -> dict:
    states = _states(ids)
    asks = max((int(s.get("ask", 0)) for s in states), default=0)
    return {
        "limited": True,
        "model": LIMITED_MODEL,
        "daily_readings": DAILY_READINGS,
        "daily_questions": DAILY_QUESTIONS,
        "reading_used": any("birth" in s for s in states),
        "questions_used": min(asks, DAILY_QUESTIONS),
        "questions_left": max(DAILY_QUESTIONS - asks, 0),
        "reset_at": reset_at(),
    }


def claim_reading(ids: list[str], birth: dict) -> None:
    """오늘의 사주 1회를 이 출생 정보로 사용. 같은 출생 정보로 다시 보는 건 허용."""
    h = birth_hash(birth)
    for s in _states(ids):
        if s.get("birth") and s["birth"] != h:
            log.info("reading blocked ids=%s", [_key(i)[-8:] for i in ids])
            raise QuotaError(
                f"오늘의 무료 사주 보기(하루 {DAILY_READINGS}회)를 이미 사용했어요. "
                f"오늘 본 사주는 같은 출생 정보로 다시 볼 수 있고, 새 사주는 {reset_at()} 이후에 볼 수 있어요."
            )
    _all(ids, "HSETNX", "birth", h)
    # 동시에 두 요청이 들어와 서로 다른 출생 정보가 기록됐는지 다시 확인
    for s in _states(ids):
        if s.get("birth") != h:
            raise QuotaError(f"오늘의 무료 사주 보기(하루 {DAILY_READINGS}회)를 이미 사용했어요.")
    log.info("reading ok ids=%s", [_key(i)[-8:] for i in ids])


def begin_report(ids: list[str], birth: dict) -> str | None:
    """리포트 생성 권한 확인. 이미 만든 리포트가 있으면 그 내용을 돌려준다(AI 재호출 없음)."""
    claim_reading(ids, birth)
    for s in _states(ids):
        if s.get("report_text"):
            return s["report_text"]
    if max((int(s.get("report_attempts", 0)) for s in _states(ids)), default=0) >= MAX_REPORT_ATTEMPTS:
        raise QuotaError(
            f"오늘 만들 수 있는 리포트 횟수를 모두 사용했어요. {reset_at()} 이후에 다시 이용해 주세요."
        )
    counts = _all(ids, "HINCRBY", "report", 1)  # 동시 생성 방지용 잠금
    if max(counts) > 1:
        _all(ids, "HINCRBY", "report", -1)
        raise QuotaError("리포트를 만드는 중이에요. 잠시 뒤 새로고침해 주세요.")
    _all(ids, "HINCRBY", "report_attempts", 1)
    return None


def finish_report(ids: list[str], text: str) -> None:
    _all(ids, "HSET", "report_text", text)


def release_report(ids: list[str]) -> None:
    """중간에 끊긴 경우: 잠금만 풀어 다시 받을 수 있게 하되, 생성 시도 횟수는 그대로 둔다(토큰은 이미 씀)."""
    _all(ids, "HINCRBY", "report", -1)


def refund_report(ids: list[str]) -> None:
    """AI 호출 자체가 실패한 경우(토큰을 거의 안 씀): 잠금과 시도 횟수를 모두 되돌린다."""
    _all(ids, "HINCRBY", "report", -1)
    _all(ids, "HINCRBY", "report_attempts", -1)


def begin_question(ids: list[str], birth: dict) -> int:
    """질문 1회 차감. 남은 질문 수를 돌려준다."""
    h = birth_hash(birth)
    if not any(s.get("birth") == h for s in _states(ids)):
        raise QuotaError("질문은 오늘 본 사주에 대해서만 할 수 있어요. 먼저 '사주 보기'를 눌러 주세요.", 400)
    counts = _all(ids, "HINCRBY", "ask", 1)
    n = max(counts)
    if n > DAILY_QUESTIONS:
        _all(ids, "HINCRBY", "ask", -1)
        raise QuotaError(
            f"오늘의 무료 질문 {DAILY_QUESTIONS}회를 모두 사용했어요. {reset_at()} 이후에 다시 질문할 수 있어요."
        )
    return DAILY_QUESTIONS - n


def refund_question(ids: list[str]) -> None:
    _all(ids, "HINCRBY", "ask", -1)
