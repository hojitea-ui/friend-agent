"""크레딧 결제(토스페이먼츠 주문서형 결제 v2. 예전 이름 결제위젯).

흐름: 주문 저장(대기) → 화면이 결제 요청 → 카드사 인증 → 서버가 주문과 대조 → 승인 API → 주문 완료와 크레딧 지급.
- 금액과 크레딧 수는 이 파일의 상품표에서만 정한다. 화면이 보낸 금액은 저장한 주문과 비교할 때만 쓴다.
- 크레딧은 승인이 확인된 뒤에만, store.complete_order 한 곳에서 쌓는다.
- 시크릿 키는 서버에서만 쓴다. 시크릿 키와 paymentKey 는 로그에 남기지 않는다.

근거 문서: https://docs.tosspayments.com/guides/v2/payment-widget/integration.md (연동, 승인 인증 헤더)
          https://docs.tosspayments.com/reference/using-api/authorization.md (멱등키)
          https://docs.tosspayments.com/reference.md (결제 승인, 결제 조회)
"""
import logging
import secrets
from datetime import datetime
from urllib.parse import quote

import httpx

from app.credits import CHAT_COST
from app.logs import log

# 상품표. 화면은 GET /api/products 로 받아 보여 주기만 한다.
PRODUCTS = {
    "credits_100": {"amount": 1000, "credits": 100},
    "credits_550": {"amount": 5000, "credits": 550},
    "credits_1200": {"amount": 10000, "credits": 1200},
}
REFUND_NOTICE = "환불 기준은 준비 중입니다."
TEST_NOTICE = "지금은 테스트 결제라 실제 돈이 빠져나가지 않습니다."

http = httpx.Client(base_url="https://api.tosspayments.com", timeout=30)

# 우리 설정이나 일시적인 문제라서 주문을 실패로 확정하지 않는 4xx. 나머지 4xx 는 결제가 거절된 것이다.
NOT_FINAL = {"UNAUTHORIZED_KEY", "INVALID_API_KEY", "INCORRECT_BASIC_AUTH_FORMAT", "INVALID_IDEMPOTENCY_KEY",
             "IDEMPOTENT_REQUEST_PROCESSING", "ALREADY_PROCESSING_REQUEST", "ALREADY_PROCESSED_PAYMENT",
             "ALREADY_COMPLETED_PAYMENT", "DUPLICATED_ORDER_ID", "DUPLICATED_REQUEST"}


class HidePaymentQuery(logging.Filter):
    """접속 기록에서 성공·실패 페이지 주소의 쿼리를 가린다(paymentKey 가 붙어 온다)."""

    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and str(args[2]).startswith("/pay/"):
            record.args = (*args[:2], str(args[2]).split("?")[0], *args[3:])
        return True


def product_name(product):
    return f"크레딧 {product['credits']:,}개"


def catalog(settings):
    test = settings.toss_client_key.startswith("test_")
    return {"products": [{"id": pid, "name": product_name(p), "amount": p["amount"], "credits": p["credits"],
                          "unit_price": round(p["amount"] / p["credits"], 1)} for pid, p in PRODUCTS.items()],
            "chat_cost": CHAT_COST, "refund_notice": f"{REFUND_NOTICE} {TEST_NOTICE}" if test else REFUND_NOTICE}


def create_order(store, uid, product_id):
    """상품표에서 금액과 크레딧을 찾아 대기 주문을 저장한다. 없는 상품이면 None."""
    product = PRODUCTS.get(product_id)
    if not product:
        return None
    order_id = f"order_{secrets.token_urlsafe(24)}"
    store.create_order(uid, order_id, product_id, product["amount"], product["credits"])
    log("INFO", "주문 저장", product=product_id, amount=product["amount"])
    return {"order_id": order_id, "order_name": product_name(product), "amount": product["amount"],
            "credits": product["credits"]}


def _toss(settings, method, path, **kwargs):
    """토스페이먼츠 API 호출. (상태 코드, 본문)을 돌려준다. 응답을 받지 못했으면 (None, {})."""
    try:
        # Basic 인증: 시크릿 키가 사용자 이름이고 비밀번호는 비운다
        r = http.request(method, path, auth=(settings.toss_secret_key, ""), **kwargs)
        body = r.json()
    except (httpx.HTTPError, ValueError) as error:
        log("ERROR", "토스페이먼츠 응답 없음", error=type(error).__name__)
        return None, {}
    return r.status_code, body if isinstance(body, dict) else {}


