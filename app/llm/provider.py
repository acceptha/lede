"""LLM provider 인터페이스 (DESIGN §3-5).

파이프라인 코드는 이 Protocol과 예외만 안다. 실제 SDK(anthropic 등)는
app/llm/providers/ 안의 구현체에서만 import한다. 테스트는 FakeProvider를 주입한다.

예외는 "누구 탓인가"로 나눈다 — 파이프라인의 처리가 여기서 갈린다:

    LLMError              이 글 때문에 난 실패(잘못된 출력, 400·413·422). dead-letter에 쌓는다.
    └ LLMTransientError   글 탓이 아닌 실패. dead-letter에 쌓지 않고 다음 실행으로 미룬다.
      │                   기본형은 공급자 쪽 일시 장애(연결 실패·타임아웃·408·409·5xx).
      ├ LLMRateLimitError 공유 rate limit(429). 잡 단위 full jitter 백오프 대상.
      └ LLMConfigError    설정·인증 문제(401·403·404 등). 어느 글을 보내도 같은 답이 온다.
                          그 실행의 요약을 즉시 접고 오류 로그를 한 줄 남긴다.

dead-letter는 "글 탓"만 받는다. 모델을 내려받지 않았거나(Ollama 404) API 키가 틀린 것
(401)을 글의 실패로 세면, 사흘 뒤 밀린 글이 전부 park되고 그 뒤로는 실행마다 0건을
보고하며 멀쩡해 보인다 — 일시 장애를 쌓지 않는 이유(DESIGN §5)와 같은 상황이다.

LLMConfigError가 LLMTransientError의 하위인 이유: "글 탓이 아니다 → dead-letter 금지"가
이 계열의 계약이다. 호출부가 LLMConfigError를 따로 잡지 않더라도 일시 장애로 처리되어
(연속 3회 뒤 중단) 글이 park되는 쪽으로는 떨어지지 않는다.

상태 코드 → 예외 변환은 두 공급자가 같은 표(classify_status)를 쓴다. 한쪽만 고치면
같은 404가 공급자에 따라 다르게 처리된다.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol

from app.llm.schema import LLMSummary


class LLMError(Exception):
    """LLM 호출 실패. 한 건 실패는 격리하고 계속 진행한다 (DESIGN §5)."""


class LLMTransientError(LLMError):
    """공급자 일시 장애 — 같은 글을 나중에 다시 보내면 성공할 수 있다."""


class LLMRateLimitError(LLMTransientError):
    """공유 rate limit(429). full jitter 백오프 대상 — 동시 재시도 파도 방지 (DESIGN §5).

    retry_after(초)는 서버가 429 응답의 `retry-after` 헤더로 알려 준 대기 시간이다(없으면
    None). 잡이 재시도를 미룰 때 이 값을 하한으로 쓴다 — 서버가 "60초 뒤"라고 했는데
    몇 초 뒤에 다시 부르면 같은 한도 구간 안에서 시도 횟수만 태운다.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMConfigError(LLMTransientError):
    """설정·인증 문제 — 이 공급자에 대한 요청은 어느 글이든 지금은 성공할 수 없다.

    예: API 키 없음·틀림(401), 권한 없음(403), 모델 이름 오타·모델 미설치(404).
    사람이 설정을 고쳐야 풀리므로 같은 실행에서 다음 글을 보내 볼 이유가 없다.
    """


# 글 때문에 거부된 것으로 보는 상태 코드 — 이것만 dead-letter로 간다.
# 400 잘못된 요청(본문이 요청을 깨뜨림), 413 본문이 너무 큼, 422 처리할 수 없는 내용.
# 허용 목록으로 둔 이유: 모르는 4xx를 "글 탓"으로 기본 처리하면 새 종류의 설정 문제가
# 나올 때마다 글이 park된다. 모르는 것은 글을 벌주지 않는 쪽(설정 문제)으로 보낸다.
CONTENT_STATUS_CODES = frozenset({400, 413, 422})

# 요청은 멀쩡한데 서버가 지금 처리하지 못한 것. 408(요청 타임아웃)·409(락 충돌)는
# Anthropic SDK의 재시도 판정(_base_client.py `_should_retry`)이 5xx·429와 함께 "다시
# 보내면 될 일"로 보는 코드다. SDK 재시도를 끄고(max_retries=0) 우리가 대신 판단하므로
# 같은 기준을 따른다.
_TRANSIENT_STATUS_CODES = frozenset({408, 409})


def classify_status(
    status: int, message: str, *, headers: Mapping[str, str] | None = None
) -> LLMError:
    """HTTP 오류 상태 → 파이프라인 예외. 두 공급자가 함께 쓰는 단일 분류표.

        429                → LLMRateLimitError (retry-after가 있으면 싣는다)
        408·409·5xx        → LLMTransientError (다음 실행으로 미룸, 연속 3회면 중단)
        400·413·422        → LLMError          (이 글의 실패 → dead-letter)
        그 밖의 4xx        → LLMConfigError    (401·403·404 등 → 실행을 즉시 접음)

    남는 한계: 400은 설정 문제일 수도 있다(예: 잘못된 요청 옵션, 크레딧 부족을 400으로
    주는 공급자). 상태 코드만으로는 가릴 수 없어 글 탓으로 둔다 — 그 경우 글은 park되지만
    dead_letters의 error에 원인이 남고 DELETE /dead-letters/{id}로 풀 수 있다.
    """
    if status == 429:
        return LLMRateLimitError(message, retry_after=parse_retry_after(headers))
    if status >= 500 or status in _TRANSIENT_STATUS_CODES:
        return LLMTransientError(message)
    if status in CONTENT_STATUS_CODES:
        return LLMError(message)
    return LLMConfigError(message)


def parse_retry_after(
    headers: Mapping[str, str] | None, *, now: datetime | None = None
) -> float | None:
    """`retry-after-ms`(밀리초) → `retry-after`(초 또는 HTTP 날짜) 순으로 읽어 초로 돌려준다.

    읽는 순서와 형식은 Anthropic SDK(_base_client.py `_parse_retry_after_header`)와 같다.
    헤더가 없거나 해석할 수 없거나 0 이하면 None — 호출부는 "서버가 알려 준 값 없음"으로
    보고 jitter만 쓴다. 상한은 여기서 두지 않는다(미루는 쪽 app/retry.py가 자른다).
    """
    if headers is None:
        return None
    seconds: float | None = None
    for name, per_second in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            seconds = float(value) / per_second
        except ValueError:
            continue
        break
    raw = headers.get("retry-after")
    if seconds is None and raw is not None:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or datetime.now(UTC))).total_seconds()
    # nan·inf는 비교가 거짓이 되거나 Arq의 defer 계산을 깨뜨린다 → 유한한 양수만 받는다
    if seconds is None or not (0 < seconds < float("inf")):
        return None
    return seconds


class LLMProvider(Protocol):
    async def summarize(self, *, title: str, body: str) -> LLMSummary: ...
