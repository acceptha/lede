# 설계 문서 — AI Newsletter Curator (`lede`)

> 생성: office-hours 세션 (2026-06-11)
> 개정: v1.1 (2026-06-12) — 다이제스트 스키마 모순 해소, 점수 적용 정책 확정, 성공 기준 보강
> 개정: v1.2 (2026-07) — 소스 3곳 채택(§11), 임베딩 점수 전략(V3 일부) 반영(§5·§10)
> 개정: v1.3 (2026-10-20) — 구현 현행화: `dead_letters`·`summaries.embedding` 스키마 추가(§5), 성공 기준 달성 표시(§9), 이메일 발송은 Fake만 구현임을 명시(§4·§7·§8), 미해결 질문 정리(§11)
> 개정: v1.4 (2026-12-10) — 코드 리뷰 반영: 수집 재시도를 소스 단위로(§5), LLM 오류를 일시/영구로 구분(§5), 요약 건별 커밋(§5), 후보 기간·URL 중복 차단(§5·§7), 다이제스트 날짜를 스케줄 타임존 기준으로(§5), compose에 migrate 단계 추가(§8)
> 개정: v1.5 (2026-12-10) — 구조 리뷰 반영: 다이제스트(선정·발송)를 별도 잡으로 분리해 재시도 횟수를 따로 둠(§5), `digest_items (digest_id, content_id)`·`sources.source_url` UNIQUE(§5), 점수 동점의 결정론적 처리(§5)
> 개정: v1.6 (2026-12-11) — 메모리·데이터 접근 리뷰 반영: 피드 크기·수신 시간 상한과 provider 타임아웃 명시(§5), 임베딩 실행당 상한 `EMBED_BATCH_LIMIT`(§5·§10), 묶음 쓰기 — 임베딩 저장은 배치당 문 하나, 수집은 조회로 거른 새 글만 INSERT(§5), 측정된 한계와 재측정 조건 표(§8)
> 상태: APPROVED
> 모드: Builder (백엔드 포트폴리오)
> 참조 기획서: [PROJECT_PLAN.md](./PROJECT_PLAN.md)

이 문서는 `PROJECT_PLAN.md`의 기획을 검토한 뒤 **확정한 기술 결정과 보완 사항**을 담는다.
기획서는 "무엇을 만들 것인가"이고, 이 문서는 "어떻게 만들 것인가 + 왜 그렇게 정했는가"이다.

---

## 1. 문제 정의

개발자·직장인은 뉴스레터·블로그·기술 아티클을 잔뜩 구독하지만 실제로 읽는 비율은 낮다.
**RSS로 수집 → LLM으로 요약 → 관심사 점수로 필터 → 하루치 다이제스트 이메일**로 묶어 보내는
배치 파이프라인으로 정보 과부하를 줄인다.

**진짜 목표(포트폴리오 관점):** 단순 기능 나열이 아니라 다음을 *깊게* 증명한다.
- API 서버 / 워커 / 스케줄러를 분리한 비동기 파이프라인 설계
- LLM 추상화 + 비용 최적화 (캐싱, 저비용 모델, 토큰 절약)
- 실패 처리(재시도·백오프·idempotency)와 데이터 중복 제거
- docker-compose 기반 재현 가능한 운영 환경

---

## 2. 확정 기술 결정

| 항목 | 확정 | 이유 |
|------|------|------|
| 언어 | Python 3.12+ | 3.7 EOL → 최신 LTS급 |
| API 서버 | **FastAPI** | async, Pydantic 검증, 자동 OpenAPI 문서 |
| 워커 | **Arq** | async 네이티브 → API와 동일한 멘탈 모델로 코드 통일 |
| 스케줄러 | **APScheduler** | MVP엔 충분. **worker 컨테이너 내 별도 프로세스로 기동** (전용 컨테이너 불필요). 둘 중 한 프로세스라도 죽으면 컨테이너를 내려 재시작시킨다(스케줄러만 조용히 죽는 상황 방지). 운영 시 Arq cron으로 흡수 가능 |
| DB | **PostgreSQL** | |
| 캐시 / 브로커 | **Redis** | Arq 작업 큐 + 캐시 겸용 |
| AI | **LLM 추상화 레이어** | 저비용 모델 시작, 프롬프트 캐싱, 공급자 교체 가능 |
| 컨테이너 | **Docker / docker-compose** | app + worker + postgres + redis 일괄 기동 (+ 한 번 돌고 끝나는 migrate 단계) |
| 테스트 | **pytest + 가짜 LLM provider 주입** | 비용 0원으로 파이프라인 검증 |

### 왜 Arq인가 (vs Celery)
FastAPI(`async def`)와 워커를 둘 다 async로 통일하면 코드 전체가 한 가지 멘탈 모델로 읽힌다.
RSS 긁기·LLM 호출은 전부 네트워크 대기(I/O)라 async 궁합이 좋다. Celery를 쓰면 async↔sync
경계 관리라는 마찰이 생긴다. (단, 재시도/모니터링 시각화를 전면에 내세우고 싶다면 Celery+Flower가
더 화려하다 — 의도적으로 Arq를 택했고, 모니터링은 구조화 로깅 + 작업 결과 테이블로 대체한다.)

### 컴포넌트 역할 (3장 다이어그램의 코드 관점 해석)
```
APScheduler (스케줄러)   정해진 시각에 작업을 Redis 큐에 등록      ← 알람시계
        │
        ▼
Arq (워커)               큐에서 꺼내 실제 실행                      ← 요리사
        │                 ├─ collect_feeds()    RSS 수집
        │                 ├─ summarize(content) LLM 요약
        │                 └─ send_digest(user)  메일 발송
        ▼
FastAPI (API)            사용자/관심사 CRUD, 다이제스트 조회        ← 홀 서버
                          무거운 일은 직접 안 하고 워커에 위임
Redis                    작업 대기열 + 캐시                         ← 주문 전표 게시판
```

