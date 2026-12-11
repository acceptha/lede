# lede — AI Newsletter Curator

RSS 수집 → LLM 요약 → 관심사 점수 필터 → 일일 다이제스트 이메일을 자동화하는 배치 파이프라인.
백엔드 포트폴리오 프로젝트. 화려한 기능보다 **비동기 파이프라인 설계, 실패 처리, 비용 최적화의 깊이**를 증명하는 것이 목적.

상세 설계는 아래 문서가 단일 진실 공급원(SSOT)이다. 이 파일과 충돌하면 설계 문서를 따르고, 이 파일의 갱신을 제안하라.

- 기획(무엇을): @docs/PROJECT_PLAN.md
- 설계(어떻게/왜): @docs/DESIGN.md

## 현재 단계

**MVP 완료 + V3 일부 구현** (DESIGN.md §7·§9·§10)
- 완료: RSS 다중 소스(3곳) · LLM 요약(캐싱) · 관심사 API + Jaccard top-N · 일일 다이제스트(idempotent) · 재시도/dead-letter · 스케줄러(기동 시 따라잡기) · 헬스 체크(`/health`·`/health/ready`) · JSON 로그(실행 문맥, 실행당 LLM 사용량 합계) · CI(린트·mypy·단위·통합·compose 기동)
- V3 일부: 임베딩 provider(ollama bge-m3) + pgvector 저장 + 점수 전략 스위치(`SCORING_STRATEGY=jaccard|embedding`)
- 미완: **SES 실발송**(sender는 Fake만 — DESIGN §8), 수집 fan-out(docs/TODO_FANOUT.md)

<!-- 단계 전환 시 이 섹션만 갱신: 0단계 → MVP → V2... -->

## 기술 스택 (확정 — 변경 제안 금지)

- Python 3.12 최신 패치(Docker·CI 기준) 또는 3.13 — 오래된 3.12 패치(3.12.6에서 관측)에서는 `tests/test_text.py`가 통과하지 않는다 / **FastAPI** (API) / **Arq** (워커) / **APScheduler** (스케줄러, worker 컨테이너 내 별도 프로세스)
- PostgreSQL (영속) / Redis (Arq 작업 큐 — 캐시로는 쓰지 않는다)
- Docker / docker-compose (app + worker + postgres + redis)
- 테스트: pytest + **가짜 LLM provider 주입**
- Celery는 검토 후 의도적으로 기각됨 (DESIGN.md §2). 제안하지 말 것.

## 명령어

```bash
docker compose up -d --build      # 전체 스택 기동 (성공 기준: 이 한 줄로 재현). 먼저 `cp .env.example .env`
docker compose up -d postgres redis   # 로컬 개발 시 인프라만
pytest                            # 단위 테스트 (LLM 실호출 0회여야 함). 통합은 TEST_DATABASE_URL이 없으면 skip
pytest -x -q tests/test_worker.py     # 워커 잡(재시도 변환) 빠른 검증
TEST_DATABASE_URL=postgresql+asyncpg://lede:lede@localhost:5433/lede_test pytest -m integration   # 파이프라인 본체 — 실 Postgres 필요. DB 이름은 `_test`로 끝나야 한다(만드는 법은 README "테스트")
uv sync --extra dev               # 로컬 환경 (uv.lock 고정). 의존성을 바꾸면 `uv lock` 후 lock도 커밋
alembic upgrade head              # DB 마이그레이션 적용
alembic revision --autogenerate --rev-id 0008 -m "msg"  # 마이그레이션 생성 — --rev-id는 alembic/versions 최신 파일의 다음 번호
ruff check . && ruff format .     # 린트 + 포맷
mypy                              # 정적 타입 검사 (Protocol 구현체 정합성, 설정은 pyproject.toml)
```

`alembic.ini`는 ASCII로만 유지한다 — 한글 주석을 넣으면 cp949 Windows에서 Alembic이 설정 파일을 읽다 죽는다.

## 절대 규칙

1. **LLM 추상화**: LLM·임베딩 SDK(openai, anthropic 등)와 외부 API 호출은 `app/llm/providers/`·`app/embedding/providers/`·`app/email/senders/` 안에만 둔다. 파이프라인 코드는 provider 인터페이스만 안다. 테스트는 항상 FakeProvider를 주입한다 — pytest 실행 중 실제 LLM 호출이 1회라도 발생하면 버그다.
2. **Idempotency**: 파이프라인은 언제든 재실행 가능해야 한다. 요약은 `content_hash`로 캐싱(같은 글 재요약 0회), 발송은 `digests(user_id, digest_date)` UNIQUE 제약 + 유저별 락 + `pending → sent` 조건부 전이로 중복 방지. 새 작업을 추가할 때마다 "두 번 실행하면?"을 자문하라.
3. **비용**: 예상 읽기 시간은 LLM에 묻지 않는다 — 글자 수 ÷ 분당 속도로 계산. 요약은 저비용 모델로 시작, 측정 없이 상위 모델로 승급 금지. LLM 출력은 구조화(JSON)로 받는다.
4. **async 일관성**: API와 워커 모두 async. 파이프라인에 sync 블로킹 I/O를 넣지 않는다 (DB는 async 드라이버, HTTP는 httpx async).
5. **실패 격리**: 한 콘텐츠의 요약 실패가 파이프라인 전체를 멈추면 안 된다. N회 재시도 후 dead-letter 기록하고 계속 진행. 일시 장애(연결 실패·타임아웃·5xx)는 dead-letter에 쌓지 않고 다음 실행으로 미룬다. 설정·인증 오류(401·403·404)도 쌓지 않는다 — 그 실행의 요약을 바로 접는다. LLM 호출 재시도에만 full jitter 적용, RSS·이메일 발송은 결정론적 백오프 (DESIGN.md §5 — 의도된 구분).
6. **키워드 정규화**: LLM 키워드 출력과 `user_interests` 등록에 동일한 정규화 함수(유니코드 NFKC + 소문자화 + 별칭 매핑, `app/keywords.py`)를 적용한다. 한쪽만 정규화하면 점수 함수가 망가진다.

