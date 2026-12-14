"""Langfuse 계측: 가리는 규칙, 키가 없을 때 꺼짐, 한 턴의 관찰 단위 이름.

실제 Langfuse 로는 보내지 않는다. 계측이 켜진 경우는 기록만 모으는 가짜 클라이언트로 확인한다.
"""
import json

from fastapi.testclient import TestClient

from app import tracing
from app.main import app

client = TestClient(app)


def test_mask_hides_phone_email_card_and_api_keys():
    text = ("전화 010-1234-5678, 01098765432, 메일 friend@example.com, 카드 1234-5678-9012-3456, "
            "키 AIzaSyA1234567890abcdefghijklmnop sk-proj-abcdefghijklmnop1234")
    masked = tracing.mask_text(text)
    for secret in ["010-1234-5678", "01098765432", "friend@example.com", "1234-5678-9012-3456",
                   "AIzaSyA1234567890abcdefghijklmnop", "sk-proj-abcdefghijklmnop1234"]:
        assert secret not in masked
    assert "[전화번호]" in masked and "[이메일]" in masked and "[카드 번호]" in masked and "[API 키]" in masked


def test_mask_keeps_dates_and_walks_nested_values():
    data = {"messages": [{"role": "user", "content": "2026-12-14 일정, 내 번호 010-1111-2222"}], "n": 3}
    masked = tracing.mask(data=data)
    assert masked["messages"][0]["content"] == "2026-12-14 일정, 내 번호 [전화번호]"
    assert masked["n"] == 3


def test_tracing_is_off_without_keys():
    assert not tracing.enabled()
    assert tracing.start_trace("chat-turn", "local-user") is tracing.OFF


class Recorder:
    """start_observation 으로 만든 관찰 단위를 이름 순서대로 모은다."""

    def __init__(self, log, name="(client)", as_type=None, **fields):
        self.log, self.name, self.as_type, self.fields, self.ended = log, name, as_type, dict(fields), False

    def start_observation(self, *, name, as_type="span", **fields):
        child = Recorder(self.log, name, as_type, **fields)
        self.log.append(child)
        return child

    def update(self, **fields):
        self.fields.update(fields)
        return self

    def end(self, **kwargs):
        self.ended = True
        return self

    def flush(self):
        pass


def test_chat_turn_records_steps_with_planned_names(monkeypatch):
    log = []
    monkeypatch.setattr(tracing, "_client", Recorder(log))
    r = client.post("/api/chat", json={"message": "오늘 좀 지쳤어"})
    assert r.status_code == 200 and any(json.loads(line)["type"] == "done" for line in r.text.splitlines())

    names = [(o.name, o.as_type) for o in log]
    assert names == [("chat-turn", "span"), ("safety", "span"), ("choose-tools", "generation"),
                     ("reply", "generation"), ("memory-update", "generation")]
    assert all(o.ended for o in log)
    choose = log[2].fields
    assert choose["model"] == "fake" and choose["usage_details"] == {"input": 0, "output": 0}
    assert choose["metadata"]["decided_by"] == "rule"
    assert "completion_start_time" in log[3].fields and log[3].fields["output"]
    # 모델 객체(키를 품은 클라이언트)는 어디에도 기록되지 않는다
    assert "LLM" not in repr([o.fields for o in log])


def test_session_id_is_user_and_korean_date():
    sid = tracing.session_id("user-1")
    assert sid.startswith("user-1-20") and len(sid) == len("user-1-") + 10


def test_every_observation_gets_user_session_version(monkeypatch):
    """스트리밍 응답에서도 모든 관찰 단위에 사용자, 세션, 버전, 환경이 붙는다(진짜 SDK, 전송 없이 메모리로 받음)."""
    from langfuse import Langfuse, is_langfuse_span
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exported = InMemorySpanExporter()
    fake_keys = {"public_key": "pk-lf-offline-test", "secret_key": "sk-lf-offline-test"}  # 어디에도 보내지 않는 시험용 값
    monkeypatch.setattr(tracing, "_client", Langfuse(**fake_keys, base_url="http://127.0.0.1:9", environment="test",
                                                     tracer_provider=TracerProvider(), span_exporter=exported,
                                                     should_export_span=is_langfuse_span, mask=tracing.mask))
    assert client.post("/api/chat", json={"message": "요즘 너무 죽고 싶어"}).status_code == 200
    assert client.post("/api/chat", json={"message": "오늘 좀 지쳤어"}).status_code == 200
    tracing._client.flush()

    spans = exported.get_finished_spans()
    assert {s.name for s in spans} >= {"chat-turn", "safety", "choose-tools", "reply", "memory-update"}
    for s in spans:
        assert s.attributes["user.id"] == "local-user"
        assert s.attributes["session.id"] == tracing.session_id("local-user")
        assert s.attributes["langfuse.environment"] == "test"
        assert "langfuse.version" in s.attributes
    assert any(list(s.attributes.get("langfuse.trace.tags", [])) == ["safety"] for s in spans)


def last_reply_id():
    r = client.post("/api/chat", json={"message": "오늘 좀 지쳤어"})
    return next(json.loads(line)["message_id"] for line in r.text.splitlines() if json.loads(line)["type"] == "done")


class ScoreRecorder(Recorder):
    def __init__(self, log):
        super().__init__(log)
        self.scores = []

    def create_score(self, **fields):
        self.scores.append(fields)


def test_feedback_and_report_become_scores_on_the_reply_trace(monkeypatch):
    rec = ScoreRecorder([])
    monkeypatch.setattr(tracing, "_client", rec)
    monkeypatch.setattr(Recorder, "trace_id", "trace-abc", raising=False)  # 관찰 단위의 트레이스 ID
    message_id = last_reply_id()

    assert client.post("/api/feedback", json={"message_id": message_id, "value": "down"}).status_code == 200
    assert client.post("/api/report", json={"message_id": message_id, "reason": "내 번호 010-1234-5678 이 나옴"}).status_code == 200
    feedback, report = rec.scores
    assert feedback == {"trace_id": "trace-abc", "name": "user-feedback", "value": 0, "data_type": "BOOLEAN", "comment": None}
    assert report["name"] == "report" and report["value"] == 1 and report["data_type"] == "BOOLEAN"
    assert "010-1234-5678" not in report["comment"] and "[전화번호]" in report["comment"]


def test_cannot_score_someone_elses_message():
    from app.main import store

    other = store.add_message("other-user", "assistant", "남의 답", {"trace_id": "trace-other"})
    assert client.post("/api/feedback", json={"message_id": other["id"], "value": "up"}).status_code == 404
    assert client.post("/api/report", json={"message_id": other["id"], "reason": ""}).status_code == 404
    assert client.post("/api/feedback", json={"message_id": 999999, "value": "up"}).status_code == 404


def test_feedback_without_langfuse_keys_still_ok():
    assert not tracing.enabled()
    message_id = last_reply_id()
    assert client.post("/api/feedback", json={"message_id": message_id, "value": "up"}).json() == {"ok": True}
    assert client.post("/api/feedback", json={"message_id": message_id, "value": "maybe"}).status_code == 422
