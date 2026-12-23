"""테스트는 실제 AI를 부르지 않는다. 가짜 응답(fake)과 서버 메모리 저장소로 실행한다.

실제 AI 호출은 비용이 들고, 느리고, 같은 질문에도 답이 달라서 통과와 실패를 판정할 수 없다.
"""
import os

# 내 컴퓨터의 .env 값이 테스트에 섞이지 않도록 기능 스위치도 여기서 고정한다(앱은 이미 있는 환경변수를 .env로 덮어쓰지 않는다).
os.environ.update({"LLM_PROVIDER": "fake", "LLM_API_KEY": "", "STORAGE": "memory", "AUTH": "none", "OCR_ENABLED": "false",
                   "TOSS_CLIENT_KEY": "", "TOSS_SECRET_KEY": "",
                   "CREDITS": "false",  # 크레딧 테스트(test_credits.py)만 안에서 켠다. 무료 크레딧 수와 상관없이 다른 테스트가 통과한다
                   # .env 에 Langfuse 키가 있어도 테스트는 트레이스를 보내지 않는다(계측 꺼짐)
                   "LANGFUSE_PUBLIC_KEY": "", "LANGFUSE_SECRET_KEY": ""})
os.environ.setdefault("ENV", "test")
