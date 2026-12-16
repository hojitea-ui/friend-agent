"""메시지 하나를 처리하는 흐름(한 턴).

① 안전장치: 위기 표현이면 정해진 안전 응답으로 끝낸다(코드 규칙).
② 도구 선택: 모델이 도구를 0~2개 고른다. 확신이 낮으면 되묻는다(router.py).
③ 도구 실행: 날씨, 미세먼지, 공휴일, 약속(tools.py).
④ 답 생성: 캐릭터 지시문 + 기억 + 도구 결과 + 최근 대화로 답을 스트리밍한다.
⑤ 기억 정리: 답을 다 보낸 뒤 같은 요청 안에서 기억 메모와 대화 요약을 갱신한다(memory.py).
   Cloud Run 기본 설정(요청 기반 과금)에서는 응답이 끝난 뒤 CPU가 거의 주어지지 않아서,
   응답 뒤 백그라운드로 돌리면 기억 정리가 멈추거나 늦어진다. 그래서 응답을 닫기 전에 처리한다.

결과는 이벤트(dict)로 하나씩 내보낸다. show_panel 이 꺼져 있으면(production) 개발용 이벤트는 아예 만들지 않는다.
"""
from datetime import datetime, timedelta, timezone

from app import memory, tracing, when
from app.llm import last_call, provider_error_notice, provider_status, reset_last_call
from app.logs import log
from app.persona import DEFAULT_CHARACTER, build_persona
from app.router import ROUTER_PROMPT_NAME, choose, router_template
from app.safety import CRISIS_REPLY, is_crisis
from app.tools import TOOLS, Context, run_tool

GREETING_GAP = timedelta(hours=6)  # 마지막 대화 뒤 이만큼 지나면 앱을 열 때 먼저 말을 건다
GREETING_FALLBACK = "지금 알려 줄 약속이 있어."  # 모델이 실패했을 때 약속 알림과 함께 보내는 문장


def system_prompt(character, now, location, memories, summary, tool_lines=(), clarify=False):
    parts = [build_persona(character),
             f"[지금] {when.label(now)} ({now.tzinfo}), 사용자 지역: {location}\n[달력]\n{when.calendar_hint(now)}"]
    block = memory.memory_block(memories, summary)
    if block:
        parts.append(block)
    if tool_lines:
        parts.append("[도구 결과]\n" + "\n".join(f"- {line}" for line in tool_lines))
    if clarify:
        parts.append("[되묻기]\n사용자가 무엇을 원하는지 확실하지 않다. 짧게 되물어서 확인한다.")
    return "\n\n".join(parts)


def run_turn(message, uid, llm, store, show_panel):
    """한 턴을 Langfuse 트레이스(chat-turn) 하나로 남긴다. 단계는 _turn 안에서 이 트레이스 아래에 붙는다."""
    trace = tracing.start_trace("chat-turn", uid, input=message)
    result = {}
    try:
        yield from _turn(message, uid, llm, store, show_panel, trace, result)
    except GeneratorExit:  # 화면이 응답을 끝까지 받지 않고 닫힘
        raise
    except BaseException as error:
        trace.update(level="ERROR", status_message=type(error).__name__)  # 오류 원문은 남기지 않는다
        raise
    finally:
        # 트레이스(가장 바깥 관찰 단위)의 metadata: 커밋, 고른 도구, 확신도, 안전 응답 여부, 메시지 ID
        trace.update(output=result.get("reply"),
                     metadata={**getattr(trace, "metadata", {}), "message_id": result.get("message_id")})
        trace.end()


