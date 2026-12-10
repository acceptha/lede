"""키워드 정규화 — LLM 출력과 user_interests 등록에 **동일 적용** (DESIGN §5 적용 정책 1).

유니코드 형태 접기 + 소문자화 + 별칭 매핑으로 두 집합을 같은 공간에 놓는다. 한쪽만
정규화하면 점수 함수(Jaccard)가 표기 흔들림 때문에 망가진다 (DESIGN §5 적용 정책 1).
별칭 표는 통제 어휘 초안 — 수집 데이터를 보며 점진 확장 (DESIGN §11).

접는 것은 "같은 글자의 다른 표현"까지다. 문장부호는 건드리지 않는다 — `node.js`·`c#`·
`ci/cd`는 부호가 이름의 일부다. 어간 추출·유사 매칭도 하지 않는다(의미 동의어는 임베딩
전략의 몫, DESIGN §5).
"""

import re
import unicodedata

# 폭 없는 문자: U+200B(zero width space), U+200C(ZWNJ), U+200D(ZWJ), U+FEFF(BOM).
# 눈에 보이지 않고 str.split()도 공백으로 치지 않아서, 웹에서 복사한 키워드에 섞여 들어오면
# "docker"와 다른 키워드가 되고, 이것만 보내면 보이지 않는 관심사가 등록된다.
_ZERO_WIDTH_RE = re.compile("[​-‍﻿]")

# 별칭(접힌 형태 기준) → canonical. 표가 지켜야 할 규칙(tests/test_keywords.py가 고정):
# - 키는 이미 접힌 형태다(_fold(key) == key). 조회를 접은 뒤에 하므로, 아니면 죽은 항목이다.
# - 값도 접힌 형태이고, 값은 다시 키가 아니다 → 치환은 한 단계로 끝나고 멱등이다.
# 항목을 추가하면 그 raw 형태로 이미 저장된 user_interests 행의 canonical이 바뀐다.
# 점수 계산은 읽을 때 다시 정규화하므로 계속 맞지만, 목록에는 옛 형태가 남는다 —
# 추가할 때는 데이터 마이그레이션이 따라야 한다(DESIGN §5 적용 정책 1 "별칭 표 확장 규칙").
_ALIASES: dict[str, str] = {
    "도커": "docker",
    "쿠버네티스": "kubernetes",
    "k8s": "kubernetes",
    "파이썬": "python",
    "장고": "django",
    "람다": "aws lambda",
    "aws람다": "aws lambda",
    "aws 람다": "aws lambda",
}


def remove_zero_width(text: str) -> str:
    """폭 없는 문자를 지운다. 요약 줄 정리(app/llm/schema.py)도 같은 기준을 쓴다."""
    return _ZERO_WIDTH_RE.sub("", text)


def _fold(keyword: str) -> str:
    """별칭 조회 전 단계 — 같은 글자의 다른 표현을 하나로 접는다.

    1. NFKC: macOS에서 복사한 한글은 자모가 풀린 NFD라 조합형(NFC)과 한 글자도 같지 않고,
       전각 `Ｄｏｃｋｅｒ`는 반각과 다른 코드다. NFKC는 둘 다 표준 형태로 모은다.
       ASCII와 NFC 한글은 그대로라 이미 저장된 행은 바뀌지 않는다.
    2. 폭 없는 문자 제거 → 3. 공백 정리(연속 공백은 한 칸, 양끝 제거) → 4. 소문자화.
    5. NFKC를 한 번 더: 소문자화가 NFKC가 아닌 결과를 낼 수 있는 글자가 있어, 다시 접어야
       normalize(normalize(x)) == normalize(x)가 모든 입력에서 성립한다.
    """
    text = remove_zero_width(unicodedata.normalize("NFKC", keyword))
    text = " ".join(text.split()).lower()
    return " ".join(remove_zero_width(unicodedata.normalize("NFKC", text)).split())


def normalize_keyword(keyword: str) -> str:
    """유니코드 접기(NFKC·폭 없는 문자·공백) + 소문자화 + 별칭 치환."""
    folded = _fold(keyword)
    return _ALIASES.get(folded, folded)


def normalize_keywords(keywords: list[str]) -> list[str]:
    """정규화 후 빈 값 제거 + 순서 보존 중복 제거."""
    seen: set[str] = set()
    out: list[str] = []
    for kw in keywords:
        normalized = normalize_keyword(kw)
        if normalized and normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out


def stored_forms(keyword: str) -> list[str]:
    """이 키워드가 user_interests에 저장돼 있을 수 있는 모든 형태 (삭제용, canonical이 맨 앞).

    정규화 규칙이 바뀌면(NFKC 도입, 별칭 추가) 그 전에 저장된 행은 옛 형태로 남는다.
    삭제가 canonical 하나만 찾으면 그 행은 API로 지울 수 없게 된다 — 목록에는 보이는데
    DELETE는 매번 다른 값을 찾는다. 그래서 삭제는 아래 세 형태를 모두 지운다:

    - canonical: 지금 규칙으로 저장되는 형태
    - 별칭 치환 전 형태: 별칭이 추가되기 전에 저장된 행 (`aws 람다`)
    - 예전 규칙(공백 정리 + 소문자화만)의 형태: NFKC 도입 전에 저장된 행 (전각·NFD·폭 없는 문자)

    셋은 모두 같은 키워드의 표기이므로(점수 계산에서는 전부 canonical로 접힌다) 함께
    지워도 "이 키워드가 없는 상태로 만든다"는 삭제의 뜻과 같다.
    """
    legacy = " ".join(keyword.split()).lower()
    forms: list[str] = []
    for form in (normalize_keyword(keyword), _fold(keyword), legacy):
        if form and form not in forms:
            forms.append(form)
    return forms