---

## 3. 도전한 전제와 보완 결정

기획서를 검토하며 짚은 빈틈과, 그에 대한 확정 처리.

| # | 짚은 점 | 확정 처리 |
|---|---------|-----------|
| 1 | Flask/FastAPI 미결정 | **FastAPI 확정** (위 2장) |
| 2 | `users`에 인증·가입 흐름 없음 | **MVP는 단일 유저(seed)로 시작. 스키마는 멀티유저(`user_id` FK 유지). 가입/로그인/JWT는 V2** |
| 3 | "관리자 페이지"는 스코프 크리프 | **별도 프론트 화면 X → FastAPI 자동 Swagger UI를 관리자 콘솔로 사용** |
| 4 | 실패 처리 부재 | **재시도/백오프, dead-letter, 발송 idempotency 명시 (5장)** — 포트폴리오의 진짜 볼거리 |
| 5 | 테스트 전략 없음 | **pytest + 가짜 LLM provider 주입. LLM 추상화가 여기서 값을 함** |
| 6 | 크롤링 ToS/차단 리스크 | **MVP는 RSS만으로 못 박음. Medium·네이버블로그 스크래핑 미약속** |
| 7 | 상시 EC2는 배치에 과함 | **docker-compose 재현 + 아키텍처 문서. 상시배포 안 함 (필요 시 Lambda+EventBridge)** |
| 8 | 필터링(2.3)과 추천(2.4)이 MVP에선 동일 기능 | **MVP는 점수 함수 하나(키워드 겹침). `user_events`는 깔아두되 행동기반 추천은 V4** |

---

## 4. 시스템 아키텍처

```
            ┌─────────────┐
            │ APScheduler │  매일 N시 → 작업을 Redis 큐에 등록
            └──────┬──────┘
                   ▼
            ┌─────────────┐
            │  Arq Worker │  async 백그라운드 실행
            └──────┬──────┘
                   ▼
  RSS 수집 → contents(DB) → LLM 요약(캐싱) → 키워드 추출
                                                │
                                                ▼
                                  관심도 점수 계산(키워드 겹침)
                                                │
                                                ▼
                                  일일 다이제스트 → Email(EmailSender — 현재 Fake, SES는 미구현 §8)

  ┌──────────────┐
  │  FastAPI App │  사용자/관심사 CRUD + 다이제스트 조회 + /docs(Swagger)
  └──────────────┘

  공통: PostgreSQL(영속), Redis(큐+캐시)
```

**분리 원칙:** API는 즉시 응답, 무거운 일(수집·요약·발송)은 전부 워커로 위임.

---

## 5. 데이터 모델 & 핵심 메커니즘

기획서 5장을 기준으로, 확정된 메커니즘을 덧붙인다.

| 테이블 | 핵심 컬럼 | 메커니즘 |
|--------|----------|----------|
| `users` | id, email, nickname, created_at | MVP는 seed 1명. 비밀번호/인증은 V2 |
| `sources` | id, source_name, **source_url**, source_type | RSS URL 등록. `source_url` UNIQUE → 같은 피드의 중복 등록 차단. seed는 `ON CONFLICT`로 멱등(여러 번 돌려도 1행) |
| `contents` | id, source_id, title, content, **original_url**, published_at, **content_hash**, collected_at | `content_hash` UNIQUE로 본문이 같은 글 차단 + 요약 캐시 키. `original_url`(정규화된 URL) UNIQUE로 주소가 같은 글 차단. `collected_at`은 발행일 없는 글의 후보 기간 판정용 |
| `summaries` | id, content_id, summary, keywords, reading_time, **embedding** | 본문 해시 기준 캐싱 → 같은 글 재요약 금지. **keywords는 JSONB 배열**(정규화된 canonical 태그, 필요 시 GIN 인덱스). **embedding은 `vector(1024)`**(bge-m3 기준, V3) — NULL이면 `embed_pending` 대상. 모델 교체로 차원이 바뀌면 마이그레이션 필요 |
| `user_interests` | id, user_id, keyword | 점수 계산 입력. **등록 시 키워드 정규화 함수 적용** (아래 적용 정책 참고) |
| `user_events` | id, user_id, content_id, event_type(view/click/save), created_at | V4 추천 엔진용 데이터 적재 (MVP는 쌓기만) |
| `digests` | id, user_id, **digest_date**, status, sent_at | 하루 한 통 발송 단위. **(user_id, digest_date) UNIQUE = 발송 idempotency의 실체** |
| `digest_items` | id, digest_id, content_id, **score** | 그날 다이제스트에 담긴 글 + 선정 당시 점수 스냅샷 → 점수 함수 품질 회고·V3/V4 개선의 측정 데이터. **(digest_id, content_id) UNIQUE** → 한 다이제스트에 같은 글은 한 번만. `content_id` 인덱스는 후보 조회용 |
| `dead_letters` | id, job_type, content_id, error, **attempts**, created_at, updated_at | 실패 처리의 실체(아래 "실패 처리"). **(job_type, content_id) UNIQUE** → 대상당 1행 upsert, attempts 누적. `attempts >= DEADLETTER_MAX_ATTEMPTS`(기본 3)이면 재처리 대상에서 제외(park) |

> **v1.1 변경:** 기존 `notifications(id, user_id, content_id, send_type, status)`를 `digests` + `digest_items`로 교체.
> 이전 스키마는 건별 발송 모델이라 (1) 문서가 약속한 (user, digest-date) 유니크 제약을 걸 컬럼이 없었고,
> (2) "하루치 한 통" 다이제스트(한 발송 = 여러 콘텐츠) 모델과 구조가 맞지 않았다. `send_type`(채널)은 멀티채널이 생기는 V2에서 `digests`에 복원.

