"""재시도 백오프 — 경로별로 의도적으로 다르게 (DESIGN §5).

- RSS·SES: herd가 없어 결정론적 지수 백오프 (deterministic_backoff).
- LLM 요약: 공유 rate limit(429)에 동시 재시도가 몰리는 thundering herd를
  흩뿌리기 위해 full jitter (full_jitter). 둘을 섞지 않는 게 의도다.
"""

import random


def deterministic_backoff(attempt: int, base: float = 2.0) -> float:
    """attempt(1부터, Arq의 job_try)에 대한 다음 재시도 대기 초.

    attempt=1 → base, 2 → 2·base, 3 → 4·base … (지수, 무작위화 없음).
    """
    return base * 2.0 ** (attempt - 1)


def full_jitter(attempt: int, base: float = 2.0) -> float:
    """uniform(0, base·2**(attempt-1)) 초. LLM 재시도 전용.

    attempt는 1부터(Arq의 job_try). 상한은 deterministic_backoff(attempt, base)와 같다:
    base=2.0이면 attempt=1 → [0, 2], 2 → [0, 4], 3 → [0, 8]. 상한(cap)은 따로 없다 —
    attempt는 잡의 MAX_TRIES가 묶는다.

    지수가 attempt가 아니라 attempt-1인 점에 주의: 첫 재시도의 상한이 2·base가 아니라
    base다. (DESIGN §5 본문은 base × 2**attempt로 적혀 있어 한 단계 어긋난다 — 이 함수의
    동작이 현행이고 tests/test_retry.py가 고정한다.)

    상한은 지수로 키우되 실제 대기는 그 안에서 균등 무작위 → 재시도 파도를 분산.
    """
    return random.uniform(0, deterministic_backoff(attempt, base))
