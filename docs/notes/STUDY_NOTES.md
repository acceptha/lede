# 복습 노트 — lede

> 세션 기록. 짧게 유지한다. 상세 설명 대신 **다시 볼 것만.**
> 커리큘럼: [STUDY_CURRICULUM.md](./STUDY_CURRICULUM.md) · 면접: [INTERVIEW.md](./INTERVIEW.md) · mypy 도입 기록: [TODO_MYPY.md](../TODO_MYPY.md)
> 코드 위치는 **파일 + 함수(클래스) 이름**으로 적는다. 줄 번호는 코드가 바뀔 때마다 틀려지지만 이름은 검색하면 나온다.

---

## 진도

| 단계 | 상태 | 날짜 |
|---|---|---|
| 0 — 지도 그리기 | ✅ 완료 | 2026-09-07 |
| 1 — 현대 파이썬 문법 | ✅ 완료 | 2026-09-07 |
| 2 — async/await | 🔄 진행 중 | 2026-09-07~ |

---

## ⚠️ 이 프로젝트에 "있는 것" / "없는 것"

> 학습 중 교과서 패턴을 여럿 접했다. **우리 코드에 있는 것과 없는 것을 섞으면 면접에서 위험하다.**
> 없는 패턴을 먼저 꺼내면 *"그럼 구현하셨어요?"* 가 오고 거기서 막힌다.
> **기본 원칙: 파일과 함수 이름을 댈 수 있는 것만 "했습니다"라고 말한다.**

| 개념 | 상태 | 근거 / 비고 |
|---|:---:|---|
| `Protocol` 기반 provider 추상화 | ✅ | `app/llm/provider.py`(`LLMProvider`), `app/email/sender.py`, `app/embedding/provider.py` |
| 키워드 전용 인자 `*` | ✅ | 거의 모든 함수 |
| `async with` · `zip(strict=True)` | ✅ | `app/embedding/pipeline.py`의 `embed_pending_summaries`, 잡의 `ctx["session_factory"]()` |
| `content_hash` UNIQUE 중복 차단 | ✅ | `app/db/models.py`의 `Content` (같은 모델에 `original_url` UNIQUE도 있다 — 주소가 같은 글 차단) |
| `digests(user_id, digest_date)` UNIQUE | ✅ | `app/db/models.py`의 `Digest` (`uq_user_digest_date`) |
| `digests.status` pending→sent | ✅ | `Digest`의 CHECK 제약(`ck_digests_status`), `app/digest/repository.py`의 `mark_sent` |
| 유저별 다이제스트 락 | ✅ | `app/digest/repository.py`의 `lock_user` (아래 "발송 멱등성") |
| dead-letter + park | ✅ | `app/db/models.py`의 `DeadLetter`, `app/deadletter/repository.py`의 `excluded_content_ids` |
| `Retry(defer=...)` + full jitter | ✅ | `app/worker.py`의 `summarize_pending`, `app/retry.py`의 `rate_limit_delay`·`full_jitter` |
| 임베딩 + pgvector 저장 | ✅ | `app/embedding/`, `app/scoring/cosine.py`. 선정용 코사인은 **파이썬에서 계산**(`rank_by_cosine`). pgvector `<=>` 질의(`find_similar`)는 구현·테스트만 돼 있고 파이프라인은 쓰지 않는다 |
| Arq Redis 키·in-progress 락·JobStatus | ✅ | 라이브러리 내부 (`.venv/` 안의 `arq/`)에서 확인 |
| **mypy** | ✅ | 2026-12-10 도입 — [TODO_MYPY.md](../TODO_MYPY.md) |
| **fan-out/fan-in (`gather` 수집)** | ❌ | 미적용 — [TODO_FANOUT.md](../TODO_FANOUT.md) |
| **멱등성 키 (Idempotency-Key)** | ❌ | 교과서 패턴. **채택 안 함** — SES 미지원 |
| **Outbox 패턴** | ❌ | 교과서 패턴. **채택 안 함** — 테이블+워커 추가 비용 |
| **SES 실발송** | ❌ | `FakeEmailSender`만 존재. 설정 `email_provider`가 `fake`만 받고, `app/email/factory.py`의 `get_email_sender`도 그 외를 `ValueError` |
| 가입/로그인/JWT · 크롤링 · 관리자 프론트 | ❌ | 스코프 가드 (CLAUDE.md) |

### 발송 멱등성 — 우리 코드의 실제

**장치는 네 개다.** 앞의 셋은 "두 번 보내기"를, 넷째는 반대쪽인 "한 번도 못 보내기"를 막는다.
(2026-12-11 이전 노트에는 "두 개뿐"이라고 적혀 있었다 — 리뷰에서 겹쳐 도는 실행과 끝내 실패한 발송이 빠져 있다는 지적을 받고 늘었다. 근거: DESIGN §5 "다이제스트 상태와 직렬화")

| # | 장치 | 위치 | 이것만 막는 것 |
|---|---|---|---|
| 1 | `(user_id, digest_date)` UNIQUE | `app/db/models.py`의 `Digest` | 같은 날 다이제스트 **행이 두 개** 생기는 것. 이미 있는 행 하나를 두 실행이 함께 읽고 함께 보내는 것은 못 막는다 |
| 2 | 유저별 락 | `app/digest/repository.py`의 `lock_user` | **겹쳐 도는 두 실행**이 같은 `pending` 다이제스트를 각자 발송하는 것. 락을 잡은 뒤에 상태를 다시 읽으므로, 기다리는 동안 다른 쪽이 보냈으면 `already_sent`로 끝난다 |
| 3 | `pending → sent` 조건부 UPDATE | `app/digest/repository.py`의 `mark_sent` | 락을 거치지 않은 변경(수동 SQL 등)이 끼어든 경우. `WHERE status = 'pending'`이라 이미 `sent`인 행은 건드리지 않고(0행), 그때는 오류가 아니라 `already_sent`로 끝낸다 — 오류로 올리면 잡이 재시도해 한 번 더 보낼 뿐이다 |
| 4 | 밀린 `pending` 재발송 | `app/digest/pipeline.py`의 `build_and_send` 앞부분 | 발송이 재시도까지 전부 실패해 `pending`으로 남은 다이제스트가 **영영 안 나가는 것**. 그 글들은 "이미 수록됨"이라 후보에서 빠지므로, 다음 실행이 자기 날짜를 처리하기 전에 최근 `DIGEST_CANDIDATE_DAYS`(기본 7)일 안의 것을 오래된 순으로 다시 보낸다 |