## 스코프 가드 (하지 말 것)

- 크롤링/스크래핑 코드 작성 금지 — MVP는 **RSS만** (ToS 리스크, DESIGN.md §3-6)
- 가입/로그인/JWT 구현 금지 — MVP는 seed 유저 1명, 인증은 V2
- 관리자 프론트엔드 금지 — FastAPI 자동 Swagger UI(`/docs`)가 관리자 콘솔
- 행동 기반 추천 금지 — V4. 기본 점수 함수는 **Jaccard + top-N(기본 5) + published_at 동점 처리**. 임베딩 전략은 V3 범위(스위치·저장)까지만 구현됨 — 유사 콘텐츠 추천·재랭킹·코사인 threshold는 측정 없이 추가하지 않는다
- AWS 상시 배포 코드 작성 금지 — docker-compose 재현이 산출물
- `user_events`는 적재만 한다. MVP에서 읽어서 추천에 쓰지 않는다.

## 코드 컨벤션

- 타입 힌트 필수, Pydantic v2로 요청/응답 및 LLM 출력 스키마 검증
- 설정은 환경변수 → pydantic-settings. 시크릿 하드코딩 금지, `.env`는 gitignore
- DB 스키마 변경은 반드시 Alembic 마이그레이션으로 (수동 DDL 금지). 테이블 정의는 DESIGN.md §5를 따른다
- 구조화 로깅(JSON) — 모니터링 도구 대신 로그 + 작업 결과 테이블로 관측 (Flower 안 씀)

## Git 규칙

이 레포는 포트폴리오다 — **커밋 히스토리도 산출물**이다. 리뷰어가 읽는다는 전제로 커밋하라.

- 메시지: conventional commits. scope 사용 — `feat(collector):`, `feat(llm):`, `fix(digest):`, `test(scoring):`, `chore(docker):`, `docs:`
- 제목은 영어 명령형 50자 이내. 본문에는 "왜"를 쓴다 (무엇은 diff가 말해준다). 설계 결정과 연결되면 본문에 `DESIGN.md §N` 참조
- 커밋 단위: 하나의 논리적 변경 = 하나의 커밋. "여러 작업을 한 덩어리로" 커밋하지 말 것. 마이그레이션은 그것을 사용하는 코드와 같은 커밋에
- 커밋 전 `ruff check . && mypy && pytest` 통과 필수. 깨진 상태로 커밋하지 않는다
- 커밋 메시지에 Claude 코오서/Generated-with 푸터 붙이지 않는다
- `git push`는 명시적으로 요청받았을 때만. `--force`, `--no-verify`, 히스토리 재작성(rebase/amend로 푸시된 커밋 수정) 금지
- `.env`, 시크릿, `__pycache__` 등은 커밋 금지 — 스테이징 전 `git status`로 확인

## 작업 방식

- 새 기능 전에 DESIGN.md의 해당 섹션을 먼저 확인하고, 설계와 다르게 구현해야 한다면 코드부터 쓰지 말고 이유를 설명하라
- 설계 결정 변경이 필요하면 DESIGN.md 수정을 먼저 제안 (문서가 SSOT)
- 성공 기준(DESIGN.md §9)에 영향을 주는 변경은 해당 항목을 명시적으로 언급
- 잡(`app/worker.py`)은 얇게 유지한다 — 로직은 `app/*/pipeline.py`에 세션·provider를 인자로 받는 함수로 두고, 잡은 그것을 부른 뒤 결과를 Arq `Retry`로 옮기기만 한다
- 스케줄 경로의 잡은 둘이다: `run_pipeline`(수집 → 요약 → 임베딩)이 끝나면서 `build_and_send_digest`를 별도 잡으로 건다. 재시도 횟수를 단계끼리 나눠 쓰지 않기 위한 분리다(DESIGN.md §5) — 발송을 `run_pipeline` 안에서 직접 부르지 말 것
- 모든 파이프라인 작업(collect/summarize/send)에는 테스트를 함께 작성 — 본체는 `tests/integration/`(실 DB), 잡의 재시도 변환은 `tests/test_worker.py`. 점수 함수 테스트에 정규화 케이스(대소문자, 한/영 별칭) 포함
