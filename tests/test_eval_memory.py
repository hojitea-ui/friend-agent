"""기억 정리 평가 스크립트의 채점. 모델 오류가 통과로 잡히지 않는지 본다."""
import json
from collections import Counter

from scripts.eval_memory import ROOT, extract, grade

TALK = [{"role": "user", "content": "나 간호사야"}, {"role": "assistant", "content": "나는 대학원생이야"}]


class ScriptedLLM:
    can_reason = True

    def __init__(self, *results):
        self.results = list(results)

    def complete_json(self, system, user):
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return {"add": [{"kind": "fact", "text": t} for t in result], "update": [], "remove": []}


class Limited(Exception):
    status_code = 429


def test_grade():
    assert grade(["간호사"], ["대학원"], ["사용자는 간호사"]) == (True, "")
    assert grade([], ["대학원"], ["사용자는 대학원생"])[0] is False
    assert grade(["간호사"], [], [])[0] is False


def test_extract_uses_service_code():
    assert extract(TALK, ScriptedLLM(["사용자는 간호사"])) == {"texts": ["사용자는 간호사"]}


def test_model_error_is_not_an_empty_result():
    assert extract(TALK, ScriptedLLM(ValueError("x"))) == {"error": "ValueError"}


def test_rate_limit_is_retried():
    waits = []
    assert extract(TALK, ScriptedLLM(Limited(), ["사용자는 간호사"]), waits.append) == {"texts": ["사용자는 간호사"]}
    assert waits == [20]


def test_dataset_has_problem_and_normal_items():
    rows = [json.loads(line) for line in (ROOT / "data/eval/memory_extraction.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len({r["id"] for r in rows}) == len(rows)
    assert Counter(r.get("group", "normal") for r in rows) == {"normal": 23, "problem": 12}
    assert all(r["must_not_include"] for r in rows if r.get("group") == "problem")
