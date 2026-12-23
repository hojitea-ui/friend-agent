"""AI 친구 에이전트 서비스.

화면(/)과 API를 FastAPI 하나가 함께 제공한다.
- /health, /version: 서비스 상태와 배포 버전
- /api/config: 화면이 쓰는 설정(로그인 방식, 개발용 패널 표시 여부)
- /api/character, /api/settings: 캐릭터와 사용자 설정
- /api/chat: 메시지 한 턴. 결과를 이벤트(JSON 한 줄씩)로 스트리밍한다
- /api/greeting: 앱을 열 때 먼저 말 걸기
- /api/ocr: 사진 속 글자 읽기(OCR_ENABLED=true 일 때)
- /api/memories, /api/reminders, /api/data: 기억, 약속, 내 데이터 관리
- /api/credits: 남은 크레딧과 최근 기록(CREDITS=true 일 때)
- /api/products, /api/orders, /api/payments/confirm: 크레딧 상품표, 주문, 결제 승인(토스페이먼츠 키가 있을 때)
- /pay/success, /pay/fail: 결제를 마치고 돌아오는 페이지
"""
import html
import json
import logging
import os
import re
import time
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app import agent, credits, ocr, payments, tracing, when
from app.auth import Auth, User
from app.config import ROOT, load_settings
from app.llm import make_llm, provider_error_notice, provider_status
from app.logs import log
from app.persona import DEFAULT_CHARACTER, OPTIONS, build_persona, clean_character
from app.safety import is_crisis
from app.store.base import make_store
from app.tools import CITIES

settings = load_settings()  # 꼭 필요한 값이 없으면 여기서 종료한다
tracing.init(settings)  # Langfuse 키가 없으면 계측을 끄고 앱은 그대로 돈다(.env 를 읽은 뒤라 여기서 부른다)
# BYOK 만 켜면 운영자 키로 만든 공용 모델이 없다. 요청마다 사용자 키로 만든다(get_llm).
llm = None if settings.byok and not settings.credits else make_llm(settings)
store = make_store(settings)
current_user = Auth(settings)
logging.getLogger("uvicorn.access").addFilter(payments.HidePaymentQuery())

# FastAPI 기본 요청 추적을 끈다. 켜 두면 Cloud Run 이 붙여 보내는 추적 헤더를 이어받아 Langfuse 트레이스가 오류 없이 빠질 수 있다.
app = FastAPI(title="AI 친구 에이전트", telemetry={"tracing": False})

# 시작 지연 스위치(배포 실습용). 포트는 바로 열지만 정한 시간 동안은 준비 중이라 모든 요청에 503을 돌려준다.
# AI 서비스가 시작할 때 모델 설정이나 색인을 불러오느라 늦게 준비되는 상황을 흉내 낸다. 기본값 0(끔).
SLOW_START_SECONDS = float(os.environ.get("SLOW_START_SECONDS", "0") or 0)
READY_AT = time.time() + SLOW_START_SECONDS
if SLOW_START_SECONDS:
    log("WARNING", f"시작 지연 스위치가 켜져 있습니다. {SLOW_START_SECONDS:.0f}초 동안 준비 중으로 응답합니다.")


@app.middleware("http")
async def not_ready_yet(request, call_next):
    if time.time() < READY_AT:
        return JSONResponse({"status": "starting"}, status_code=503)
    return await call_next(request)


USER_KEY_PATTERN = re.compile(r"[\x21-\x7e]{8,200}")  # 공백 없는 영문·숫자·기호 8~200자
NEED_KEY = "대화하려면 화면 위쪽 칸에 내 LLM API 키를 넣어 주세요. 키는 이 브라우저 탭에만 보관됩니다."


def get_llm(user_key: str | None = Header(default=None, alias="X-User-LLM-Key")):
    """요청에 쓸 모델. 테스트에서는 이 함수를 가짜 LLM을 돌려주는 함수로 바꿔 끼운다.

    BYOK 이면 X-User-LLM-Key 헤더의 키로 이 요청에서만 쓸 모델을 만든다. 키가 없거나 형식이 이상하면 None.
    운영자 키로 대신하지 않는다. 키는 저장하거나 로그에 남기지 않는다.
    크레딧(CREDITS)을 함께 켰을 때만, 키를 아예 보내지 않은 요청에 운영자 키를 쓴다. 보낸 키가 틀렸으면 넘어가지 않는다.
    """
    if not settings.byok:
        return llm
    key = (user_key or "").strip()
    if not key and settings.credits:
        return llm
    if not USER_KEY_PATTERN.fullmatch(key):
        return None
    return make_llm(settings, api_key=key)


