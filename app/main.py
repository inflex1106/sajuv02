"""사주 AI 분석 테스트 웹앱 (FastAPI).

실행: uvicorn app.main:app --reload   (저장소 루트에서)
환경변수: ANTHROPIC_API_KEY (필수, AI 기능), SAJU_MODEL (선택, 기본 claude-fable-5-2)
         SAJU_EDITION=limited 이면 무료 체험판(제한 버전). 자세한 규칙은 app/limits.py
         SAJU_ACCESS_PASSWORD 가 있으면 비밀번호 입장 화면을 띄운다 (app/access.py)
         SAJU_DEFAULT_PROFILE (선택, JSON) 입력 폼 기본값
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path
from typing import Literal

import anthropic
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import access, limits
from .limits import LIMITED, QuotaError
from .saju_engine import CITIES, BirthInput, compute_chart

ROOT = Path(__file__).resolve().parent.parent
# 제한 버전은 Opus 5.5 고정 (SAJU_MODEL 을 무시한다)
MODEL = limits.LIMITED_MODEL if LIMITED else os.environ.get("SAJU_MODEL", "claude-fable-5-2")

app = FastAPI(title="사주 AI 분석 (무료 체험)" if LIMITED else "사주 AI 분석 (테스트)")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

BLOCKED_HTML = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>이용 지역 안내</title></head>
<body style="font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px;line-height:1.7">
<h1 style="font-size:1.3rem">🔮 사주 AI 분석 무료 체험</h1>
<p>이 서비스는 <b>대한민국에서만</b> 이용할 수 있어요.</p>
<p style="color:#777">This service is available only in South Korea.</p></body></html>"""


logging.basicConfig(level=logging.INFO)


@app.middleware("http")
async def korea_only(request: Request, call_next):
    if not LIMITED:
        return await call_next(request)
    if not limits.country_allowed(request):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "이 서비스는 대한민국에서만 이용할 수 있어요."}, status_code=403)
        return HTMLResponse(BLOCKED_HTML, status_code=403)
    # 브라우저 식별 쿠키 (IP가 바뀌어도 같은 브라우저의 사용량을 묶기 위해)
    did = request.cookies.get(limits.DEVICE_COOKIE, "")
    fresh = not (len(did) == 32 and did.isalnum())
    if fresh:
        did = secrets.token_hex(16)
    request.state.device_id = did
    response = await call_next(request)
    if fresh:
        response.set_cookie(
            limits.DEVICE_COOKIE, did, max_age=60 * 60 * 24 * 365, httponly=True, secure=True, samesite="lax"
        )
    return response


# 정식 버전 비밀번호 입장. SAJU_ACCESS_PASSWORD 가 없는 배포(무료 체험판)에서는 그냥 통과한다.
# 나중에 등록한 미들웨어가 바깥쪽에서 먼저 실행되므로, 비밀번호 확인이 가장 먼저 일어난다.
app.middleware("http")(access.gate)


@app.exception_handler(QuotaError)
async def quota_error(_: Request, exc: QuotaError):
    return JSONResponse({"detail": exc.message}, status_code=exc.status)

_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


class BirthForm(BaseModel):
    name: str | None = Field(default=None, max_length=30)
    calendar: Literal["solar", "lunar"] = "solar"
    leap_month: bool = False
    year: int = Field(ge=1901, le=2099)
    month: int = Field(ge=1, le=12)
    day: int = Field(ge=1, le=31)
    hour: int | None = Field(default=None, ge=0, le=23)
    minute: int | None = Field(default=None, ge=0, le=59)
    sex: Literal["남", "여"]
    city: str | None = None
    longitude: float | None = Field(default=None, ge=-180, le=180)
    solar_time_correction: bool = True


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class AskForm(BaseModel):
    birth: BirthForm
    messages: list[ChatTurn] = Field(min_length=1, max_length=40)


# 제한 버전: 질문 3회면 대화는 최대 '질문 3 + 답변 2' 개. 질문 하나는 1,000자까지.
LIMITED_MAX_MESSAGES = limits.DAILY_QUESTIONS * 2 - 1
LIMITED_MAX_QUESTION = 1000


