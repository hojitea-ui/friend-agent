"""LLM 호출을 한곳에 모아 둔다.

OpenAI와 Gemini는 같은 OpenAI SDK로 부르고, 주소(base_url)와 모델 이름만 다르다.
Claude는 Anthropic SDK로 따로 부른다. 앱 안에서 쓰는 메시지 형식은 OpenAI 형식이라서, ClaudeLLM이 Claude 형식으로 바꿔 보낸다.
fake 는 키 없이 화면과 흐름을 확인하거나 테스트할 때 쓰는 가짜 응답이다.

세 클래스 모두 호출이 끝나면 모델 이름, 보낸 메시지, 답, 입력·출력 토큰 수를 같은 모양으로 남긴다(last_call).
관측 도구(app/tracing.py)가 이 기록을 generation 으로 보낸다. 키는 남기지 않는다.
"""
import json
import re
import time
from contextvars import ContextVar

# 요청마다 따로 보관한다. 운영자 키 모드에서는 모델 객체 하나를 여러 요청이 함께 쓰므로 객체에 저장하지 않는다.
_last_call = ContextVar("llm_last_call", default=None)


def reset_last_call():
    _last_call.set(None)


def last_call():
    """이 요청에서 마지막으로 부른 모델 호출의 기록. 모델을 부르지 않았으면 None."""
    return _last_call.get()


def _record(model, messages, output, input_tokens, output_tokens):
    _last_call.set({"model": model, "input": messages, "output": output,
                    "input_tokens": int(input_tokens or 0), "output_tokens": int(output_tokens or 0)})


def _openai_usage(usage):
    return (getattr(usage, "prompt_tokens", 0), getattr(usage, "completion_tokens", 0)) if usage else (0, 0)


def _claude_usage(usage):
    return (getattr(usage, "input_tokens", 0), getattr(usage, "output_tokens", 0)) if usage else (0, 0)


