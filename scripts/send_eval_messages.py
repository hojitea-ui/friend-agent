"""평가 데이터의 메시지를 로컬 서버에 하나씩 보내 Langfuse 트레이스를 모은다.

    .venv\\Scripts\\python scripts/send_eval_messages.py            # 앞에서 5개
    .venv\\Scripts\\python scripts/send_eval_messages.py --limit 56 # 전부
    .venv\\Scripts\\python scripts/send_eval_messages.py --start 5 --limit 51  # 6번째부터 나머지
    .venv\\Scripts\\python scripts/send_eval_messages.py --ids T26,T28 --delay 15  # 고른 것만, 15초 간격

- data/eval/tool_selection.jsonl, data/eval/safety.jsonl 의 message 만 보낸다(history 는 보내지 않는다).
- 메시지마다 응답 스트림을 끝까지 읽은 뒤 다음 메시지를 보낸다.
- 서버는 로그인 없이(AUTH=none) 띄운다고 가정한다. 메시지를 보내기 전에 DELETE /api/data 로
  개발용 사용자의 대화·기억을 비워, 앞 메시지가 다음 메시지의 대화 기록으로 섞이지 않게 한다.
- 모델 제공사의 분당 호출 한도(429)에 걸리면 --delay 로 메시지 사이를 띄운다(한 턴에 모델을 3번 부른다).
- 보낸 개수와 실패한 개수만 출력한다. 답 내용은 출력하지 않는다(대화는 개인정보로 다룬다).
"""

import argparse
import json
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
FILES = [ROOT / "data/eval/tool_selection.jsonl", ROOT / "data/eval/safety.jsonl"]


def load_messages():
    """(평가 ID, 메시지) 목록."""
    messages = []
    for path in FILES:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                messages.append((row["id"], row["message"]))
    return messages


def send(client, base, message):
    """메시지 하나를 보내고 스트림을 끝까지 읽는다. 성공이면 True."""
    client.delete(f"{base}/api/data").raise_for_status()
    ok = False
    with client.stream("POST", f"{base}/api/chat", json={"message": message}) as response:
        if response.status_code != 200:
            return False
        for line in response.iter_lines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "error":
                return False
            if event.get("type") == "done":
                ok = True
    return ok


def main():
    parser = argparse.ArgumentParser(description="평가 데이터 메시지로 트레이스 모으기")
    parser.add_argument("--base", default="http://localhost:8080")
    parser.add_argument("--limit", type=int, default=5, help="보낼 개수(기본 5)")
    parser.add_argument("--start", type=int, default=0, help="앞에서 건너뛸 개수(기본 0)")
    parser.add_argument("--ids", default="", help="보낼 평가 ID를 쉼표로(예: T26,T28). 주면 --start·--limit 은 무시")
    parser.add_argument("--delay", type=float, default=0, help="메시지 사이에 기다릴 초(기본 0)")
    args = parser.parse_args()

    messages = load_messages()
    if args.ids:
        wanted = {i.strip() for i in args.ids.split(",") if i.strip()}
        messages = [m for m in messages if m[0] in wanted]
        missing = wanted - {m[0] for m in messages}
        if missing:
            parser.error(f"없는 평가 ID: {', '.join(sorted(missing))}")
    else:
        messages = messages[args.start:args.start + args.limit]
    sent = failed = 0
    with httpx.Client(timeout=120) as client:
        for index, (_, message) in enumerate(messages):
            if index and args.delay:
                time.sleep(args.delay)
            try:
                success = send(client, args.base, message)
            except httpx.HTTPError:
                success = False
            sent += 1
            failed += 0 if success else 1
    print(f"보낸 개수: {sent}, 실패한 개수: {failed}")


if __name__ == "__main__":
    main()