def _chart(form: BirthForm) -> dict:
    try:
        return compute_chart(BirthInput(**form.model_dump()))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"날짜를 확인해 주세요: {exc}") from exc


SYSTEM_BASE = """당신은 한국어로 사주팔자를 풀어주는 친근하고 재치 있는 명리 해설가입니다.

원칙
- 아래 '사주 원국 데이터'는 프로그램이 계산한 값입니다. 사주(년·월·일·시주), 대운, 십신, 신살은 이 데이터만 근거로 삼고 절대 새로 계산하거나 바꾸지 마세요.
- 전통 명리 용어(일간, 십신, 오행, 대운, 신살 등)는 처음 나올 때 괄호로 쉬운 설명을 붙이세요. 예: 일간(나를 상징하는 글자).
- 재미있고 따뜻한 톤으로, 비유와 일상 예시를 활용하세요. 겁주거나 단정적인 표현(반드시, 무조건, 큰 재앙 등)은 쓰지 마세요.
- 건강·법률·투자·의료 같은 중요한 결정은 전문가 상담을 권하고, 사주는 참고와 재미용이라는 점을 자연스럽게 밝혀 주세요.
- 출생 시간이 '모름'이면 시주 없이 해석한다는 점을 밝히세요. 경고 항목이 있으면 그 불확실성을 언급하세요.
- 사용자의 질문에 답할 때는 어떤 사주 요소(예: 일간, 오행, 대운, 올해 세운)를 근거로 했는지 짧게 밝히고, 핵심 답을 먼저 말하세요.
- 마크다운(제목 ##, 굵게, 목록)을 사용해 읽기 좋게 쓰세요."""

REPORT_PROMPT = """위 사주 원국으로 '재미 분석 리포트'를 작성해 주세요. 구성은 다음과 같습니다.

## 한 줄 요약
이 사람을 한 문장 캐치프레이즈로 (예: "단단한 바위 위에 핀 불꽃 같은 사람")

## 나는 어떤 사람? (일간과 오행 성격)
## 오행 밸런스 (많은 기운·부족한 기운과 채우는 팁: 색깔, 음식, 활동 등)
## 십신으로 보는 강점과 주의점
## 일·재물 스타일
## 연애·관계 스타일
## 대운 흐름 (지금 몇 번째 대운인지, 인생 시기별 키워드)
## 올해 운세 키워드
## 행운 아이템 (색, 숫자, 방향)

분량은 1,500~2,500자 정도로, 각 섹션은 짧고 경쾌하게 써 주세요."""


def _system(chart: dict) -> list[dict]:
    data = {k: v for k, v in chart.items() if k != "engine_report"}
    text = (
        SYSTEM_BASE
        + "\n\n<사주_원국_데이터>\n"
        + json.dumps(data, ensure_ascii=False, indent=1)
        + "\n\n원본 계산 엔진 출력(중국어 표기):\n"
        + chart["engine_report"]
        + "\n</사주_원국_데이터>"
    )
    # 같은 사람에게 리포트 → 여러 번 질문하는 흐름이라 시스템 프롬프트를 캐시한다.
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


# 스트림 끝에 붙이는 '답변 엔진' 메타데이터 구분자 (ASCII Record Separator).
# 화면은 이 뒤의 JSON을 떼어 배지로 보여주고, 대화 기록에는 넣지 않는다.
ENGINE_SEP = "\x1e"

MODEL_NAMES = {
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-opus-5": "Claude Opus 5",
    "claude-opus-4-8": "Claude Opus 4.8",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-sonnet-5": "Claude Sonnet 5",
    "claude-haiku-5-5": "Claude Haiku 5.5",
    "claude-fable-5-2": "Claude Fable 5.2",
    "claude-fable-5-1": "Claude Fable 5.1",
    "claude-mythos-5-2": "Claude Mythos 5.2",
}


