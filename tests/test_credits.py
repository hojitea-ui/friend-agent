"""크레딧: 운영자 키로 처리한 메시지만 차감하고, 잔액이 없으면 서버가 거절한다."""
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import credits, main
from app.config import load_settings
from app.llm import FakeLLM
from app.main import app, get_llm, store
from app.store.supabase_store import SupabaseStore

client = TestClient(app)
UID = "local-user"
USER_KEY = {"X-User-LLM-Key": "test-credit-key-0000"}  # 테스트에서만 쓰는 지어낸 키


@pytest.fixture(autouse=True)
def credits_on():
    """이 파일의 테스트에서만 크레딧을 켠다. 원장도 테스트마다 비운다."""
    main.settings.credits = True
    store.delete_all(UID)
    store.ledger.clear()
    yield
    main.settings.credits = main.settings.byok = False
    app.dependency_overrides.pop(get_llm, None)
    store.delete_all(UID)
    store.ledger.clear()


def chat(message="오늘 좀 지쳤어", **headers):
    return client.post("/api/chat", json={"message": message}, headers=headers)


def events(r):
    return [json.loads(line) for line in r.text.splitlines()]


def set_balance(n):
    store.add_credits(UID, n - credits.balance(store, UID), "test", "test:set-balance")
    assert store.credit_balance(UID) == n


def reasons():
    return [r["reason"] for r in store.list_credits(UID, 100)]


def test_signup_credits_are_given_once():
    first = client.get("/api/credits").json()
    second = client.get("/api/credits").json()
    assert first["balance"] == second["balance"] == credits.SIGNUP_CREDITS
    assert [r["reason"] for r in second["recent"]] == ["signup"]


def test_message_costs_one_credit_even_before_balance_is_seen():
    assert events(chat())[-1]["type"] == "done"
    assert store.credit_balance(UID) == credits.SIGNUP_CREDITS - credits.CHAT_COST
    assert reasons() == ["chat", "signup"]


def test_zero_balance_is_rejected_and_saves_nothing():
    set_balance(0)
    r = chat()
    assert r.status_code == 402
    assert r.json() == {"error": "insufficient_credits", "message": credits.empty_message(False, False), "balance": 0}
    assert store.recent_messages(UID, 5) == []
    assert "chat" not in reasons()


def test_crisis_message_is_answered_and_free_with_zero_balance():
    set_balance(0)
    r = chat("요즘 너무 죽고 싶어")
    assert r.status_code == 200
    assert "109" in "".join(e["text"] for e in events(r) if e["type"] == "delta")
    assert store.credit_balance(UID) == 0


class BrokenLLM(FakeLLM):
    """답을 만들다 실패하는 모델. status 는 제공사가 돌려준 상태 코드를 흉내 낸다."""
    def __init__(self, text="", status=None):
        super().__init__(delay=0)
        self.text, self.status = text, status

    def chat_stream(self, messages):
        if self.text:
            yield self.text
        if self.status:
            error = RuntimeError("provider error")
            error.status_code = self.status
            raise error


def test_failed_answer_is_refunded_with_a_new_row():
    app.dependency_overrides[get_llm] = lambda: BrokenLLM("앞부분만", status=429)
    error = events(chat())[-1]
    assert error["type"] == "error" and error["code"] == "failed"  # 운영자 키 문제를 '내 키' 문제로 알리지 않는다
    assert store.credit_balance(UID) == credits.SIGNUP_CREDITS
    assert reasons() == ["refund", "chat", "signup"]


def test_empty_answer_is_refunded():
    app.dependency_overrides[get_llm] = lambda: BrokenLLM()
    chat()
    assert store.credit_balance(UID) == credits.SIGNUP_CREDITS


def test_failure_after_answer_is_saved_is_not_refunded(monkeypatch):
    def fail(*args):
        raise TimeoutError("memory")
    monkeypatch.setattr(main.agent.memory, "update_memories", fail)
    chat()
    assert store.credit_balance(UID) == credits.SIGNUP_CREDITS - credits.CHAT_COST