### 비용 최적화 (확정)
- LLM 호출은 인터페이스로 추상화 → 모델 교체 + 테스트 더블 주입
- 요약·키워드는 저비용 모델(flash/mini/nano급)로 시작, 측정 후에만 승급
- **프롬프트 캐싱**으로 반복 시스템 프롬프트 비용 절감
- **예상 읽기 시간은 LLM이 아니라** 본문 글자수 ÷ 분당 속도로 직접 계산
- 출력은 **구조화(JSON)** 로 받아 파싱
- `content_hash` 캐싱으로 동일 콘텐츠 재요약 0회

### 실패 처리 (확정 — 신규)
- **재시도/백오프:** LLM·SES·RSS 호출은 지수 백오프로 재시도. 재시도 단위는 경로마다 다르다 — LLM 429는 **`run_pipeline` 잡 단위**, 발송 실패는 **다이제스트 잡 단위**(둘 다 Arq `Retry`, 시도 횟수는 잡마다 따로), RSS는 **소스 단위**(잡 안에서)
  - **잡은 둘로 나눈다 (v1.5)** — 스케줄러는 `run_pipeline` 하나만 건다. `run_pipeline`은 수집 → 요약 → (임베딩)까지 하고, 끝나면 `build_and_send_digest`(선정·발송)를 **별도 잡으로** 큐에 넣는다. 한 잡 안에서 발송까지 부르면 (1) 발송 실패의 재시도가 잡 전체를 다시 돌려 피드를 또 긁고 요약 배치(LLM 호출 최대 `SUMMARIZE_BATCH_LIMIT`건)를 또 돌리며, (2) 요약이 429로 시도 횟수를 쓴 날엔 발송이 재시도할 횟수가 남지 않는다 — 아래 RSS를 소스 단위로 옮긴 것과 같은 이유다. 요약이 재시도 중일 때는 다이제스트 잡을 걸지 않고, 요약이 끝났을 때(마지막 시도의 429 포함) 건다. 다이제스트 날짜는 스케줄러 → `run_pipeline` → 다이제스트 잡으로 같은 값이 그대로 전달된다.
  - **다이제스트 잡의 id는 날짜에서 나온다 (v1.5)** — `digest:<digest_date>`. Arq는 같은 id의 잡이 대기·실행 중이면 새로 넣지 않으므로, `run_pipeline`이 다시 돌아도 큐에는 하나만 남는다. 중복 발송을 막는 실체는 여전히 `digests` UNIQUE이고, 이 id는 그 앞단의 정리다. Arq는 결과가 남아 있는 id도 거절하므로(기본 1시간), 이 잡은 결과를 Redis에 남기지 않게 등록한다 — 끝난 뒤 같은 날짜를 바로 다시 걸 수 있다. 발송 여부는 `digests` 테이블과 로그로 본다.
  - **수집과 요약은 나누지 않는다 (v1.5)** — 요약의 429 재시도는 수집부터 다시 돈다. 수집은 멱등이고 LLM 비용이 없으며, 스스로 잡을 재시도시키지 않아 시도 횟수도 쓰지 않는다. 발송에서 문제였던 두 가지가 해당하지 않으므로 그대로 둔다.
  - **LLM 요약 경로엔 full jitter 적용** — 새 글 다수를 병렬로 요약하다 공유 rate limit(429)에 걸리면 작업들이 동시에 실패→동시에 재시도하며 thundering herd가 발생한다. 대기 시간을 `random(0, base × 2**attempt)`로 무작위화(full jitter)해 재시도 파도를 흩뿌린다. (Arq `Retry(defer=...)`에 이 값을 실어 보냄)
  - **RSS는 소스 단위로 재시도 (v1.4)** — 한 소스가 실패했다고 잡 전체를 재시도하면 멀쩡한 소스를 다시 긁고, 뒤 단계(요약·발송)가 밀리며, 잡의 재시도 횟수를 수집이 다 써서 요약 쪽 429 재시도 여유가 사라진다. 그래서 실패한 소스만 `COLLECT_MAX_TRIES`(기본 3)회까지 다시 시도하고, 끝내 실패하면 로그와 결과 요약(`failed`)에 남긴 채 다음 단계로 진행한다.
  - **RSS·이메일 발송엔 jitter 미적용 (의도된 생략)** — RSS는 피드마다 호스트가 달라 한 대상에 몰리지 않고, 발송은 하루 1통(단일 유저)이라 herd가 없다. 불필요한 무작위화를 피하는 분별이지 누락이 아니다. → 두 경로는 결정론적 지수 백오프 그대로. (발송 경로의 백오프는 `EmailError` 기준으로 구현돼 있고, 실제 sender는 현재 Fake — SES 연결 시 그대로 적용된다.)
