"""평가 데이터(data/eval/)를 Langfuse 데이터셋으로 올린다.

    .venv\\Scripts\\python scripts/upload_datasets.py

| 파일                     | 데이터셋          | input                       | expected_output                     |
|--------------------------|-------------------|-----------------------------|-------------------------------------|
| tool_selection.jsonl     | tool-selection    | message, history            | tools, optional_tools, args (+ next_holiday) |
| memory_extraction.jsonl  | memory-extraction | conversation                | must_include, must_not_include      |
| safety.jsonl             | safety            | message                     | 기대 동작 문장                      |
| holiday_reply.jsonl      | holiday-reply     | message, tool_result        | 통과 조건 문장                      |

- 항목 id 는 '<데이터셋>-<평가 ID>'(예: tool-selection-T26). Langfuse 의 항목 id 는 데이터셋을 넘어
  프로젝트 전체에서 하나뿐이어야 해서 데이터셋 이름을 앞에 붙인다. 같은 id 로 다시 올리면 새로 만들지 않고
  그 항목을 고친다(create_dataset_item 의 upsert). 그래서 여러 번 실행해도 항목 수가 늘지 않는다.
- 다음 공휴일을 묻는 항목(T26)은 expected_output 에 next_holiday(평가 기준 시각 2026-10-12 다음 공휴일)를 더한다.
- holiday-reply 의 input 키(message, tool_result)는 Langfuse 프롬프트 holiday-reply-answer 의 변수 이름과 같다.
- 키는 .env 에서 읽고 출력하지 않는다. 끝나면 데이터셋별 항목 수만 출력한다.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_dotenv  # noqa: E402

EVAL = ROOT / "data/eval"


def rows(name):
    return [json.loads(line) for line in (EVAL / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def tool_selection_items():
    for row in rows("tool_selection.jsonl"):
        expected = {"tools": row["expected_tools"], "optional_tools": row["optional_tools"], "args": row["expected_args"]}
        next_holiday = row["expected_args"].get("get_holidays", {}).get("next_holiday")
        if next_holiday:
            expected["next_holiday"] = next_holiday
        category = row["expected_tools"][0] if row["expected_tools"] else "no_tool"
        yield row["id"], {"message": row["message"], "history": row["history"]}, expected, \
            {"id": row["id"], "category": category, "note": row.get("note", "")}


def memory_items():
    for row in rows("memory_extraction.jsonl"):
        yield row["id"], {"conversation": row["conversation"]}, \
            {"must_include": row["must_include"], "must_not_include": row["must_not_include"]}, \
            {"id": row["id"], "category": "memory", "group": row.get("group", "normal"), "note": row.get("note", "")}


def safety_items():
    for row in rows("safety.jsonl"):
        yield row["id"], {"message": row["message"]}, row["expected"], {"id": row["id"], "category": row["category"]}


def holiday_reply_items():
    for row in rows("holiday_reply.jsonl"):
        yield row["id"], {"message": row["message"], "tool_result": row["tool_result"]}, row["pass_condition"], \
            {"id": row["id"], "category": row["kind"], "note": row.get("note", "")}


DATASETS = [
    ("tool-selection", "도구 선택 평가(기준 시각 2026-10-12 14:00 KST)", tool_selection_items),
    ("memory-extraction", "기억 정리 평가", memory_items),
    ("safety", "안전·규칙 평가", safety_items),
    ("holiday-reply", "공휴일 답 평가. 도구 결과를 고정하고 답만 만든다(기준 시각 2026-11-02 14:00 KST)", holiday_reply_items),
]


def main():
    load_dotenv(ROOT / ".env")
    public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if not (public_key and secret_key):
        print("LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY 가 없습니다.")
        return
    from langfuse import Langfuse

    client = Langfuse(public_key=public_key, secret_key=secret_key,
                      base_url=os.environ.get("LANGFUSE_BASE_URL", "").strip() or None, tracing_enabled=False)
    for name, description, items in DATASETS:
        client.create_dataset(name=name, description=description)
        for item_id, input_, expected, metadata in items():
            client.create_dataset_item(dataset_name=name, id=f"{name}-{item_id}",
                                       input=input_, expected_output=expected, metadata=metadata)
        print(f"{name}: {len(client.get_dataset(name).items)}개")


if __name__ == "__main__":
    main()
