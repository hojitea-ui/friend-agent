"""도구 선택 평가. data/eval/tool_selection.jsonl 의 메시지마다 고른 도구와 핵심 인자가 정답과 맞는지 센다.

실행:
  python scripts/eval_tools.py            # .env 의 LLM 으로 모델 선택기를 평가 (호출 40번, 비용 발생)
  python scripts/eval_tools.py --rule     # 키워드 규칙 선택기를 평가 (비용 없음)
  python scripts/eval_tools.py --delay 4  # 호출 사이 4초 쉼 (모델 제공사의 분당 호출 한도에 걸릴 때)
  python scripts/eval_tools.py --label staging --run-name router-v2-1 --delay 4
      # Langfuse 프롬프트 router 의 staging 라벨 버전으로, Langfuse 데이터셋 tool-selection 실험(run_experiment)을 한다.
      # 실행 결과와 항목별 판정(tool-choice, tool-args)이 Langfuse > Datasets > tool-selection > Runs 에 남는다.

정답의 날짜와 시각은 '2026-10-12(월) 14:00 한국 시간'을 지금으로 보고 만들었다. 평가도 그 시각을 지금으로 쓴다.
"""
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_settings  # noqa: E402
from app.llm import make_llm  # noqa: E402
from app.router import ROUTER_PROMPT_NAME, model_choose, rule_choose  # noqa: E402

NOW = datetime.fromisoformat("2026-10-12T14:00:00+09:00")
LOCATION = "서울"


def args_match(expected, actual):
    """정답에 적힌 인자만 비교한다. due_at 은 분 단위까지 같은 시각이면 맞다."""
    wrong = []
    for key, want in expected.items():
        got = actual.get(key)
        if key == "due_at":
            try:
                same = datetime.fromisoformat(str(got)).replace(tzinfo=None, second=0) == datetime.fromisoformat(want)
            except ValueError:
                same = False
        elif key == "next_holiday":   # 조회 기간(from~to)에 다음 공휴일이 들어가는가. 비우면 도구가 오늘부터 1년을 본다
            try:
                start = date.fromisoformat(str(actual.get("from") or NOW.date().isoformat()))
                end = date.fromisoformat(str(actual.get("to") or (NOW.date() + timedelta(days=365)).isoformat()))
                same = start <= date.fromisoformat(want) <= end
            except ValueError:
                same = False
            got = f"{actual.get('from')}~{actual.get('to')}"
        elif key in ("from", "to"):
            same = str(got or "")[:7] == want[:7]   # 월까지만 비교
        elif key == "day":   # 정답은 '오늘로부터 며칠 뒤', 결과는 date(YYYY-MM-DD)
            try:
                same = (datetime.fromisoformat(str(actual.get("date"))).date() - NOW.date()).days == want
            except ValueError:
                same = False
            got = actual.get("date")
        else:
            same = want in str(got or "")
        if not same:
            wrong.append(f"{key}: 정답 {want}, 결과 {got}")
    return wrong


def grade(expected_tools, optional_tools, expected_args, tools):
    """고른 도구가 정답 범위인지, 정답에 적힌 인자가 맞는지. (고른 도구, 도구 정답 여부, 틀린 인자 목록)"""
    picked = {t["name"] for t in tools}
    required, optional = set(expected_tools), set(optional_tools)
    tools_right = required <= picked <= required | optional
    wrong = []
    if tools_right:
        got = {t["name"]: t["args"] for t in tools}
        for name, expected in expected_args.items():
            wrong += args_match(expected, got.get(name, {}))
    return sorted(picked), tools_right, wrong