- **dead-letter:** N회 실패한 작업은 `dead_letters` 테이블에 기록하고 파이프라인은 계속 진행 (한 건 실패가 전체를 막지 않음). park된 글은 `DELETE /dead-letters/{id}`로 풀 수 있다
- **LLM 오류 분류 (v1.4):** "다시 하면 될 일인가"로 나눈다. **영구 오류**(잘못된 구조화 출력, 4xx)만 dead-letter에 쌓는다. **일시 장애**(연결 실패·타임아웃·5xx)는 글 탓이 아니므로 쌓지 않고 다음 실행으로 미룬다 — 구분하지 않으면 공급자가 며칠 죽은 것만으로 밀린 글이 전부 park되어 영구 제외된다. 일시 장애가 3회 연속되면 공급자가 내려간 것으로 보고 그 실행의 요약을 접는다(남은 글마다 타임아웃을 기다리지 않음). **429**는 `run_pipeline` 잡 단위 full jitter 재시도이고, 마지막 시도에서도 429면 잡을 실패시키지 않고 이미 요약된 글로 다이제스트 잡을 건다
- **요약은 건별 커밋 (v1.4):** LLM 호출은 느리고 비용이 든다. 한 건 끝날 때마다 커밋해, 도중에 프로세스가 죽거나 잡 타임아웃에 걸려도 끝난 요약은 남는다(재요약 0회 유지). 한 실행의 요약 건수는 `SUMMARIZE_BATCH_LIMIT`(기본 50)으로 제한하고 남은 글은 다음 실행이 이어서 처리한다
- **외부 호출에는 크기·시간 상한을 명시한다 (v1.6):** 상한이 없는 외부 입력 하나가 잡 전체(`job_timeout` 1,800초)를 붙잡지 못하게 한다. 피드는 크기(`COLLECT_MAX_FEED_BYTES`, 기본 5 MB — 넘으면 그 소스는 재시도 없이 실패)와 전체 수신 시간(`COLLECT_FETCH_TIMEOUT_SECONDS`, 기본 30초)을 제한한다. provider는 타임아웃을 SDK 기본값에 맡기지 않는다 — Anthropic SDK의 기본 읽기 타임아웃은 600초라, 위 "일시 장애 3회 연속이면 접는다"가 동작하기 전에(3 × 600초 = 1,800초) 잡 타임아웃이 먼저 터진다. 읽기 60초(Anthropic)·120초(Ollama 요약)·60초(Ollama 임베딩), 연결은 모두 5초
- **임베딩도 실행당 상한 (v1.6):** 한 실행의 임베딩 건수는 `EMBED_BATCH_LIMIT`(기본 160 = provider 배치 16건 × 10회)으로 제한한다. 상한이 없으면 `SCORING_STRATEGY`를 jaccard에서 embedding으로 바꾼 뒤의 첫 실행에 밀린 요약이 전부 한 잡에 실린다(측정: 대기 9,900건 → 조회 9.1 MB, provider 호출 619회). 남은 요약은 다음 실행이 이어서 채우고, 급하면 `embed_pending` 잡을 여러 번 걸면 된다. 순서는 **최신 요약부터**다 — 다이제스트 후보는 최근 글뿐이라, 오래된 것부터 채우면 밀린 분량이 끝날 때까지 다이제스트가 빈다. 임베딩이 아직 없는 글은 그 실행의 후보에서 빠질 뿐 오류가 아니며(후보 조회의 `IS NOT NULL`), 채워진 뒤의 실행에서 후보가 된다(후보 기간 안이라면). 160은 측정으로 정한 값이 아니라 출발값이다 — 하루 요약 상한(50)의 3배 남짓이고, 호출 10회는 매번 읽기 타임아웃(60초)에 걸려도 600초다. 임베딩 호출 지연을 재고 나서 조정한다
- **쓰기는 묶어서, 중복 판정은 DB가 (v1.6):** 임베딩 저장은 배치(16건)당 UPDATE 문 하나(executemany)로 보낸다 — 행마다 보내면 문 16개(측정: 801 ms → 51 ms). 수집은 저장 전에 피드당 조회 한 번으로 이미 있는 URL·해시를 확인하고 새 글만 INSERT한다 — 전부 보내면 매 실행마다 저장되지 않을 본문을 DB로 싣는다(측정: 피드 3개 × 20건이 전부 기존 글일 때 INSERT 60개·약 1.3 MB·3.0초, 확인 조회는 5.8 ms. 충돌한 INSERT는 `contents.id` 시퀀스 값도 버린다). 조회는 최적화일 뿐이다: INSERT의 `ON CONFLICT DO NOTHING`은 그대로 두어 조회와 INSERT 사이의 경합·같은 피드 안의 중복을 흡수하고, 수집 결과의 `new`는 조회가 아니라 INSERT가 실제로 쓴 행으로 센다. 절대 시간은 측정 환경(Windows Docker 포트 포워딩)의 값이라 문 수와 바이트를 근거로 본다
- **idempotency:** 파이프라인 재실행해도 (1) 요약은 `content_hash`로, (2) 발송은 `digests`의 (user_id, digest_date) 유니크 제약으로 중복 방지
- **다이제스트 날짜 (v1.4):** `digest_date`는 서버 시계가 아니라 **스케줄 타임존(`SCHEDULE_TIMEZONE`) 기준**이다. 컨테이너 시계는 UTC라, KST 08:00 실행 시 UTC 날짜를 쓰면 하루 밀린다. 스케줄러가 enqueue 시점에 날짜를 확정해 잡 인자로 넘기고 `run_pipeline`이 그 값을 다이제스트 잡에 그대로 넘기므로, 어느 잡의 재시도가 자정을 넘겨도 같은 날짜의 다이제스트로 처리된다

### 관심도 점수 함수 (확정 — 키워드 겹침)

`user_interests.keyword`(집합 A)와 `summaries.keywords`(집합 B)를 비교해 숫자 하나를 만든다.
MVP는 **Jaccard 계수 하나로 못 박는다.** 아래는 검토한 측도와 그 출처.

| 방식 | 식 | 계열 | 성격 / 채택 여부 |
|------|-----|------|------------------|
| 교집합 크기 | `\|A∩B\|` | 기초 집합론 | 단순하지만 길이 편향 → 단독 사용 X |
| **Jaccard 계수** | `\|A∩B\| / \|A∪B\|` | 집합 유사도 | 0~1 정규화, 직관적 → **채택** |
| Overlap 계수 | `\|A∩B\| / min(\|A\|,\|B\|)` | 집합 유사도 | 작은 집합이 포함되면 1.0, 관대 → 보류 |
| Sørensen–Dice | `2\|A∩B\| / (\|A\|+\|B\|)` | 집합 유사도 | Jaccard의 단조변환, 교집합 가중 → 보류 |
| Tversky 지수 | `\|A∩B\| / (\|A∩B\| + α\|A∖B\| + β\|B∖A\|)` | 비대칭 일반화 | α·β로 비대칭 부여, 위 측도들의 상위 일반화 → MVP엔 과함 |

