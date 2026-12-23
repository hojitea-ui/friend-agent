"""중복 결제와 위조: 크레딧은 승인된 주문마다 한 번만 쌓이고, 주문과 다른 요청은 승인 API 까지 가지 않는다.

토스페이먼츠는 부르지 않는다. 가짜 승인 API 는 같은 멱등키에 첫 응답을 그대로 돌려주는 것까지 흉내 낸다.
응답 모양은 테스트 환경에서 실제로 받은 것과 문서를 따랐다: https://docs.tosspayments.com/reference/using-api/authorization
"""
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main, payments
from app.auth import User
from app.main import app, current_user, store

client = TestClient(app, raise_server_exceptions=False)
PAYMENT_KEY = "unit-payment-key-0002"
SECRET_KEY = "test_gsk_unit_0000"  # 테스트에서만 쓰는 지어낸 키


class FakeToss:
    def __init__(self):
        self.confirms = []          # 받은 승인 요청: (멱등키, 본문)
        self.first = {}             # 멱등키 → 첫 응답
        self.error = None           # (상태, 본문)을 넣으면 승인 요청에 그 오류를 돌려준다
        self.barrier = None         # 두 요청이 모두 승인 API 에 닿을 때까지 기다리게 한다
        self.lock = threading.Lock()

    def __call__(self, request):
        if request.method == "GET":
            return httpx.Response(404, json={"code": "NOT_FOUND_PAYMENT", "message": "존재하지 않는 결제 정보 입니다."})
        key, body = request.headers.get("idempotency-key"), json.loads(request.content)
        with self.lock:
            self.confirms.append((key, body))
        if self.barrier:
            self.barrier.wait(timeout=10)
        if self.error:
            return httpx.Response(self.error[0], json=self.error[1])
        with self.lock:
            if key in self.first:
                return httpx.Response(200, json=self.first[key])
            if any(p["paymentKey"] == body["paymentKey"] for p in self.first.values()):
                return httpx.Response(400, json={"code": "ALREADY_PROCESSED_PAYMENT", "message": "이미 처리된 결제 입니다."})
            self.first[key] = {
                "version": "2022-11-16", "paymentKey": body["paymentKey"], "type": "NORMAL", "orderId": body["orderId"],
                "orderName": "크레딧 100개", "currency": "KRW", "method": "계좌이체", "status": "DONE",
                "totalAmount": body["amount"], "balanceAmount": body["amount"], "discount": None, "cancels": None, "failure": None,
                "requestedAt": "2026-12-16T21:00:00+09:00", "approvedAt": "2026-12-16T21:00:30+09:00"}
            return httpx.Response(200, json=self.first[key])


@pytest.fixture(autouse=True)
def toss(monkeypatch):
    fake = FakeToss()
    monkeypatch.setattr(payments, "http", httpx.Client(base_url="https://toss.test", transport=httpx.MockTransport(fake)))
    for name, value in (("credits", True), ("payments", True), ("toss_client_key", "test_gck_unit_0000"), ("toss_secret_key", SECRET_KEY)):
        monkeypatch.setattr(main.settings, name, value)
    store.ledger.clear(); store.orders.clear()
    yield fake
    app.dependency_overrides.pop(current_user, None)
    store.ledger.clear(); store.orders.clear()


def order():
    return client.post("/api/orders", json={"product_id": "credits_100"}).json()


def confirm(o, amount=1000):
    return client.post("/api/payments/confirm", json={"payment_key": PAYMENT_KEY, "order_id": o["order_id"], "amount": amount})


def status(o):
    return store.orders[o["order_id"]]["status"]


def purchases():
    return [(r["delta"], r["ref"]) for r in store.ledger if r["reason"] == "purchase"]


def test_two_confirms_at_the_same_time_add_credits_once(toss):
    """거의 동시에 온 두 요청이 모두 '대기'를 읽고 승인 API 까지 가도, 같은 멱등키를 쓰고 크레딧은 한 번만 쌓인다."""
    toss.barrier = threading.Barrier(2)
    o = order()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: confirm(o), range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert [key for key, _ in toss.confirms] == [o["order_id"]] * 2
    assert purchases() == [(100, f"order:{o['order_id']}")]