용어 두 개:
- **advisory lock** — 테이블이나 행이 아니라 "숫자 키"에 거는 Postgres의 락. 2번은 (고정 숫자, `user_id`) 쌍이 키다. 행 락(`SELECT ... FOR UPDATE`)을 쓰지 않은 이유: 행 락은 이미 있는 행에만 걸리는데, 그날 다이제스트가 아직 없을 때 겹친 두 실행은 잠글 행이 없다.
- **트랜잭션 범위** — 2번의 락은 커밋·롤백·연결 종료 때 저절로 풀린다(`pg_try_advisory_xact_lock`). 프로세스가 죽어도 락이 남지 않는다. 대가: 커밋하면 풀리므로 다이제스트 하나를 처리할 때마다 다시 잡는다. 그리고 **발송하는 동안에도 잡고 있다**(그래야 확인 → 발송 → 기록 사이에 아무도 못 끼어든다).

**남은 구멍:** `sender.send()` 성공과 `mark_sent` 커밋 사이(둘 다 `app/digest/pipeline.py`의 `_send_and_mark` 안)에
프로세스가 죽으면 `status`가 `pending`으로 남아 재발송된다.
외부 호출은 DB 트랜잭션에 넣을 수 없는 구조적 한계 (at-least-once). 락은 "겹침"을 막을 뿐 이 구간은 못 막고,
4번(밀린 pending 재발송)은 이 구멍이 드러나는 경로를 하나 더 늘린 것이기도 하다 — 못 받는 것보다 두 번 받는 쪽을 택했다(DESIGN §8).
**지금은 sender가 fake라 실제 문제가 아니다** — SES를 붙일 때 다뤄야 할 지점.

> **면접에서 말할 범위:** 위 네 장치까지가 "했습니다".
> *"완벽한가요?"* 를 물으면 그때 밀리초 창을 언급한다.
> **Outbox·멱등성 키는 묻지 않으면 꺼내지 않는다.**

---

## 0단계 — 지도

**프로젝트 전체 = `app/worker.py`의 잡 두 개: `run_pipeline` → `build_and_send_digest`** (잡은 얇은 래퍼이고, 각 단계의 본체는 `app/*/pipeline.py`에 있다)

아래는 `run_pipeline`에서 로그·시간 측정을 걷어낸 **요약본**이다(실제 코드 그대로가 아니다).

```python
async def run_pipeline(ctx, digest_date=None):
    target = digest_date or 오늘(스케줄 타임존)            # 날짜를 먼저 확정
    try:
        async with asyncio.timeout(PIPELINE_DEADLINE_SECONDS):   # 자체 기한 1,740초
            collected  = await collect_feeds(ctx)          # 수집  app/collect/
            summarized = await summarize_pending(ctx)      # 요약  app/summarize/ + app/llm/
            if uses_embedding(strategy):                   # embedding 전략일 때만
                embedded = await embed_pending(ctx)        # 임베딩 app/embedding/
    except Retry:
        raise                                  # 요약이 429 → 이 잡이 다시 돈다. 다이제스트는 그때
    except Exception:
        (다이제스트 잡을 큐에 넣고)                # 단계가 실패해도 건다
        raise                                  # 원래 예외는 그대로 올린다
    if not summarized.get("skipped_concurrent"):
        await ctx["redis"].enqueue_job("build_and_send_digest", target, _job_id=f"digest:{target}")
```

**발송은 `run_pipeline`이 직접 부르지 않고 별도 잡으로 큐에 넣는다** (선정·발송 = `build_and_send_digest`, 본체는 `app/digest/` + `app/email/`). 한 줄씩 이유:

- **왜 잡을 나눴나** — Arq의 재시도는 잡을 처음부터 다시 돌린다. 발송이 같은 잡 안에 있으면 발송 실패의 재시도가 피드를 또 긁고 요약 배치를 또 돌린다. 그리고 시도 횟수(`MAX_TRIES` = 4)를 잡마다 따로 세므로, 요약이 429로 횟수를 써도 발송의 재시도 횟수는 그대로 남는다.
- **`_job_id=digest:<날짜>`** — Arq는 같은 id의 잡이 대기·실행 중이면 새로 넣지 않는다. `run_pipeline`이 다시 돌아도 큐에는 다이제스트 잡이 하나다. (중복 발송을 막는 실체는 위 "발송 멱등성"의 장치들이고, 이 id는 그 앞단의 정리다.)
- **단계가 실패해도 다이제스트 잡은 건다** — Arq는 `Retry`가 아닌 예외를 재시도하지 않는다. 걸지 않으면 그때까지 커밋된 요약이 있는데도 그날은 메일이 없다. 다이제스트 잡은 밀린 pending 재발송도 맡는다.
- **자체 기한** — Arq의 잡 타임아웃(1,800초)은 잡에게 "취소"로 보여서 워커 종료와 구분되지 않는다. 그래서 60초 일찍 스스로 멈춰(`TimeoutError` = 일반 예외) 위 "실패해도 건다" 경로를 탄다.
- **걸지 않는 경우** — ① 요약이 `Retry`를 올렸을 때(이 잡이 다시 돈다) ② 다른 실행이 요약 중이라 이번 실행이 요약을 건너뛰었을 때(`skipped_concurrent` — 지금 걸면 그쪽 요약이 끝나기 전에 메일이 나간다) ③ 취소(워커 종료 — Arq가 잡을 다시 돌린다).

자세한 근거는 DESIGN §5 "실패 처리"와 `run_pipeline`의 docstring.

