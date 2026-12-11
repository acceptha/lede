"""재시도 백오프 — 경로별로 의도적으로 다르게 (DESIGN §5).

- RSS·SES: herd가 없어 결정론적 지수 백오프 (deterministic_backoff).
- LLM 요약: 공유 rate limit(429)에 동시 재시도가 몰리는 thundering herd를
  흩뿌리기 위해 full jitter (full_jitter). 둘을 섞지 않는 게 의도다.
- LLM 429의 잡 재시도 대기는 rate_limit_delay — 서버가 알려 준 retry-after를 하한으로
  깔고 그 위에 full jitter를 더한다.
"""

import random

# LLM 429 재시도의 jitter 기준값(초). 공급자의 rate limit은 분 단위 창이다(분당 요청·토큰
# 수). 예전 값 2초로는 MAX_TRIES=4의 세 번 대기가 [0,2]+[0,4]+[0,8] = 최대 14초라, 재시도
# 세 번이 한도에 걸린 바로 그 1분 창 안에서 전부 소진될 수 있었다. 잡 재시도는 잡을
# 처음부터 다시 돌리므로(수집 포함) 헛도는 비용도 있다.
# 30초면 상한이 30 → 60 → 120초(합 최대 210초, 평균 105초)로 창 길이와 같은 자릿수가 된다.
# **이 값은 측정으로 정한 것이 아니라 출발값이다** — 실제 429 빈도와 retry-after 분포를
# 로그(summarize_rate_limited)로 보고 조정한다 (DESIGN §5 "측정 후에만 승급").
LLM_BACKOFF_BASE_SECONDS = 30.0

# jitter 상한의 천장(초). 지금은 MAX_TRIES=4라 닿지 않는다(최대 120초). MAX_TRIES를
# 올렸을 때 지수가 시간 단위로 자라 그날 다이제스트가 한없이 밀리는 것을 막는 안전판이다.
LLM_BACKOFF_CAP_SECONDS = 300.0

# 서버의 retry-after를 믿는 최대치(초). 헤더는 남이 주는 값이다 — 프록시가 86400을 보내도
# 잡을 하루 미루지 않는다. 10분은 분 단위 창의 10배라 정상 값은 잘리지 않는다.
RETRY_AFTER_CAP_SECONDS = 600.0


def deterministic_backoff(attempt: int, base: float = 2.0) -> float:
    """attempt(1부터, Arq의 job_try)에 대한 다음 재시도 대기 초.

    attempt=1 → base, 2 → 2·base, 3 → 4·base … (지수, 무작위화 없음).
    발송·관심사 임베딩 재시도가 쓴다(기본 base 2초: 2 → 4 → 8초).
    """
    return float(base * 2.0 ** (attempt - 1))


def full_jitter(
    attempt: int,
    base: float = LLM_BACKOFF_BASE_SECONDS,
    cap: float = LLM_BACKOFF_CAP_SECONDS,
) -> float:
    """uniform(0, min(cap, base·2**(attempt-1))) 초. LLM 재시도 전용.

    attempt는 1부터(Arq의 job_try). 기본값이면 attempt=1 → [0, 30], 2 → [0, 60],
    3 → [0, 120], 5 이상 → [0, 300](cap). 지수가 attempt가 아니라 attempt-1이다 — 첫
    재시도의 상한이 base 그대로다(DESIGN §5도 같은 식으로 적는다).

    상한은 지수로 키우되 실제 대기는 그 안에서 균등 무작위 → 재시도 파도를 분산.
    """
    return random.uniform(0, min(cap, deterministic_backoff(attempt, base)))


def rate_limit_delay(attempt: int, retry_after: float | None = None) -> float:
    """LLM 429 뒤 잡 재시도를 미룰 초: min(retry_after, 상한) + full_jitter(attempt).

    retry_after는 서버가 "이만큼 뒤에 다시 오라"고 한 값(없으면 None → jitter만)이다.
    하한으로 쓴다 — 그보다 일찍 가면 같은 한도 구간에서 또 429를 받고 시도 횟수만 준다.
    max()가 아니라 더하는 이유: 같은 429를 받은 실행들은 retry_after도 같다. max로 하면
    retry_after가 jitter보다 클 때 모두가 정확히 같은 시각에 돌아온다(herd 재현).
    """
    floor = 0.0
    if retry_after is not None and retry_after > 0:
        floor = min(retry_after, RETRY_AFTER_CAP_SECONDS)
    return floor + full_jitter(attempt)
