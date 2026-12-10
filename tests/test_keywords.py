"""키워드 정규화 단위 테스트 — 대소문자·한/영 별칭 (DESIGN §5 적용 정책 1).

이 함수는 LLM 키워드와 user_interests 양쪽에 똑같이 걸린다. 여기서 같은 값으로 접히지
않는 표기는 Jaccard에서 서로 다른 키워드가 되므로, 접지 않는 경우도 현재 동작으로 고정한다.
"""

import pytest

from app.keywords import normalize_keyword, normalize_keywords


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 소문자화
        ("Docker", "docker"),
        ("PYTHON", "python"),
        ("Node.js", "node.js"),
        ("C++", "c++"),
        # 한글 별칭 → canonical
        ("도커", "docker"),
        ("쿠버네티스", "kubernetes"),
        ("파이썬", "python"),
        ("장고", "django"),
        ("람다", "aws lambda"),
        ("AWS람다", "aws lambda"),  # 별칭 조회는 소문자화 뒤에 한다
        # 영문 별칭 → canonical (대소문자 무관)
        ("k8s", "kubernetes"),
        ("K8S", "kubernetes"),
        # canonical은 그대로 (멱등)
        ("docker", "docker"),
        ("kubernetes", "kubernetes"),
        ("aws lambda", "aws lambda"),
        # 주변·중간 공백 정리 — 탭·개행·전각 공백(U+3000)도 공백으로 본다
        ("  AWS   Lambda ", "aws lambda"),
        (" 도커 ", "docker"),
        ("Docker\t", "docker"),
        ("\n k8s \n", "kubernetes"),
        ("도커　", "docker"),
        ("aws　lambda", "aws lambda"),
        # 빈 값
        ("", ""),
        ("   ", ""),
    ],
)
def test_normalize_keyword(raw, expected):
    assert normalize_keyword(raw) == expected


@pytest.mark.parametrize(
    ("raw", "actual", "would_be_canonical"),
    [
        # 전각 영문은 반각으로 접지 않는다(NFKC 미적용) → "docker"와 다른 키워드가 된다
        ("Ｄｏｃｋｅｒ", "ｄｏｃｋｅｒ", "docker"),
        # 별칭 표는 "aws람다"(붙여 쓴 형태)만 안다 — 띄어 쓰면 매핑되지 않는다
        ("AWS 람다", "aws 람다", "aws lambda"),
        # "lambda" 단독은 별칭이 아니다 ("람다"는 aws lambda로 가는데 영문은 안 간다)
        ("Lambda", "lambda", "aws lambda"),
        # 폭 없는 공백(U+200B)은 공백으로 치지 않아 남는다
        ("​docker", "​docker", "docker"),
    ],
)
def test_known_unfolded_variants_are_pinned(raw, actual, would_be_canonical):
    # 현재 동작 고정 — 표기 흔들림이 새는 자리다. 접기로 결정하면 위 표로 옮긴다
    assert normalize_keyword(raw) == actual
    assert actual != would_be_canonical


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Docker + 도커 → 같은 canonical → 하나로 합쳐짐, 순서 보존
        (["Docker", "도커", "Python"], ["docker", "python"]),
        (["k8s", "쿠버네티스", "Kubernetes", "K8S"], ["kubernetes"]),
        (["Python", "docker", "파이썬", "Go"], ["python", "docker", "go"]),  # 첫 등장 순서
        (["", "  ", "Go"], ["go"]),  # 빈 값 제거
        ([" Go", "go ", "GO"], ["go"]),  # 공백·대소문자 차이도 중복으로 본다
        ([], []),
        # 전각은 접히지 않으므로 중복 제거도 되지 않는다 (위 고정 케이스의 귀결)
        (["Ｄｏｃｋｅｒ", "docker"], ["ｄｏｃｋｅｒ", "docker"]),
    ],
)
def test_normalize_keywords(raw, expected):
    assert normalize_keywords(raw) == expected


@pytest.mark.parametrize("raw", ["Docker", "도커", "  AWS   Lambda ", "K8S", "Ｄｏｃｋｅｒ"])
def test_is_idempotent(raw):
    # 점수 계산 때 이미 정규화된 값에 한 번 더 걸린다(app/scoring/service.py) → 멱등이어야 한다
    once = normalize_keyword(raw)
    assert normalize_keyword(once) == once
