# tests/test_air_quality.py
import json

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_air_quality_question_picks_air_quality_tool():
    # 예시 E04: "오늘 미세먼지 어때?" → 미세먼지 도구(get_air_quality)를 고른다
    r = client.post("/api/chat", json={"message": "오늘 미세먼지 어때?"})
    assert r.status_code == 200
    events = [json.loads(line) for line in r.text.splitlines()]
    turn = next(e for e in events if e["type"] == "turn")
    assert [t["name"] for t in turn["tools"]] == ["get_air_quality"]
