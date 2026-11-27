"""비밀번호 입장 (정식 버전 전용).

환경변수 SAJU_ACCESS_PASSWORD 가 설정된 배포에서만 동작한다.
설정되지 않은 배포(예: 무료 체험판 배포)는 아무 영향이 없다.

- 비밀번호를 맞히면 30일짜리 쿠키를 준다. 쿠키 값은 비밀번호로 만든 HMAC이라
  Vercel에서 비밀번호를 바꾸고 다시 배포하면 기존 쿠키는 모두 무효가 된다.
- 비밀번호가 틀리면 1초 늦게 응답하고, 같은 IP에서 10분에 10번 넘게 틀리면 잠시 막는다.
  (서버리스라 인스턴스마다 따로 세는 간이 제한이다. 비밀번호는 길게 정하는 것이 가장 확실하다.)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import os
import time
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

PASSWORD = os.environ.get("SAJU_ACCESS_PASSWORD", "")
ENABLED = bool(PASSWORD)
COOKIE = "saju_access"
MAX_AGE = 60 * 60 * 24 * 30
OPEN_PATHS = {"/login", "/logout", "/favicon.ico"}

_FAILS: dict[str, list[float]] = {}
FAIL_WINDOW = 600
FAIL_LIMIT = 10


def _token() -> str:
    return hmac.new(PASSWORD.encode(), b"saju-access-v1", hashlib.sha256).hexdigest()


def _authed(request: Request) -> bool:
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())


def _ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")


def _too_many(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _FAILS.get(ip, []) if now - t < FAIL_WINDOW]
    _FAILS[ip] = recent
    return len(recent) >= FAIL_LIMIT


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
        if request.method == "GET":
            return RedirectResponse("/", status_code=303) if _authed(request) else login_page()
        if request.method != "POST":
            return login_page(status=405)
        ip = _ip(request)
        if _too_many(ip):
            return login_page("시도가 너무 많아요. 10분 뒤에 다시 시도해 주세요.", status=429)
        body = (await request.body())[:4096].decode("utf-8", "replace")
        given = parse_qs(body).get("password", [""])[0]
        if hmac.compare_digest(given.encode(), PASSWORD.encode()):
            _FAILS.pop(ip, None)
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE, _token(), max_age=MAX_AGE, httponly=True, secure=_secure(request), samesite="lax")
            return resp
        _FAILS.setdefault(ip, []).append(time.time())
        await asyncio.sleep(1)
        return login_page("비밀번호가 맞지 않아요.", status=401)

    if path in OPEN_PATHS or _authed(request):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "비밀번호가 필요해요. 페이지를 새로고침해 주세요."}, status_code=401)
    return RedirectResponse("/login", status_code=303)