**채택: Jaccard.** 이유 (1) 0~1 정규화라 threshold·top-N 자르기가 직관적, (2) A·B 크기가 달라도 동작, (3) README에 한 줄로 근거 설명 가능.
Overlap 계수는 "유저 관심사가 콘텐츠 키워드에 다 포함되면 무조건 1.0"이라 변별력이 떨어져 보류.

**한계(중요):** Jaccard는 키워드 빈도(tf)·희소성(idf)을 무시하고, 정확 토큰 매칭이라 표기 흔들림에 약하다.
IR 교과서가 정확히 이 한계를 지적하며 tf-idf·코사인 유사도로 넘어간다(Manning et al. 2008, 6장).
`lede`에서 그 방향(가중 벡터·임베딩)은 **V3(벡터 검색)**이다. MVP는 키워드 겹침까지.

> **실측(2026-07, V3 착수)**: 임베딩 코사인(bge-m3, 로컬)이 Jaccard가 0으로 놓치는 의미 동의어를 잡음 — `AI↔인공지능` 0.828, `주식↔증시` 0.757 (Jaccard 0.0), 무관 `AI↔떡볶이` 0.452. 알려진 표기 변형은 정규화, 의미 동의어는 임베딩이 담당(상보). 코드: `app/embedding/`, `app/scoring/cosine.py`.
>
> **알려진 한계 — 임베딩 전략엔 하한선이 없다:** Jaccard 전략은 `score > 0`이 "전혀 안 겹치면 제외"를 보장하지만, 코사인은 무관한 쌍도 0보다 큰 값을 준다(`AI↔떡볶이` 0.452). 현재 `rank_by_cosine`은 하한선 없이 상위 N건을 고르므로, 후보가 적은 날엔 무관한 글이 다이제스트에 들어갈 수 있다. 하한선 값은 측정 없이 정하지 않는다(§5 "측정 후에만 승급") — 코사인 threshold 튜닝은 §10 V3 확장 항목. 선정 경로는 파이썬 계산(`rank_by_cosine`)이며, pgvector `<=>` 질의는 `EmbeddingRepository.find_similar`에 구현·통합 테스트돼 있으나 파이프라인에선 아직 쓰지 않는다(V3 유사 콘텐츠 추천용).

#### 적용 정책 (확정 — v1.1 신규)

측도(Jaccard)만큼 중요한 것이 **입력 품질과 절단 방식**이다. 다음 네 가지를 MVP에 포함한다.

1. **키워드 정규화 (통제 어휘)** — Jaccard의 최대 약점인 표기 흔들림(`도커`/`Docker`/`docker`, `람다`/`AWS Lambda`)은
   V3 임베딩 없이 생성 시점에 막는다. LLM 요약 프롬프트에서 키워드를 **canonical 형태(영문 소문자, 별칭 통일)**로
   출력하도록 강제하고, `user_interests` 등록 시에도 **동일한 정규화 함수**(소문자화 + 별칭 매핑 테이블)를 태워
   두 집합을 같은 공간에 놓는다. 토큰 비용 증가 거의 없음.
2. **선정 정책: 절대 threshold 대신 top-N** — 관심사 5개 × 콘텐츠 키워드 4~5개 수준의 작은 집합에서
   Jaccard 값은 0, 0.11, 0.25처럼 이산적이다. 절대 기준("0.3 이상")은 발송 분량이 날마다 널뛴다.
   **`score > 0` 중 상위 N건(기본 N=5), 동점은 `published_at` 최신순**으로 확정. 해당 글이 0건인 날은 발송 스킵.
   점수와 `published_at`까지 같으면 **콘텐츠 id 오름차순**으로 정한다 — 같은 입력이면 실행할 때마다 같은 순서가 나와야 한다(v1.5).
   임베딩 전략(코사인) 경로에도 같은 동점 처리(`published_at` 최신순 → id 오름차순)를 적용한다.
   선정된 점수는 `digest_items.score`에 스냅샷으로 기록한다.
3. **관찰 트리거 (전환 조건 명시)** — 관심사가 많은 유저일수록 분모(합집합)가 커져 점수가 전반적으로
   깎이는 현상이 *측정되면*, 위 표의 Tversky 지수에서 α=0, β=1로 둔 비대칭형 `|A∩B|/|B|`
   ("콘텐츠 키워드 중 관심사에 닿는 비율")로 전환을 검토한다. 측정 전 선제 도입은 하지 않는다 — 본 문서의
   "측정 후에만 승급" 원칙과 동일.
4. **후보 기간 (v1.4 신규)** — 후보는 최근 `DIGEST_CANDIDATE_DAYS`(기본 7)일 안에 발행된 글로 제한한다(발행일이 없으면 수집 시각 기준).
   기간이 없으면 한 번 안 뽑힌 글이 영원히 후보로 남아 몇 달 전 글이 오늘 다이제스트에 들어갈 수 있고, 후보 수도 끝없이 늘어난다.
   7일은 측정으로 정한 값이 아니라 출발값이다 — 소스의 발행 빈도를 보고 조정한다.

