"""비밀번호 입장 (정식 버전 전용).

환경변수 SAJU_ACCESS_PASSWORD 가 설정된 배포에서만 동작한다.
설정되지 않은 배포(예: 무료 체험판 배포)는 아무 영향이 없다.

- 비밀번호를 맞히면 30일짜리 쿠키를 준다. 쿠키 값은 비밀번호로 만든 HMAC이라
  Vercel에서 비밀번호를 바꾸고 다시 배포하면 기존 쿠키는 모두 무효가 된다.
- 비밀번호가 틀리면 1초 늦게 응답한다. 같은 IP(IPv6는 /64 대역)에서 3번 틀리면 그 IP는
  12시간 동안 입장할 수 없다. 이미 입장 쿠키가 있는 브라우저는 영향이 없다.
- 틀린 횟수와 차단 기록은 Upstash Redis(KV_REST_API_URL/TOKEN)에 저장해서 서버 인스턴스가
  여러 개여도 함께 적용된다. IP 원문은 저장하지 않고 해시만 저장한다.
  Redis가 연결되지 않았으면 인스턴스 메모리에 기록한다(서버가 새로 뜨면 초기화되는 약한 제한).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import limits

PASSWORD = os.environ.get("SAJU_ACCESS_PASSWORD", "")
ENABLED = bool(PASSWORD)
COOKIE = "saju_access"
MAX_AGE = 60 * 60 * 24 * 30
OPEN_PATHS = {"/login", "/logout", "/favicon.ico"}

MAX_FAILS = 3
BLOCK_SECONDS = 60 * 60 * 12
log = logging.getLogger("saju.access")


class _MemoryLock:
    """Redis가 없을 때 쓰는 인스턴스 메모리 기록 (key -> (값, 만료 시각))."""

    def __init__(self):
        self.data: dict[str, tuple[int, float]] = {}
        self.lock = threading.Lock()

    def _get(self, key: str) -> tuple[int, float] | None:
        item = self.data.get(key)
        if item and item[1] <= time.time():
            self.data.pop(key, None)
            return None
        return item

    def pipeline(self, commands: list[list]) -> list:
        out = []
        with self.lock:
            for cmd, key, *args in commands:
                item = self._get(key)
                if cmd == "INCR":
                    n = (item[0] if item else 0) + 1
                    self.data[key] = (n, item[1] if item else time.time() + BLOCK_SECONDS)
                    out.append(n)
                elif cmd == "EXPIRE":
                    if item:
                        self.data[key] = (item[0], time.time() + int(args[0]))
                    out.append(1 if item else 0)
                elif cmd == "SET":  # SET key value EX seconds
                    self.data[key] = (int(args[0]), time.time() + int(args[2]))
                    out.append("OK")
                elif cmd == "TTL":
                    out.append(int(item[1] - time.time()) if item else -2)
                elif cmd == "DEL":
                    out.append(1 if self.data.pop(key, None) else 0)
                else:
                    raise ValueError(cmd)
        return out


_memory = _MemoryLock()


def _pipeline(commands: list[list]) -> list:
    try:
        return limits.store().pipeline(commands)
    except limits.QuotaError:
        # Redis 미설정 또는 일시 오류: 입장 자체가 막히지 않도록 메모리 기록으로 대신한다.
        return _memory.pipeline(commands)


def _keys(request: Request) -> tuple[str, str]:
    h = hashlib.sha256(limits.ip_bucket(limits.client_ip(request)).encode()).hexdigest()[:20]
    return f"saju:access:fail:{h}", f"saju:access:block:{h}"


def _blocked_for(request: Request) -> int:
    """차단 중이면 남은 초, 아니면 0."""
    ttl = _pipeline([["TTL", _keys(request)[1]]])[0]
    return int(ttl) if ttl and int(ttl) > 0 else 0


def _record_fail(request: Request) -> int:
    """틀린 횟수를 1 올리고, 3번째면 차단한다. 남은 기회를 돌려준다(0이면 방금 차단됨)."""
    fail_key, block_key = _keys(request)
    n = int(_pipeline([["INCR", fail_key], ["EXPIRE", fail_key, BLOCK_SECONDS]])[0])
    if n >= MAX_FAILS:
        _pipeline([["SET", block_key, 1, "EX", BLOCK_SECONDS], ["DEL", fail_key]])
        log.warning("login blocked for 12h ip=%s", fail_key[-8:])
        return 0
    return MAX_FAILS - n


def _clear_fails(request: Request) -> None:
    _pipeline([["DEL", _keys(request)[0]]])


def _block_message(seconds: int) -> str:
    until = datetime.now(limits.SEOUL) + timedelta(seconds=seconds)
    ampm = "오전" if until.hour < 12 else "오후"
    hour = until.hour % 12 or 12
    return (
        f"비밀번호를 {MAX_FAILS}번 틀려서 이 인터넷 주소(IP)에서는 12시간 동안 입장할 수 없어요. "
        f"{until.month}월 {until.day}일 {ampm} {hour}시 {until.minute:02d}분(한국 시간) 이후에 다시 시도해 주세요."
    )


def _token() -> str:
    return hmac.new(PASSWORD.encode(), b"saju-access-v1", hashlib.sha256).hexdigest()


def _authed(request: Request) -> bool:
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())


def _secure(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def login_page(error: str = "", status: int = 200) -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(
        f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>사주 AI 분석 · 입장</title>
<style>
:root {{ --bg:#faf7f2; --card:#fff; --ink:#2b2420; --muted:#7a6f66; --line:#e8e0d6; --accent:#b5452f; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#1a1715; --card:#24201d; --ink:#f1ebe4; --muted:#a89c91; --line:#3a332e; --accent:#e0694f; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink); font-family:"Pretendard","Apple SD Gothic Neo","Noto Sans KR",system-ui,sans-serif; }}
main {{ max-width:380px; margin:18vh auto; padding:0 16px; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:24px; }}
h1 {{ font-size:1.3rem; margin:0 0 6px; }} p {{ color:var(--muted); margin:0 0 16px; font-size:.92rem; }}
input {{ width:100%; padding:12px; border:1px solid var(--line); border-radius:8px; background:var(--bg); color:var(--ink); font:inherit; }}
button {{ width:100%; margin-top:12px; background:var(--accent); color:#fff; border:0; border-radius:10px; padding:12px; font:inherit; font-weight:600; cursor:pointer; }}
.err {{ color:var(--accent); margin:10px 0 0; }}
</style></head><body><main><form class="card" method="post" action="/login">
<h1>🔮 사주 AI 분석</h1><p>비밀번호를 입력해 주세요.</p>
<input type="password" name="password" autocomplete="current-password" autofocus required aria-label="비밀번호">
{err}<button type="submit">입장하기</button></form></main></body></html>""",
        status_code=status,
    )


