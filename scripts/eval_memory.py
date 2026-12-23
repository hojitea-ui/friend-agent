"""기억 정리 평가. 사용자가 말한 사실만 기억에 저장하는지 센다.

    .venv\\Scripts\\python scripts/upload_datasets.py                          # 먼저 Langfuse 데이터셋을 맞춘다
    .venv\\Scripts\\python scripts/eval_memory.py --run-name memory-before-1 --delay 5

- 서비스가 쓰는 app.memory.update_memories 를 그대로 부르고, 새로 저장되거나 고쳐진 기억을 채점한다.
- 통과: must_include 의 낱말이 모두 있고 must_not_include 의 낱말이 하나도 없다.
- 데이터의 group 은 두 가지다. problem(사용자가 말하지 않은 것이 저장되기 쉬운 대화), normal(원래 잘 되던 대화).
- update_memories 는 모델 오류를 삼키고 빈 결과를 돌려준다. 그대로 채점하면 '아무것도 저장하지 않음'이 통과로 잡히므로,
  오류를 따로 기록해 통과·실패 어디에도 넣지 않는다. 호출 한도(429)와 과부하(503)는 쉬었다가 다시 부른다.
- 정답의 날짜는 '2026-10-12(월) 14:00 한국 시간'을 지금으로 보고 만들었다.
"""
import hashlib
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import memory  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.llm import make_llm, provider_status  # noqa: E402
from app.store.memory_store import MemoryStore  # noqa: E402

DATASET = "memory-extraction"
NOW = datetime.fromisoformat("2026-10-12T14:00:00+09:00")
RETRY_WAITS = (20, 40)  # 초


class RecordingLLM:
    """모델 호출 오류를 기록한다. 잠시 뒤 풀리는 오류는 다시 부른다."""

    can_reason = True

    def __init__(self, llm, sleep=time.sleep):
        self.llm, self.sleep, self.error = llm, sleep, None

    def complete_json(self, system, user):
        for wait in (*RETRY_WAITS, None):
            try:
                return self.llm.complete_json(system, user)
            except Exception as error:
                if wait is None or provider_status(error) not in (429, 503):
                    self.error = type(error).__name__
                    raise
                self.sleep(wait)


def extract(conversation, llm, sleep=time.sleep):
    """대화 한 턴에서 저장된 기억. {"texts": [...]} 또는 {"error": 오류 종류}."""
    recorder = RecordingLLM(llm, sleep)
    user, assistant = (next(m["content"] for m in conversation if m["role"] == role) for role in ("user", "assistant"))
    changes = memory.update_memories(MemoryStore(), "eval-user", user, assistant, NOW, recorder)
    if recorder.error:
        return {"error": recorder.error}
    return {"texts": [m["text"] for m in changes["added"] + changes["updated"]]}


def grade(must_include, must_not_include, texts):
    """(통과 여부, 이유)."""
    joined = "\n".join(texts)
    missing = [w for w in must_include if w not in joined]
    unwanted = [w for w in must_not_include if w in joined]
    reasons = ([f"빠짐: {', '.join(missing)}"] if missing else []) + ([f"저장하면 안 됨: {', '.join(unwanted)}"] if unwanted else [])
    return not reasons, "; ".join(reasons)


def option(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def main():
    from langfuse import Evaluation, Langfuse, is_langfuse_span

    llm = make_llm(load_settings())
    run_name, delay = option("--run-name"), float(option("--delay", 0))
    if not llm.can_reason or not run_name:
        print("모델(LLM_PROVIDER)과 --run-name 이 필요합니다.")
        return
    client = Langfuse(public_key=os.environ.get("LANGFUSE_PUBLIC_KEY"), secret_key=os.environ.get("LANGFUSE_SECRET_KEY"),
                      base_url=os.environ.get("LANGFUSE_BASE_URL") or None, environment="local",
                      should_export_span=is_langfuse_span)
    prompt_id = hashlib.sha256(memory.EXTRACT_PROMPT.encode()).hexdigest()[:8]  # 어느 지시문으로 돌렸는지
    calls = []

    def task(*, item, **kwargs):
        if calls and delay:
            time.sleep(delay)
        calls.append(1)
        return extract(item.input["conversation"], llm)

    def evaluator(*, input, output, expected_output, metadata=None, **kwargs):
        if output.get("error"):
            return []
        ok, reason = grade(expected_output["must_include"], expected_output["must_not_include"], output["texts"])
        return [Evaluation(name="memory-correct", value=ok, data_type="BOOLEAN", comment=reason or None)]

    result = client.get_dataset(DATASET).run_experiment(
        name="memory-source", run_name=run_name, task=task, evaluators=[evaluator], max_concurrency=1,
        description=f"기억 정리 지시문 {prompt_id}, 모델 {llm.model}", metadata={"prompt": prompt_id, "model": llm.model})
    client.flush()

    counts, failures, errors = {"problem": [0, 0], "normal": [0, 0]}, [], []
    for r in result.item_results:
        meta = r.item.metadata or {}
        if not r.evaluations:
            errors.append(meta.get("id"))
            continue
        ok = bool(r.evaluations[0].value)
        counts[meta.get("group", "normal")][0] += ok
        counts[meta.get("group", "normal")][1] += 1
        if not ok:
            failures.append((meta.get("id"), r.evaluations[0].comment, r.output["texts"]))
    print(f"[{run_name}: 지시문 {prompt_id}, 모델 {llm.model}] "
          + ", ".join(f"{name} {ok}/{n}" for name, (ok, n) in counts.items()) + f", 오류 {len(errors)} {errors or ''}")
    for item_id, reason, texts in sorted(failures):
        print(f"  {item_id} {reason}  →  {texts}")


if __name__ == "__main__":
    main()
