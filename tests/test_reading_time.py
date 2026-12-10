"""읽기 시간 단위 테스트 — 글자수 ÷ 분당 속도, 올림 (DESIGN §5 비용 최적화).

경계값으로 본다. 딱 떨어지는 값(1000자 ÷ 500)만으로는 올림·내림·반올림을 구분할 수 없다.
"""

import inspect

import pytest

from app.reading_time import estimate_reading_time

# 분당 글자수 기본값을 함수에서 직접 읽는다 — 숫자를 여기에 다시 적으면 기본값이 바뀔 때
# 테스트가 엉뚱한 경계를 보게 된다.
CPM: int = inspect.signature(estimate_reading_time).parameters["chars_per_min"].default


@pytest.mark.parametrize(
    ("chars", "expected"),
    [
        (0, 0),  # 빈 글은 0분
        (1, 1),  # 한 글자라도 있으면 최소 1분 (내림·반올림이면 0)
        (CPM - 1, 1),
        (CPM, 1),  # 정확히 1분 분량
        (CPM + 1, 2),  # 한 글자 넘으면 올림 (내림·반올림이면 1)
        (CPM + CPM // 2, 2),  # 1.5분 → 2
        (2 * CPM, 2),
        (2 * CPM + 1, 3),
    ],
)
def test_reading_time_rounds_up_at_boundaries(chars, expected):
    assert estimate_reading_time("가" * chars) == expected


@pytest.mark.parametrize(
    ("chars", "chars_per_min", "expected"),
    [(3, 2, 2), (4, 2, 2), (5, 2, 3), (1, 1000, 1)],
)
def test_reading_time_uses_given_speed(chars, chars_per_min, expected):
    assert estimate_reading_time("가" * chars, chars_per_min) == expected
