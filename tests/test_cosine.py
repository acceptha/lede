"""코사인 유사도·랭킹 단위 테스트 (순수, 네트워크/DB 0)."""

from datetime import UTC, datetime

import pytest

from app.scoring.cosine import cosine_similarity, mean_vector, rank_by_cosine
from app.scoring.service import EmbeddedCandidate, Selection


def test_identical_vectors_is_one():
    assert cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)


def test_orthogonal_is_zero():
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


def test_opposite_is_negative():
    assert cosine_similarity([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)


def test_zero_vector_is_zero():
    assert cosine_similarity([0.0, 0.0], [1.0, 1.0]) == 0.0


def test_dimension_mismatch_raises():
    with pytest.raises(ValueError):
        cosine_similarity([1.0], [1.0, 2.0])


def test_mean_vector_is_centroid():
    assert mean_vector([[1.0, 0.0], [0.0, 2.0]]) == [0.5, 1.0]


def test_mean_vector_empty():
    assert mean_vector([]) == []


@pytest.mark.parametrize(
    "vectors",
    [
        [[1.0, 0.0], [1.0]],  # 뒤가 짧다 — 예전에는 IndexError
        [[1.0], [1.0, 0.0]],  # 뒤가 길다 — 예전에는 뒤 성분이 말없이 버려졌다
        [[1.0, 0.0], []],
    ],
)
def test_mean_vector_rejects_ragged_vectors(vectors):
    with pytest.raises(ValueError, match="차원 불일치"):
        mean_vector(vectors)


def test_rank_rejects_query_of_another_dimension():
    # 길이가 다른 벡터끼리는 IndexError나 잘린 내적이 아니라 이름 있는 오류로 끊는다
    with pytest.raises(ValueError, match="차원 불일치"):
        rank_by_cosine([1.0, 0.0, 0.0], [EmbeddedCandidate(1, [1.0, 0.0], None)], top_n=1)


def test_rank_orders_by_similarity_desc_and_top_n():
    query = [1.0, 0.0]
    candidates = [
        EmbeddedCandidate(1, [0.0, 1.0], None),  # 직교 → 0
        EmbeddedCandidate(2, [1.0, 0.0], None),  # 동일 → 1
        EmbeddedCandidate(3, [1.0, 1.0], None),  # 45도 → ~0.707
    ]
    ranked = rank_by_cosine(query, candidates, top_n=2)
    # Jaccard 경로와 같은 타입(Selection)을 돌려준다 — 호출부가 전략별로 분기하지 않게
    assert all(isinstance(s, Selection) for s in ranked)
    assert [s.content_id for s in ranked] == [2, 3]
    assert ranked[0].score == pytest.approx(1.0)


def test_rank_top_n_larger_than_candidates_returns_all():
    candidates = [EmbeddedCandidate(1, [1.0, 0.0], None), EmbeddedCandidate(2, [0.0, 1.0], None)]
    assert [s.content_id for s in rank_by_cosine([1.0, 0.0], candidates, top_n=10)] == [1, 2]


@pytest.mark.parametrize("order", [[0, 1, 2, 3], [3, 2, 1, 0], [2, 0, 3, 1]])
def test_rank_tiebreak_newest_first_then_undated_then_id(order):
    """점수가 같으면 published_at 최신순(DESIGN §5 적용 정책 2), 발행일 없는 글은 맨 뒤.

    같은 벡터 → 같은 점수. 입력 순서를 바꿔도 결과가 같아야 한다 — 입력 순서(=DB가 돌려준
    순서)에 기대면 top-N 경계에서 누가 잘리는지가 실행마다 달라진다.
    """
    same = [1.0, 0.0]
    pool = [
        EmbeddedCandidate(1, same, datetime(2026, 6, 1, tzinfo=UTC)),
        EmbeddedCandidate(2, same, datetime(2026, 6, 10, tzinfo=UTC)),
        EmbeddedCandidate(3, same, None),
        EmbeddedCandidate(4, [0.0, 1.0], datetime(2026, 6, 20, tzinfo=UTC)),  # 점수가 낮다
    ]
    ranked = rank_by_cosine([1.0, 0.0], [pool[i] for i in order], top_n=4)
    # 최신 글이어도 점수가 낮은 4번은 맨 뒤 — 발행일은 동점일 때만 본다
    assert [s.content_id for s in ranked] == [2, 1, 3, 4]


@pytest.mark.parametrize("order", [[0, 1, 2], [2, 1, 0], [1, 2, 0]])
def test_rank_full_tie_falls_back_to_content_id(order):
    # 점수도 발행 시각도 같으면 content_id 오름차순 → top-N 경계가 실행마다 같다
    when = datetime(2026, 6, 1, tzinfo=UTC)
    pool = [EmbeddedCandidate(cid, [1.0, 0.0], when) for cid in (7, 3, 5)]
    ranked = rank_by_cosine([1.0, 0.0], [pool[i] for i in order], top_n=2)
    assert [s.content_id for s in ranked] == [3, 5]