점수 = `app/scoring/` · 정규화 = `app/keywords.py` · 스케줄 = `app/scheduler.py` · API = `app/main.py`

테이블 9개: `users` `sources` `contents` `summaries` `user_interests` `user_events` `digests` `digest_items` `dead_letters`

### 소스 조사 결과 — 9곳 조사, 3곳 채택 (`app/seed.py`)

**채택 기준: 본문 전문(full-text)이 오는가.** 요약 파이프라인은 본문이 없으면 의미가 없다.

| 소스 | RSS | 본문 | 판정 | 사유 |
|---|:---:|:---:|---|---|
| **어피티** `uppity.co.kr/feed` | ✅ | ✅ 전문 | **채택** | RSS 2.0 + `content:encoded` (경제) |
| **토스** `toss.tech/rss.xml` | ✅ | ✅ 전문 | **채택** | `content:encoded` ~8500자. **브라우저형 UA 필요** |
| **네이버 D2** `d2.naver.com/d2.atom` | ✅ | ✅ 전문 | **채택** | Atom, 본문 포함 |
| 우아한형제들 | ✅ | ✅ 전문 | 보류 | **Cloudflare JS 챌린지로 403** — 헤드리스 우회는 스코프 밖 |
| 카카오 | ✅ | ❌ 발췌 | 보류 | `description` ~280자만, `content:encoded` 없음 |
| 너겟 | ✅ | ❌ 없음 | 보류 | 전 항목 `<description>` 빈 태그 |
| 캐릿 · 순살브리핑 · 뉴닉 | ❌ | — | 보류 | 공개 RSS 없음 (표준 경로 전부 404) |

> **면접 포인트:** *"9곳을 조사해 3곳만 채택했습니다. 기준은 '본문 전문이 있는가'였고, RSS가 있어도 발췌만 주면 요약할 게 없어서 뺐습니다. Cloudflare로 막힌 곳은 헤드리스로 뚫을 수 있지만 ToS 리스크가 있어 스코프 밖으로 뒀습니다."* — **안 한 것에 이유가 있다**가 드러난다.
> 경제 뉴스레터는 대부분 full-text RSS를 안 줘서, 멀티소스 확장은 기술 블로그로 갔다.

> 면접에서 "구조 설명해주세요" → 수집 → 요약 → (임베딩) → 다이제스트 잡 + 각 단계마다 "여기서 실패하면?"

---

## 1단계 — 핵심 정리

### 타입 힌트

- 파이썬은 **검사하지 않는다**. 강제가 아니라 약속. 검사는 mypy의 몫
- 3.10+ 문법: `list[str]`, `str | None`, `list[tuple[int, float]]`
- **시그니처는 "입력 → 출력" 쌍으로 읽는다.** 중첩 깊이 변화가 함수의 역할:
  - 깊어짐 = 변환 (`list[str]` → `list[list[float]]`)
  - 얕아짐 = 집계 (`list[list[float]]` → `list[float]`)
  - 유지 = 필터·정렬
- `Mapped[X]`(SQLAlchemy 2.0)는 예외 — **여기선 타입이 실제 DDL을 만든다**
  (`Mapped[str]` → NOT NULL, `Mapped[datetime | None]` → NULL 허용)

### `| None` — 판별 질문: "값이 없는 상태가 정상인가?"

**쓰는 경우 5가지**
1. 외부가 안 줄 수 있음 — `published_at`(RSS가 pubDate 미제공), `nickname`
2. 아직 그 상태가 아님 — `sent_at`, `embedding`, `reading_time`
3. 찾았을 수도/못 찾았을 수도 — DB 조회 결과 (`User | None`) ← 실무에서 가장 많음
4. 구조적으로 해당 없음 — `DeadLetter.content_id` (잡 단위 실패용으로 NULL을 허용해 뒀다. 지금 NULL로 기록하는 경로는 없다)
5. 선택적 입력 — `FakeProvider(response=None)`

**쓰면 안 되는 경우**
- 도메인상 반드시 존재 — `title`, `content_hash`, `email`, `score`
- **컬렉션** — 리스트는 "없음"을 `[]`로 표현. `default_factory=list` 사용
  (`None`이면 `for k in keywords:`가 TypeError)

**의무 = 가드 절(guard clause)** — `if user is None: return ...` 로 위에서 쳐내고 본문은 평평하게

### `*` 키워드 전용 인자

```python
def f(*args)     # 임의 개수 수집
def f(*, a, b)   # 맨 별표 = 구분선. 뒤는 이름 필수. 받는 개수는 안 바뀜
def f(x, /, y, *, z)   # x=위치전용  y=둘다  z=키워드전용
```

- **왜:** `title`·`body`·`url`·`content_hash`가 전부 `str` → 순서 뒤바뀜을 파이썬도 mypy도 못 잡음
  (`url`↔`content_hash`가 바뀌면 UNIQUE가 URL 기준이 돼 **멱등성이 조용히 붕괴**)
- **대가 ①** 호출이 길어짐 → 인자 2개 이상 + 타입 겹칠 때만 쓴다
- **대가 ②** 인자 이름이 **공개 API**가 됨. "공개" = 실사용자 배포가 아니라
  **바꾸면 호출부가 깨진다**는 뜻. `*`가 이름을 "내부 구현"에서 "계약"으로 승격시킴

### 기타 문법

| 문법 | 뜻 |
|---|---|
| `...` (Protocol 본문) | 구현 없음 |
| `Field(...)` | Pydantic에서 **필수 값** (기본값 없음) |
| `default_factory=list` | 호출 때마다 새 리스트. `= []`는 모든 인스턴스가 공유하는 함정 |
| `@lru_cache` (`get_settings`) | 프로세스당 한 번만 생성 = 싱글턴 |
| 함수 안 `import` (factory) | lazy import — fake 경로에선 SDK를 아예 로드 안 함 |

### ★ 타입은 **모양**이지 **크기**가 아니다

