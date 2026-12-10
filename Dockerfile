# app·worker 공용 이미지. 실행 커맨드는 docker-compose에서 분기한다.
FROM python:3.12-slim

# uv — uv.lock에 고정된 버전 그대로 설치하기 위한 도구 (재현성, DESIGN §9 성공 기준 1)
COPY --from=ghcr.io/astral-sh/uv:0.7.8 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# 1) 의존성만 먼저 설치한다. 이 레이어는 pyproject.toml·uv.lock이 바뀔 때만 다시
#    만들어지므로, 코드만 고친 빌드는 의존성 설치를 건너뛴다.
#    --frozen: lock 파일을 고치지 않고 그대로 따른다. dev 의존성(pytest·ruff)은 넣지 않는다.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# 2) 소스 복사 후 프로젝트 자체를 설치
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
RUN uv sync --frozen

# root가 아닌 전용 계정으로 실행
RUN useradd --create-home --uid 1000 lede
USER lede

# 기본은 API. worker는 compose에서 command 오버라이드
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