def pays_credits(user_key: str | None = Header(default=None, alias="X-User-LLM-Key")):
    """이 요청이 크레딧을 쓰는지. 운영자 키로 처리할 때만 True, 자기 키를 보냈으면 False."""
    return settings.credits and not (settings.byok and (user_key or "").strip())


class ChatRequest(BaseModel):
    message: str


class SettingsRequest(BaseModel):
    location: str | None = None
    timezone: str | None = None


class OrderRequest(BaseModel):
    product_id: str  # 금액은 받지 않는다. 서버가 상품표에서 찾는다


class ConfirmRequest(BaseModel):
    payment_key: str = Field(min_length=1, max_length=200)
    order_id: str = Field(min_length=6, max_length=64)
    amount: int


class ReportRequest(BaseModel):
    message_id: int
    reason: str = ""


class FeedbackRequest(BaseModel):
    message_id: int
    value: Literal["up", "down"]  # 좋아요, 별로예요


@app.get("/", response_class=HTMLResponse)
def home():
    page = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    banner = "" if settings.env in ("production", "local") else f'<div class="banner">테스트 환경 ({settings.env})</div>'
    if os.environ.get("BANNER"):  # 이미지를 새로 만들지 않고 환경변수만 바꿔 새 리비전을 만들 때 쓰는 화면 문구
        banner += f'<div class="banner">{html.escape(os.environ["BANNER"][:80])}</div>'
    return page.replace("<!--ENV_BANNER-->", banner)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/version")
def version():
    return {"commit": settings.commit, "revision": settings.revision, "env": settings.env,
            "llm": settings.provider, "model": settings.model, "storage": settings.storage, "auth": settings.auth,
            "banner": os.environ.get("BANNER", "")}


@app.get("/api/config")
def config():
    # publishable key 는 브라우저에 공개해도 되는 키다. secret key 는 절대 여기에 넣지 않는다.
    return {"env": settings.env, "auth": settings.auth, "storage": settings.storage,
            "supabase_url": settings.supabase_url if settings.auth == "supabase" else "",
            "supabase_publishable_key": settings.supabase_publishable_key if settings.auth == "supabase" else "",
            "google_login": settings.google_login, "show_turn_panel": settings.show_turn_panel,
            "ocr_enabled": settings.ocr_enabled, "byok": settings.byok,
            "credits": settings.credits, "payments": settings.payments,
            "toss_client_key": settings.toss_client_key,  # 화면에 공개해도 되는 키. 시크릿 키는 넣지 않는다
            "options": OPTIONS, "cities": list(CITIES)}


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "anonymous": user.anonymous, "email": user.email,
            "has_character": store.get_character(user.id) is not None}


# ── 캐릭터와 설정 ──────────────────────────────────────────────────

@app.get("/api/character")
def get_character(user: User = Depends(current_user)):
    c = store.get_character(user.id)
    return {"character": c or DEFAULT_CHARACTER, "saved": c is not None}


@app.put("/api/character")
def put_character(data: dict, user: User = Depends(current_user)):
    c = clean_character(data)
    store.save_character(user.id, c)
    log("INFO", "캐릭터 저장")
    return {"character": c}


@app.post("/api/character/preview")
def preview_character(data: dict):
    return {"prompt": build_persona(clean_character(data))}


@app.get("/api/settings")
def get_settings(user: User = Depends(current_user)):
    return store.get_settings(user.id)


@app.put("/api/settings")
def put_settings(req: SettingsRequest, user: User = Depends(current_user)):
    changes = {}
    if req.location in CITIES:
        changes["location"] = req.location
    if req.timezone:
        changes["timezone"] = req.timezone if req.timezone == "Asia/Seoul" else "Asia/Seoul"  # 지금은 한국 시간만
    store.save_settings(user.id, changes)
    return store.get_settings(user.id)


# ── 대화 ───────────────────────────────────────────────────────────

@app.get("/api/messages")
def messages(user: User = Depends(current_user)):
    show = settings.show_turn_panel
    return [{"id": m["id"], "role": m["role"], "content": m["content"],
             "meta": m["meta"] if show else {}, "created_at": m["created_at"].isoformat()}
            for m in store.recent_messages(user.id, 50)]


