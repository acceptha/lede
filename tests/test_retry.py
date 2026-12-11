"""재시도 백오프 단위 테스트 — 결정론적 값, full jitter의 범위, 429 대기 시간 (DESIGN §5).

full jitter는 LLM 429 재시도가 한꺼번에 몰리는 것(thundering herd)을 흩뿌리는 장치다.
상수로 바뀌어도 다른 테스트는 전부 통과하므로, "무작위 범위가 무엇인가"를 여기서 못 박는다.

상한은 min(cap, base·2**(attempt-1))이다(attempt는 1부터). DESIGN §5도 같은 식으로 적는다.
LLM 경로의 기본 base는 30초(분 단위 rate limit 창과 같은 자릿수 — 측정값이 아니라 출발값),
발송 경로(deterministic_backoff)의 기본 base는 2초로 서로 다르다.
"""

import random
from datetime import UTC, datetime

import pytest

import app.retry as retry_module
from app.llm.provider import parse_retry_after
from app.retry import (
    LLM_BACKOFF_BASE_SECONDS,
    LLM_BACKOFF_CAP_SECONDS,
    RETRY_AFTER_CAP_SECONDS,
    deterministic_backoff,
    full_jitter,
    rate_limit_delay,
)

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


def _capture_uniform(monkeypatch, value: float = 0.123) -> list[tuple[float, float]]:
    """난수원을 가로채 "어떤 범위로 뽑는가"를 직접 본다. 반환값만 보면 범위가 틀려도 모른다."""
    calls: list[tuple[float, float]] = []

    def fake_uniform(low: float, high: float) -> float:
        calls.append((low, high))
        return value

    monkeypatch.setattr(retry_module.random, "uniform", fake_uniform)
    return calls


def test_llm_backoff_constants_are_on_the_order_of_a_rate_limit_window():
    # 값을 고정한다 — 바꾸면 DESIGN §5와 app/config.py의 "최악 대기" 계산도 같이 고쳐야 한다.
    # 예전 base 2초는 세 번의 대기 합이 최대 14초라 재시도를 같은 1분 창 안에서 다 썼다.
    assert LLM_BACKOFF_BASE_SECONDS == 30.0
    assert LLM_BACKOFF_CAP_SECONDS == 300.0
    assert RETRY_AFTER_CAP_SECONDS == 600.0


@pytest.mark.parametrize(
    ("attempt", "upper"),
    [
        (1, 30.0),  # 첫 재시도의 상한은 base 그대로(지수가 attempt-1)
        (2, 60.0),
        (3, 120.0),  # MAX_TRIES=4에서 쓰는 마지막 대기
        (4, 240.0),
        (5, 300.0),  # 480이 아니라 cap
        (12, 300.0),
    ],
)
def test_full_jitter_default_range_grows_from_base_and_stops_at_cap(monkeypatch, attempt, upper):
    calls = _capture_uniform(monkeypatch)
    assert full_jitter(attempt) == 0.123  # 뽑은 값을 가공 없이 돌려준다
    assert calls == [(0, upper)]  # 하한 0(full jitter)


@pytest.mark.parametrize(
    ("attempt", "base", "cap", "upper"),
    [(1, 2.0, 100.0, 2.0), (3, 2.0, 100.0, 8.0), (3, 0.5, 100.0, 2.0), (4, 2.0, 10.0, 10.0)],
)
def test_full_jitter_uses_given_base_and_cap(monkeypatch, attempt, base, cap, upper):
    calls = _capture_uniform(monkeypatch)
    full_jitter(attempt, base=base, cap=cap)
    assert calls == [(0, upper)]


@pytest.mark.parametrize("attempt", [1, 2, 3, 4])
def test_full_jitter_upper_bound_follows_the_same_curve_as_deterministic(monkeypatch, attempt):
    # 두 경로의 지수 곡선은 같고(cap 아래에서), 차이는 무작위화 여부와 base뿐이다
    monkeypatch.setattr(retry_module.random, "uniform", lambda low, high: high)
    assert full_jitter(attempt) == deterministic_backoff(attempt, LLM_BACKOFF_BASE_SECONDS)


