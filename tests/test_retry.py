"""재시도 백오프 단위 테스트 — 결정론적 값과 full jitter의 범위 (DESIGN §5).

full jitter는 LLM 429 재시도가 한꺼번에 몰리는 것(thundering herd)을 흩뿌리는 장치다.
상수로 바뀌어도 다른 테스트는 전부 통과하므로, "무작위 범위가 무엇인가"를 여기서 못 박는다.

현재 구현의 상한은 base·2**(attempt-1)이다(attempt는 1부터). DESIGN §5는
base × 2**attempt로 적고 있어 문서와 한 단계 어긋난다 — 이 테스트는 코드의 현재 동작을 고정한다.
"""

import random

import pytest

import app.retry as retry_module
from app.retry import deterministic_backoff, full_jitter

# --- deterministic_backoff --------------------------------------------------


@pytest.mark.parametrize(
    ("attempt", "expected"),
    [
        (1, 2.0),  # 첫 재시도는 base 그대로
        (2, 4.0),
        (3, 8.0),
        (4, 16.0),
        # 상한(cap)이 없다 — 지수가 그대로 자란다. 실제로는 잡의 MAX_TRIES가 attempt를 묶는다
        (10, 1024.0),
    ],
)
def test_deterministic_backoff_doubles_per_attempt(attempt, expected):
    assert deterministic_backoff(attempt) == expected


@pytest.mark.parametrize(
    ("attempt", "base", "expected"),
    [(1, 0.5, 0.5), (3, 0.5, 2.0), (2, 10.0, 20.0)],
)
def test_deterministic_backoff_scales_with_base(attempt, base, expected):
    assert deterministic_backoff(attempt, base=base) == expected


def test_deterministic_backoff_has_no_randomness():
    # RSS·발송 경로는 일부러 무작위화하지 않는다 — 같은 입력이면 항상 같은 값
    assert {deterministic_backoff(3) for _ in range(50)} == {8.0}


# --- full_jitter ------------------------------------------------------------


@pytest.mark.parametrize(
    ("attempt", "base", "cap"),
    [
        (1, 2.0, 2.0),
        (2, 2.0, 4.0),
        (3, 2.0, 8.0),
        (4, 2.0, 16.0),
        (3, 0.5, 2.0),
    ],
)
def test_full_jitter_draws_uniformly_between_zero_and_cap(monkeypatch, attempt, base, cap):
    # 난수원을 가로채 "어떤 범위로 뽑는가"를 직접 본다. 반환값만 보면 범위가 틀려도 모른다
    calls: list[tuple[float, float]] = []

    def fake_uniform(low: float, high: float) -> float:
        calls.append((low, high))
        return 0.123

    monkeypatch.setattr(retry_module.random, "uniform", fake_uniform)

    assert full_jitter(attempt, base=base) == 0.123  # 뽑은 값을 가공 없이 돌려준다
    assert calls == [(0, cap)]  # 하한 0(full jitter), 상한은 base·2**(attempt-1)


@pytest.mark.parametrize("attempt", [1, 2, 3, 4])
def test_full_jitter_cap_equals_deterministic_backoff(monkeypatch, attempt):
    # 두 경로의 지수 곡선은 같고, 차이는 무작위화 여부뿐이다
    monkeypatch.setattr(retry_module.random, "uniform", lambda low, high: high)
    assert full_jitter(attempt) == deterministic_backoff(attempt)


@pytest.mark.parametrize(("attempt", "cap"), [(1, 2.0), (2, 4.0), (3, 8.0)])
def test_full_jitter_samples_stay_within_cap_and_actually_spread(monkeypatch, attempt, cap):
    # 시드를 고정해 재현 가능하게 하되, 실제 난수원으로 성질을 확인한다
    monkeypatch.setattr(retry_module, "random", random.Random(20261210))
    samples = [full_jitter(attempt) for _ in range(2000)]

    assert all(0 <= s <= cap for s in samples)
    # 상수로 바뀌면 여기서 걸린다 — 재시도가 흩어져야 herd가 풀린다
    assert len(set(samples)) > 1900
    # [0, cap] 전체에 퍼지는지: 아래쪽 절반·위쪽 절반 모두에 충분히 떨어진다
    lower = sum(1 for s in samples if s < cap / 2)
    assert 800 < lower < 1200
    assert min(samples) < cap * 0.05
    assert max(samples) > cap * 0.95
