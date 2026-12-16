"""도구 선택 지시문의 프롬프트 관리: 코드 기본값, 라벨, 코드 기본값으로 대신하기, generation 연결.

실제 Langfuse 로는 보내지 않는다. 가져오기는 가짜 클라이언트로 확인한다.
"""
from app import router, tracing


class FakePrompt:
    def __init__(self, text, version=2, is_fallback=False):
        self.prompt, self.version, self.is_fallback = text, version, is_fallback

    def compile(self, **variables):
        text = self.prompt
        for key, value in variables.items():
            text = text.replace("{{" + key + "}}", value)
        return text


class FakeClient:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def get_prompt(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if self.fail:
            return FakePrompt(kwargs["fallback"], version=0, is_fallback=True)
        return FakePrompt("[v2]\n{{tools}}")


def test_code_default_fills_tool_list_from_TOOLS():
    text = router.router_prompt()
    assert "{{tools}}" not in text
    for name in router.TOOLS:
        assert f"- {name}: " in text
    assert router.router_template().count("{{tools}}") == 1


def test_langfuse_prompt_gets_the_tool_list():
    text = router.router_prompt(FakePrompt("[v2]\n{{tools}}"))
    assert text == "[v2]\n" + router.tool_list()


def test_label_is_production_only_on_production(monkeypatch):
    for env, label in [("production", "production"), ("staging", "staging"), ("local", "staging")]:
        monkeypatch.setitem(tracing._deploy, "environment", env)
        assert tracing.prompt_label() == label


def test_no_keys_means_code_default_and_no_link():
    assert tracing.get_prompt(router.ROUTER_PROMPT_NAME, router.router_template()) is None
    assert tracing.link_prompt(None) == {}


def test_get_prompt_asks_with_label_and_fallback(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(tracing, "_client", fake)
    monkeypatch.setitem(tracing._deploy, "environment", "production")
    prompt = tracing.get_prompt("router", "기본 문장 {{tools}}")
    name, kwargs = fake.calls[0]
    assert name == "router" and kwargs["label"] == "production" and kwargs["fallback"] == "기본 문장 {{tools}}"
    assert tracing.link_prompt(prompt) == {"prompt": prompt}


def test_fallback_prompt_is_used_but_not_linked(monkeypatch):
    monkeypatch.setattr(tracing, "_client", FakeClient(fail=True))
    prompt = tracing.get_prompt("router", router.router_template())
    assert prompt.is_fallback and tracing.link_prompt(prompt) == {}
    assert router.router_prompt(prompt) == router.router_prompt()   # 못 가져오면 지금 코드 문장 그대로


# ── A/B 테스트 ──────────────────────────────────────────────────────

class LabelClient:
    """라벨마다 다른 문장을 돌려주는 가짜 클라이언트. missing 에 든 라벨은 가져오지 못한다."""

    def __init__(self, missing=()):
        self.labels, self.missing = [], missing

    def get_prompt(self, name, *, label, fallback=None, **kwargs):
        self.labels.append(label)
        if label in self.missing:
            if fallback is None:
                raise RuntimeError("not found")
            return FakePrompt(fallback, version=0, is_fallback=True)
        return FakePrompt(f"[{label}]")


def user_in(variant):
    return next(f"user-{i}" for i in range(1000) if tracing.ab_variant(f"user-{i}") == variant)


def test_same_user_always_gets_the_same_group_and_both_groups_exist():
    groups = [tracing.ab_variant(f"user-{i}") for i in range(1000)]
    assert groups == [tracing.ab_variant(f"user-{i}") for i in range(1000)]
    assert 400 < groups.count("a") < 600 and set(groups) == {"a", "b"}
    # 프로세스가 달라져도 같은 값이어야 하므로 계산 결과를 고정해 둔다
    assert [tracing.ab_variant(u) for u in ("user-0", "user-1", "user-2", "user-3")] == ["b", "b", "b", "a"]


def test_ab_off_uses_the_usual_label(monkeypatch):
    fake = LabelClient()
    monkeypatch.setattr(tracing, "_client", fake)
    monkeypatch.setattr(tracing, "_ab_test", False)
    _, variant = tracing.get_user_prompt("router", "기본", "user-1")
    assert variant is None and fake.labels == [tracing.prompt_label()]


def test_ab_on_uses_the_group_label(monkeypatch):
    monkeypatch.setattr(tracing, "_ab_test", True)
    for variant in ("a", "b"):
        fake = LabelClient()
        monkeypatch.setattr(tracing, "_client", fake)
        prompt, got = tracing.get_user_prompt("router", "기본", user_in(variant))
        assert got == variant and fake.labels == [f"prod-{variant}"] and prompt.prompt == f"[prod-{variant}]"


def test_ab_falls_back_to_production_then_code(monkeypatch):
    monkeypatch.setattr(tracing, "_ab_test", True)
    user = user_in("b")
    monkeypatch.setattr(tracing, "_client", LabelClient(missing=["prod-b"]))
    prompt, variant = tracing.get_user_prompt("router", "기본", user)
    assert prompt.prompt == "[production]" and variant == "fallback"
    monkeypatch.setattr(tracing, "_client", LabelClient(missing=["prod-b", "production"]))
    prompt, variant = tracing.get_user_prompt("router", "기본", user)
    assert prompt.is_fallback and prompt.prompt == "기본" and variant == "fallback"


def test_ab_without_langfuse_keys_uses_code_default(monkeypatch):
    monkeypatch.setattr(tracing, "_ab_test", True)
    assert tracing.get_user_prompt("router", "기본", "user-1") == (None, None)
