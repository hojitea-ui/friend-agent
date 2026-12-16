"""크레딧 결제: 서버가 주문과 대조한 뒤에만 승인하고, 승인이 확인된 뒤에만 한 번 크레딧을 준다.

토스페이먼츠는 부르지 않는다. 가짜 응답(FakeToss)으로 승인, 거절, 응답 없음을 흉내 낸다.
"""
import base64
import io
import json
import logging
from contextlib import redirect_stdout

import httpx
import pytest
from fastapi.testclient import TestClient

from app import credits, main, payments
from app.auth import User
from app.config import load_toss
from app.main import app, current_user, store
from app.store.supabase_store import SupabaseStore

client = TestClient(app)
UID = "local-user"
CLIENT_KEY, SECRET_KEY = "test_gck_unit_0000", "test_gsk_unit_0000"  # 테스트에서만 쓰는 지어낸 키
PAYMENT_KEY = "unit-payment-key-0001"


class FakeToss:
    """승인 API 와 조회 API. mode: approve, reject, timeout(승인은 됐지만 응답이 안 옴), down, already, key_error"""

    def __init__(self):
        self.mode, self.confirms, self.paid = "approve", [], {}

    def payment(self, order_id, amount):
        return {"status": "DONE", "orderId": order_id, "totalAmount": amount, "paymentKey": PAYMENT_KEY,
                "approvedAt": "2026-12-16T21:00:00+09:00"}

    def __call__(self, request):
        assert request.headers["authorization"] == "Basic " + base64.b64encode(f"{SECRET_KEY}:".encode()).decode()
        if request.method == "GET":
            found = self.paid.get(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={"code": "NOT_FOUND_PAYMENT"})
        body = json.loads(request.content)
        assert request.headers["idempotency-key"] == body["orderId"]
        self.confirms.append(body)
        if self.mode == "reject":
            return httpx.Response(403, json={"code": "REJECT_ACCOUNT_PAYMENT", "message": "잔액부족으로 결제에 실패했습니다."})
        if self.mode == "key_error":
            return httpx.Response(401, json={"code": "UNAUTHORIZED_KEY", "message": "인증되지 않은 시크릿 키입니다."})
        if self.mode == "down":
            return httpx.Response(500, json={"code": "FAILED_INTERNAL_SYSTEM_PROCESSING"})
        paid = self.paid[body["paymentKey"]] = self.payment(body["orderId"], body["amount"])
        if self.mode == "timeout":
            raise httpx.ReadTimeout("slow")
        if self.mode == "already":
            return httpx.Response(400, json={"code": "ALREADY_PROCESSED_PAYMENT", "message": "이미 처리된 결제 입니다."})
        return httpx.Response(200, json=paid)


@pytest.fixture(autouse=True)
def toss(monkeypatch):
    fake = FakeToss()
    monkeypatch.setattr(payments, "http", httpx.Client(base_url="https://toss.test", transport=httpx.MockTransport(fake)))
    for name, value in (("credits", True), ("payments", True), ("toss_client_key", CLIENT_KEY), ("toss_secret_key", SECRET_KEY)):
        monkeypatch.setattr(main.settings, name, value)
    store.ledger.clear(); store.orders.clear()
    yield fake
    app.dependency_overrides.pop(current_user, None)
    store.ledger.clear(); store.orders.clear()


def order(product="credits_100"):
    r = client.post("/api/orders", json={"product_id": product})
    assert r.status_code == 200
    return r.json()


def confirm(o, amount=None):
    return client.post("/api/payments/confirm", json={"payment_key": PAYMENT_KEY, "order_id": o["order_id"],
                                                      "amount": o["amount"] if amount is None else amount})


def status(o):
    return store.orders[o["order_id"]]["status"]


def purchases():
    return [(r["delta"], r["ref"]) for r in store.ledger if r["reason"] == "purchase"]


def test_products_come_from_server_catalog():
    body = client.get("/api/products").json()
    assert [(p["id"], p["amount"], p["credits"]) for p in body["products"]] == [
        ("credits_100", 1000, 100), ("credits_550", 5000, 550), ("credits_1200", 10000, 1200)]
    assert body["chat_cost"] == credits.CHAT_COST


def test_order_ignores_amount_from_the_screen():
    r = client.post("/api/orders", json={"product_id": "credits_1200", "amount": 100, "credits": 99999})
    saved = store.orders[r.json()["order_id"]]
    assert (saved["amount"], saved["credits"], saved["status"]) == (10000, 1200, "pending")
    assert client.post("/api/orders", json={"product_id": "free"}).status_code == 400


def test_order_ids_are_random_and_fit_toss_rules():
    ids = {order()["order_id"] for _ in range(50)}
    assert len(ids) == 50
    assert all(6 <= len(i) <= 64 and i.replace("-", "").replace("_", "").isalnum() for i in ids)


def test_approved_payment_gives_credits_once():
    o = order()
    r = confirm(o)
    assert r.status_code == 200 and r.json()["credits"] == 100
    assert status(o) == "done" and store.orders[o["order_id"]]["approved_at"].tzinfo is not None
    assert purchases() == [(100, f"order:{o['order_id']}")]


def test_repeated_confirm_does_not_call_toss_or_add_credits_again(toss):
    o = order()
    first, second = confirm(o), confirm(o)
    assert first.json()["balance"] == second.json()["balance"]
    assert len(toss.confirms) == 1 and len(purchases()) == 1


def test_tampered_amount_is_rejected_before_calling_toss(toss):
    o = order()
    r = confirm(o, amount=100)
    assert r.status_code == 400 and r.json()["error"] == "amount_mismatch"
    assert toss.confirms == [] and status(o) == "pending" and purchases() == []