"입력 N개면 출력도 N개"는 **타입으로 표현 불가.** `list[str]`은 0개도 100만 개도 같은 타입.

| | 무엇을 보나 | 개수 불일치 |
|---|---|---|
| mypy (실행 전) | 타입의 모양 | ❌ 불가능 |
| 런타임 코드 (`_parse_embeddings`) | 실제 값 | ✅ 여기가 잡음 |
| pytest | 그 코드가 제대로 잡는지 | 🔍 검증의 검증 |

### mypy와 Protocol

Protocol은 상속이 없어 **구현체가 인터페이스와 맞는지를 런타임이 검증하지 않는다.** 파이프라인 테스트는 Fake만 주입하므로
`AnthropicProvider`·`OllamaProvider`의 시그니처가 `LLMProvider`와 어긋나도 그 테스트들은 통과한다.
→ mypy가 그 구멍을 메운다. 검사 지점은 각 `factory.py`의 반환 타입. **2026-12-10에 도입했고 CI의 `test` 잡이 돌린다.**
(실제 provider 클래스 자체는 가짜 HTTP 응답으로 단위 테스트한다 — `tests/test_anthropic_provider.py`, `tests/test_ollama_provider.py`. 실제 API 호출은 여전히 0회.)

### `zip(strict=True)`

기본 `zip`은 **짧은 쪽에 맞춰 조용히 자른다** → 벡터 하나가 소리 없이 누락돼도 에러도 로그도 없음.
`strict=True`는 길이 불일치 시 `ValueError`. 발생 원인은 **provider가 "N개→N개" 계약을 어겼을 때**뿐.

**"예상된 실패는 삼키고, 계약 위반은 터뜨린다"** — `EmbeddingError`는 `continue`, `ValueError`는 전파.
데이터가 틀리는 것보다 멈추는 게 낫다.

### 자가 치유

```
ValueError → commit 도달 못 함 → 롤백 → embedding 은 여전히 NULL
→ 다음 실행의 select_needs_embedding() 이 다시 집어옴
```
**"아직 안 된 것"의 정의(`embedding IS NULL`)가 곧 재시도 큐.** 별도 플래그·재시도 목록 불필요.

### 임베딩

`embed` = 텍스트를 **의미 공간 좌표(1024차원)에 박아 넣는 것.** 그래야 "얼마나 가까운가"를 잴 수 있다.

| 쌍 | Jaccard | 코사인 |
|---|---|---|
| AI ↔ 인공지능 | 0.0 | **0.828** |
| 주식 ↔ 증시 | 0.0 | **0.757** |
| AI ↔ 떡볶이 | 0.0 | 0.452 |

표기 흔들림(`Docker`/`도커`)은 정규화가, 의미 동의어(`AI`/`인공지능`)는 임베딩이. **상보 관계.**

### 트레이드오프

> 하나를 얻으려면 하나를 내준다. **면접 정답 = 얻은 것 + 내준 것 + 메운 방법 (3단)**

| 결정 | 내준 것 | 메운 방법 |
|---|---|---|
| Protocol | 런타임의 정합성 검증 없음 | mypy (CI에서 실행) |
| Arq (vs Celery) | Flower 모니터링 UI | 구조화 로깅 + `dead_letters` 테이블 |
| RSS만 | 수집 소스 제한 | ToS 리스크 0으로 상쇄 |
| Jaccard | `AI↔인공지능` 못 잡음 | V3 임베딩 |
| 키워드 전용 인자 | 이름이 공개 API | 순서 버그 원천 차단으로 상쇄 |

---

## 2단계 — async/await

### 기본

- **async = 동시성(concurrency), 병렬성 아님.** 스레드 1개로 돈다. CPU를 더 쓰는 게 아니라 **대기 시간을 겹치는** 것
- I/O bound(네트워크·DB·LLM 대기)에만 이득. CPU bound는 async로 안 빨라짐 → 멀티프로세싱 영역
- `await` = **"기다리는 동안 다른 일 하러 가도 됨"** 선언. 제어권을 이벤트 루프에 반납
- **`async def` 호출은 실행이 아니다** — 코루틴 객체(실행 계획서)만 반환. `await`를 붙여야 실행됨.
  빠뜨리면 요청이 아예 안 나가고 `RuntimeWarning: coroutine was never awaited`만 뜬다

### 동시성을 넣을 곳 / 넣지 말 곳

**원칙: 공유 자원을 건드리지 않는 구간만 동시에 돌린다.**

| 구간 | 공유 자원 | 동시 가능 |
|---|---|---|
| `fetch_feed` (네트워크) | 없음 | ✅ |
| `parse_feed` (계산) | 없음 | (겹칠 이유 없음) |
| `sink.find_existing`·`sink.add_if_absent` (DB) | **세션 1개 = 커넥션 1개** | ❌ |

`AsyncSession`은 커넥션 1개를 감싼다 → 코루틴 둘이 동시에 쓰면
`InvalidRequestError: concurrent operations are not permitted`.
세션을 코루틴마다 만들면 **커넥션 풀 고갈** + 트랜잭션 분할 문제로 옮겨갈 뿐.

- `asyncio.gather`는 **입력 순서**로 결과를 돌려준다 (완료 순 아님. 완료 순은 `as_completed`)
- `gather(..., return_exceptions=True)`면 예외도 결과 배열에 담겨 와서 **실패 분류 가능**
- **`gather`는 서로 독립일 때만.** `run_pipeline`이 순차인 이유는 **데이터 의존성**
  (수집 결과를 요약이 읽고, 요약 결과를 임베딩·발송이 읽는다)

### `Retry` vs `sleep` — 자원을 쥐고 기다리지 않는다

| | 이벤트 루프 | DB 커넥션 | 워커 슬롯 | 워커 재시작 시 |
|---|---|---|---|---|
| `time.sleep(30)` | **전체 정지** | 점유 | 점유 | 소멸 |
| `asyncio.sleep(30)` | 정상 | **점유** | **점유** | **소멸** |
| `raise Retry(defer=...)` | 정상 | 반납 | 반납 | **Redis에 남아 생존** |