async def gate(request: Request, call_next):
    """SAJU_ACCESS_PASSWORD 가 있을 때만 모든 페이지·API 앞에서 비밀번호 쿠키를 확인한다."""
    if not ENABLED:
        return await call_next(request)
    path = request.url.path

    if path == "/logout":
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    if path == "/login":
        blocked = _blocked_for(request)
        if request.method == "GET":
            if _authed(request):
                return RedirectResponse("/", status_code=303)
            return login_page(_block_message(blocked), status=429) if blocked else login_page()
        if request.method != "POST":
            return login_page(status=405)
        if blocked:
            return login_page(_block_message(blocked), status=429)
        body = (await request.body())[:4096].decode("utf-8", "replace")
        given = parse_qs(body).get("password", [""])[0]
        if hmac.compare_digest(given.encode(), PASSWORD.encode()):
            _clear_fails(request)
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE, _token(), max_age=MAX_AGE, httponly=True, secure=_secure(request), samesite="lax")
            return resp
        left = _record_fail(request)
        await asyncio.sleep(1)
        if left == 0:
            return login_page(_block_message(BLOCK_SECONDS), status=429)
        return login_page(f"비밀번호가 맞지 않아요. {left}번 더 틀리면 12시간 동안 입장할 수 없어요.", status=401)

    if path in OPEN_PATHS or _authed(request):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "비밀번호가 필요해요. 페이지를 새로고침해 주세요."}, status_code=401)
    return RedirectResponse("/login", status_code=303)