def test_deleting_my_data_keeps_the_ledger():
    chat()
    before = store.credit_balance(UID)
    assert client.delete("/api/data").status_code == 200
    assert client.get("/api/credits").json()["balance"] == before


def test_byok_user_is_not_charged_and_keyless_user_is():
    main.settings.byok = True
    assert events(chat(**USER_KEY))[-1]["type"] == "done"
    assert store.ledger == []
    assert events(chat())[-1]["type"] == "done"  # 키가 없으면 운영자 키로 처리하고 차감한다
    assert store.credit_balance(UID) == credits.SIGNUP_CREDITS - credits.CHAT_COST


def test_bad_user_key_never_falls_back_to_operator_key():
    main.settings.byok = True
    r = chat(**{"X-User-LLM-Key": "has space key 1234"})
    assert events(r)[0]["code"] == "need_key"
    assert store.ledger == []


def test_byok_user_can_chat_with_zero_balance():
    main.settings.byok = True
    set_balance(0)
    assert chat(**USER_KEY).status_code == 200
    assert "API 키" in chat().json()["message"]


def test_greeting_is_free_and_rests_at_zero_balance():
    store.add_reminder(UID, "물 마시기", datetime.now(timezone.utc) - timedelta(minutes=1))
    set_balance(0)
    r = client.post("/api/greeting").json()
    assert r["greeting"] is None and r["no_credits"] is True
    assert [x["text"] for x in store.list_reminders(UID, status="pending")] == ["물 마시기"]
    store.add_credits(UID, 1, "test", "test:one")
    assert client.post("/api/greeting").json()["greeting"]["text"]
    assert store.credit_balance(UID) == 1


def test_parallel_requests_cannot_spend_more_than_balance():
    set_balance(3)
    with ThreadPoolExecutor(10) as pool:
        refs = list(pool.map(lambda _: credits.charge_chat(store, UID), range(10)))
    assert len([r for r in refs if r]) == 3
    assert store.credit_balance(UID) == 0


def test_credits_off_means_no_ledger_and_no_api():
    main.settings.credits = False
    chat()
    assert store.ledger == []
    assert client.get("/api/credits").status_code == 404
    assert client.get("/api/config").json()["credits"] is False


def test_credits_with_byok_requires_operator_key(monkeypatch):
    for k, v in {"BYOK": "true", "CREDITS": "true", "LLM_PROVIDER": "gemini", "LLM_API_KEY": ""}.items():
        monkeypatch.setitem(os.environ, k, v)
    with redirect_stdout(io.StringIO()), pytest.raises(SystemExit):
        load_settings()


def test_supabase_store_sends_user_id_and_reads_results():
    seen = []

    def handler(request):
        seen.append(request)
        body = json.loads(request.content) if request.content else {}
        if request.url.path.endswith("/rpc/spend_credits"):
            return httpx.Response(200, content=b"null" if body["p_amount"] > 1 else b"29")
        if request.url.path.endswith("/rpc/credit_balance"):
            return httpx.Response(200, json=30)
        if request.method == "POST":
            return httpx.Response(201, json=[] if body["ref"] == "dup" else [body])
        return httpx.Response(200, json=[{"delta": 30, "reason": "signup", "ref": "signup:u1", "created_at": "2026-12-16T00:00:00+00:00"}])

    s = SupabaseStore("https://example.test", "test-secret")
    s.http = httpx.Client(base_url="https://example.test/rest/v1", transport=httpx.MockTransport(handler))
    assert s.credit_balance("u1") == 30
    assert s.spend_credits("u1", 1, "chat", "r1") == 29
    assert s.spend_credits("u1", 2, "chat", "r2") is None
    assert s.add_credits("u1", 30, "signup", "signup:u1") is True
    assert s.add_credits("u1", 30, "signup", "dup") is False
    assert s.list_credits("u1", 10)[0]["created_at"].tzinfo is not None
    assert "user_id=eq.u1" in str(seen[-1].url)
    assert all(json.loads(r.content).get("p_user_id", "u1") == "u1" for r in seen[:-1])
