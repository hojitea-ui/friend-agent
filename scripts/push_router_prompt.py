"""도구 선택 지시문(app/router.py 의 router_template)을 Langfuse 프롬프트 router 버전 1로 올린다.

    .venv\\Scripts\\python scripts/push_router_prompt.py

- 버전 1에 production, staging 라벨을 붙인다. 서비스는 ENV=production 이면 production, 그 밖은 staging 라벨을 가져온다.
- 도구 목록 자리는 {{tools}} 로 두고 서비스가 채운다(router.tool_list).
- router 프롬프트가 이미 있으면 아무것도 하지 않는다. 새 버전은 Langfuse 화면이나 create_prompt 로 따로 만든다.
  (같은 이름으로 다시 올리면 버전이 하나 늘어나므로 두 번 실행해도 버전 1만 남게 한다.)
- 라벨 옮기기(배포, 롤백)는 이 스크립트가 하지 않는다. production 라벨을 옮기면 production 서비스 동작이 바로 바뀐다.
- 키는 .env 에서 읽고 출력하지 않는다.
근거: Langfuse.create_prompt, Langfuse.get_prompt (langfuse 5.3.0)
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_dotenv  # noqa: E402
from app.router import ROUTER_PROMPT_NAME, router_template  # noqa: E402


def main():
    load_dotenv(ROOT / ".env")
    from langfuse import Langfuse

    client = Langfuse(public_key=os.environ.get("LANGFUSE_PUBLIC_KEY"), secret_key=os.environ.get("LANGFUSE_SECRET_KEY"),
                      base_url=os.environ.get("LANGFUSE_BASE_URL") or None, tracing_enabled=False)
    existing = client.api.prompts.list(name=ROUTER_PROMPT_NAME).data
    if any(p.name == ROUTER_PROMPT_NAME for p in existing):
        prompt = client.get_prompt(ROUTER_PROMPT_NAME, label="production", type="text", cache_ttl_seconds=0)
        print(f"{ROUTER_PROMPT_NAME} 이미 있음: production 라벨 = 버전 {prompt.version}. 올리지 않았습니다.")
        return
    prompt = client.create_prompt(name=ROUTER_PROMPT_NAME, type="text", prompt=router_template(),
                                  labels=["production", "staging"],
                                  commit_message="app/router.py router_prompt 그대로, 도구 목록만 {{tools}}")
    print(f"{ROUTER_PROMPT_NAME} 버전 {prompt.version} 만듦, 라벨 {prompt.labels}")


if __name__ == "__main__":
    main()
