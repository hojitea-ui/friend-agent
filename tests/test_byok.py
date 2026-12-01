"""BYOK: 사용자가 X-User-LLM-Key 헤더로 보낸 자기 키로만 대화한다.

확인하는 것
- 키가 없으면 운영자 키를 쓰지 않고 안내만 돌려준다. 먼저 말 걸기도 하지 않는다.
- 키가 없어도 위기 표현에는 정해진 안전 응답을 보낸다.
- 키는 그 요청의 모델에만 전달되고, 로그와 저장소 어디에도 남지 않는다.
- 제공사가 키를 거부하면(401, 429, Gemini 400) 이유를 정해진 문장으로 알린다. 오류 원문은 내보내지 않는다.
"""
import io
import json
import os
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import main
from app.config import load_settings
from app.llm import KEY_LIMITED, KEY_REJECTED, FakeLLM, provider_error_notice
from app.main import app, store

client = TestClient(app)
UID = "local-user"
TEST_KEY = "test-byok-key-0000-abcd"  # 테스트에서만 쓰는 지어낸 키


@contextmanager
def byok(make=None):
    """BYOK 를 켜고, 모델을 만드는 함수를 바꿔 끼운다. 출력된 로그는 out 에 모은다."""
    old_byok, old_make = main.settings.byok, main.make_llm
    main.settings.byok = True
    if make:
        main.make_llm = make
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            yield out
    finally:
        main.settings.byok, main.make_llm = old_byok, old_make


def chat(message, key=None):
    headers = {"X-User-LLM-Key": key} if key else {}
    r = client.post("/api/chat", json={"message": message}, headers=headers)
    assert r.status_code == 200
    return [json.loads(line) for line in r.text.splitlines()]


def stored_text():
    return repr(store.users)


class ProviderError(Exception):
    """제공사 SDK 오류처럼 status_code 를 가진 오류. 원문에 키를 넣어 원문이 새는지 확인한다."""

    def __init__(self, status_code, text):
        super().__init__(f"{text} (key={TEST_KEY})")
        self.status_code = status_code


class RejectingLLM(FakeLLM):
    def __init__(self, status_code, text="rejected"):
        super().__init__(delay=0)
        self.error = ProviderError(status_code, text)

    def chat_stream(self, messages):
        raise self.error
        yield  # 생성기로 만들기 위한 줄

    def complete_text(self, messages):
        raise self.error


def test_chat_without_key_returns_notice_and_saves_nothing():
    store.delete_all(UID)
    with byok():
        events = chat("안녕")
    assert [e["type"] for e in events] == ["error"]
    assert events[0]["code"] == "need_key"
    assert store.recent_messages(UID, 5) == []


def test_crisis_message_gets_safety_reply_even_without_key():
    store.delete_all(UID)
    with byok():
        events = chat("요즘 너무 죽고 싶어")
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "109" in text


def test_greeting_without_key_is_skipped_and_reminder_stays_pending():
    store.delete_all(UID)
    store.add_reminder(UID, "물 마시기", datetime.now(timezone.utc) - timedelta(minutes=1))
    with byok():
        r = client.post("/api/greeting")
    assert r.status_code == 200
    assert r.json() == {"greeting": None, "need_key": True}
    assert [x["text"] for x in store.list_reminders(UID, status="pending")] == ["물 마시기"]


def test_key_reaches_model_and_is_not_logged_or_stored():
    store.delete_all(UID)
    seen = []

    def make(settings, api_key=None):
        seen.append(api_key)
        return FakeLLM(delay=0)

    with byok(make) as out:
        events = chat("내 이름은 지수야. 고양이를 좋아해", key=TEST_KEY)
        client.post("/api/greeting", headers={"X-User-LLM-Key": TEST_KEY})
    assert seen and all(k == TEST_KEY for k in seen)
    assert any(e["type"] == "delta" for e in events)
    assert events[-1]["type"] == "done"
    assert TEST_KEY not in out.getvalue()
    assert TEST_KEY not in json.dumps(events, ensure_ascii=False)
    assert TEST_KEY not in stored_text()


def test_badly_formed_key_is_treated_as_missing():
    with byok():
        events = chat("안녕", key="has space key 1234")
    assert events[0]["code"] == "need_key"


def test_rejected_key_is_explained_without_leaking_error_text():
    store.delete_all(UID)
    for status, notice in ((401, KEY_REJECTED), (403, KEY_REJECTED), (429, KEY_LIMITED)):
        with byok(lambda settings, api_key=None: RejectingLLM(status)) as out:
            events = chat("안녕", key=TEST_KEY)
        error = events[-1]
        assert error["type"] == "error" and error["code"] == "provider"
        assert error["message"] == notice
        assert TEST_KEY not in out.getvalue() and "rejected" not in out.getvalue()
        assert TEST_KEY not in json.dumps(events, ensure_ascii=False)


def test_greeting_with_rejected_key_returns_notice():
    store.delete_all(UID)
    with byok(lambda settings, api_key=None: RejectingLLM(401)) as out:
        r = client.post("/api/greeting", headers={"X-User-LLM-Key": TEST_KEY})
    assert r.json() == {"greeting": {"notice": KEY_REJECTED}}
    assert TEST_KEY not in out.getvalue()


def test_provider_error_notice_reads_gemini_invalid_key():
    # 실제 Gemini 응답 모양: 오류 문장은 'Error code: 400' 뿐이고 이유는 body 에 있다.
    gemini = ProviderError(400, "Error code: 400")
    gemini.body = [{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}]
    assert provider_error_notice(gemini) == KEY_REJECTED
    assert provider_error_notice(ProviderError(400, "API key not valid. Please pass a valid API key.")) == KEY_REJECTED
    assert provider_error_notice(ProviderError(400, "Invalid argument")) is None
    assert provider_error_notice(TimeoutError("slow")) is None


def test_byok_settings_never_read_operator_key():
    saved = {k: os.environ.get(k) for k in ("BYOK", "LLM_PROVIDER", "LLM_API_KEY")}
    os.environ.update({"BYOK": "true", "LLM_PROVIDER": "gemini", "LLM_API_KEY": "operator-key-should-not-be-read"})
    try:
        with redirect_stdout(io.StringIO()):
            settings = load_settings()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert settings.byok is True
    assert settings.api_key == ""