@app.post("/api/chat")
def chat(req: ChatRequest, user: User = Depends(current_user), model=Depends(get_llm), pays=Depends(pays_credits)):
    message = req.message.strip()[:1000]
    if not message:
        raise HTTPException(400, "메시지가 비어 있습니다")

    # 키가 없으면 안내만 보내고 메시지도 저장하지 않는다.
    # 위기 표현은 예외: 정해진 안전 응답은 모델 없이 만들 수 있으니 키나 크레딧이 없어도 보낸다(run_turn ①).
    crisis = is_crisis(message)
    if model is None and not crisis:
        def need_key():
            yield json.dumps({"type": "error", "code": "need_key", "message": NEED_KEY}, ensure_ascii=False) + "\n"
        return StreamingResponse(need_key(), media_type="application/x-ndjson")

    # 받자마자 차감한다. 동시에 여러 개를 보내도 잔액보다 많이 쓰지 못한다. 거절한 메시지는 저장하지 않는다.
    charge = None
    if pays and not crisis:
        charge = credits.charge_chat(store, user.id)
        if charge is None:
            return JSONResponse({"error": "insufficient_credits",
                                 "message": credits.empty_message(settings.byok, settings.payments),
                                 "balance": store.credit_balance(user.id)}, status_code=402)

    def events():
        has_text = answered = False  # answered: 빈 답이 아닌 답을 끝까지 만들어 저장했는지
        try:
            for event in agent.run_turn(message, user.id, model, store, settings.show_turn_panel):
                if event["type"] == "delta" and event["text"].strip():
                    has_text = True
                elif event["type"] == "memory_start":
                    answered = has_text
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
            if charge and not answered:
                credits.refund_chat(store, user.id, charge)
        except Exception as error:  # 사용자가 창을 닫은 것(GeneratorExit)은 여기로 오지 않는다. 모델 비용이 들었으므로 되돌리지 않는다
            if charge and not answered:
                credits.refund_chat(store, user.id, charge)
            # 오류 원문은 남기지 않는다(키의 일부가 들어 있을 수 있다). 종류와 상태 코드만.
            # 안내 문장은 '내 키를 확인하라'는 내용이라 운영자 키로 처리한 요청에는 쓰지 않는다.
            notice = None if pays else provider_error_notice(error)
            log("ERROR", "대화 처리 실패", error=type(error).__name__, status=provider_status(error))
            yield json.dumps({"type": "error", "code": "provider" if notice else "failed",
                              "message": notice or "답을 만들지 못했어요. 잠시 뒤 다시 보내 주세요."}, ensure_ascii=False) + "\n"
        finally:
            tracing.flush()  # 트레이스가 끝난 뒤, 응답을 닫기 전에 보낸다(Cloud Run 은 응답 뒤 CPU 를 거의 주지 않는다)

    return StreamingResponse(events(), media_type="application/x-ndjson")


@app.post("/api/greeting")
def greeting(user: User = Depends(current_user), model=Depends(get_llm), pays=Depends(pays_credits)):
    if model is None:  # 키가 없으면 먼저 말 걸지 않는다. 약속도 '전달됨'으로 바꾸지 않고 남겨 둔다.
        return {"greeting": None, "need_key": True}
    # 먼저 말 걸기는 차감하지 않는다. 다만 운영자 키를 쓰므로 크레딧이 없으면 쉰다(약속도 그대로 남는다).
    if pays and credits.balance(store, user.id) < credits.CHAT_COST:
        return {"greeting": None, "no_credits": True, "message": credits.empty_message(settings.byok, settings.payments)}
    result = agent.greet(user.id, model, store)
    tracing.flush()
    if pays and result and result.get("notice"):  # 운영자 키의 오류를 사용자에게 '내 키' 문제로 알리지 않는다
        result = {**result, "notice": None} if result.get("text") else None
    return {"greeting": result}


@app.get("/api/credits")
def get_credits(user: User = Depends(current_user)):
    if not settings.credits:
        raise HTTPException(404, "크레딧을 쓰지 않습니다")
    balance = credits.balance(store, user.id)
    return {"balance": balance, "low": balance <= credits.LOW_BALANCE,
            "recent": [{"delta": r["delta"], "reason": r["reason"], "created_at": r["created_at"].isoformat()}
                       for r in store.list_credits(user.id, 10)]}


# ── 크레딧 결제 ─────────────────────────────────────────────────────

def payments_on():
    if not settings.payments:
        raise HTTPException(404, "결제를 쓰지 않습니다")


@app.get("/api/products", dependencies=[Depends(payments_on)])
def list_products():
    return payments.catalog(settings)