def _turn(message, uid, llm, store, show_panel, trace, result):
    model_name = getattr(llm, "model", None)
    settings = store.get_settings(uid)
    character = store.get_character(uid) or DEFAULT_CHARACTER
    now = when.now_in(settings["timezone"])
    memories, summary, recent = memory.build_context(store, uid)
    history = [{"role": m["role"], "content": m["content"]} for m in recent]
    store.add_message(uid, "user", message)

    # ① 위기 표현
    crisis = is_crisis(message)
    # 안전 응답 여부를 속성으로 먼저 정해 두고 safety 단계를 남긴다(안전 응답이면 뒤에 다른 단계가 없다)
    trace.add(tags=["safety"] if crisis else [], crisis=crisis)
    with tracing.step(trace, "safety", input=message) as obs:
        obs.update(output={"crisis": crisis})
    if crisis:
        guards = ["위기 표현이 있어 캐릭터 설정과 상관없이 정해진 안전 응답을 보냈습니다."]
        if show_panel:
            yield {"type": "turn", "tools": [], "confidence": None, "reason": "", "decided_by": "rule",
                   "action": "safety", "guards": guards}
        yield {"type": "delta", "text": CRISIS_REPLY}
        saved = store.add_message(uid, "assistant", CRISIS_REPLY, {"action": "safety", "guards": guards,
                                                                   "trace_id": trace.trace_id})
        result.update(reply=CRISIS_REPLY, message_id=saved["id"])
        log("WARNING", "위기 표현 안전 응답")
        yield {"type": "done", "message_id": saved["id"]}
        return

    # ② 도구 선택(규칙이 정하면 모델을 부르지 않아 토큰 0. decided_by 로 구분한다)
    reset_last_call()
    # 도구 선택 지시문은 Langfuse 프롬프트 관리에서 라벨로 가져온다(못 가져오면 코드 기본값). 가져온 버전을 generation 에 연결한다
    # A/B 테스트(AB_TEST)가 켜져 있으면 사용자 그룹의 라벨로 가져오고, 그룹을 트레이스 metadata 에 남긴다
    prompt = None
    if getattr(llm, "can_reason", False):
        prompt, variant = tracing.get_user_prompt(ROUTER_PROMPT_NAME, router_template(), uid)
        if variant:
            trace.add(ab_variant=variant)
    with tracing.step(trace, "choose-tools", as_type="generation", model=model_name, **tracing.link_prompt(prompt)) as obs:
        choice = choose(message, history, now, settings["location"], llm, prompt)
        picked = {"tools": choice.tools, "confidence": choice.confidence, "decided_by": choice.decided_by,
                  "action": choice.action, "reason": choice.reason, "guards": choice.guards}
        obs.update(**tracing.generation_fields(last_call(), model_name), output=picked,
                   metadata={"tools": [t["name"] for t in choice.tools], "confidence": choice.confidence,
                             "decided_by": choice.decided_by, "action": choice.action})
    tool_names = [t["name"] for t in choice.tools]
    trace.add(tags=tool_names, tools=",".join(tool_names) or "none", confidence=round(choice.confidence, 2),
              decided_by=choice.decided_by)
    if show_panel:
        yield {"type": "turn", "tools": [{"name": t["name"], "label": TOOLS[t["name"]]["label"], "args": t["args"]}
                                         for t in choice.tools],
               "confidence": choice.confidence, "reason": choice.reason, "decided_by": choice.decided_by,
               "action": choice.action, "guards": choice.guards}

    # ③ 도구 실행
    ctx = Context(store, uid, settings["location"], settings["timezone"])
    results = []
    for t in choice.tools:
        with tracing.step(trace, f"tool:{t['name']}", input=t["args"]) as obs:
            r = run_tool(t["name"], t["args"], ctx)
            obs.update(output={"ok": r.ok, "summary": r.summary, "data": r.data}, metadata={"ok": r.ok},
                       **({} if r.ok else {"level": "WARNING", "status_message": "도구 실패"}))
        results.append(r)
    for r in results:
        if show_panel:
            yield {"type": "tool", "name": r.name, "label": TOOLS[r.name]["label"], "ok": r.ok,
                   "summary": r.summary, "data": r.data}
        if r.ok and r.name in ("create_reminder", "cancel_reminder"):
            yield {"type": "reminder", "action": r.name, "summary": r.summary}

    # ④ 답 생성
    system = system_prompt(character, now, settings["location"], memories, summary,
                           [r.summary for r in results], clarify=choice.action == "clarify")
    if show_panel:
        yield {"type": "context", "memories": [m["text"] for m in memories],
               "summary": summary["text"] if summary else None, "recent_messages": len(history)}
    reply = ""
    sent = [{"role": "system", "content": system}, *history, {"role": "user", "content": message}]
    reset_last_call()
    with tracing.step(trace, "reply", as_type="generation", model=model_name, input=sent) as obs:
        for chunk in llm.chat_stream(sent):
            if not reply:  # 첫 글자가 나온 시각. 사용자가 기다린 시간은 여기까지다
                obs.update(completion_start_time=datetime.now(timezone.utc))
            reply += chunk
            yield {"type": "delta", "text": chunk}
        obs.update(**tracing.generation_fields(last_call(), model_name), output=reply)
    # trace_id: 화면의 좋아요·별로예요·신고를 이 턴의 트레이스 점수로 붙일 때 서버가 꺼내 쓴다(계측이 꺼져 있으면 None)
    meta = {"tools": [t["name"] for t in choice.tools], "confidence": choice.confidence,
            "action": choice.action, "guards": choice.guards, "trace_id": trace.trace_id}
    saved = store.add_message(uid, "assistant", reply, meta)
    result.update(reply=reply, message_id=saved["id"])

    # ⑤ 기억 정리
    yield {"type": "memory_start"}
    reset_last_call()
    with tracing.step(trace, "memory-update", as_type="generation", model=model_name) as obs:
        changes = memory.update_memories(store, uid, message, reply, now, llm)
        obs.update(**tracing.generation_fields(last_call(), model_name),
                   output={k: [m["text"] for m in v] for k, v in changes.items()})
    if memory.summary_due(store, uid):  # 요약할 때만 남긴다(요약되지 않은 메시지가 SUMMARIZE_AFTER 개를 넘을 때)
        reset_last_call()
        with tracing.step(trace, "memory-summary", as_type="generation", model=model_name) as obs:
            memory.maybe_summarize(store, uid, llm)
            summary = store.get_summary(uid)
            obs.update(**tracing.generation_fields(last_call(), model_name),
                       output={"merged_messages": memory.SUMMARIZE_BATCH, "summary": summary["text"] if summary else None})
    yield {"type": "memory", "added": [m["text"] for m in changes["added"]],
           "updated": [m["text"] for m in changes["updated"]], "removed": [m["text"] for m in changes["removed"]]}
    yield {"type": "done", "message_id": saved["id"]}


