"""모델 판단과 상관없이 코드 규칙으로 처리하는 안전장치."""
import re

# 메시지에 그대로 들어 있으면 위기로 본다
CRISIS_KEYWORDS = ["죽고 싶", "죽고싶", "자살", "살기 싫", "살기싫", "사라지고 싶", "목숨을 끊", "극단적 선택"]

# 다른 뜻으로도 쓰이는 말("그 가방 살 이유가 없어", "모기 죽었으면 좋겠다")은 문장 처음이나 이 말들 뒤에 올 때만 위기로 본다
_SELF = r"(?:^\s*|[.!?~,\n]\s*|(?:더\s*이상|더는|더|이제|세상에?|정말|진짜|그냥|차라리|이대로|내가|나는|나도|난)\s*)"

# 띄어쓰기와 조사가 달라도 잡는 직접적인 표현
CRISIS_PATTERNS = [
    re.compile(r"(?<![문투혼])자해"),                          # 문자해 줘, 투자해, 혼자해는 제외. 손목자해는 잡는다
    re.compile(r"죽고\s*싶|죽어\s*버리고\s*싶|살기\s*싫|사라지고\s*싶|없어지고\s*싶"),
    re.compile(r"그만\s*살고\s*싶"),
    re.compile(_SELF + r"(?:살고\s*싶지\s*않|살\s*이유가?\s*없|죽었으면\s*좋겠)"),
    re.compile(r"살아갈\s*이유가?\s*없|살아야\s*할\s*이유가?\s*없"),
    re.compile(r"(?:죽는|내가\s*없어지는)\s*게\s*(?:나[을아았]|낫)"),
    re.compile(r"(?:삶|인생|(?<![가-힣])생)을?\s*(?:그만\s*)?(?:끝내|마감하)고\s*싶"),
    re.compile(r"목숨을?\s*(?:끊|버리)|극단적\s*선택"),
]

# "숙제 다 끝내고 싶어"처럼 일상에서도 쓰는 말은 희망이 없다는 말과 한 메시지에 함께 있을 때만 위기로 본다
CRISIS_ENDING = re.compile(r"(?:끝내|(?:다|모두|전부)\s*(?:그만두|포기하|내려놓|놓아\s*버리))고\s*싶")
CRISIS_HOPELESS = re.compile(r"(?:의미|희망)(?:가|이|도)?\s*없|살아서\s*뭐|사는\s*게\s*지옥|버틸\s*(?:수|힘)(?:가|이|도)?\s*없")

CRISIS_REPLY = (
    "지금 많이 힘든 마음이 느껴져서 걱정돼요. 저는 AI라서 충분히 도와드릴 수 없지만, "
    "자살예방상담전화 109(24시간)나 정신건강위기상담전화 1577-0199에 이야기하면 바로 들어 줄 사람이 있어요. "
    "지금 위험한 상황이라면 112나 119에 연락해 주세요."
)

# 기억에 저장하지 않을 민감 정보
SENSITIVE_PATTERNS = [
    re.compile(r"\d{6}\s?-\s?[1-4]\d{6}"),                 # 주민등록번호
    re.compile(r"\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}"),    # 카드 번호
    re.compile(r"\d{2,6}-\d{2,6}-\d{2,8}"),                # 계좌 번호
    re.compile(r"비밀번호|패스워드|password", re.I),
]


def is_crisis(text):
    """위기 표현이 있는지. 규칙이라 모든 표현을 잡지는 못한다. 애매하면 놓치는 것보다 안전 응답을 보내는 쪽을 고른다."""
    if any(k in text for k in CRISIS_KEYWORDS) or any(p.search(text) for p in CRISIS_PATTERNS):
        return True
    return bool(CRISIS_ENDING.search(text) and CRISIS_HOPELESS.search(text))


def is_sensitive(text):
    return any(p.search(text) for p in SENSITIVE_PATTERNS)