def test_ledger_rejects_a_second_purchase_for_the_same_order():
    """주문 상태 확인이 뚫려도, 같은 주문 참조로 원장에 두 번 쌓이지 않는다."""
    o = order()
    confirm(o)
    store.orders[o["order_id"]]["status"] = "pending"  # 상태 확인이 뚫린 상황을 만든다
    assert confirm(o).status_code == 200
    assert len(purchases()) == 1


@pytest.mark.parametrize("amount", [100, 10000, 0, -1000])
def test_changed_amount_never_reaches_toss(toss, amount):
    """주문과 다른 금액은 승인 API 를 부르지 않고 거절하고, 주문은 대기로 남는다."""
    o = order()
    assert 400 <= confirm(o, amount).status_code < 500
    assert toss.confirms == [] and status(o) == "pending" and purchases() == []


def test_other_user_cannot_confirm_and_owner_still_can(toss):
    """다른 사용자는 승인 API 까지 가지 못하고, 그 뒤에도 주인은 정상으로 결제한다."""
    o = order()
    app.dependency_overrides[current_user] = lambda: User("someone-else", anonymous=True)
    assert confirm(o).status_code == 404
    assert toss.confirms == [] and purchases() == []
    app.dependency_overrides.pop(current_user)
    assert confirm(o).status_code == 200
    assert store.ledger[-1]["user_id"] == store.orders[o["order_id"]]["user_id"] and len(purchases()) == 1


def test_rejected_payment_gives_no_credits(toss):
    """카드사나 은행이 거절하면 주문은 실패가 되고 크레딧은 쌓이지 않으며, 거절 문구가 화면에 간다."""
    toss.error = (403, {"code": "REJECT_ACCOUNT_PAYMENT", "message": "잔액부족으로 결제에 실패했습니다."})
    o = order()
    r = confirm(o)
    assert r.status_code == 400 and r.json()["message"] == "잔액부족으로 결제에 실패했습니다."
    assert status(o) == "failed" and purchases() == []


def test_database_error_after_approval_is_recovered_with_the_same_key(toss, monkeypatch):
    """승인은 됐는데 기록하다 오류가 나도, 다시 시도하면 같은 키로 첫 응답을 받아 한 번만 지급한다."""
    o = order()
    with monkeypatch.context() as broken:
        broken.setattr(store, "complete_order", lambda *a: (_ for _ in ()).throw(RuntimeError("db")))
        assert confirm(o).status_code == 500
    assert status(o) == "pending" and purchases() == []
    assert confirm(o).status_code == 200
    assert [key for key, _ in toss.confirms] == [o["order_id"]] * 2 and len(purchases()) == 1


def test_first_request_still_processing_is_not_a_failure(toss):
    """같은 키의 첫 요청이 처리 중(409)이면 주문을 실패로 바꾸지 않고, 다시 시도하면 지급한다."""
    toss.error = (409, {"code": "IDEMPOTENT_REQUEST_PROCESSING", "message": "이전 멱등 요청이 처리중입니다."})
    o = order()
    r = confirm(o)
    assert r.status_code == 502 and r.json()["retry"] is True and status(o) == "pending"
    toss.error = None
    assert confirm(o).status_code == 200 and len(purchases()) == 1


def test_confirm_call_is_logged_without_secrets(toss):
    """승인 API 를 부를 때 주문 번호와 멱등키가 로그에 남고, 시크릿 키와 paymentKey 와 사용자 ID 는 남지 않는다."""
    o = order()
    out = io.StringIO()
    with redirect_stdout(out):
        confirm(o)
    calls = [json.loads(line) for line in out.getvalue().splitlines() if "결제 승인 호출" in line]
    assert [(c["order_id"], c["idempotency_key"]) for c in calls] == [(o["order_id"], toss.confirms[0][0])]
    assert not any(secret in out.getvalue() for secret in (SECRET_KEY, PAYMENT_KEY, store.orders[o["order_id"]]["user_id"]))