def option(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def run_with_label(llm, label, run_name, delay):
    """Langfuse 의 router 프롬프트(label)로 tool-selection 데이터셋 실험을 돌린다. 채점은 이 파일의 코드 채점 그대로다.

    근거: Langfuse.get_prompt, DatasetClient.run_experiment, Evaluation (langfuse 5.3.0)
    https://langfuse.com/docs/evaluation/experiments/experiments-via-sdk
    """
    import os

    from langfuse import Evaluation, Langfuse, is_langfuse_span

    client = Langfuse(public_key=os.environ.get("LANGFUSE_PUBLIC_KEY"), secret_key=os.environ.get("LANGFUSE_SECRET_KEY"),
                      base_url=os.environ.get("LANGFUSE_BASE_URL") or None, environment="local",
                      should_export_span=is_langfuse_span)
    prompt = client.get_prompt(ROUTER_PROMPT_NAME, label=label, type="text")   # 실험은 코드 기본값으로 대신하지 않는다
    dataset = client.get_dataset("tool-selection")
    run_name = run_name or f"router-v{prompt.version}"
    calls = []

    def task(*, item, **kwargs):
        if calls and delay:
            time.sleep(delay)
        calls.append(1)
        try:
            choice = model_choose(item.input["message"], item.input["history"], NOW, LOCATION, llm, prompt)
        except Exception as error:   # 호출 한도 같은 오류는 그 항목만 실패로 남기고 다음 항목으로 간다
            return {"error": type(error).__name__}
        return {"tools": choice.tools, "confidence": choice.confidence, "reason": choice.reason}

    def evaluator(*, input, output, expected_output, metadata=None, **kwargs):
        if output.get("error"):
            comment = f"모델 호출 실패: {output['error']}"
            return [Evaluation(name="tool-choice", value=False, data_type="BOOLEAN", comment=comment),
                    Evaluation(name="tool-args", value=False, data_type="BOOLEAN", comment=comment)]
        picked, tools_right, wrong = grade(expected_output["tools"], expected_output["optional_tools"],
                                           expected_output["args"], output["tools"])
        detail = "; ".join(wrong) if wrong else f"정답 {expected_output['tools'] or '도구 없음'}, 결과 {picked or '도구 없음'}"
        return [Evaluation(name="tool-choice", value=tools_right, data_type="BOOLEAN", comment=None if tools_right else detail),
                Evaluation(name="tool-args", value=tools_right and not wrong, data_type="BOOLEAN",
                           comment=None if tools_right and not wrong else detail)]

    result = dataset.run_experiment(
        name=f"router-{label}", run_name=run_name, task=task, evaluators=[evaluator], max_concurrency=1,
        description=f"router 프롬프트 {label} 라벨(버전 {prompt.version}), 모델 {llm.model}",
        metadata={"prompt": ROUTER_PROMPT_NAME, "label": label, "prompt_version": str(prompt.version), "model": llm.model})
    client.flush()

    n = len(result.item_results)
    passed = {"tool-choice": 0, "tool-args": 0}
    failures = []
    for r in result.item_results:
        scores = {e.name: e for e in r.evaluations}
        for key in passed:
            passed[key] += bool(scores.get(key) and scores[key].value)
        if not (scores.get("tool-args") and scores["tool-args"].value):
            failures.append(((r.item.metadata or {}).get("id"), r.item.input["message"],
                             scores["tool-args"].comment if scores.get("tool-args") else "판정 없음"))
    print(f"[{run_name}: router {label} 라벨 버전 {prompt.version}, 모델 {llm.model}] "
          f"도구 정답 {passed['tool-choice']}/{n}, 도구와 인자 모두 정답 {passed['tool-args']}/{n}")
    for item_id, message, detail in sorted(failures, key=lambda f: str(f[0])):
        print(f"  {item_id} {message}  →  {detail}")


def main():
    use_rule = "--rule" in sys.argv
    delay = float(option("--delay", 0))
    llm = None if use_rule else make_llm(load_settings())
    if llm is not None and not llm.can_reason:
        print("LLM_PROVIDER=fake 에서는 모델 평가를 할 수 없습니다. --rule 로 실행하세요.")
        return
    if "--label" in sys.argv:
        run_with_label(llm, option("--label"), option("--run-name"), delay)
        return

    rows = [json.loads(line) for line in (ROOT / "data/eval/tool_selection.jsonl").read_text(encoding="utf-8").splitlines()]
    tool_ok = args_ok = 0
    failures = []
    for index, row in enumerate(rows):
        if index and delay and not use_rule:
            time.sleep(delay)
        if use_rule:
            choice = rule_choose(row["message"], NOW, LOCATION)
        else:
            choice = model_choose(row["message"], row["history"], NOW, LOCATION, llm)
        picked, tools_right, wrong = grade(row["expected_tools"], row["optional_tools"], row["expected_args"], choice.tools)
        tool_ok += tools_right
        args_ok += tools_right and not wrong
        if not tools_right or wrong:
            failures.append((row, picked, wrong, choice.confidence))

    n = len(rows)
    print(f"[{'키워드 규칙' if use_rule else '모델 ' + llm.model}] 도구 정답 {tool_ok}/{n}, 도구와 인자 모두 정답 {args_ok}/{n}")
    for row, picked, wrong, conf in failures:
        detail = "; ".join(wrong) if wrong else f"정답 {row['expected_tools'] or '도구 없음'}, 결과 {picked or '도구 없음'}"
        print(f"  {row['id']} {row['message']}  →  {detail}  (확신도 {conf:.2f})")


if __name__ == "__main__":
    main()