def _approved(body, order):
    return body.get("status") == "DONE" and body.get("orderId") == order["order_id"] and bool(body.get("paymentKey"))


def _fail(status, error, message, retry=False):
    return status, {"error": error, "message": message, "retry": retry}


def confirm(store, settings, uid, order_id, payment_key, amount):
    """결제 승인. (HTTP 상태 코드, 화면에 돌려줄 본문)."""
    order = store.get_order(uid, order_id)
    # 승인 API 를 부르기 전에 ① 이 사용자의 주문인지 ② 대기 상태인지 ③ 금액이 같은지 확인한다. 다르면 부르지 않는다.
    if not order:
        return _fail(404, "order_not_found", "주문을 찾을 수 없어요. 결제를 시작한 브라우저에서 다시 확인해 주세요.")
    if order["status"] == "done":  # 새로고침이나 재시도. 이미 지급했으므로 결과만 다시 알려 준다
        return 200, {"status": "done", "credits": order["credits"], "balance": store.credit_balance(uid)}
    if order["status"] != "pending":
        return _fail(409, "order_not_pending", "이미 끝난 주문이에요. 크레딧을 다시 골라 주세요.")
    if amount != order["amount"]:
        log("WARNING", "결제 금액 불일치로 승인하지 않음", product=order["product_id"], expected=order["amount"], received=amount)
        return _fail(400, "amount_mismatch", "결제 금액이 주문과 달라 승인하지 않았어요. 돈은 빠져나가지 않았습니다.")

    # 멱등키는 주문 번호다. 같은 주문의 승인을 다시 보내도 토스페이먼츠는 첫 응답을 그대로 돌려준다.
    # 오류가 나도 키를 바꾸지 않는다. 바꾸면 승인된 결제가 "이미 처리된 결제" 오류로 돌아온다.
    idempotency_key = order_id
    log("INFO", "결제 승인 호출", order_id=order_id, idempotency_key=idempotency_key)
    status, body = _toss(settings, "POST", "/v1/payments/confirm", headers={"Idempotency-Key": idempotency_key},
                         json={"paymentKey": payment_key, "orderId": order_id, "amount": order["amount"]})
    code = str(body.get("code") or "")
    if status is not None and 400 <= status < 500 and status != 429 and code not in NOT_FINAL:
        store.fail_order(uid, order_id)
        log("WARNING", "결제 승인 거절", status=status, code=code, product=order["product_id"])
        return _fail(400, "payment_rejected", str(body.get("message") or "결제가 승인되지 않았어요.")[:200])
    # 승인 요청에 주문 금액을 보냈고 토스페이먼츠가 인증한 금액과 맞춰 본다. 그래서 바로 성공한 응답의 총액은 다시 비교하지 않는다
    # (즉시 할인이 붙은 결제의 총액이 주문 금액과 다르게 오더라도, 돈이 나간 주문에 크레딧을 주지 못하는 일이 없게).
    approved = status == 200 and _approved(body, order)
    if not approved:
        # 응답을 받지 못했거나 이미 처리된 결제라는 답이면, 실제로 승인됐는지 조회해서 확인한다.
        log("WARNING", "결제 승인 결과 조회", status=status, code=code)
        _, body = _toss(settings, "GET", f"/v1/payments/{quote(payment_key, safe='')}")
        approved = _approved(body, order) and body.get("totalAmount") == order["amount"]
    if not approved:  # 주문은 대기로 둔다. 같은 멱등키로 다시 시도할 수 있다
        return _fail(502, "confirm_unknown", "결제 결과를 아직 확인하지 못했어요. 잠시 뒤 다시 확인해 주세요.", retry=True)

    balance = store.complete_order(uid, order_id, body["paymentKey"], datetime.fromisoformat(body["approvedAt"]))
    log("INFO", "결제 완료", product=order["product_id"], amount=order["amount"], credits=order["credits"])
    return 200, {"status": "done", "credits": order["credits"], "balance": balance}