@pytest.mark.parametrize(("attempt", "upper"), [(1, 30.0), (2, 60.0), (3, 120.0)])
def test_full_jitter_samples_stay_within_range_and_actually_spread(monkeypatch, attempt, upper):
    # 시드를 고정해 재현 가능하게 하되, 실제 난수원으로 성질을 확인한다
    monkeypatch.setattr(retry_module, "random", random.Random(20261210))
    samples = [full_jitter(attempt) for _ in range(2000)]

    assert all(0 <= s <= upper for s in samples)
    # 상수로 바뀌면 여기서 걸린다 — 재시도가 흩어져야 herd가 풀린다
    assert len(set(samples)) > 1900
    # [0, upper] 전체에 퍼지는지: 아래쪽 절반·위쪽 절반 모두에 충분히 떨어진다
    lower = sum(1 for s in samples if s < upper / 2)
    assert 800 < lower < 1200
    assert min(samples) < upper * 0.05
    assert max(samples) > upper * 0.95


# --- rate_limit_delay: retry-after를 하한으로 -----------------------------------


@pytest.mark.parametrize("retry_after", [None, 0, 0.0, -5.0])
def test_rate_limit_delay_without_retry_after_is_just_jitter(monkeypatch, retry_after):
    calls = _capture_uniform(monkeypatch, 7.5)
    assert rate_limit_delay(2, retry_after) == 7.5
    assert calls == [(0, 60.0)]


def test_rate_limit_delay_uses_retry_after_as_lower_bound(monkeypatch):
    # jitter가 0으로 뽑혀도 서버가 말한 시간만큼은 기다린다 — 그보다 일찍 가면 또 429다
    _capture_uniform(monkeypatch, 0.0)
    assert rate_limit_delay(1, 45.0) == 45.0


def test_rate_limit_delay_adds_jitter_on_top_of_retry_after(monkeypatch):
    # max(retry_after, jitter)가 아니라 합이다. 같은 429를 받은 실행들은 retry_after가
    # 같아서, max면 retry_after가 jitter보다 클 때 모두 같은 시각에 돌아온다(herd 재현).
    calls = _capture_uniform(monkeypatch, 11.0)
    assert rate_limit_delay(3, 45.0) == 56.0
    assert calls == [(0, 120.0)]  # jitter 범위는 retry_after와 무관하게 시도 횟수로 정해진다


def test_rate_limit_delay_caps_an_unreasonable_retry_after(monkeypatch):
    # 헤더는 남이 주는 값이다 — 86400이 와도 잡을 하루 미루지 않는다
    _capture_uniform(monkeypatch, 1.0)
    assert rate_limit_delay(1, 86_400.0) == RETRY_AFTER_CAP_SECONDS + 1.0


def test_rate_limit_delay_never_goes_below_retry_after_with_real_randomness(monkeypatch):
    monkeypatch.setattr(retry_module, "random", random.Random(7))
    samples = [rate_limit_delay(1, 20.0) for _ in range(500)]
    assert all(20.0 <= s <= 50.0 for s in samples)
    assert len(set(samples)) > 450  # 하한 위에서 여전히 흩어진다


# --- parse_retry_after: 429 응답 헤더 → 초 --------------------------------------

_NOW = datetime(2026, 12, 11, 0, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"retry-after": "30"}, 30.0),
        ({"retry-after": "1.5"}, 1.5),  # 비표준 소수도 받는다(SDK와 같은 관용)
        ({"retry-after-ms": "2500"}, 2.5),
        ({"retry-after-ms": "2500", "retry-after": "60"}, 2.5),  # ms가 우선
        ({"retry-after-ms": "junk", "retry-after": "60"}, 60.0),  # ms를 못 읽으면 초로
        ({"retry-after": "Fri, 11 Dec 2026 00:01:30 GMT"}, 90.0),  # HTTP 날짜
        ({"retry-after": "Fri, 11 Dec 2026 00:00:00 GMT"}, None),  # 이미 지난 시각
        ({"retry-after": "Thu, 10 Dec 2026 23:00:00 GMT"}, None),
        ({"retry-after": "0"}, None),
        ({"retry-after": "-3"}, None),
        ({"retry-after": "nan"}, None),
        ({"retry-after": "inf"}, None),
        ({"retry-after": "soon"}, None),
        ({"retry-after": ""}, None),
        ({}, None),
    ],
)
def test_parse_retry_after(headers, expected):
    assert parse_retry_after(headers, now=_NOW) == expected


def test_parse_retry_after_without_headers_is_none():
    assert parse_retry_after(None) is None
