"""점수 함수 단위 테스트 — Jaccard 값 + 적용 정책(정규화·top-N·score>0·동점).

성공 기준의 정규화 케이스(대소문자·한/영 별칭)와 "미겹침 콘텐츠 미포함"을 검증한다.
"""

from datetime import UTC, datetime

import pytest

from app.scoring.jaccard import jaccard
from app.scoring.service import Candidate, score_and_select


def test_jaccard_values():
    assert jaccard({"a", "b"}, {"b", "c"}) == 1 / 3
    assert jaccard({"a"}, {"a"}) == 1.0
    assert jaccard({"a"}, {"b"}) == 0.0
    assert jaccard(set(), set()) == 0.0


@pytest.mark.parametrize(
    ("top_n", "expected_ids"),
    [
        (1, [1]),
        (2, [1, 4]),  # 양수 후보 4건 중 2건만 — 자르기가 없으면 4건이 나온다
        (3, [1, 4, 2]),
        (4, [1, 4, 2, 5]),
        (10, [1, 4, 2, 5]),  # N이 후보보다 커도 있는 만큼만
    ],
)
def test_filters_zero_and_limits_top_n(top_n, expected_ids):
    interests = {"python", "docker"}
    # 입력 순서를 점수 순서와 일부러 어긋나게 둔다 — 정렬 없이 앞에서 자르면 틀린다
    candidates = [
        Candidate(2, ["python", "go"], None),  # 1/3
        Candidate(3, ["java"], None),  # 0 → 제외
        Candidate(5, ["docker", "go", "rust"], None),  # 1/4
        Candidate(1, ["python", "docker"], None),  # 2/2 = 1.0
        Candidate(4, ["python"], None),  # 1/2
    ]
    selections = score_and_select(candidates=candidates, interests=interests, top_n=top_n)

    # 정확한 순서와 길이까지 본다 — 안 겹치는 3번은 어떤 N에서도 없다 (성공 기준)
    assert [s.content_id for s in selections] == expected_ids
    assert [s.score for s in selections] == [1.0, 1 / 2, 1 / 3, 1 / 4][: len(expected_ids)]


def test_no_positive_score_returns_empty():
    # 관심사는 있지만 겹치는 글이 하나도 없는 날 → 빈 리스트(발송 스킵의 근거)
    candidates = [Candidate(1, ["java"], None), Candidate(2, [], None), Candidate(3, ["go"], None)]
    assert score_and_select(candidates=candidates, interests={"python"}, top_n=5) == []


def test_normalization_case_and_korean_alias_match():
    # 관심사 "Docker"(대문자) ↔ 콘텐츠 "도커"(한글 별칭) → 같은 canonical → 매칭
    selections = score_and_select(
        candidates=[Candidate(1, ["도커"], None)], interests={"Docker"}, top_n=5
    )
    assert len(selections) == 1
    assert selections[0].score == 1.0


def test_tiebreak_by_published_at_desc():
    interests = {"python"}
    older = Candidate(1, ["python"], datetime(2026, 6, 1, tzinfo=UTC))
    newer = Candidate(2, ["python"], datetime(2026, 6, 10, tzinfo=UTC))
    selections = score_and_select(candidates=[older, newer], interests=interests, top_n=5)
    assert [s.content_id for s in selections] == [2, 1]  # 동점이면 최신 먼저


@pytest.mark.parametrize("order", [[0, 1, 2], [2, 1, 0], [1, 2, 0]])
def test_tiebreak_treats_missing_published_at_as_oldest(order):
    # 발행일 없는 글은 "가장 오래된 것"으로 취급 → 동점이면 맨 뒤. 입력 순서와 무관해야 한다
    pool = [
        Candidate(1, ["python"], None),
        Candidate(2, ["python"], datetime(2026, 6, 10, tzinfo=UTC)),
        Candidate(3, ["python"], datetime(2020, 1, 1, tzinfo=UTC)),
    ]
    selections = score_and_select(
        candidates=[pool[i] for i in order], interests={"python"}, top_n=5
    )
    assert [s.content_id for s in selections] == [2, 3, 1]


def test_tiebreak_missing_published_at_loses_top_n_slot():
    # 동점 처리는 순서만이 아니라 "누가 잘리는가"도 정한다
    undated = Candidate(1, ["python"], None)
    dated = Candidate(2, ["python"], datetime(2026, 6, 10, tzinfo=UTC))
    selections = score_and_select(candidates=[undated, dated], interests={"python"}, top_n=1)
    assert [s.content_id for s in selections] == [2]


@pytest.mark.parametrize("order", [[0, 1, 2], [2, 1, 0], [1, 2, 0]])
def test_full_tie_falls_back_to_content_id(order):
    # 점수도 발행 시각도 같으면 content_id 오름차순. 이 마지막 기준이 없으면 순서가
    # 입력 순서(=DB가 돌려준 순서)에 맡겨져 top-N 경계에서 잘리는 글이 실행마다 달라진다
    when = datetime(2026, 6, 1, tzinfo=UTC)
    pool = [Candidate(cid, ["python"], when) for cid in (7, 3, 5)]
    selections = score_and_select(
        candidates=[pool[i] for i in order], interests={"python"}, top_n=2
    )
    assert [s.content_id for s in selections] == [3, 5]


def test_empty_interests_returns_nothing():
    selections = score_and_select(
        candidates=[Candidate(1, ["python"], None)], interests=set(), top_n=5
    )
    assert selections == []
