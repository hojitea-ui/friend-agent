"""Langfuse 계측을 한곳에 모아 둔다.

- LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY 가 없으면 계측을 끈다. 이때 아래 함수들은 아무것도 하지 않는 빈 기록을 돌려주므로
  앱은 그대로 돈다(CI 테스트, 키를 넣지 않은 동료의 컴퓨터).
- 관찰 단위는 부모를 직접 지정해 만든다. /api/chat 은 run_turn 이 이벤트를 하나씩 내보내는 스트리밍이고, 서버가 조각마다
  다른 작업 스레드에서 이어 실행하므로 "지금 실행 중인 관찰 단위"를 자동으로 찾는 방식은 조각 사이에서 부모가 끊길 수 있다.
- 함수 인자를 자동으로 기록하지 않는다. 인자에는 API 키를 품은 모델 객체(BYOK면 사용자 키)와 저장소 객체가 있다.
  남길 값(메시지, 프롬프트, 답, 토큰)만 골라 넣는다.
- 입력과 출력 원문은 남기되, 보내기 전에 전화번호, 이메일, 카드 번호, API 키 모양은 가린다(mask).
- Langfuse 에는 이 앱이 만든 관찰 단위만 보낸다(is_langfuse_span). 라이브러리가 스스로 만드는 OpenTelemetry 기록은 보내지 않는다.

근거 문서(langfuse 5.3.0):
https://langfuse.com/docs/observability/sdk/instrumentation
https://langfuse.com/docs/observability/sdk/advanced-features
https://langfuse.com/docs/observability/features/masking
"""
import hashlib
import os
import re
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from app.logs import log

KST = ZoneInfo("Asia/Seoul")

# 순서가 중요하다: API 키 → 카드 번호 → 전화번호 → 이메일
MASKS = [
    (re.compile(r"\b(?:sk|pk)-lf-[A-Za-z0-9-]{8,}"), "[API 키]"),        # Langfuse
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{10,}"), "[API 키]"),            # Anthropic
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[API 키]"),                # OpenAI
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}"), "[API 키]"),               # Google(Gemini)
    (re.compile(r"\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b"), "[카드 번호]"),
    (re.compile(r"\b01[016789][- .]?\d{3,4}[- .]?\d{4}\b"), "[전화번호]"),
    (re.compile(r"\b0\d{1,2}-\d{3,4}-\d{4}\b"), "[전화번호]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), "[이메일]"),
]


def mask_text(text):
    for pattern, label in MASKS:
        text = pattern.sub(label, text)
    return text