**`sleep`은 자원을 쥔 채 기다리는 것, `Retry`는 자원을 놓고 큐에 순번을 맡기는 것.**

동작 원리: Arq 큐 = Redis **sorted set**(score = 실행 예정 시각).
`Retry`를 받으면 잡을 큐에서 지우지 않고 `zincrby`로 score를 `defer`만큼 밀어
"그 시각 이후에 다시 꺼내라"가 된다. (`arq/worker.py`의 `Worker.run_job`이 `Retry`를 잡고, `Worker.finish_job`이 `zincrby`를 한다)

우리 코드에서 `defer` 값: 요약 429는 `rate_limit_delay`(서버가 준 `retry-after` + full jitter, 기준 30초), 발송 실패는 `deterministic_backoff`(2 → 4 → 8초). 둘 다 `app/retry.py`.

### `with` vs `async with` — 이름 차이가 아니다

**`with`의 정체 = `try/finally`의 축약.** "어떤 경로로 블록을 나가도 정리한다"를 보장.

```python
async with httpx.AsyncClient() as c:   # 이것과
    ...
# ↓ 완전히 동일
c = httpx.AsyncClient()
try:
    ...
finally:
    await c.aclose()
```

> ⚠️ **"마지막 줄에 `await aclose()` 쓰면 된다"는 동등하지 않다** — 예외가 나면 그 줄에 도달하지 못한다. `try/finally`라야 동등하고, `async with`는 그것을 **빠뜨릴 수 없게** 만든 형태.

| | `with` | `async with` |
|---|---|---|
| 호출 메서드 | `__enter__`/`__exit__` | `__aenter__`/`__aexit__` |
| 정리 함수 | 일반 함수 | **코루틴** |
| 정리 중 양보 | ❌ 불가 | ✅ **가능** (실측 확인) |
| 쓸 수 있는 곳 | 어디서나 | `async def` 안에서만 |
| 잘못 쓰면 | — | `TypeError: does not support the context manager protocol` |

**정리 작업이 I/O일 수 있다**는 게 진짜 차이. `AsyncSession.__aexit__`는 미커밋 트랜잭션에
**ROLLBACK을 DB로 전송**하고 응답을 기다린다(= `await`) → 그동안 다른 코루틴이 돈다.

**왜 async 자원은 `async with`가 필수인가**

| | 깜빡 잊었을 때 |
|---|---|
| 동기 파일 | GC가 `__del__` → `close()` **자동 구제** |
| 비동기 클라이언트 | 정리가 코루틴 → **GC는 `await`를 할 수 없음** → **누수 확정** |

### 자원 고갈 — FD와 메모리는 다른 것

| | 메모리 | 파일 디스크립터(FD) |
|---|---|---|
| 정체 | 데이터를 담는 **공간**(바이트) | 커널이 열어준 것을 가리키는 **번호표**(정수) |
| 한도 | 물리 RAM | **프로세스당 개수** (`ulimit -n`, 보통 1024) |
| 관리 | GC가 대체로 알아서 | **직접 닫아야 함** |

클라이언트 객체는 몇 KB라 **메모리보다 FD가 먼저 고갈된다.**

| | Too many open files | OOM |
|---|---|---|
| 원인 | FD **개수** 초과 | 메모리 **용량** 초과 |
| 파이썬에서 | `OSError: [Errno 24]` | **아무것도 안 옴** |
| 예외로 잡히나 | ✅ | ❌ (`SIGKILL`) |
| 프로세스 | 살아 있음 | **즉사** — `finally`·`shutdown()`도 안 돎 |
| 로그 | 스택트레이스 | **없음.** 도커 `exit 137` |

→ FD 초과는 **시끄러운 실패**, OOM은 **조용한 실패**.
OOM으로 워커가 죽으면 `aclose()`도 롤백도 안 되고, Arq 잡은 in-progress로 남아 TTL 만료 후 재시도된다.

### Arq의 Redis 구조 (라이브러리 내부 — 우리가 정한 게 아니다)

```
arq:queue              ZSET.  score = 실행 예정 시각(ms)
arq:job:<id>           잡 정의(함수명·인자). TTL 기본 1일
arq:in-progress:<id>   처리 중 락. TTL = job_timeout + 10 = 1810초
arq:result:<id>        실행 결과
arq:retry:<id>         시도 횟수 ← ctx["job_try"]의 출처 (워커 재시작에도 유지)
arq:abort              취소 요청 집합
```

**in-progress 키 = 분산 락.** 값은 `b'1'`로 무의미, **존재 여부**만 본다.
워커는 잡을 집을 때 `watch`+`exists`로 확인하고 `psetex`로 찜한다 → 먼저 만든 워커가 주인.
(`arq/worker.py`의 `Worker.start_jobs`. 낙관적 잠금이라 워커 여러 대가 동시에 시도해도 하나만 성공)

**JobStatus는 저장되지 않고 키 3개로 계산된다** (`arq/jobs.py`의 `Job.status`)

| result 키 | in-progress 키 | 큐 score | 상태 |
|:---:|:---:|:---:|---|
| 있음 | — | — | `complete` |
| 없음 | 있음 | — | `in_progress` |
| 없음 | 없음 | **미래** | `deferred` ← `Retry(defer=...)`가 만드는 상태 |
| 없음 | 없음 | **과거** | `queued` |
| 없음 | 없음 | 없음 | `not_found` |

> **워커가 죽으면?** in-progress 키만 TTL로 사라지고 **잡은 큐 ZSET에 그대로 남아 있다**
> (`zrem`은 정상 완료 시에만 실행). 따라서 `not_found`가 아니라 **`queued`가 되어 재실행된다.**

### 큐의 상태 ≠ 도메인의 상태

| | 관리 주체 | 저장 위치 | 목적 | 값 |
|---|---|---|---|---|
| `JobStatus` | Arq | Redis (키 조합, **만료됨**) | 잡 실행 상태 | deferred/queued/in_progress/complete/not_found |
| `digests.status` | **우리 코드** | PostgreSQL (**영구**) | **발송 멱등성** | `pending` → `sent` (둘뿐) |

