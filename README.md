# lede — AI Newsletter Curator

[![CI](https://github.com/acceptha/lede/actions/workflows/ci.yml/badge.svg)](https://github.com/acceptha/lede/actions/workflows/ci.yml)

> RSS 수집 → LLM 요약 → 관심사 점수 필터 → 일일 다이제스트 이메일을 자동화하는 **비동기 배치 파이프라인**.
> *Collects RSS, summarizes with an LLM, scores against your interests, and emails a daily digest.*

백엔드 포트폴리오 프로젝트입니다. 화려한 기능이 아니라 **비동기 파이프라인 설계 · 실패 처리 · 비용 최적화의 깊이**를 증명하는 것이 목적입니다.

설계 단일 진실 공급원(SSOT): [docs/DESIGN.md](docs/DESIGN.md) · 기획: [docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md)

---

## 이 레포가 증명하는 것

| 기둥 | 무엇을 / 어디서 |
|------|----------------|
| **비동기 파이프라인 설계** | API(FastAPI) / 워커(Arq) / 스케줄러(APScheduler)를 분리. 전 구간 `async`. `docker compose up` 한 줄로 재현 |
| **실패 처리** | 재시도 백오프(LLM=full jitter / RSS·발송=결정론적, 의도적 구분), 소스·콘텐츠 단위 실패 격리, 일시 장애와 영구 오류 구분, **dead-letter retry-then-park**, 구조화 JSON 로깅 |
| **비용 최적화** | LLM 추상화로 공급자 교체, `content_hash` 캐싱(재요약 0회), HTML 제거(토큰 절감), 읽기시간 직접 계산(LLM 미사용), 구조화 출력, 로컬 모델($0) |
| **idempotency** | 파이프라인 전체 재실행 안전 — `content_hash`·정규화 URL UNIQUE(재수집·재요약 0), 요약 건별 커밋(도중에 죽어도 재요약 0), `(user_id, digest_date)` UNIQUE(중복 발송 0) |

---

## 아키텍처

```mermaid
flowchart TD
    SCH["⏰ APScheduler<br/>(매일 정해진 시각)"] -->|run_pipeline enqueue| REDIS[("Redis<br/>큐 + 캐시")]
    REDIS --> WORKER["⚙️ Arq Worker (async, 멱등)"]

    WORKER --> COLLECT["collect_feeds<br/>RSS 수집 · content_hash 중복차단"]
    COLLECT --> SUMM["summarize_pending<br/>LLM 요약 · 캐싱"]
    SUMM --> EMBED["embed_pending<br/>임베딩 · pgvector"]
    EMBED -->|"별도 잡으로 enqueue<br/>(재시도 횟수 분리)"| DIGEST["build_and_send_digest<br/>점수(Jaccard·코사인) → 이메일"]

    COLLECT --> PG[("PostgreSQL<br/>+ pgvector")]
    SUMM --> PG
    EMBED --> PG
    DIGEST --> PG

    API["🌐 FastAPI<br/>/interests · /dead-letters · /docs"] --> PG

    LLMP["LLM provider<br/>fake · anthropic · ollama"] -.요약.-> SUMM
    EMBP["임베딩 provider<br/>fake · ollama(bge-m3)"] -.임베딩.-> EMBED
    MAIL["EmailSender<br/>fake · (SES)"] -.발송.-> DIGEST
```

- **분리 원칙**: API는 즉시 응답, 무거운 일(수집·요약·임베딩·발송)은 워커/스케줄러로 위임.
- **데이터 흐름**: 수집 → 요약 → (임베딩) → 점수(추천) → 전달 전 과정 자동화.
- **점수 전략**: `SCORING_STRATEGY`로 Jaccard(토큰 겹침) ↔ 임베딩 코사인(의미) 교체.
- **provider 추상화**: LLM·임베딩·이메일 모두 인터페이스 뒤에 → 설정으로 교체.

---

## 빠른 시작

```bash
cp .env.example .env          # 필요 시 값 수정 (LLM_PROVIDER 등)
docker compose up -d --build  # postgres + redis + migrate(1회) + app + worker(+scheduler)
```
- `.env`가 없으면 compose가 `env file ... .env not found`로 멈춥니다 — 첫 줄(`cp .env.example .env`)을 먼저 실행하세요. 기본값 그대로 뜹니다.
- `migrate` 단계가 **마이그레이션(alembic) + seed**를 먼저 수행하고, 성공하면 app과 worker가 뜹니다. worker 컨테이너는 스케줄러(별도 프로세스)와 Arq 워커를 함께 띄우며, 둘 중 하나가 죽으면 컨테이너가 재시작됩니다.
- 스케줄러는 예정 시각(`SCHEDULE_HOUR`, 기본 08:00 KST)을 **지나서 뜨면 오늘 분을 바로 한 번** 겁니다(예정 시각 무렵의 재시작으로 그날 실행을 잃지 않기 위한 따라잡기). 같은 날 다시 띄워도 한 번만 돕니다. 원치 않으면 `.env`에 `SCHEDULE_CATCH_UP=false`.
- host의 5433(Postgres)·6379(Redis) 포트가 이미 쓰이고 있으면 `.env`의 `POSTGRES_HOST_PORT`·`REDIS_HOST_PORT`로 옮깁니다.
- 상태 확인: `docker compose ps`(app·worker·postgres·redis 모두 `healthy`). 기동을 기다리려면 `docker compose up -d --build --wait`. `docker compose stop`은 워커가 실행 중인 잡을 취소하고 정리한 뒤 끝납니다(잡은 다음 기동 때 다시 돕니다).
- 수신자는 `.env`의 `SEED_USER_EMAIL`로 정합니다(기본값 `me@example.com`).
- API: http://localhost:8000/docs (Swagger UI = 관리자 콘솔), 헬스: `/health`

### LLM 공급자 선택 (`.env`의 `LLM_PROVIDER`)
| 값 | 비용 | 준비 |
|----|------|------|
| `fake` | $0 | 없음 (테스트·개발 기본) |
| `ollama` | $0 (로컬) | `ollama pull exaone3.5:2.4b` — [docs/OLLAMA.md](docs/OLLAMA.md) 참고 |
| `anthropic` | 유료 | `ANTHROPIC_API_KEY` 설정 (Claude Haiku) |

> 한국어 콘텐츠라 로컬은 한국어 특화 **EXAONE 3.5**를 기본 모델로 둡니다. worker 컨테이너는 `.env`의 `OLLAMA_BASE_URL`(host에서 직접 돌릴 때의 값) 대신 host의 Ollama(`http://host.docker.internal:11434`)로 연결됩니다. 다른 주소를 쓰려면 `.env`의 `OLLAMA_DOCKER_BASE_URL`로 바꿉니다.

---

## 핵심 설계 결정 (요약)

- **LLM 추상화** — SDK는 `app/llm/providers/`에서만 import. 파이프라인은 `LLMProvider` 프로토콜만 안다. 그래서 Anthropic↔Ollama 전환이 **코드 0줄 수정**. 테스트는 항상 `FakeProvider` 주입.
- **idempotency를 DB 제약으로** — `contents.content_hash` UNIQUE = 요약 캐시 키, `contents.original_url`(정규화) UNIQUE = 수정된 글 재수집 방지, `digests(user_id, digest_date)` UNIQUE = 발송 1회. `INSERT ... ON CONFLICT`로 재실행 안전.
- **점수 함수 = Jaccard** — 최근 7일 후보의 `score>0` 중 top-N(기본 5), 동점은 `published_at` 최신순. 관심사·키워드는 **동일 정규화 함수**(소문자+별칭)로 같은 공간에. (한계·근거는 DESIGN §5)
- **실패 처리** — LLM 재시도엔 **full jitter**(thundering herd 방지), RSS·이메일 발송엔 **결정론적 백오프**(의도적 구분). RSS는 실패한 소스만 다시 시도. LLM 오류는 일시 장애(다음 실행으로 미룸)와 영구 오류(**dead-letter**, N회 초과 시 park)를 구분. 요약은 건별 커밋.
- **잡은 얇게, 본체는 따로** — `app/worker.py`의 잡은 의존성을 꺼내 본체를 부르고 결과를 Arq 재시도로 옮기기만 한다. 다이제스트(선정·발송)는 `run_pipeline`이 끝나면서 거는 별도 잡이라, 발송 실패의 재시도가 수집·요약을 다시 돌리지 않는다. 본체(`app/*/pipeline.py`)는 세션과 provider를 인자로 받아 Arq 없이 실 DB로 테스트한다.
- **관측** — Flower 대신 **구조화 JSON 로그 + 작업 결과/dead-letter 테이블**.

---

## 측정된 숫자 (비용 최적화 근거)

- **테스트 비용 $0** — `pytest` 119개(단위 93 + 통합 26), `FakeProvider` 주입으로 **실 LLM 호출 0회**.
- **로컬 추론 $0** — Ollama(EXAONE 3.5 2.4b) 기사 1건 요약: prompt ~500–3700 tok / 출력 ~60–150 tok / **비용 $0(로컬)**. JSON 로그 예:
  ```json
  {"msg":"llm_usage","provider":"ollama","model":"exaone3.5:2.4b","prompt_tokens":2460,"eval_tokens":116,"cost_usd":0}
  ```
- **`content_hash` 캐싱 전/후** — 같은 콘텐츠를 파이프라인 재실행할 때, 캐시가 재요약을 0으로 만든다. EXAONE 3.5(로컬) 3건 기준 실측:

  | | LLM 호출 | 토큰 | 시간 |
  |---|:---:|:---:|:---:|
  | 캐시 미적용(재요약) | 3 | 4,229 | 79.7s |
  | **캐시 적용(재실행)** | **0** | **0** | ~0s |

  > 매 스케줄 실행마다 이미 요약한 글을 다시 부르지 않는다 — 소스·콘텐츠가 쌓일수록 절감폭이 커진다.
- **컨텍스트 창을 명시하지 않으면 긴 글이 조용히 잘린다** — 12,000자 본문을 Ollama 서버 기본값으로 보내면 5,560토큰 중 2,050토큰만 들어갔다. `num_ctx=8192`를 명시해 전부 읽게 했다(긴 글 18.8s → 45.2s, 보통 길이 글은 동일). 상세: [docs/OLLAMA.md](docs/OLLAMA.md)
- **중복 발송 0회** — 다이제스트 잡 재실행 시 `already_sent`로 재발송 없음.
- **Anthropic 경로(Claude Haiku 4.5) 실측(2026-10-28)** — 같은 코드로 어피티 3건: 호출 3회 / 15,278 tok / 14.96s / **$0.0199**(≈$0.0066/건), 재실행 0회. 상세: [docs/ANTHROPIC-실측.md](docs/ANTHROPIC-실측.md)
- **점수 함수 진화 근거 (Jaccard → 임베딩, V3 방향)** — 토큰이 안 겹쳐 Jaccard가 0으로 놓치는 의미 동의어를, 임베딩 코사인(bge-m3, 로컬)이 잡아낸다. 실측:

  | 관심사 ↔ 콘텐츠 | Jaccard | 코사인 |
  |---|:---:|:---:|
  | AI ↔ 인공지능 | 0.000 | **0.828** |
  | 주식 ↔ 증시 | 0.000 | **0.757** |
  | AI ↔ 떡볶이 (무관) | 0.000 | 0.452 |

  > 알려진 표기 변형(`도커`↔`Docker`)은 정규화(별칭맵)가, 의미 동의어는 임베딩이 잡는다 → 상보적. DESIGN §5의 "Jaccard 한계 → tf-idf/임베딩(V3)"을 실측으로 뒷받침.
  > 단, 무관한 쌍도 코사인 0.452가 나오듯 임베딩 전략엔 아직 하한선이 없어 "전혀 무관한 글 제외"는 Jaccard(기본값)만 보장한다 — threshold는 측정 후 결정(DESIGN §5 알려진 한계).

---

## API

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/health` | 헬스 체크 |
| GET/POST/DELETE | `/interests` | 관심 키워드 등록·조회·삭제 (정규화 적용) |
| GET | `/dead-letters` | 실패한 요약 작업 관측 |
| DELETE | `/dead-letters/{id}` | park 해제 — 다음 실행에서 다시 시도 |
| GET | `/docs` | Swagger UI (관리자 콘솔) |

---

## 명령어

```bash
docker compose up -d --build          # 전체 스택
uv sync --extra dev                   # 로컬 개발 환경 (uv.lock 고정 버전)
pytest                                # 전체 테스트 (실 LLM 호출 0회)
pytest -x -q tests/test_worker.py     # 워커 잡(재시도 변환) 빠른 검증
alembic upgrade head                  # 마이그레이션
ruff check . && ruff format .         # 린트 + 포맷
mypy                                  # 정적 타입 검사 (Protocol 구현체 정합성)
```

### 테스트

`pytest`만 실행하면 단위 테스트만 돌고 통합 테스트(`tests/integration/`)는 skip된다. 통합 테스트는 실 Postgres가 필요하다.

```bash
# 1) 테스트 전용 DB 만들기 (최초 1회) — compose의 postgres는 `lede`만 만든다
docker compose up -d postgres
docker compose exec postgres psql -U lede -d lede -c "CREATE DATABASE lede_test"

# 2) 통합 테스트 실행 (host에서 compose postgres는 5433 포트)
TEST_DATABASE_URL=postgresql+asyncpg://lede:lede@localhost:5433/lede_test uv run pytest -m integration
```

PowerShell에서는 `$env:TEST_DATABASE_URL = "postgresql+asyncpg://lede:lede@localhost:5433/lede_test"; uv run pytest -m integration`.

- **DB 이름은 반드시 `_test`로 끝나야 한다.** 통합 테스트는 매 테스트마다 전 테이블을 `TRUNCATE`하므로, 개발 DB(`lede`)를 가리키면 실행을 시작하기 전에 중단한다.
- 스키마는 테스트 세션이 시작될 때 `alembic upgrade head`로 만든다 — 마이그레이션이 깨지면 로컬에서도 드러난다.
- CI(`CI` 환경변수)에서는 `TEST_DATABASE_URL`이 없으면 skip이 아니라 실패한다(통합 테스트 0건이 초록불로 보이는 것 방지).
- provider 환경변수는 테스트에서 `fake`로 고정되고, 로컬이 아닌 호스트로의 연결은 테스트 실패로 처리된다 — `.env`가 `ollama`/`anthropic`이어도 실호출 0회.

---

## 기술 스택

Python 3.12 · FastAPI · Arq · APScheduler · PostgreSQL · Redis · SQLAlchemy(async)/asyncpg · Alembic · httpx · feedparser · Docker Compose · uv · pytest · ruff · mypy

> Celery는 검토 후 의도적으로 기각(async 일관성). 근거: DESIGN §2.

---

## 스코프 / 로드맵

**구현 완료**: RSS **다중 소스**(어피티·토스·네이버 D2) + content_hash·URL 중복 제거 / LLM 요약(캐싱) / 관심사 등록 + **점수 전략 스위치(Jaccard ↔ 임베딩 코사인)** / 일일 다이제스트(idempotent) / 실패 처리(재시도·dead-letter park) / 스케줄 자동화 / 구조화 JSON 로깅 / **임베딩 저장(pgvector) + embed_pending** / CI(린트·타입 검사·단위+통합 테스트·이미지 빌드).

**미구현**: SES 실발송 — `EmailSender` 추상화와 발송 재시도는 있지만 구현체는 `FakeEmailSender`뿐 (렌더 결과는 [docs/samples/](docs/samples/)). 수집 fan-out([TODO](docs/TODO_FANOUT.md)).

| 버전 | 계획 |
|------|------|
| V3 (일부 구현) | 임베딩 provider + pgvector + 점수 전략 스위치 **완료** → 유사 콘텐츠 추천·재랭킹·threshold 튜닝은 확장 여지 |
| V2 | 가입/로그인/JWT, 멀티유저, Slack/Discord/Telegram 연동, SES 프로덕션 |
| V4 | `user_events` 기반 개인화 추천 |

상세: [docs/DESIGN.md](docs/DESIGN.md) §10

---

## 문서

- [docs/DESIGN.md](docs/DESIGN.md) — 기술 결정·메커니즘·성공 기준 (SSOT)
- [docs/samples/](docs/samples/) — 산출물 예시(렌더된 다이제스트 이메일)
- [docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md) — 기획 원본 · [docs/lede_interest_score.md](docs/lede_interest_score.md) — 점수 함수 초안(DESIGN §5로 흡수) · [docs/OLLAMA.md](docs/OLLAMA.md) — 로컬 LLM(Ollama) 설정
- [docs/TODO_FANOUT.md](docs/TODO_FANOUT.md) — 알고 미룬 작업과 전환 조건 · [docs/TODO_MYPY.md](docs/TODO_MYPY.md) — mypy 도입 기록(완료)
- [docs/ANTHROPIC-실측.md](docs/ANTHROPIC-실측.md) — Anthropic 경로 실측
- [docs/notes/](docs/notes/) — 개인 정리(포트폴리오 요약·면접 준비·학습 기록). 설계 문서가 아니며 코드보다 늦게 갱신될 수 있음

## 라이선스
MIT — [LICENSE](LICENSE)