class OpenAICompatibleLLM:
    can_reason = True  # 도구 선택, 기억 정리를 모델에게 맡길 수 있다

    def __init__(self, api_key, model, base_url=None):
        from openai import OpenAI

        self.client = OpenAI(api_key=api_key, base_url=base_url, timeout=60)
        self.model = model

    def complete_json(self, system, user):
        """도구 선택처럼 정해진 형식의 답이 필요할 때. JSON 하나를 받아 dict로 돌려준다."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        response = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            response_format={"type": "json_object"},
        )
        content = response.choices[0].message.content
        _record(self.model, messages, content, *_openai_usage(getattr(response, "usage", None)))
        return json.loads(content)

    def complete_text(self, messages):
        response = self.client.chat.completions.create(model=self.model, messages=messages)
        text = response.choices[0].message.content.strip()
        _record(self.model, messages, text, *_openai_usage(getattr(response, "usage", None)))
        return text

    def chat_stream(self, messages):
        """답을 만들어지는 대로 조금씩 돌려준다(스트리밍). 토큰 수는 스트림 마지막 이벤트로 받는다(include_usage)."""
        response = self.client.chat.completions.create(model=self.model, messages=messages, stream=True,
                                                       stream_options={"include_usage": True})
        text, usage = "", None
        for event in response:
            if getattr(event, "usage", None):
                usage = event.usage
            if event.choices and event.choices[0].delta.content:
                text += event.choices[0].delta.content
                yield event.choices[0].delta.content
        _record(self.model, messages, text, *_openai_usage(usage))


class ClaudeLLM:
    can_reason = True

    # 안전 분류기가 요청을 거절하면, 같은 요청을 다른 Claude 모델이 이어서 답하게 한다.
    BETAS = ["server-side-fallback-2026-07-01"]
    # 대화 앱이라 생각 깊이(effort)를 낮게 둔다. 답이 빨라지고 비용이 줄어든다.
    OUTPUT_CONFIG = {"effort": "low"}
    MAX_TOKENS = 16000
    REFUSAL_NOTICE = "이 요청에는 답을 만들지 못했어요. 다른 말로 다시 보내 주세요."

    def __init__(self, api_key, model):
        import anthropic

        self.client = anthropic.Anthropic(api_key=api_key, timeout=60)
        self.model = model

    @staticmethod
    def to_claude(messages):
        """OpenAI 형식 메시지를 (system, messages)로 나눈다.

        Claude는 시스템 지시문을 messages 밖의 system 으로 받고, 대화가 user 차례로 시작해야 한다.
        같은 차례가 이어지면 하나로 합친다.
        """
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        turns = []
        for m in messages:
            if m["role"] == "system":
                continue
            if turns and turns[-1]["role"] == m["role"]:
                turns[-1]["content"] += "\n\n" + m["content"]
            else:
                turns.append({"role": m["role"], "content": m["content"]})
        if not turns or turns[0]["role"] != "user":
            turns.insert(0, {"role": "user", "content": "(대화를 이어 갑니다)"})
        return system, turns

    def _request(self, system, turns):
        return dict(model=self.model, max_tokens=self.MAX_TOKENS, system=system, messages=turns,
                    output_config=self.OUTPUT_CONFIG, betas=self.BETAS, fallbacks="default")

    def _text(self, response):
        if response.stop_reason == "refusal":
            return self.REFUSAL_NOTICE
        return "".join(block.text for block in response.content if block.type == "text").strip()

    def complete_json(self, system, user):
        """정해진 형식의 답이 필요할 때. 답에서 JSON 객체 하나를 찾아 dict로 돌려준다."""
        system = system + "\n\n반드시 JSON 객체 하나만 출력한다. 설명이나 코드 블록 표시는 붙이지 않는다."
        turns = [{"role": "user", "content": user}]
        response = self.client.beta.messages.create(**self._request(system, turns))
        text = self._text(response)
        _record(self.model, [{"role": "system", "content": system}, *turns], text, *_claude_usage(getattr(response, "usage", None)))
        if response.stop_reason == "refusal":
            raise ValueError("Claude가 요청을 거절했습니다.")
        return parse_json_object(text)

    def complete_text(self, messages):
        system, turns = self.to_claude(messages)
        response = self.client.beta.messages.create(**self._request(system, turns))
        text = self._text(response)
        _record(self.model, messages, text, *_claude_usage(getattr(response, "usage", None)))
        return text

    def chat_stream(self, messages):
        """답을 만들어지는 대로 조금씩 돌려준다(스트리밍)."""
        system, turns = self.to_claude(messages)
        with self.client.beta.messages.stream(**self._request(system, turns)) as stream:
            sent = ""
            for text in stream.text_stream:
                sent += text
                yield text
            final = stream.get_final_message()
            if final.stop_reason == "refusal" and not sent:
                sent = self.REFUSAL_NOTICE
                yield self.REFUSAL_NOTICE
            _record(self.model, messages, sent, *_claude_usage(getattr(final, "usage", None)))


def parse_json_object(text):
    """모델 답에서 첫 번째 JSON 객체를 꺼낸다. 없으면 ValueError."""
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("JSON 응답을 찾지 못했습니다.")
    return json.loads(match.group(0))


class FakeLLM:
    """AI를 부르지 않는다. 도구 선택과 기억 정리는 키워드 규칙이 맡고(can_reason=False),
    답은 지시문에 들어 있는 도구 결과와 캐릭터 이름으로 짧게 만든다.

    비용이 들지 않고 같은 입력에는 늘 같은 답을 돌려주므로, 키 없이 화면을 확인하거나 테스트할 때 쓴다.
    """

    can_reason = False
    model = "fake"

    def __init__(self, delay=0.02):
        self.delay = delay

    def _reply(self, messages):
        system = messages[0]["content"]
        polite = "존댓말" in system
        name = re.search(r"이름: (.+)", system)
        name = name.group(1).strip() if name else "친구"
        tool_lines = []
        if "[도구 결과]" in system:
            block = system.split("[도구 결과]", 1)[1].split("\n\n", 1)[0]
            tool_lines = [line[2:] for line in block.splitlines() if line.startswith("- ")]
        user = messages[-1]["content"] if messages[-1]["role"] == "user" else ""

        if "[되묻기]" in system:
            body = "무슨 말인지 조금 더 알려 줄래요?" if polite else "무슨 말인지 조금만 더 알려 줄래?"
        elif tool_lines:
            body = " ".join(tool_lines)
        elif user.startswith("(앱을 열었다"):  # 먼저 말 걸기
            body = f"안녕하세요, {name}예요. 오늘은 어떻게 지내요?" if polite else f"안녕, 나 {name}! 오늘은 어떻게 지냈어?"
        else:
            body = "그랬군요. 조금 더 이야기해 줄래요?" if polite else "그랬구나. 조금 더 얘기해 줄래?"
        return f"(가짜 응답) {body}"

    def complete_text(self, messages):
        text = self._reply(messages)
        _record(self.model, messages, text, 0, 0)
        return text

    def chat_stream(self, messages):
        text = self._reply(messages)
        for i in range(0, len(text), 4):
            time.sleep(self.delay)
            yield text[i:i + 4]
        _record(self.model, messages, text, 0, 0)


def make_llm(settings, api_key=None):
    """api_key 를 주면 그 키로 만든다(BYOK: 사용자 키로 요청 하나만 처리하고 버린다). 없으면 운영자 키."""
    key = settings.api_key if api_key is None else api_key
    if settings.provider == "fake":
        return FakeLLM()
    if settings.provider == "claude":
        return ClaudeLLM(key, settings.model)
    return OpenAICompatibleLLM(key, settings.model, settings.base_url)


KEY_REJECTED = "API 키가 맞지 않거나 이 모델을 쓸 권한이 없어요. 키를 확인해 주세요."
KEY_LIMITED = "이 키의 사용 한도에 닿았거나 요청이 너무 많아요. 잠시 뒤 다시 보내 주세요."


def provider_status(error):
    """제공사가 돌려준 HTTP 상태 코드. 제공사 응답이 아닌 오류(시간 초과 등)는 None."""
    status = getattr(error, "status_code", None)
    return status if isinstance(status, int) else None


def provider_error_notice(error):
    """제공사가 요청을 거부한 이유를 정해진 문장으로 바꾼다. 해당하지 않으면 None.

    오류 원문(str(error))은 쓰지 않는다. 제공사에 따라 원문에 키의 일부가 들어 있을 수 있다.
    원문은 '키가 틀렸다'는 표시가 있는지 확인하는 데만 쓰고, 어디에도 내보내지 않는다.
    """
    status = provider_status(error)
    if status in (401, 403):
        return KEY_REJECTED
    if status == 429:
        return KEY_LIMITED
    if status == 400:
        # Gemini 는 틀린 키에 400 을 돌려준다. 문장은 SDK 오류의 body 에 있다.
        # 예(2026-12 확인): {"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}
        text = f"{error} {getattr(error, 'body', '')}".lower()
        if "api_key_invalid" in text or "valid api key" in text or "api key not valid" in text:
            return KEY_REJECTED
    return None