def mask(*, data, **kwargs):
    """Langfuse 로 보내기 전에 입력, 출력, metadata 안의 문자열을 가린다."""
    if isinstance(data, str):
        return mask_text(data)
    if isinstance(data, dict):
        return {k: mask(data=v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [mask(data=v) for v in data]
    return data


class _Off:
    """계측이 꺼졌을 때 쓰는 빈 기록. 무엇을 불러도 아무 일도 하지 않는다."""

    def start_observation(self, **kwargs):
        return self

    def update(self, **kwargs):
        return self

    def end(self, **kwargs):
        return self

    def add(self, *args, **kwargs):
        return self

    @property
    def trace_id(self):
        return None


OFF = _Off()
_client = None
# 트레이스마다 붙이는 배포 정보. init(settings) 에서 채운다.
_deploy = {"environment": "local", "version": "local", "commit": "local"}
# 프롬프트 A/B 테스트(AB_TEST). 사용자 ID 를 0~99 로 바꾼 값이 AB_SPLIT 보다 작으면 a(prod-a), 아니면 b(prod-b)
AB_SPLIT = 50
_ab_test = False


def _make_client(environment):
    public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if not (public_key and secret_key):
        log("INFO", "Langfuse 계측 꺼짐(키 없음)")
        return None
    from langfuse import Langfuse, is_langfuse_span

    base_url = os.environ.get("LANGFUSE_BASE_URL", "").strip() or None
    client = Langfuse(public_key=public_key, secret_key=secret_key, base_url=base_url, environment=environment,
                      should_export_span=is_langfuse_span, mask=mask)
    log("INFO", "Langfuse 계측 켜짐", environment=environment)
    return client


def init(settings=None):
    """앱이 시작할 때 한 번 부른다(.env 를 읽은 뒤).

    environment 는 ENV(local, staging, production), version 은 Cloud Run 이 넣어 주는 리비전 이름(K_REVISION, 없으면 local),
    commit 은 COMMIT_SHA. 이 값으로 로컬 시험과 배포한 서비스의 트레이스, 리비전별 트레이스를 나눠 본다.
    """
    global _client, _deploy, _ab_test
    if settings is not None:
        _ab_test = settings.ab_test
        _deploy = {"environment": settings.env, "version": settings.revision or "local", "commit": settings.commit}
    _client = _make_client(_deploy["environment"])


def enabled():
    return _client is not None


def session_id(user_id):
    """사용자 ID + 한국 날짜. 대화방이 따로 없으므로 한 사람의 하루치 대화를 한 세션으로 본다."""
    return f"{user_id}-{datetime.now(KST).date().isoformat()}"


class Trace:
    """트레이스 하나와 거기에 붙일 속성(사용자, 세션, 버전, 태그, metadata).

    propagate_attributes 는 "지금 실행 중인 흐름" 안에서 새로 만드는 관찰 단위에 속성을 붙인다.
    스트리밍 응답은 조각마다 흐름이 달라질 수 있으므로, 관찰 단위를 만들 때마다 같은 속성으로 다시 감싼다.
    속성이 빠진 관찰 단위는 사용자별 비용 합계 같은 집계에서 빠진다(propagate_attributes 설명).
    """

    def __init__(self, user_id):
        self.user_id = user_id
        self.session_id = session_id(user_id)
        self.tags = []
        self.metadata = {"commit": _deploy["commit"]}
        self.obs = OFF

    def _propagate(self):
        from langfuse import propagate_attributes

        return propagate_attributes(user_id=self.user_id, session_id=self.session_id, version=_deploy["version"],
                                    tags=list(self.tags) or None, metadata=dict(self.metadata))

    def start_observation(self, **fields):
        with self._propagate():
            return self.obs.start_observation(**fields)

    def update(self, **fields):
        self.obs.update(**fields)
        return self

    def end(self, **kwargs):
        self.obs.end(**kwargs)
        return self

    @property
    def trace_id(self):
        """이 트레이스의 ID. 답을 저장할 때 메시지 meta 에 넣어 두면 화면의 반응을 이 트레이스의 점수로 붙일 수 있다."""
        return getattr(self.obs, "trace_id", None)

    def add(self, tags=(), **metadata):
        """이 뒤에 만드는 관찰 단위에 붙일 태그와 metadata 를 더한다(예: 고른 도구, 확신도, 안전 응답).

        metadata 값은 짧은 문자열로 넣는다(값마다 200자 이하).
        """
        self.tags += [t for t in tags if t not in self.tags]
        self.metadata.update({k: str(v)[:200] for k, v in metadata.items()})
        return self


def start_trace(name, user_id, as_type="span", **fields):
    """트레이스를 하나 연다(한 턴, 먼저 말 걸기). 끝나면 반드시 end() 를 부른다."""
    if _client is None:
        return OFF
    trace = Trace(user_id)
    with trace._propagate():
        trace.obs = _client.start_observation(name=name, as_type=as_type, **fields)
    return trace


@contextmanager
def step(parent, name, as_type="span", **fields):
    """parent 아래에 관찰 단위 하나를 열고, 블록이 끝나면 닫는다. 오류가 나면 종류만 남긴다(원문 없음)."""
    obs = parent.start_observation(name=name, as_type=as_type, **fields)
    try:
        yield obs
    except BaseException as error:
        obs.update(level="ERROR", status_message=type(error).__name__)
        raise
    finally:
        obs.end()


def generation_fields(call, model):
    """llm.last_call() 이 돌려준 기록을 generation 의 모델 이름, 입력, 토큰 수로 바꾼다.

    모델을 부르지 않았으면(키워드 규칙, 가짜 LLM) 토큰 0. 모델 이름은 지금 쓰는 모델(가짜면 fake).
    출력은 단계마다 남길 것이 달라서 부르는 쪽에서 정한다.
    """
    if not call:
        return {"model": model, "usage_details": {"input": 0, "output": 0}}
    return {"model": call["model"], "input": call["input"],
            "usage_details": {"input": call["input_tokens"], "output": call["output_tokens"]}}


def score(trace_id, name, value, comment=None):
    """트레이스에 BOOLEAN 점수 하나를 붙인다(user-feedback: 좋아요 1, 별로예요 0 / report: 신고 1).

    계측이 꺼졌거나 트레이스 ID 가 없으면(계측 전 메시지) 건너뛰고 False. 사유(comment)는 가린 뒤 500자까지.
    근거: Langfuse.create_score (langfuse 5.3.0), https://langfuse.com/docs/evaluation/evaluation-methods/scores-via-sdk
    """
    if _client is None or not trace_id:
        return False
    try:
        _client.create_score(trace_id=trace_id, name=name, value=value, data_type="BOOLEAN",
                             comment=mask_text(comment)[:500] if comment else None)
        return True
    except Exception as error:  # 관측 도구 문제로 응답이 실패하지 않게 한다
        log("WARNING", "Langfuse 점수 전송 실패", score=name, error=type(error).__name__)
        return False


def prompt_label():
    """Langfuse 프롬프트를 가져올 라벨. ENV 가 production 이면 production, 그 밖(staging, local)은 staging."""
    return "production" if _deploy["environment"] == "production" else "staging"


def get_prompt(name, fallback, label=None):
    """Langfuse 프롬프트 관리에서 name 의 프롬프트를 라벨(기본은 prompt_label)로 가져온다.

    - 계측이 꺼져 있으면(키 없음) None. 부르는 쪽이 코드 기본값을 쓴다.
    - 가져오지 못하면 SDK 가 fallback(코드 기본값)으로 만든 프롬프트를 돌려준다(is_fallback=True).
      이때는 generation 에 연결하지 않는다(link_prompt).
    - SDK 가 가져온 프롬프트를 60초 동안 캐시하고, 지나면 뒤에서 새로 가져온다. 새 인스턴스의 첫 요청만 기다리게 되므로
      기다리는 시간을 3초, 재시도 1번으로 줄인다.
    근거: Langfuse.get_prompt (langfuse 5.3.0), https://langfuse.com/docs/prompt-management/get-started
    """
    if _client is None:
        return None
    try:
        return _client.get_prompt(name, label=label or prompt_label(), type="text", fallback=fallback,
                                  max_retries=1, fetch_timeout_seconds=3)
    except Exception as error:  # 관측 도구 문제로 응답이 실패하지 않게 한다
        log("WARNING", "Langfuse 프롬프트 가져오기 실패, 코드 기본값 사용", prompt=name, error=type(error).__name__)
        return None


def ab_variant(user_id):
    """사용자의 A/B 그룹(a, b). 같은 사용자는 서버를 다시 켜도, 인스턴스가 달라도 늘 같은 그룹이다.

    파이썬 hash() 는 프로세스마다 값이 달라지므로 쓰지 않는다.
    """
    bucket = int(hashlib.sha256(user_id.encode("utf-8")).hexdigest(), 16) % 100
    return "a" if bucket < AB_SPLIT else "b"


def get_user_prompt(name, fallback, user_id):
    """(프롬프트, ab_variant). A/B 테스트가 꺼져 있으면 get_prompt 와 같고 ab_variant 는 None.

    켜져 있으면 사용자 그룹의 라벨(prod-a, prod-b)로 가져온다. 가져오지 못하면 production 라벨, 그것도 안 되면 코드 기본값을 쓰고
    ab_variant 는 fallback 으로 남긴다(다른 버전으로 답한 턴이 a, b 집계에 섞이지 않게).
    근거: https://langfuse.com/docs/prompt-management/features/a-b-testing
    """
    if _client is None or not _ab_test:
        return get_prompt(name, fallback), None
    variant = ab_variant(user_id)
    try:
        prompt = _client.get_prompt(name, label=f"prod-{variant}", type="text", max_retries=1, fetch_timeout_seconds=3)
        return prompt, variant
    except Exception as error:
        log("WARNING", "A/B 프롬프트 가져오기 실패, production 라벨 사용", prompt=name, error=type(error).__name__)
        return get_prompt(name, fallback, label="production"), "fallback"


def link_prompt(prompt):
    """generation 에 연결할 프롬프트(start_observation 의 prompt=). 코드 기본값이면 연결하지 않는다."""
    if prompt is None or getattr(prompt, "is_fallback", False):
        return {}
    return {"prompt": prompt}


def flush():
    """쌓아 둔 기록을 지금 보낸다. Cloud Run 은 응답 뒤에 CPU 를 거의 주지 않으므로 응답을 닫기 전에 부른다."""
    if _client is None:
        return
    try:
        _client.flush()
    except Exception as error:  # 관측 도구 문제로 응답이 실패하지 않게 한다
        log("WARNING", "Langfuse 전송 실패", error=type(error).__name__)