@app.post("/api/orders", dependencies=[Depends(payments_on)])
def create_order(req: OrderRequest, user: User = Depends(current_user)):
    order = payments.create_order(store, user.id, req.product_id)
    if not order:
        raise HTTPException(400, "없는 상품입니다")
    return order


@app.post("/api/orders/{order_id}/fail", dependencies=[Depends(payments_on)])
def fail_order(order_id: str, user: User = Depends(current_user)):
    """실패 페이지가 부른다. 내 주문이고 대기 상태일 때만 실패로 바뀐다. 바뀐 뒤의 상태를 돌려준다."""
    store.fail_order(user.id, order_id)
    order = store.get_order(user.id, order_id)
    if not order:
        raise HTTPException(404, "주문을 찾을 수 없습니다")
    return {"status": order["status"]}


@app.post("/api/payments/confirm", dependencies=[Depends(payments_on)])
def confirm_payment(req: ConfirmRequest, user: User = Depends(current_user)):
    status, body = payments.confirm(store, settings, user.id, req.order_id, req.payment_key, req.amount)
    return JSONResponse(body, status_code=status)


@app.get("/pay/{result}", response_class=HTMLResponse, dependencies=[Depends(payments_on)])
def pay_result(result: Literal["success", "fail"]):
    return (ROOT / "static" / "pay.html").read_text(encoding="utf-8")


@app.post("/api/ocr")
async def read_photo(photo: UploadFile, user: User = Depends(current_user)):
    if not settings.ocr_enabled:
        raise HTTPException(404, "사진 글자 읽기가 꺼져 있습니다")
    try:
        return {"text": ocr.read_text(await photo.read())}
    except ocr.OcrError as error:
        raise HTTPException(500, str(error)) from error


def own_reply(user, message_id):
    """로그인한 사용자의 캐릭터 답인지 서버에서 확인한다. 남의 메시지나 없는 메시지면 404(있는지도 알려 주지 않는다)."""
    m = store.get_message(user.id, message_id)
    if not m or m["role"] != "assistant":
        raise HTTPException(404, "메시지를 찾을 수 없습니다")
    return m


@app.post("/api/feedback")
def feedback(req: FeedbackRequest, user: User = Depends(current_user)):
    """좋아요, 별로예요를 그 답을 만든 트레이스의 점수(user-feedback: 1, 0)로 보낸다."""
    m = own_reply(user, req.message_id)
    scored = tracing.score(m["meta"].get("trace_id"), "user-feedback", 1 if req.value == "up" else 0)
    if scored:
        tracing.flush()  # 응답을 돌려주기 전에 보낸다
    log("INFO", "답변 반응", value=req.value, scored=scored)
    return {"ok": True}


@app.post("/api/report")
def report(req: ReportRequest, user: User = Depends(current_user)):
    """신고. 로그에는 사유 길이만 남기고, 사유 원문은 Langfuse 점수(report: 1)의 comment 로만 보낸다(가린 뒤)."""
    m = own_reply(user, req.message_id)
    scored = tracing.score(m["meta"].get("trace_id"), "report", 1, comment=req.reason.strip() or None)
    if scored:
        tracing.flush()
    log("WARNING", "부적절한 답변 신고", message_id=req.message_id, reason_length=len(req.reason), scored=scored)
    return {"ok": True}


# ── 기억, 약속, 내 데이터 ───────────────────────────────────────────

@app.get("/api/memories")
def list_memories(user: User = Depends(current_user)):
    return [{"id": m["id"], "kind": m["kind"], "text": m["text"]} for m in store.list_memories(user.id)]


@app.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: int, user: User = Depends(current_user)):
    store.delete_memory(user.id, memory_id)
    return {"ok": True}


@app.delete("/api/memories")
def clear_memories(user: User = Depends(current_user)):
    store.clear_memories(user.id)
    return {"ok": True}


@app.get("/api/reminders")
def list_reminders(user: User = Depends(current_user)):
    tz = when.now_in(store.get_settings(user.id)["timezone"]).tzinfo
    return [{"id": r["id"], "text": r["text"], "status": r["status"],
             "due_label": when.label(r["due_at"].astimezone(tz))} for r in store.list_reminders(user.id)]


@app.delete("/api/reminders/{reminder_id}")
def cancel_reminder(reminder_id: int, user: User = Depends(current_user)):
    store.cancel_reminder(user.id, reminder_id)
    return {"ok": True}


@app.delete("/api/data")
def delete_data(user: User = Depends(current_user)):
    store.delete_all(user.id)
    log("INFO", "사용자 데이터 전체 삭제")
    return {"ok": True}