def _display(model_id: str | None) -> str:
    if not model_id:
        return "알 수 없음"
    for key, name in MODEL_NAMES.items():
        if model_id == key or model_id.startswith(key + "-"):
            return name
    return model_id


def _engine_info(final) -> dict:
    """실제로 답변을 생성한 모델. 거절로 대체 모델이 이어 쓴 경우 그 경로도 함께."""
    served = getattr(final, "model", None) or MODEL
    chain = []
    for block in final.content:
        if getattr(block, "type", None) == "fallback":
            src = getattr(getattr(block, "from_", None), "model", None)
            dst = getattr(getattr(block, "to", None), "model", None)
            chain.append({"from": src, "to": dst})
            if dst:
                served = dst
    usage = getattr(final, "usage", None)
    return {
        "model": served,
        "name": _display(served),
        "requested": MODEL,
        "fallback": [{"from": _display(c["from"]), "to": _display(c["to"])} for c in chain],
        "output_tokens": getattr(usage, "output_tokens", None),
    }


def _stream_claude(system: list[dict], messages: list[dict], on_success=None, on_failure=None, on_abort=None):
    """사용량 처리용 콜백.
    on_success(본문+메타 전체): 정상 완료, on_failure(): AI 호출 오류, on_abort(): 사용자가 중간에 끊음."""
    if LIMITED:
        # Opus 5.5 만 쓰도록 다른 모델로의 자동 대체(fallback)를 쓰지 않는다.
        extra = {}
    else:
        # 안전 분류기가 거절하면 서버가 다른 모델로 자동 재시도
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}

    def _refund():
        # 오류 안내를 보내기 전에 바로 환불한다 (응답 뒤에는 함수가 멈출 수 있음)
        try:
            on_failure and on_failure()
        except Exception:
            logging.exception("on_failure failed")

    def gen():
        ok = failed = False
        out = []
        try:
            with client().beta.messages.stream(
                model=MODEL,
                max_tokens=8000,
                system=system,
                messages=messages,
                output_config={"effort": "medium"},
                **extra,
            ) as stream:
                for text in stream.text_stream:
                    out.append(text)
                    yield text
                final = stream.get_final_message()
                tail = ""
                if final.stop_reason == "refusal":
                    tail = "\n\n(이 질문에는 답변하기 어려워요. 다른 질문을 해 주세요.)"
                elif final.stop_reason == "max_tokens":
                    tail = "\n\n(답변이 길어 중간에 끊겼어요.)"
                tail += ENGINE_SEP + json.dumps(_engine_info(final), ensure_ascii=False)
                out.append(tail)
                ok = True
                # 응답이 끝난 뒤에는 서버리스 함수가 멈출 수 있어, 마지막 조각을 보내기 전에 저장한다.
                if on_success:
                    try:
                        on_success("".join(out))
                    except Exception:
                        logging.exception("on_success failed")
                yield tail
        except anthropic.AuthenticationError:
            failed = True
            _refund()
            yield "⚠️ Anthropic API 키가 없거나 올바르지 않아요. 서버의 ANTHROPIC_API_KEY 환경변수를 확인해 주세요."
        except anthropic.RateLimitError:
            failed = True
            _refund()
            yield "⚠️ 요청이 많아 잠시 제한됐어요. 조금 뒤에 다시 시도해 주세요."
        except anthropic.APIStatusError as exc:
            failed = True
            _refund()
            yield f"⚠️ AI 호출 오류 ({exc.status_code}): {exc.message}"
        except anthropic.APIConnectionError:
            failed = True
            _refund()
            yield "⚠️ AI 서버에 연결하지 못했어요. 네트워크를 확인해 주세요."
        except Exception as exc:  # 인증 정보 자체가 없을 때 등
            failed = True
            _refund()
            if "authentication" in str(exc).lower():
                yield "⚠️ Anthropic API 키가 설정되지 않았어요. 서버를 ANTHROPIC_API_KEY 환경변수와 함께 실행해 주세요. (사주 계산은 키 없이도 동작해요.)"
            else:
                yield f"⚠️ AI 호출 실패: {exc}"
        finally:
            try:
                if not ok and not failed:  # 성공·실패는 위에서 처리, 여기는 중간에 끊긴 경우
                    on_abort and on_abort()
            except Exception:
                pass

    return StreamingResponse(gen(), media_type="text/plain; charset=utf-8")


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