def test_other_users_order_is_not_found(toss):
    o = order()
    app.dependency_overrides[current_user] = lambda: User("someone-else", anonymous=True)
    assert confirm(o).status_code == 404
    assert client.post(f"/api/orders/{o['order_id']}/fail").status_code == 404
    assert toss.confirms == [] and status(o) == "pending"


def test_rejected_payment_fails_the_order(toss):
    toss.mode = "reject"
    o = order()
    r = confirm(o)
    assert r.status_code == 400 and "잔액부족" in r.json()["message"]
    assert status(o) == "failed" and purchases() == []
    toss.mode = "approve"
    assert confirm(o).status_code == 409 and len(toss.confirms) == 1


@pytest.mark.parametrize("mode", ["timeout", "already"])
def test_approved_without_clear_answer_is_found_by_lookup(toss, mode):
    toss.mode = mode
    o = order()
    assert confirm(o).status_code == 200
    assert status(o) == "done" and len(purchases()) == 1


@pytest.mark.parametrize("mode", ["down", "key_error"])
def test_unknown_result_keeps_order_pending_and_can_retry(toss, mode):
    toss.mode = mode
    o = order()
    r = confirm(o)
    assert r.status_code == 502 and r.json()["retry"] is True
    assert status(o) == "pending" and purchases() == []
    toss.mode = "approve"
    assert confirm(o).status_code == 200 and len(purchases()) == 1


def test_lookup_for_another_order_is_not_accepted(toss):
    toss.mode = "down"
    o = order()
    for found in (toss.payment("order_other", 1000), toss.payment(o["order_id"], 100)):  # 다른 주문, 다른 금액
        toss.paid[PAYMENT_KEY] = found
        assert confirm(o).status_code == 502 and purchases() == []


def test_approved_payment_with_instant_discount_gets_credits(toss, monkeypatch):
    monkeypatch.setattr(toss, "payment", lambda order_id, amount: {**FakeToss().payment(order_id, amount), "totalAmount": 970})
    o = order()
    assert confirm(o).status_code == 200 and purchases() == [(100, f"order:{o['order_id']}")]


def test_fail_page_changes_only_pending_orders():
    a, b = order(), order()
    confirm(a)
    assert client.post(f"/api/orders/{a['order_id']}/fail").json() == {"status": "done"}
    assert client.post(f"/api/orders/{b['order_id']}/fail").json() == {"status": "failed"}


def test_deleting_my_data_keeps_orders_and_credits():
    o = order()
    confirm(o)
    client.delete("/api/data")
    assert status(o) == "done" and len(purchases()) == 1


def test_keys_do_not_leak_to_screen_or_logs():
    out = io.StringIO()
    with redirect_stdout(out):
        confirm(order())
    assert PAYMENT_KEY not in out.getvalue() and SECRET_KEY not in out.getvalue()
    config = client.get("/api/config").text
    assert CLIENT_KEY in config and SECRET_KEY not in config
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1", "GET", f"/pay/success?paymentKey={PAYMENT_KEY}&amount=1000", "1.1", 200), None)
    assert payments.HidePaymentQuery().filter(record) and PAYMENT_KEY not in record.getMessage()


def test_empty_balance_message_mentions_payment():
    main.settings.byok = True
    try:
        assert "충전하거나" in credits.empty_message(True, True)
    finally:
        main.settings.byok = False


def test_payments_off_hides_everything(monkeypatch):
    monkeypatch.setattr(main.settings, "payments", False)
    assert client.get("/api/products").status_code == 404
    assert client.post("/api/orders", json={"product_id": "credits_100"}).status_code == 404
    assert client.get("/pay/success").status_code == 404


def test_toss_keys_must_match_kind_and_environment(monkeypatch):
    def keys(c, s, env="staging", on=True):
        monkeypatch.setenv("TOSS_CLIENT_KEY", c)
        monkeypatch.setenv("TOSS_SECRET_KEY", s)
        with redirect_stdout(io.StringIO()):
            return load_toss(on, env)
    assert keys(CLIENT_KEY, SECRET_KEY) == (CLIENT_KEY, SECRET_KEY)
    assert keys(SECRET_KEY, CLIENT_KEY) == ("", "")  # 바꿔 넣으면 시크릿 키가 화면으로 나간다
    assert keys(CLIENT_KEY, "live_gsk_unit") == ("", "")
    assert keys(CLIENT_KEY, SECRET_KEY, env="production") == ("", "")
    assert keys("live_gck_unit", "live_gsk_unit", env="production") == ("live_gck_unit", "live_gsk_unit")
    assert keys(CLIENT_KEY, SECRET_KEY, on=False) == ("", "")


def test_supabase_store_always_filters_by_user():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/rpc/complete_order"):
            return httpx.Response(200, content=b"130")
        return httpx.Response(200, json=[])

    s = SupabaseStore("https://example.test", "test-secret")
    s.http = httpx.Client(base_url="https://example.test/rest/v1", transport=httpx.MockTransport(handler))
    assert s.get_order("u1", "o1") is None
    s.fail_order("u1", "o1")
    assert all("user_id=eq.u1" in str(r.url) for r in seen) and "status=eq.pending" in str(seen[1].url)
    from datetime import datetime, timezone
    assert s.complete_order("u1", "o1", "pk", datetime(2026, 12, 16, tzinfo=timezone.utc)) == 130
    assert json.loads(seen[2].content)["p_user_id"] == "u1"