#### 참고 출처
- **Jaccard 계수:** Jaccard, P. (1901). *Étude comparative de la distribution florale dans une portion des Alpes et des Jura.* Bulletin de la Société Vaudoise des Sciences Naturelles, 37, 547–579. (영문판: Jaccard, P. (1912). *The distribution of the flora in the alpine zone.* New Phytologist, 11(2), 37–50.)
- **Overlap 계수 (Szymkiewicz–Simpson):** 이름 귀속은 통설 수준이며 1차 출처가 불분명(위키피디아도 citation needed). 흔히 Simpson의 생물지리학 논문(1943·1947·1960)으로 거슬러 올라가고, IR 맥락의 "overlap" 용어는 McGill, Koll & Noreault (1979)에 등장.
- **Sørensen–Dice 계수:** Dice, L. R. (1945). *Measures of the amount of ecologic association between species.* Ecology, 26(3), 297–302.
- **Tversky 지수:** Tversky, A. (1977). *Features of similarity.* Psychological Review, 84(4), 327–352.
- **IR 관점 · Jaccard의 스코어링 한계 · tf-idf/코사인:** Manning, C. D., Raghavan, P., & Schütze, H. (2008). *Introduction to Information Retrieval.* Cambridge University Press. (6장 스코어링, 19장 near-duplicate/shingling. 전문 무료: nlp.stanford.edu/IR-book)

---

## 6. 검토한 접근 방식

### Approach A — 수직 슬라이스 우선 (채택) ✅
- **요약:** RSS 1개 → DB → 요약 1건 → 내 메일. 파이프라인 뼈대를 끝까지 관통 후 살 붙이기.
- **효과:** 가장 위험한 "수집→요약→전달 연결"을 1주 안에 검증. 이후 확장은 저위험.
- **재사용:** 기획서 7장 0단계가 이미 이 전략.

### Approach B — 기능별 수평 구축
- **요약:** 수집 모듈 완성 → 요약 모듈 완성 → 발송 모듈 완성 순으로.
- **단점:** 끝까지 연결되기 전엔 동작하는 게 없음. 통합 시점에 위험이 몰림. **기각.**

### Approach C — LLM 없이 규칙 기반 먼저
- **요약:** 요약을 LLM 대신 추출 요약(문장 스코어링)으로 먼저, 나중에 LLM 교체.
- **장점:** 비용 0으로 파이프라인 검증.
- **판단:** 불필요. LLM 추상화 레이어 + 가짜 provider로 같은 효과를 더 깔끔하게 얻음. 보류.

**채택: Approach A.** 포트폴리오에서 "동작하는 한 줄기"가 "미완성 여러 줄기"를 이긴다.

---

## 7. 빌드 순서

### 0단계 — 수직 슬라이스 (약 1주)
1. RSS 피드 **하나** 수집
2. DB에 원문 저장 (`content_hash` 포함)
3. LLM으로 3줄 요약 1건 생성 (추상화 레이어 통해)
4. 결과를 **내 이메일로** 발송 (`EmailSender` 추상화 — 현재 구현은 Fake, SES는 §8)
- 동시에: docker-compose 뼈대(app+worker+postgres+redis), pytest 첫 통과

### MVP (약 2~4주)
- RSS 다중 소스 수집 + 중복 제거(URL 정규화 + content_hash) — URL은 scheme·host 소문자화, fragment·추적 쿼리(`utm_*` 등) 제거 후 UNIQUE. 본문이 수정돼 해시가 달라진 글도 URL이 같으면 다시 수집하지 않는다(수정본 재요약은 하지 않는 선택)
- LLM 요약 (캐싱 적용)
- 관심사 등록 + 단순 점수 기반 필터링 (점수 함수 1개 + 키워드 정규화 + top-N 선정)
- Email 일일 다이제스트 발송 (idempotent)
- 실패 처리(재시도/백오프/dead-letter)
- Swagger UI = 관리자 콘솔
- pytest 커버리지 (가짜 LLM provider)

---

## 8. 배포 / 운영

- **docker-compose up** 한 줄로 전체 스택 재현 (app + worker + postgres + redis). 마이그레이션·seed는 `migrate` 단계가 먼저 수행하고, 성공해야 app·worker가 뜬다
- 의존성은 `uv.lock`으로 버전을 고정한다 — 로컬·Docker·CI가 같은 버전을 설치해야 "재현"이 시간이 지나도 유지된다
- README에 아키텍처 다이어그램 + 분리 설계 근거
- 기획서의 AWS EC2/RDS/S3는 **"이런 클라우드 아키텍처를 안다"는 설계 의도**로 README에 명시 (실제 상시배포는 안 함)
- 라이브 URL이 필요해지면 → 배치 성격에 맞는 **Lambda + EventBridge(cron)** 를 후속 마일스톤으로 (비용 거의 0). MVP 범위 아님.

### 측정된 한계와 재측정 조건 (v1.6)

고치지 않고 **알고 두는** 한계다. 지금 규모(소스 3곳, 유입 연 약 1,000건 — 추정)에서는 문제가 되지 않고, 미리 고치면 측정 없는 최적화가 된다(§5 "측정 후에만 승급"). 대신 어느 숫자에서 다시 볼지를 적어 둔다.
측정은 합성 데이터(contents 10,000건, 본문 8,500자, 임베딩 1,024차원) 기준이다. 절대 시간은 측정 환경(Windows Docker 포트 포워딩)에 따라 달라지므로 건수·바이트를 먼저 본다.