Redis 결과 키는 만료되므로 *"어제 보냈나?"*를 물을 수 없다.
**영구히 남아야 할 사실은 DB에 쓴다** → `digests(user_id, digest_date)` UNIQUE + status 전이.

> Redis의 잡 상태를 도메인 진실로 믿은 시스템은 Redis를 비우면 중복 발송을 한다.

### 실수를 문법으로 막는 패턴 (이 프로젝트가 반복하는 것)

| 문법 | 사람이 실수할 수 있는 것 | 언어로 막은 방법 |
|---|---|---|
| `*` (키워드 전용) | 같은 타입 인자의 순서 뒤바뀜 | 이름을 강제 |
| `async with` | `try/finally` 누락 | 정리를 블록에 예약 |
| `zip(strict=True)` | 길이 불일치를 조용히 넘김 | 예외로 승격 |

→ "코드 품질을 어떻게 지켰나요?"에 대한 답이 이 셋.

### 프로세스와 이벤트 루프 — 루프는 프로세스당 하나

```
컨테이너: migrate ├ alembic upgrade head          루프 1 → 끝나면 소멸 (env.py가 asyncio.run)
 (한 번 돌고 끝)  └ python -m app.seed            루프 1 → 끝나면 소멸
컨테이너: app     └ uvicorn app.main:app          루프 1 (상시)  ← FastAPI
컨테이너: worker  ├ bash 감시 스크립트 (PID 1)    루프 없음 — 아래 두 프로세스를 띄우고 지켜본다
                  ├ python -m app.scheduler       루프 1 (상시)  ← asyncio.run
                  └ arq app.worker.WorkerSettings 루프 1 (상시)  ← arq CLI가 생성
```

마이그레이션과 seed는 worker가 아니라 **`migrate` 컨테이너**가 한다. `migrate`가 성공으로 끝나야 app·worker가 뜬다(`docker-compose.yml`의 `depends_on: service_completed_successfully`) — 예전처럼 worker가 겸하면 app이 테이블이 생기기 전에 요청을 받을 수 있었다.

**상시 루프 3개. 서로 메모리를 공유하지 않고 Redis로만 통신한다.**
`app/scheduler.py`의 `enqueue_daily_pipeline`은 함수가 아니라 `"run_pipeline"` **문자열**(`PIPELINE_JOB_NAME`)만 enqueue하고,
`app.worker`를 import하지도 않는다. 워커는 `WorkerSettings.functions`에서 이름으로 찾아 실행.

**`asyncio.run`이 있는 곳 / 없는 곳**

| 모듈 | 진입점 | 루프를 만드는 주체 | 제공하는 것 |
|---|---|---|---|
| `main.py` | `uvicorn app.main:app` | **uvicorn** | `app` 객체 |
| `worker.py` | `arq app.worker.WorkerSettings` | **arq CLI** | `WorkerSettings` (설정 명세서) |
| `scheduler.py` | `python -m app.scheduler` | **우리** | — |
| `seed.py` | `python -m app.seed` | **우리** | — |

→ **프레임워크가 진입점을 제공하면 루프도 프레임워크가 만든다.**
그래서 `worker.py`에는 `__main__` 블록도 `asyncio.run`도 없다.

### PID 1이 신호를 전달하고 기다려야 정상 종료된다 (`docker-compose.yml`의 worker `command`)

> 예전 노트는 `exec arq ...`(쉘을 arq로 교체해 arq가 PID 1이 되게 하는 방법)를 설명했다. 2026-12-11부터는 그 구조가 아니다 — 스케줄러와 arq **둘 다** 지켜봐야 해서, PID 1은 두 프로세스를 띄우는 **bash 감시 스크립트**다.

`docker stop`은 PID 1에게만 SIGTERM을 보낸다. 그리고 **PID 1이 끝나는 순간 컨테이너의 남은 프로세스는 SIGKILL**된다. 그래서 감시 스크립트가 하는 일은 둘이다:

| 상황 | 감시 스크립트의 동작 | 결과 |
|---|---|---|
| 종료 요청 (SIGTERM·SIGINT) | 두 자식에게 SIGTERM을 **전달**하고 **끝날 때까지 기다린 뒤** 0으로 종료 | arq가 실행 중인 잡을 취소하고 `on_shutdown`(`aclose()`·DB 풀 정리)을 마친다 |
| 자식 하나가 스스로 끝남 | 다른 자식도 끝내고 1로 종료 | restart 정책이 컨테이너를 다시 올린다 — 스케줄러만 조용히 죽어 다이제스트가 끊기는 상황을 막는다 |

전달만 하고 기다리지 않으면(또는 전달을 안 하면) arq는 정리할 틈 없이 SIGKILL된다 → `on_shutdown`이 안 돌고(FD 누수), 처리 중이던 잡의 in-progress 락이 **1810초 방치**되어 재시작 뒤 약 30분 동안 그 잡을 다시 집지 못한다.

> 둘 다 죽지만 **"인사하고 죽느냐, 뒤통수 맞고 죽느냐"** 의 차이.
> SIGTERM 뒤 SIGKILL까지 기다려 주는 시간은 `stop_grace_period: 30s`. 스크립트의 신호 처리는 `scripts/test_supervisor.sh`가 검증하고 CI의 `compose` 잡이 돌린다. (DESIGN §2)

### 스케줄러는 폴링하지 않는다 (`apscheduler/schedulers/asyncio.py`의 `AsyncIOScheduler._start_timer`·`wakeup`)

```python
def _start_timer(self, wait_seconds):
    self._timeout = self._eventloop.call_later(wait_seconds, self.wakeup)   # 예약
def wakeup(self):
    wait_seconds = self._process_jobs()     # 실행 + "다음까지 몇 초?" 계산
    self._start_timer(wait_seconds)         # 다시 예약  ← 스스로 재예약하는 연쇄
```

