"""키워드 정규화 단위 테스트 — 대소문자·유니코드 형태·한/영 별칭 (DESIGN §5 적용 정책 1).

이 함수는 LLM 키워드와 user_interests 양쪽에 똑같이 걸린다. 여기서 같은 값으로 접히지
않는 표기는 Jaccard에서 서로 다른 키워드가 되므로, 접지 않는 경우도 현재 동작으로 고정한다.
"""

import unicodedata

import pytest

from app.keywords import _ALIASES, _fold, normalize_keyword, normalize_keywords, stored_forms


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
        ("AWS 람다", "aws lambda"),  # 띄어 쓴 형태도 같은 canonical
        ("AWS   람다", "aws lambda"),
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
        # 문장부호는 이름의 일부다 — 지우지도 바꾸지도 않는다
        ("node.js", "node.js"),
        ("C#", "c#"),
        ("c#", "c#"),
        ("CI/CD", "ci/cd"),
        ("ci/cd", "ci/cd"),
        ("TCP/IP", "tcp/ip"),
        (".NET", ".net"),
        ("gpt-4", "gpt-4"),
        # 전각 → 반각 (NFKC)
        ("Ｄｏｃｋｅｒ", "docker"),
        ("ＣＩ／ＣＤ", "ci/cd"),
        ("ｋ８ｓ", "kubernetes"),  # 접은 뒤에 별칭을 찾는다
        # 자모가 풀린 한글(NFD — macOS에서 복사한 글자) → 조합형
        (unicodedata.normalize("NFD", "금리"), "금리"),
        (unicodedata.normalize("NFD", "도커"), "docker"),
        # 폭 없는 문자(U+200B·U+200C·U+200D·U+FEFF) 제거
        ("\u200bdocker", "docker"),
        ("doc\u200cker", "docker"),
        ("docker\u200d", "docker"),
        ("\ufeffdocker", "docker"),
        ("aws\u200b \u200blambda", "aws lambda"),  # 지운 뒤 남은 공백을 다시 접는다
        # 빈 값
        ("", ""),
        ("   ", ""),
        ("\u200b", ""),  # 폭 없는 문자뿐이면 빈 값 — 보이지 않는 키워드를 만들지 않는다
        ("\u200b \ufeff", ""),
    ],
)
def test_normalize_keyword(raw, expected):
    assert normalize_keyword(raw) == expected


@pytest.mark.parametrize(
    ("raw", "actual", "would_be_canonical"),
    [
        # "lambda" 단독은 별칭이 아니다 ("람다"는 aws lambda로 가는데 영문은 안 간다)
        ("Lambda", "lambda", "aws lambda"),
        # 문장부호는 접지 않는다 — 표기가 다르면 다른 키워드다
        ("nodejs", "nodejs", "node.js"),
        ("ci-cd", "ci-cd", "ci/cd"),
        # 의미 동의어는 정규화의 몫이 아니다(임베딩 전략의 몫, DESIGN §5)
        ("인공지능", "인공지능", "ai"),
    ],
)
def test_known_unfolded_variants_are_pinned(raw, actual, would_be_canonical):
    # 현재 동작 고정 — 표기 흔들림이 새는 자리다. 접기로 결정하면 위 표로 옮긴다
    assert normalize_keyword(raw) == actual
    assert actual != would_be_canonical


@pytest.mark.parametrize(
    "stored",
    [
        "docker",
        "python",
        "aws lambda",
        "node.js",
        "c#",
        "c++",
        "ci/cd",
        "금리",
        "인공지능",
        "주식 투자",
    ],
)
def test_ascii_and_nfc_keywords_are_unchanged(stored):
    # NFKC 도입 전에 저장된 행 중 ASCII·조합형 한글은 그대로다 → 데이터 마이그레이션 불필요
    assert normalize_keyword(stored) == stored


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
        # 전각·폭 없는 문자가 접히므로 중복 제거도 된다
        (["Ｄｏｃｋｅｒ", "docker", "\u200bDocker"], ["docker"]),
        (["", " ", "\u200b"], []),  # 전부 빈 값
    ],
)
def test_normalize_keywords(raw, expected):
    assert normalize_keywords(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "Docker",
        "도커",
        "  AWS   Lambda ",
        "AWS 람다",
        "K8S",
        "Ｄｏｃｋｅｒ",
        "Node.js",
        "C#",
        "CI/CD",
        unicodedata.normalize("NFD", "쿠버네티스"),
        "\u200bdocker\ufeff",
        "a\u200b b",
        "İstanbul",  # 소문자화가 결합 문자를 만드는 글자
        "ǅ",  # 소문자화 결과가 다시 접히는지
        "ﬁntech",  # 합자(ﬁ) → fi
        "㈜카카오",  # 호환 문자 → (주)
        "ΌΣΟΣ",  # 그리스어 끝자리 시그마
        "ẞ",
        "",
    ],
)
def test_is_idempotent(raw):
    # 점수 계산 때 이미 정규화된 값에 한 번 더 걸린다(app/scoring/service.py) → 멱등이어야 한다.
    # 저장된 값이 다시 정규화될 때 달라지면 같은 키워드가 두 형태로 갈린다.
    once = normalize_keyword(raw)
    assert normalize_keyword(once) == once


# --- 별칭 표의 불변식 ---------------------------------------------------------


def test_alias_keys_are_already_folded():
    # 조회는 접은(_fold) 뒤에 한다 — 접힌 형태가 아닌 키는 절대 조회되지 않는 죽은 항목이다
    assert [key for key in _ALIASES if _fold(key) != key] == []


def test_alias_values_are_folded_and_not_keys():
    # 값이 접힌 형태가 아니면 canonical이 다시 정규화될 때 달라진다.
    # 값이 다시 키이면 치환이 두 단계가 되어 normalize(normalize(x)) != normalize(x)가 된다.
    assert [value for value in _ALIASES.values() if _fold(value) != value] == []
    assert [value for value in _ALIASES.values() if value in _ALIASES] == []


@pytest.mark.parametrize("alias", sorted(_ALIASES))
def test_every_alias_maps_in_one_step(alias):
    canonical = normalize_keyword(alias)
    assert canonical == _ALIASES[alias]
    assert normalize_keyword(canonical) == canonical


# --- stored_forms: 옛 규칙으로 저장된 행도 지울 수 있게 ---------------------------


@pytest.mark.parametrize(
    ("raw", "forms"),
    [
        ("Docker", ["docker"]),  # 대부분의 키워드는 형태가 하나다
        ("CI/CD", ["ci/cd"]),
        ("도커", ["docker", "도커"]),  # 별칭 추가 전에 저장됐을 수 있는 raw 형태
        ("AWS 람다", ["aws lambda", "aws 람다"]),
        ("Ｄｏｃｋｅｒ", ["docker", "ｄｏｃｋｅｒ"]),  # NFKC 도입 전에는 전각 그대로 저장됐다
        ("\u200bDocker", ["docker", "\u200bdocker"]),
        ("   ", []),
        ("\u200b", ["\u200b"]),  # 지금은 등록되지 않지만 예전에 등록된 행은 지울 수 있어야 한다
    ],
)
def test_stored_forms_lists_canonical_first_then_legacy_forms(raw, forms):
    assert stored_forms(raw) == forms
