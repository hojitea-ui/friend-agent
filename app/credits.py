"""크레딧: 운영자 키로 대화하는 사용자가 메시지를 보낼 때 줄어드는 수(CREDITS=true 일 때).

- 잔액은 원장(credit_ledger)에 쌓인 변화량의 합이다. 줄을 고치거나 지우지 않는다.
- 메시지를 받자마자 차감하고, 답을 만들지 못하면 되돌리는 줄을 쌓는다.
- 자기 키(BYOK)로 보낸 메시지와 위기 표현의 안전 응답은 차감하지 않는다(main.py).
개수는 여기서만 정한다.
"""
from uuid import uuid4

from app.logs import log

SIGNUP_CREDITS = 30  # 처음 온 사용자에게 한 번 준다
CHAT_COST = 1        # 메시지 하나
LOW_BALANCE = 10     # 이만큼 이하로 남으면 화면에 알린다


def empty_message(byok, payments):
    ways = [text for on, text in ((payments, "크레딧을 충전하"), (byok, "위쪽 칸에 내 LLM API 키를 넣으")) if on]
    return "크레딧을 모두 썼어요." + (f" {'거나 '.join(ways)}면 계속 대화할 수 있어요." if ways else "")


def grant_signup(store, uid):
    """가입 무료 크레딧. 참조가 사용자마다 하나라서 여러 번 불러도 한 번만 들어간다. 이번에 들어갔으면 True."""
    return store.add_credits(uid, SIGNUP_CREDITS, "signup", f"signup:{uid}")


def balance(store, uid):
    grant_signup(store, uid)
    return store.credit_balance(uid)


def charge_chat(store, uid):
    """메시지 하나를 차감하고 참조를 돌려준다. 잔액이 모자라면 None."""
    ref = f"chat:{uuid4()}"
    left = store.spend_credits(uid, CHAT_COST, "chat", ref)
    if left is None and grant_signup(store, uid):  # 잔액을 본 적 없이 바로 메시지를 보낸 첫 사용자
        left = store.spend_credits(uid, CHAT_COST, "chat", ref)
    return None if left is None else ref


def refund_chat(store, uid, ref):
    """답을 만들지 못한 메시지를 되돌린다. 되돌리기가 실패해도 대화 응답은 끝까지 보낸다."""
    try:
        if store.add_credits(uid, CHAT_COST, "refund", f"refund:{ref}"):
            log("INFO", "크레딧 되돌림", amount=CHAT_COST)
    except Exception as error:
        log("ERROR", "크레딧 되돌리기 실패", error=type(error).__name__, ref=ref)