- `CronTrigger`가 **다음 발화 시각**을 계산 → **남은 초**(절대 시각 아님)로 변환 → `call_later`
- 시각 확인의 실체는 **이벤트 루프**: 가장 이른 마감을 OS에 넘기고(epoll 타임아웃) **잠든다** → 대기 중 CPU 0%
- `app/scheduler.py`의 `main()`에 있는 `code = await exit_code`는 시각과 무관 — **프로세스를 살려두는 장치**.
  (`exit_code`는 Future = "나중에 값이 채워질 빈 칸". 종료 신호가 오면 0, 큐 등록을 끝내 못 하면 1이 채워지고 그때 `main()`이 정리 후 끝난다. 예전 코드의 `await asyncio.Event().wait()`와 같은 역할인데, 종료 코드를 실어 나른다는 점이 다르다.)
  없으면 `main()` 종료 → `asyncio.run`이 루프를 닫음 → 예약된 타이머까지 소멸
  → **"켜졌다는 로그는 찍히는데 아무 일도 안 일어나는"** 버그
- 스케줄러가 예정 시각을 지나서 뜨면 오늘 분을 한 번 건다(`catch_up_missed_run` — 기동 시 따라잡기). 잡 저장소가 메모리라 다시 뜬 프로세스는 놓친 실행을 모르기 때문이다. 두 번 걸려도 job id가 `pipeline:<날짜>`로 같아 Arq가 하나만 받는다(`pipeline_job_id`)

### 이 프로젝트에서 async가 실제로 이득인 지점 (정직하게)

현재 규모(소스 3개, 유저 1명, 하루에 `run_pipeline` 한 번 + 다이제스트 잡 한 번)에서는 **성능 이득이 거의 없다.**
두 잡이 차례로 돌고(다이제스트 잡은 `run_pipeline`이 끝나면서 건다) 각 잡 안도 전부 순차이기 때문.

**진짜 채택 이유는 성능이 아니라 일관성:** API·워커·HTTP·DB를 전부 async로 통일해
`asyncio.run()`·`run_in_executor` 같은 **async↔sync 경계 코드가 아예 없다** (DESIGN §2).
이득이 실현되는 지점은 → 피드 fan-out, 잡 여러 개 동시 실행(`max_jobs=10`), 멀티유저 발송.

---

## 오답 노트

| 내가 한 생각 | 실제 |
|---|---|
| 시그니처의 **반환 타입만** 읽음 | 입력→출력 쌍 + shape 변화까지 |
| `*`는 "아무 파라미터나 받겠다" | 그건 `*args`. 맨 `*`는 **구분선** |
| `*` 쓰면 모호해짐 | **반대.** 더 명확해짐 |
| 순서 뒤바뀜은 mypy가 잡음 | **못 잡음** (같은 타입끼리) |
| 개수(N) 일치를 mypy가 검사 | **불가능.** 타입에 길이 개념 없음 |
| `f(1,2)`는 "b가 없어서" 실패 | "**2를 놓을 자리가 없어서**" 먼저 실패 |
| 공개 API = 실사용자에게 공개 | **바꾸면 호출부가 깨진다**는 뜻 |
| `async def` 호출하면 실행됨 | **코루틴 객체만 반환.** 요청조차 안 나감 |
| `await` 없이 부르면 응답까지 멈춤 | 멈추지도 않음. **아무 일도 안 일어남** |
| `gather`는 완료 순으로 결과를 줌 | **입력 순서** 보장 (완료 순은 `as_completed`) |
| `async def`면 자동으로 동시 실행 | `for` + `await`는 **순차**. 동시성은 `gather`로 명시해야 생김 |
| `gather` 못 쓰는 이유 = 실패 분류 | `return_exceptions=True`로 가능. 진짜 이유는 **세션 공유** |
| `self._base_url` = 서버 자신에게 보냄 | `self`는 **객체 자신**(파이썬 문법). 로컬인 건 값이 `localhost`여서 |
| `async with`는 비동기 함수를 만든다 | **`try/finally`의 축약.** 정리를 보장하는 문법 |
| `with`/`async with`는 이름 차이만 | **정리 중 양보 가능 여부**가 실제로 다름 |
| 마지막 줄에 `aclose()` 쓰면 됨 | 예외 시 **도달 못 함**. `try/finally`라야 동등 |
| 워커가 죽으면 잡이 `not_found` | in-progress 키만 만료. 잡은 큐에 남아 **`queued`로 재실행** |
| 잡 상태를 우리가 정의했다 | Arq가 정의하고 **키 조합으로 계산**. 우리 것은 `digests.status`뿐 |
| 스케줄러가 워커를 실행한다 | **별개 프로세스.** Redis로만 통신, 문자열만 전달 |
| `await exit_code`(예전엔 `Event().wait()`)가 루프를 만든다 | 루프는 `asyncio.run`이 만듦. 이건 **프로세스를 살려둘 뿐** |
| 스케줄러가 주기적으로 시각을 확인 | **폴링 없음.** `call_later` 예약 + 이벤트 루프가 OS에 맡기고 잠듦 |
| PID 1이 먼저 끝나도 arq는 살아남는다 | 같이 죽되 **SIGKILL로 즉사** — 정리 코드가 안 돎. 그래서 감시 스크립트가 신호를 전달하고 **기다린다** |
| 발송 중복은 UNIQUE + status 체크 둘이 막는다 | 지금은 **넷**: UNIQUE · 유저별 락 · 조건부 UPDATE · 밀린 pending 재발송 |
| `run_pipeline`이 발송까지 직접 부른다 | 발송은 **별도 잡**(`build_and_send_digest`). `run_pipeline`은 큐에 넣기만 한다 |
| 멱등성 키·Outbox가 우리 코드에 있다 | **없음.** 교과서 패턴. 위 "있는 것/없는 것" 표 참조 |

---

## 면접 답변 카드