| 한계 | 값 (측정/추정) | 다시 볼 조건 |
|------|----------------|--------------|
| **임베딩 후보를 파이썬 float 리스트로 든다** — 코사인 선정(`rank_by_cosine`)이 후보 벡터를 전부 메모리에 올린다 | 후보 1건당 44 KB, float32 크기의 11배 (측정). 후보 103건(7일분) = 4.8 MB, 3,456건 = 155 MB·피크 186 MB (측정) | 후보 기간 안의 글이 **약 1,000건**(44 MB, 추정)에 가까워질 때. numpy float32면 건당 4 KB지만 후보 100건에서는 오히려 느렸고(39 ms vs 8 ms, 측정) 직접 의존성도 아니다 — 그때 다시 잰다 |
| **후보 조회가 매 실행 `contents`·`summaries`를 전부 훑는다** | contents 10,000건에서 4.4 ms (측정), 100,000건에서 약 45 ms (추정). 하루 한 번 | contents **약 100,000건**. `coalesce(published_at, collected_at)` 표현식 인덱스로 1.1 ms까지 줄어드는 것은 확인했으나(측정) 추가하지 않았다 |
| **park된 dead-letter id를 요약 대기 조회의 바인드 파라미터로 넘긴다** | asyncpg의 문당 파라미터 상한 32,767개 (드라이버 고정값) | park된 글이 **수만 건**에 가까워질 때. park가 그만큼 쌓였다는 것 자체가 먼저 볼 문제다 |
| **보존 기간 정책이 없다** — 글·요약을 지우지 않는다 | `contents` 10,000건당 약 232 MB (측정 — 압축되지 않는 합성 본문이라 상한), 임베딩 포함 `summaries` 9,900건당 약 74 MB (측정). 현재 유입이면 연 수십 MB (추정) | 디스크가 문제 되거나 삭제를 도입할 때. `user_events.content_id`·`dead_letters.content_id`·`contents.source_id`에 인덱스가 없어 CASCADE 삭제가 그 테이블들을 훑는다는 점을 그때 함께 다룬다 |
| **잡 시간 예산** — `job_timeout` 1,800초, `SUMMARIZE_BATCH_LIMIT` 50 | 로컬 Ollama 지연 분포([OLLAMA.md](./OLLAMA.md)) 기준 배치 하나에 약 1,055초 = 예산의 59% (추정) | 건당 평균 지연이 **36초**(1,800 ÷ 50)를 넘으면 예산을 넘는다. Arq는 시간 초과된 잡을 재시도하지 않는다 — 건별 커밋이라 끝난 요약은 남지만 그날 다이제스트 잡은 걸리지 않는다. `SUMMARIZE_BATCH_LIMIT`·`EMBED_BATCH_LIMIT`을 올리거나 더 느린 모델로 바꿀 때 다시 계산한다 |
| **Arq `max_jobs`가 기본값 10** — 수동 `summarize_pending`이 스케줄된 `run_pipeline`과 겹치면 같은 대기 글을 양쪽이 LLM에 보낸다 | 중복 요약은 저장되지 않는다(`summaries.content_id` UNIQUE). 버리는 것은 호출 비용 — 한 번 겹칠 때 로컬 CPU 약 15분, Haiku면 약 0.33 USD (추정) | 수동 실행이 잦아지거나 유료 provider를 상시로 쓸 때. `max_jobs=1`로 바꾸지 않았다 — 헬스체크용 `ping`까지 파이프라인 뒤에 줄을 선다 |
| **피드 크기 상한 5 MB**(`COLLECT_MAX_FEED_BYTES`)가 글 길이와 피드당 항목 수의 실질적 상한이다 | feedparser 피크 메모리는 문서 크기의 4.2배 (측정). gzip 청크 하나가 풀리는 순간에는 일시적으로 수십 MB까지 늘 수 있다 (추정) | 상한을 올릴 때, 또는 워커 메모리 제한(compose)을 낮출 때 |
| **요약 대기 글을 본문째 읽는다** | 행당 약 18 KB, 그중 17 KB가 본문 (측정). 50행 = 1.8 MB, 5,000행 = 94 MB (측정) | `SUMMARIZE_BATCH_LIMIT`을 올릴 때 — 이 수치로 메모리를 먼저 계산한다 |

### 이메일 발송 주의 (SES)
- **현황(2026-10): SES sender는 미구현.** `app/email/senders/`에는 `FakeEmailSender`만 있고, `EMAIL_PROVIDER`가 `fake` 외 값이면 `app/email/factory.py`가 `ValueError`를 던진다. 렌더링 결과는 `docs/samples/`로 확인.
- 알려진 구멍: `sender.send()` 성공과 `mark_sent` 커밋 사이에 프로세스가 죽으면 재발송된다(at-least-once). sender가 Fake인 지금은 실제 피해가 없고, SES를 붙일 때 다룬다.
- SES는 초기 **샌드박스 모드** — 인증된 주소로만 발송 가능. MVP("내 메일")엔 무관.
- 멀티유저(V2) 전환 시 SES 프로덕션 액세스 승인 필요 → 알려진 게이트로 기록.

---

## 9. 성공 기준

> 현황 기준일: 2026-12-10

- [x] `docker compose up` 한 줄로 전체 스택 기동 (migrate 단계가 마이그레이션·seed, worker가 스케줄러까지 자동)
- [ ] RSS 다중 소스 → 요약 → 일일 다이제스트 이메일이 스케줄대로 자동 발송 — **부분 달성**: 다중 소스 수집·요약·다이제스트 빌드는 스케줄로 자동 실행. **실제 메일 발송은 미달성**(sender가 Fake, §8)
- [x] 같은 콘텐츠 재실행 시 재요약 0회, 중복 발송 0회 (실 Postgres 통합 테스트로 검증 — 배치 도중 죽은 뒤 재실행하는 경우 포함)
- [x] 관심사와 키워드가 전혀 겹치지 않는 콘텐츠는 다이제스트에 미포함 — **`SCORING_STRATEGY=jaccard`(기본) 기준.** `embedding` 전략은 하한선이 없어 미보장(§5 "알려진 한계")
- [x] LLM 호출 실패가 전체 파이프라인을 멈추지 않음 (실패 격리 + `dead_letters` retry-then-park, 일시 장애는 park하지 않음 — `tests/integration/test_pipeline_jobs.py`)
- [x] pytest가 가짜 LLM provider로 비용 0원에 파이프라인 통과
- [x] LLM 비용을 측정된 숫자로 README에 제시 (캐싱 전/후 비교 — 로컬 EXAONE 3.5 기준 토큰·시간, Anthropic Haiku 4.5 기준 토큰·시간·USD는 [ANTHROPIC-실측.md](./ANTHROPIC-실측.md))