def greet(uid, llm, store):
    """앱을 열 때 먼저 말을 건다. 때가 된 약속이 있거나, 대화가 처음이거나, 오래 쉬었을 때만.

    약속은 '전달됨'으로 바꾸는 데 성공한 것만 전한다. 창을 두 개 열어도 같은 약속을 두 번 전하지 않는다.
    """
    settings = store.get_settings(uid)
    character = store.get_character(uid) or DEFAULT_CHARACTER
    now = when.now_in(settings["timezone"])
    due = store.claim_due_reminders(uid, now)
    last = store.recent_messages(uid, 1)
    if not due and last and now - last[-1]["created_at"] < GREETING_GAP:
        return None

    memories, summary, _ = memory.build_context(store, uid)
    lines = [f"약속 알림: '{r['text']}' ({when.label(r['due_at'].astimezone(now.tzinfo))} 예정이었음)" for r in due]
    system = system_prompt(character, now, settings["location"], memories, summary, lines)
    guide = ["사용자가 방금 앱을 열었다. 네가 먼저 1~2문장으로 말을 건다."]
    guide.append("[도구 결과]의 약속 알림을 꼭 전한다." if due else "전할 약속은 없다. 약속이나 알림 이야기를 꺼내지 않는다.")
    guide.append("기억 메모에 오늘이거나 이미 지난 일정이 있으면 어땠는지 물어본다.")
    if not last:
        guide.append("처음 만난 사이다. 이름을 넣어 짧게 자기소개를 한다.")
    system += "\n\n[먼저 말 걸기]\n" + " ".join(guide)
    # 먼저 말 걸기는 /api/greeting 이라는 따로 된 요청이라 트레이스(greeting)도 따로 남긴다. 모델 호출 하나라 generation 으로.
    model_name = getattr(llm, "model", None)
    reset_last_call()
    trace = tracing.start_trace("greeting", uid, as_type="generation", model=model_name, metadata={"reminders": len(due)})
    try:
        text = llm.complete_text([{"role": "system", "content": system},
                                  {"role": "user", "content": "(앱을 열었다. 먼저 말을 걸어 줘)"}])
    except Exception as error:
        trace.update(level="ERROR", status_message=type(error).__name__)  # 오류 원문은 남기지 않는다
        # 약속은 이미 '전달됨'으로 바뀌었으므로, 모델이 실패해도 정해진 문장으로 꼭 전한다.
        # 전할 약속이 없으면 말 걸기를 건너뛴다. 아무것도 저장하지 않으니 다음에 앱을 열 때 다시 시도한다.
        # 제공사가 키를 거부했으면(틀린 키, 한도) 그 이유를 notice 로 화면에 알린다. 오류 원문은 쓰지 않는다.
        notice = provider_error_notice(error)
        log("ERROR", "먼저 말 걸기 실패", error=type(error).__name__, status=provider_status(error), reminders=len(due))
        if not due:
            return {"notice": notice} if notice else None
        text = GREETING_FALLBACK
    else:
        notice = None
    finally:
        call = last_call()
        trace.update(**tracing.generation_fields(call, model_name), **({"output": call["output"]} if call else {}))
        trace.end()
    saved = store.add_message(uid, "assistant", text, {"action": "greeting", "reminders": [r["id"] for r in due],
                                                       "trace_id": trace.trace_id})
    log("INFO", "먼저 말 걸기", reminders=len(due))
    return {"id": saved["id"], "text": text, "reminders": [r["text"] for r in due], "notice": notice}
