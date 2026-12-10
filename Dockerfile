# app·worker 공용 이미지. 실행 커맨드는 docker-compose에서 분기한다.
FROM python:3.12-slim

# uv — uv.lock에 고정된 버전 그대로 설치하기 위한 도구 (재현성, DESIGN §9 성공 기준 1).
# 빌드할 때만 필요하므로 이미지에 복사하지 않고, 아래 RUN마다 --mount로 잠깐 빌려 쓴다.
# 복사해 두면 실행 중에는 쓰지 않는 바이너리가 최종 이미지에 그대로 남는다.
#
# UV_COMPILE_BYTECODE=1: 설치하면서 의존성의 .pyc를 미리 만든다. .pyc가 없으면 프로세스가
# 뜰 때마다 전부 다시 컴파일한다 — 실측 기동 시간(.pyc 있음 → 없음):
# worker 0.72초 → 2.32초, scheduler 0.35초 → 2.17초, app 0.66초 → 1.84초.
# PYTHONDONTWRITEBYTECODE=1은 그대로 둔다: 실행 계정(lede)은 /app에 쓸 수 없어 어차피
# 실행 중에는 .pyc를 만들지 못한다. 그래서 빌드 때 만들어 둬야 한다(이 값은 import 시의
# 자동 기록만 막고, 빌드 단계의 명시적 컴파일은 막지 않는다).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# 1) 의존성만 먼저 설치한다. 이 레이어는 pyproject.toml·uv.lock이 바뀔 때만 다시
#    만들어지므로, 코드만 고친 빌드는 의존성 설치를 건너뛴다.
#    --frozen: lock 파일을 고치지 않고 그대로 따른다. dev 의존성(pytest·ruff)은 넣지 않는다.
COPY pyproject.toml uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.7.8,source=/uv,target=/bin/uv \
    uv sync --frozen --no-install-project

# 2) 소스 복사 후 프로젝트 자체를 설치
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
# uv는 site-packages에 설치한 것만 컴파일한다. 우리 코드(/app/app)는 따로 컴파일한다.
RUN --mount=from=ghcr.io/astral-sh/uv:0.7.8,source=/uv,target=/bin/uv \
    uv sync --frozen \
    && python -m compileall -q app

# root가 아닌 전용 계정으로 실행
RUN useradd --create-home --uid 1000 lede
USER lede

# 기본은 API. worker는 compose에서 command 오버라이드
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