**중복 차단** — "앱의 SELECT-후-INSERT가 아니라 DB UNIQUE 제약으로 걸었습니다. 앱에서 확인하면 동시 실행 시 레이스가 나는데, 제약은 DB가 원자적으로 막습니다."
(주의: 수집은 INSERT 전에 조회도 한 번 한다 — `app/collect/service.py`의 `collect_source`가 부르는 `find_existing`. 이미 있는 글의 본문을 DB로 보내지 않으려는 **최적화**이고, 중복을 막는 실체는 여전히 `ON CONFLICT DO NOTHING`이다. "조회는 왜 하죠?"가 오면 이렇게 답한다.)

**임베딩 근거** — "Jaccard가 `AI↔인공지능`에 0.0을 줬고 코사인은 0.828, 무관한 `AI↔떡볶이`는 0.452로 변별력이 있었습니다. 표기 변형은 정규화가, 의미 동의어는 임베딩이 담당합니다."

**타입 검사의 한계** — "'입력 N개면 출력 N개'는 타입으로 표현할 수 없어서, 진입점에 런타임 검증을 넣고 그 검증을 테스트로 고정했습니다."

**Protocol의 대가** — "Protocol은 상속이 없어 구현체가 인터페이스와 맞는지를 런타임이 확인해 주지 않습니다. 파이프라인 테스트는 Fake만 주입하니 거기서도 안 드러나고요. 그래서 mypy를 CI에 넣었습니다. factory의 반환 타입이 검사 지점이고, 일부러 인자명을 바꿔 mypy가 잡는 것까지 확인했습니다."

**조용한 실패 제거** — "`zip`은 짧은 쪽에 맞춰 조용히 자릅니다. 그러면 일부 글의 벡터가 소리 없이 누락되고 에러도 안 납니다. `strict=True`로 계약 위반을 즉시 예외로 만들었고, 이건 잡아서 무마하지 않고 잡을 실패시킵니다."

**자가 치유** — "실패 목록을 따로 관리하지 않고 '아직 안 된 것'의 정의(`embedding IS NULL`)가 곧 재시도 큐가 되게 했습니다."

---

## ★ "개선하고 싶은 점 있나요?" 답변 재료

> 면접 단골 질문. **자기 코드의 약점을 먼저 말하는 지원자는 강하게 기억된다** —
> 면접관은 "이 사람은 남의 코드도 이렇게 볼 수 있겠구나"로 읽는다.
> 형식: **무엇이 / 왜 지금은 괜찮고 / 언제 문제가 되며 / 어떻게 고칠지**

**① `embed_pending`의 커밋 타이밍**
> (2026-12-10 해소 — 지금은 요약은 건별, 임베딩은 배치별로 커밋한다. 아래는 고치기 전의 답변이고, 이제는 "이런 약점이 있었고 이렇게 고쳤다"로 말하면 된다.) "`summarize_pending`은 재시도 전에 진행분을 커밋하는데, `embed_pending`은 루프가 끝난 뒤 한 번만 커밋합니다. 중간 배치에서 실패하면 앞선 배치의 임베딩도 함께 롤백되죠. 임베딩은 로컬 Ollama라 비용이 0이어서 지금은 문제없지만, 유료 임베딩 API로 바꾸면 배치마다 커밋하도록 고쳐야 합니다."

**② mypy 미도입** (2026-12-10 해소 — CI에 도입됨. 아래는 도입 전 답변)
> "Protocol로 provider를 추상화했는데 정합성을 검증하는 도구가 없습니다. 테스트는 Fake만 주입해서 실제 provider는 한 번도 실행되지 않고요. CI에 `mypy app/`을 넣는 게 다음 작업입니다." → [TODO_MYPY.md](../TODO_MYPY.md)
> (지금 상태: CI의 `test` 잡이 `mypy`를 돌리고, 실제 provider 클래스는 가짜 HTTP 응답으로 단위 테스트한다. 위 문장을 현재형으로 말하면 틀린다.)

**③ 점수 함수 관찰 트리거**
> "관심사가 많은 유저일수록 Jaccard 분모가 커져 점수가 깎이는 현상이 예상됩니다. `digest_items.score`에 선정 당시 점수를 스냅샷으로 남기고 있어서, 그게 측정되면 Tversky 비대칭형으로 전환할 계획입니다. 측정 전에 선제 도입은 하지 않았습니다." (DESIGN §5)

**⑤ 피드 수집 fan-out (동시 수집)**
> "현재 피드 수집은 `for` + `await`라 순차입니다. 소스가 3개뿐이라 실익이 1초 수준이어서인데, 늘어나면 `fetch_feed`만 `asyncio.gather`로 묶고 DB INSERT는 순차로 유지하는 fan-out/fan-in으로 바꿀 수 있습니다. `AsyncSession`은 커넥션 1개라 동시 사용이 안 되지만 네트워크 구간은 공유 자원이 없거든요. `fetch`·`parse`·`sink`가 이미 분리돼 있어서 구조 변경 없이 가능하고, 실패 분류는 `return_exceptions=True`로 합니다. 대가는 모든 피드 바이트를 동시에 메모리에 들고 있어야 한다는 것과, 같은 호스트에 몰릴 경우 `Semaphore`로 동시 개수를 제한해야 한다는 점입니다."

**④ 발송 시각·사용자 설정**
> "지금은 seed 유저 1명에 매일 08:00 고정입니다. 멀티유저가 되면 발송 시각을 사용자 설정으로 빼야 하고, SES도 샌드박스에서 프로덕션 액세스를 받아야 합니다." (DESIGN §8)

---

## 다음

- [ ] **2단계 마무리 실습** — sync vs async 시간 비교 ([PRACTICE.md](./PRACTICE.md) 2-1)
- [ ] **3단계 FastAPI** — `main.py` → `router.py` → `schema.py`, `Depends` 의존성 주입
- [x] mypy 실제 도입 ([TODO_MYPY.md](../TODO_MYPY.md)) — 2026-12-10
- [ ] `embed_pending` 배치별 commit 검토 (코드는 이미 배치마다 커밋한다 — `app/embedding/pipeline.py`의 `embed_pending_summaries`. 남은 일은 읽고 이해하는 것)