---

## 10. 향후 고도화 (기획서 8장 유지)

| 버전 | 내용 |
|------|------|
| V2 | 가입/로그인/JWT 인증, 멀티유저, Slack/Discord/Telegram 연동, SES 프로덕션 |
| V3 (일부 구현) | **임베딩 provider(ollama bge-m3) + pgvector 저장 + 점수 전략 스위치(jaccard↔embedding) 완료.** 임베딩 단계는 `SCORING_STRATEGY=embedding`일 때만 파이프라인에서 실행된다(쓰지 않을 벡터를 만들지 않음, v1.4). 한 실행은 `EMBED_BATCH_LIMIT`건까지만 임베딩한다(v1.6, §5). 유사 콘텐츠 추천·재랭킹·코사인 threshold 튜닝(관찰 트리거)·Jaccard+임베딩 하이브리드는 확장 여지 |
| V4 | `user_events` 기반 개인화 추천 엔진, AI 에이전트 큐레이션 |
| V5 | SaaS 공개, 유료 구독 모델 검토 |

---

## 11. 미해결 질문

- ~~LLM 공급자 1순위?~~ → **잠정 해소(2026-06): 로컬 Ollama(EXAONE 3.5 2.4b).** 1순위였던 Anthropic(Claude Haiku)은 당시 결제 불가로 실측하지 못했고 코드 경로만 유지 → **2026-10-28 같은 코드로 실측 완료**(3건 $0.0199, 건당 ~5s): [ANTHROPIC-실측.md](./ANTHROPIC-실측.md). 한국어 요약 품질의 정량 비교는 여전히 미측정. 근거: [OLLAMA.md](./OLLAMA.md)
- 다이제스트 발송 시각 (매일 1회·top-5는 확정, 시각과 사용자 설정은 V2)
- ~~RSS 첫 소스 후보~~ → **해소(2026-06): 어피티 채택.** 아래 소스 조사 결과 참고.
- 통제 어휘(canonical 태그) 초안 확보 방법 — 수동 시드 목록 vs 첫 수집분 키워드에서 추출 후 정리

### 소스 조사 결과 (2026-06, 후보 5곳)

| 소스 | RSS | 본문 | 판정 | 비고 |
|------|:---:|:----:|------|------|
| **어피티** (uppity.co.kr/feed) | ✅ | ✅ 전문 | **채택 (seed)** | RSS 2.0 + `content:encoded` 본문 전문 (경제) |
| **토스** (toss.tech/rss.xml) | ✅ | ✅ 전문 | **채택 (seed, B3)** | `content:encoded` ~8500자 (기술). 브라우저형 UA 필요 |
| **네이버 D2** (d2.naver.com/d2.atom) | ✅ | ✅ 전문 | **채택 (seed, B3)** | Atom, 본문 포함 (기술) |
| 우아한형제들 (techblog.woowahan.com/feed/) | ✅ | ✅ 전문 | 보류 | full-text지만 **Cloudflare JS 챌린지**로 HTTP 차단(403) → 헤드리스 우회는 스코프 밖 |
| 카카오 (tech.kakao.com/feed/) | ✅ | ❌ 발췌 | 보류 | `description` ~280자, `content:encoded` 없음 — 발췌만 |
| 너겟 (nugget.im/rss) | ✅ | ❌ 없음 | 보류 | imweb 헤드라인형 — 전 항목 `<description>` 빈 태그 |
| 캐릿 (careet.net) | ❌ | — | 보류 | 표준 피드 경로 전부 404 |
| 순살브리핑 (soonsal.com) | ❌ | — | 보류 | 동일 — 공개 RSS 없음 |
| 뉴닉 (newneek.co) | ❌ | — | 보류 | 동일 — 공개 RSS 없음 |

**기준:** 요약 파이프라인은 **본문 전문**이 있어야 의미가 있다. RSS가 있어도 본문이 없거나(너겟) 발췌만(카카오) 있으면 채택하지 않는다.
경제 뉴스레터는 대부분 full-text RSS 미제공 → 멀티소스는 본문 전문이 안정적인 기술 블로그(토스·네이버 D2)로 확장. 우아한형제들은 full-text지만 Cloudflare 차단으로 보류. 보류 소스의 본문 보강은 크롤링이 필요 → **스코프 밖**(§3-6 RSS만, 크롤링 금지).

---

## 12. 세션에서 관찰한 점

- "비동기 파이프라인"을 내세우면서 워커는 sync(Celery)로 두는 흔한 함정을 피하고, FastAPI를 정하자마자 워커까지 async(Arq)로 통일하는 판단을 했다. 멘탈 모델 일관성을 중요하게 본다는 신호.
- 기획서 v1.1에 이미 `content_hash` 중복 차단, 요약 캐싱, 읽기 시간 직접 계산, LLM 추상화가 들어 있었다. 비용을 "측정 가능한 숫자"로 만들 줄 아는 사람의 설계.
- 결정을 던졌을 때 바로 고르지 않고 "Arq와 Celery는 어디에 쓰이는거야"를 먼저 물었다. 이름이 아니라 역할을 이해한 뒤 고르려는 태도 — 코드에서 우유부단함이 안 드러나는 사람의 습관.