def _load_default_profile() -> dict | None:
    """입력 폼 기본값. 개인정보라 코드에 두지 않고 환경변수 SAJU_DEFAULT_PROFILE(JSON)로만 받는다.
    예: {"name":"홍길동","sex":"여","calendar":"solar","date":"1990-01-01","time":"09:00","city":"서울"}
    비밀번호 화면 뒤의 /api/config 로만 내려간다(비밀번호를 켠 배포에서만 쓰는 것을 권장)."""
    raw = os.environ.get("SAJU_DEFAULT_PROFILE", "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        logging.warning("SAJU_DEFAULT_PROFILE is not valid JSON; ignoring")
        return None
    if not isinstance(data, dict):
        return None
    allowed = {"name", "sex", "calendar", "date", "time", "city", "leap_month"}
    return {k: v for k, v in data.items() if k in allowed and isinstance(v, (str, bool))}


DEFAULT_PROFILE = None if LIMITED else _load_default_profile()


@app.get("/api/config")
def config(request: Request):
    """화면이 제한 안내·남은 횟수를 보여주기 위한 정보."""
    if not LIMITED:
        return {"limited": False, "locked": access.ENABLED, "defaults": DEFAULT_PROFILE}
    try:
        return limits.status(limits.identities(request))
    except QuotaError:
        return {
            "limited": True,
            "model": limits.LIMITED_MODEL,
            "daily_readings": limits.DAILY_READINGS,
            "daily_questions": limits.DAILY_QUESTIONS,
            "reset_at": limits.reset_at(),
            "unavailable": True,
        }


@app.get("/api/cities")
def cities():
    return {"cities": list(CITIES.keys())}


@app.post("/api/chart")
def chart(form: BirthForm, request: Request):
    c = _chart(form)  # 잘못된 날짜는 횟수를 쓰기 전에 걸러낸다
    if LIMITED:
        limits.claim_reading(limits.identities(request), form.model_dump())
    c.pop("engine_report", None)
    return c


@app.post("/api/report")
def report(form: BirthForm, request: Request):
    c = _chart(form)
    msgs = [{"role": "user", "content": REPORT_PROMPT}]
    if not LIMITED:
        return _stream_claude(_system(c), msgs)
    ids = limits.identities(request)
    cached = limits.begin_report(ids, form.model_dump())
    if cached is not None:
        # 오늘 이미 받은 리포트는 AI를 다시 부르지 않고 저장된 내용을 그대로 보여준다.
        return StreamingResponse(iter([cached]), media_type="text/plain; charset=utf-8")
    return _stream_claude(
        _system(c),
        msgs,
        on_success=lambda text: limits.finish_report(ids, text),
        on_failure=lambda: limits.refund_report(ids),
        on_abort=lambda: limits.release_report(ids),  # 끊긴 리포트는 하루 MAX_REPORT_ATTEMPTS 회까지 다시 생성
    )


@app.post("/api/ask")
def ask(form: AskForm, request: Request):
    if form.messages[-1].role != "user":
        raise HTTPException(status_code=400, detail="마지막 메시지는 질문이어야 해요.")
    c = _chart(form.birth)
    msgs = [m.model_dump() for m in form.messages]
    if not LIMITED:
        return _stream_claude(_system(c), msgs)
    if len(msgs) > LIMITED_MAX_MESSAGES or len(msgs[-1]["content"]) > LIMITED_MAX_QUESTION:
        raise HTTPException(status_code=400, detail="질문이 너무 길거나 대화가 너무 길어요.")
    ids = limits.identities(request)
    limits.begin_question(ids, form.birth.model_dump())
    return _stream_claude(_system(c), msgs, on_failure=lambda: limits.refund_question(ids))
