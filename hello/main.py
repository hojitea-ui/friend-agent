"""배포 연습용 최소 앱. 화면 한 장과 /health, /slow 만 있고 AI를 부르지 않는다."""
import asyncio

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()


@app.get("/", response_class=HTMLResponse)
def home():
    return "<h1>안녕하세요, hello 앱입니다</h1>"


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/slow")
async def slow():
    """부하 테스트용. LLM 응답을 기다리는 에이전트처럼 2초 걸린다.
    asyncio.sleep 이라 기다리는 동안 CPU를 쓰지 않고, 같은 인스턴스의 다른 요청도 막지 않는다."""
    await asyncio.sleep(2)
    return {"status": "ok"}
