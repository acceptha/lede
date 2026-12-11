# lede — 예상 면접 질문 & 답변 포인트

> 이 프로젝트로 면접관이 물어볼 법한 질문 모음. 답변은 실제 구현·결정 근거로 정리(암기용 아니라 이해용).
> 관련 코드/문서를 함께 표기.

---

## A. 아키텍처 · 비동기

**Q1. 왜 API/워커/스케줄러를 분리했나요?**
- API는 즉시 응답해야 하는데 RSS 수집·LLM 요약·발송은 수 초~수십 초 걸리는 I/O 작업. → 무거운 일은 워커(Arq)에 위임, API(FastAPI)는 CRUD·조회만. 스케줄러(APScheduler)는 매일 정해진 시각에 잡을 큐에 등록하는 "알람시계". (DESIGN §2·§4)

**Q2. 왜 Celery가 아니라 Arq인가요?**
- FastAPI가 `async def`인데 워커까지 async(Arq)로 통일하면 코드 전체가 한 멘탈 모델. RSS·LLM 호출은 전부 네트워크 대기라 async 궁합이 좋음. Celery는 async↔sync 경계 마찰이 생김. (모니터링 화려함이 필요하면 Celery+Flower지만, 여기선 구조화 로깅+작업결과 테이블로 대체) — 의도적 선택. (DESIGN §2)

**Q3. 스케줄러를 왜 별도 컨테이너가 아니라 워커 컨테이너 내 프로세스로?**
- 전용 컨테이너는 배치 성격에 과함. 같은 이미지·컨테이너 안에서 스케줄러(`python -m app.scheduler`)와 `arq`를 별도 프로세스로 띄우고, 컨테이너의 PID 1인 bash 감시 스크립트가 둘을 지켜본다(`docker-compose.yml`의 worker `command`). 종료 신호는 두 프로세스에 전달하고 끝날 때까지 기다리며, 하나가 스스로 죽으면 컨테이너를 내려 restart 정책이 다시 올린다. 운영 시 Arq cron으로 흡수 가능. (DESIGN §2)
- 스케줄러는 큐에 등록만 한다. 예정 시각을 지나서 뜨면 오늘 분을 한 번 걸고(기동 시 따라잡기, `catch_up_missed_run`), job id를 `pipeline:<날짜>`로 고정해 두 번 걸려도 Arq가 하나만 받는다.

**Q4. 동기 블로킹이 파이프라인에 섞이지 않게 어떻게 보장했나요?**
- DB는 async 드라이버(asyncpg), HTTP는 httpx async. feedparser 파싱은 순수 CPU(바이트→객체)라 네트워크는 async fetch로 분리(`fetch_feed`/`parse_feed`).

---

## B. LLM 추상화 · 비용 최적화

**Q5. LLM provider를 왜 추상화했고, 어떻게 검증했나요?**
- 파이프라인은 `LLMProvider` Protocol만 알고 SDK는 `app/llm/providers/`에서만 import. → Anthropic↔Ollama를 **코드 0줄 수정**으로 교체(실측). 테스트는 `FakeProvider` 주입으로 실호출 0회. (절대규칙 1)

**Q6. 비용을 어떻게 줄였나요?**
- ① `content_hash` 캐싱(같은 글 재요약 0회) ② HTML 제거 후 LLM 전달(토큰↓) ③ 읽기 시간은 LLM이 아니라 글자수÷속도로 직접 계산 ④ 저비용/로컬 모델 시작 ⑤ 구조화 출력(JSON)으로 파싱 안정. 캐싱 전/후를 실측: 3건 재요약 4,229토큰/79.7s → 재실행 0.

**Q7. content_hash 캐싱과 프롬프트 캐싱의 차이는?**
- content_hash 캐싱: 같은 콘텐츠면 요약 자체를 다시 안 함(DB, 가장 큰 절감). 프롬프트 캐싱: 반복되는 시스템 프롬프트 토큰 비용 절감(모델 단). 우리 시스템 프롬프트는 짧아 Haiku 최소 캐시 prefix(4096토큰)에 못 미쳐 실질 효과는 작음 → 주 레버는 content_hash라고 정직하게 문서화.

**Q8. 구조화 출력은 어떻게 강제했나요?**
- Anthropic: 강제 tool use(`tool_choice` 고정)로 `{summary_lines, keywords}` 받아 dict 검증. Ollama: `format`(JSON 스키마)로 제약. → `LLMSummary`(Pydantic)로 검증.

---

## C. 실패 처리

**Q9. 재시도 백오프를 경로별로 다르게 한 이유는? (핵심)**
- **LLM = full jitter**: rate limit(429)은 같은 키를 쓰는 호출들이 **함께 나눠 쓰는 한도**다. 한도에 걸린 쪽들이 똑같은 간격으로 기다렸다 돌아오면 같은 순간에 다시 몰린다(thundering herd). 대기를 `random(0, min(cap, base × 2^(시도−1)))`로 무작위화해 재시도 파도를 분산. base 30초·cap 300초 — rate limit이 분 단위 창이라 초 단위 대기로는 같은 창 안에서 재시도를 다 써 버린다(30초는 측정값이 아니라 출발값).
  - 서버가 429에 `retry-after`를 실어 주면 그 값(상한 600초)을 **하한으로 깔고 그 위에 jitter를 더한다**(`app/retry.py`의 `rate_limit_delay`). `max`가 아니라 더하는 이유: 같은 429를 받은 쪽들은 `retry-after`도 같아서 `max`면 전부 같은 시각에 돌아온다.
  - ※ 정직하게: 지금 코드는 한 잡 안에서 글을 **순차로** 요약한다(`app/summarize/pipeline.py`의 `summarize_pending_contents`). "병렬 요약"이라고 말하지 말 것. jitter가 값을 하는 것은 겹쳐 도는 실행이나 같은 키를 쓰는 다른 프로세스가 있을 때이고, 설계 문서는 그 상황을 대비해 넣은 것이다(DESIGN §5).
- **RSS·이메일 발송 = 결정론적 백오프**: RSS는 호스트가 달라 한 대상에 안 몰리고, 발송은 하루 1통이라 herd 없음 → 무작위화 불필요. (DESIGN §5, `app/retry.py`의 `deterministic_backoff`) ※ 발송 sender는 현재 Fake — SES 실발송은 미구현이라는 점을 먼저 밝힐 것.

**Q10. 한 콘텐츠 요약이 실패하면 어떻게 되나요?**
- 실패 격리: 해당 콘텐츠만 처리하고 `continue`, 배치는 계속. 오류는 **"누구 탓인가"**로 네 갈래다. 상태 코드 → 예외 변환은 `app/llm/provider.py`의 `classify_status` 한 곳(두 공급자가 같은 표를 쓴다), 갈래별 처리는 `app/summarize/pipeline.py`의 `summarize_pending_contents`.
  - **글 탓**(잘못된 구조화 출력, 400·413·422) → `LLMError` → dead-letter 기록. **dead-letter는 이것만 받는다.** 요약은 받았는데 저장이 거부된 경우(값 문제)도 그 글의 실패로 기록한다.
  - **설정·인증 문제**(401·403·404와 그 밖의 4xx — 틀린 API 키, 내려받지 않은 모델, 모델 이름 오타) → `LLMConfigError` → 어느 글을 보내도 같은 답이므로 **첫 건에서 그 실행의 요약을 접고** 오류 로그(`summarize_config_error`)를 남긴다. dead-letter에 쌓지 않고 잡도 재시도하지 않는다(몇 분 뒤에도 같은 답).
  - **일시 장애**(연결 실패·타임아웃·408·409·5xx) → `LLMTransientError` → dead-letter에 쌓지 않고 다음 실행으로 미룸. 3회 연속이면 공급자가 죽은 것으로 보고 그 실행의 요약을 접음.
  - **429**(공유 한도) → `LLMRateLimitError` → `run_pipeline` 잡을 full jitter로 재시도(`retry-after`가 있으면 그만큼은 기다린다 — Q9). 마지막 시도에서도 429면 잡을 죽이지 않고 이미 요약된 글로 다이제스트 잡을 건다.
- "4xx는 전부 영구 오류"라고 답하면 **틀린다**(예전 구현). 모르는 4xx는 글을 벌주지 않는 쪽(설정 문제)으로 보낸다. 남는 한계: 400은 설정 문제일 수도 있지만 상태 코드로는 가릴 수 없어 글 탓으로 둔다.
- 요약은 **건별 커밋**이라 도중에 죽어도 끝난 요약은 남는다(재요약 0회).

**Q10-0. 왜 401·404를 dead-letter에 안 쌓나요? (리뷰에서 나온 버그)**
- 예전엔 4xx 전부가 영구 오류였다. 그러면 Ollama에 모델을 내려받지 않은 채(404) 사흘을 돌면 밀린 글이 전부 park되고, 나흘째부터는 실행마다 0건을 보고하며 멀쩡해 보인다 — 아래 Q10-1과 같은 구조의 문제. 필요한 설정(API 키·서버 주소·모델 이름)이 아예 없으면 워커가 기동 때 멈추고(`app/llm/factory.py`의 `get_provider`), 값이 틀린 경우는 첫 호출의 401·404가 위 경로로 알린다.

**Q10-1. 왜 일시 장애를 dead-letter에 안 쌓나요? (리뷰에서 나온 버그)**
- 처음엔 모든 실패를 같은 `LLMError`로 세서 attempts를 올렸다. 그러면 Ollama가 3일 꺼져 있는 것만으로 밀린 글이 전부 park되어 영구 제외된다 — 글 탓이 아닌데 글을 벌주는 구조. 서버가 꺼진 것과 요청이 거부된 것을 예외 타입으로 구분해 고쳤다. 검증: `test_provider_outage_does_not_fill_dead_letters`.

**Q10-2. 요약을 왜 건별로 커밋하나요? (리뷰에서 나온 버그)**
- 처음엔 배치 끝에 한 번만 커밋했다. 로컬 LLM은 건당 수십 초라 50건이면 잡 타임아웃(1800초)에 닿을 수 있는데, 그러면 그때까지의 요약이 전부 롤백되어 같은 LLM 호출을 다시 한다. "재요약 0회"가 정상 경로에서만 참이었던 것. LLM을 기다리는 동안 트랜잭션을 열어두지도 않는다. 검증: `test_summaries_survive_a_crash_later_in_the_batch`.

**Q11. dead-letter를 어떻게 설계했나요? 무한 재시도는 어떻게 막나요?**
- `dead_letters(job_type, content_id, attempts, error)` upsert(대상당 1행, attempts 누적). `attempts >= 임계(DEADLETTER_MAX_ATTEMPTS, 기본 3)`이면 요약 대상에서 제외(**park**) — 제외 목록은 `app/deadletter/repository.py`의 `excluded_content_ids`가 만든다. → 글 탓인 실패만 여기에 쌓이고 N회 후 park(일시 장애·설정 오류는 Q10). `GET /dead-letters`로 관측, `DELETE /dead-letters/{id}`로 park 해제(원인을 고친 뒤 다시 시도시키는 수단). (처음 도입한 커밋 `c0565ee`)
- **attempts는 "실행" 단위로 센다.** 한 번 실패한 글은 마지막 실패 시각에서 `DEADLETTER_RETRY_INTERVAL_HOURS`(기본 12시간)가 지나기 전에는 다시 부르지 않는다. 간격이 없으면 429로 잡이 처음부터 다시 돌 때마다 방금 실패한 글을 또 불러, 한 번의 스케줄 실행 안에서 3회를 채우고 park된다 — "3회 실패"는 사흘에 걸친 세 번의 기회라는 뜻이다. 12시간은 한 실행의 최악 소요(약 2시간 34분)보다 길고 스케줄 간격(24시간)보다 짧은 값.
- **성공하면 지운다.** 실패했던 글이 나중에 요약되면 그 행을 요약 저장과 같은 트랜잭션에서 지운다(`_save`) — `GET /dead-letters`가 "지금 실패 중인 글" 목록이어야 믿을 수 있다. `error`는 2,000자에서 자른다(오류 문구는 남이 만든다).

**Q12. 재시도가 안전한 근거는?**
- 모든 단계가 멱등. 재실행이 곧 재시도인데도 content_hash·URL UNIQUE·발송 UNIQUE·embedding NULL 조회로 중복이 0. dead-letter park가 무한 루프를 막음.
- 재시도 단위는 경로마다 다르다. RSS는 **소스 단위**(잡 안에서 실패한 소스만 `COLLECT_MAX_TRIES`=3회까지 다시. 크기 상한 초과·잘못된 URL처럼 다시 해도 같은 실패는 바로 포기), 요약 429와 발송 실패는 **잡 단위**(Arq `Retry`). RSS를 잡 단위로 재시도하면 멀쩡한 소스를 다시 긁고, 잡의 재시도 횟수를 수집이 다 써서 429 재시도 여유가 사라진다.
- **잡이 둘이고 시도 횟수(각 4회, `MAX_TRIES`)를 따로 센다.** `run_pipeline`(수집 → 요약 → 임베딩)이 끝나면서 `build_and_send_digest`(선정·발송)를 별도 잡으로 큐에 넣는다. 한 잡이면 발송 실패의 재시도가 수집·요약까지 다시 돌리고, 요약이 429로 횟수를 쓴 날엔 발송이 재시도할 횟수가 없다. 수집·요약·임베딩이 예상 못 한 예외로 끝나도 다이제스트 잡은 건다(Arq는 `Retry` 아닌 예외를 재시도하지 않으므로, 안 걸면 그날 메일이 없다).
- 다이제스트 날짜는 스케줄러가 스케줄 타임존 기준으로 확정해 잡 인자로 넘긴다. 재시도가 자정을 넘겨도 같은 날짜로 처리된다.

---

## D. idempotency · 데이터 모델

**Q13. "언제든 재실행 가능"을 어떻게 보장했나요?**
- DB 제약으로: `contents.content_hash` UNIQUE(재요약 캐시 키), `contents.original_url` UNIQUE(주소가 같은 글), `digests(user_id, digest_date)` UNIQUE(발송 1회). `INSERT ... ON CONFLICT DO NOTHING RETURNING`로 신규/중복 판정. 통합 테스트로 자동 증명.
- "두 번 실행하면?"에 더해 **"겹쳐서 실행하면?"**: UNIQUE는 같은 날의 두 번째 행만 막는다. 이미 있는 다이제스트 행을 두 실행이 함께 읽고 함께 보내는 것은 유저별 락(트랜잭션 범위 advisory lock, `DigestRepository.lock_user`)과 `pending → sent` 조건부 UPDATE(`mark_sent`)가 막는다. 요약이 겹치는 것은 세션 수준 advisory lock(`summarize_run_lock`)이 막는다 — 못 잡은 실행은 기다리지 않고 요약만 건너뛴다(같은 글로 LLM을 두 번 부르지 않기 위함).
- **"끝내 실패하면?"**: 발송이 재시도까지 다 실패해 `pending`으로 남은 다이제스트는 다음 실행이 먼저 다시 보낸다(최근 `DIGEST_CANDIDATE_DAYS`일 안의 것). (DESIGN §5 "다이제스트 상태와 직렬화")
- 남은 구멍도 말할 것: 발송 성공과 `sent` 기록 사이에 프로세스가 죽으면 재발송된다(at-least-once). sender가 Fake인 지금은 피해가 없다.

**Q14. content_hash는 무엇으로 계산하나요? URL이 아니라 왜 본문 해시?**
- 정규화(공백 접기)한 본문의 sha256. 같은 글이 표기 흔들림에 관계없이 같은 해시 → 중복 차단 + 요약 캐시 키. (`app/collect/hashing.py`)

**Q15. 마이그레이션은 어떻게 관리하나요?**
- Alembic(async). 수동 DDL 금지. `docker compose up` 시 `migrate` 단계가 `alembic upgrade head`와 seed를 먼저 수행하고, 성공해야 app·worker가 뜬다. 스키마 변경은 반드시 마이그레이션으로. CI는 테스트 스키마를 마이그레이션으로 만들고 `alembic check`로 모델과의 어긋남을 잡는다.

---

## E. 점수 함수 · 추천

**Q16. 왜 Jaccard인가요? 한계는?**
- 0~1 정규화라 top-N 자르기가 직관적, 집합 크기 달라도 동작. 한계: tf·idf 무시, **정확 토큰 매칭**이라 표기 흔들림(`AI`≠`인공지능`)에 약함. IR 교과서(Manning 6장)가 지적하는 그 한계. (DESIGN §5)

**Q17. threshold가 아니라 top-N을 쓴 이유는?**
- 관심사 5개 × 키워드 4~5개 수준의 작은 집합에서 Jaccard는 0, 0.11, 0.25처럼 이산적. 절대 기준("0.3 이상")은 발송 분량이 날마다 널뜀. → `score>0` 중 top-N(기본 5), 동점은 `published_at` 최신순 → 그것도 같으면 콘텐츠 id 오름차순(같은 입력이면 항상 같은 순서), 0건이면 스킵.
- 후보는 최근 `DIGEST_CANDIDATE_DAYS`(기본 7)일 안에 발행된 글만(발행일이 없으면 수집 시각). 기간의 시작은 실행 시각이 아니라 **`digest_date`의 7일 전 0시**(스케줄 타임존)에서 계산한다(`app/digest/pipeline.py`의 `candidate_window_start`) — 재시도가 몇 시에 돌든 후보가 같다.

**Q18. 키워드 정규화를 왜 양쪽에 적용하나요?**
- LLM 키워드 출력과 `user_interests` 등록에 **동일 정규화 함수**(`app/keywords.py`의 `normalize_keyword`: 유니코드 NFKC → 폭 없는 문자 제거 → 공백 정리 → 소문자화 → 별칭맵)를 태워야 두 집합이 같은 공간에. 한쪽만 하면 Jaccard가 표기 차이로 망가짐. (절대규칙 6)
- NFKC는 "같은 글자의 다른 표현"을 하나로 모으는 유니코드 표준 변환이다. macOS에서 복사한 한글(자모가 풀린 형태)이나 전각 영문(`Ｄｏｃｋｅｒ`)은 눈에는 같아도 코드가 달라 매칭이 0이 된다. 문장부호는 건드리지 않는다(`c#`, `node.js`).
- 한계: 별칭 표는 기술 용어 8개뿐이라, 영문으로 태깅된 경제 키워드(`interest rate`)와 한글 관심사(`금리`)는 Jaccard 0이다. 미해결 질문으로 문서화돼 있다(DESIGN §11) — 의미 동의어는 임베딩 전략의 몫.

**Q19. 임베딩 코사인은 언제 쓰고 Jaccard와 어떻게 공존하나요?**
- `SCORING_STRATEGY`로 교체. 임베딩은 토큰 안 겹쳐도 의미로 매칭(`AI↔인공지능` Jaccard 0 → 코사인 0.828). 알려진 표기 변형은 정규화(별칭맵), 의미 동의어는 임베딩 → **상보적**. 하이브리드가 최선(확장 여지).

---

## F. 벡터 검색 (V3)

**Q20. pgvector를 왜 도입했고 유사도는 어떻게 계산하나요?**
- 임베딩(bge-m3, 1024차원)을 `summaries.embedding vector(1024)`에 저장. 다이제스트 선정은 관심사 키워드 임베딩의 centroid(평균 벡터)와 콘텐츠 임베딩의 코사인을 **파이썬에서 계산**(`rank_by_cosine`) — 소량이라 DB 질의가 필요 없음. pgvector 코사인 거리(`<=>`) 질의는 `find_similar`로 구현·통합 테스트까지 했지만 파이프라인에선 아직 미사용(유사 콘텐츠 추천용으로 준비). (`app/embedding/`, `app/scoring/cosine.py`)
- 한계: 코사인엔 하한선이 없어 무관한 글(`AI↔떡볶이` 0.452)도 후보가 적으면 선정될 수 있음 → threshold는 측정 후 결정(DESIGN §5).

**Q21. 임베딩 차원을 하드코딩했는데 모델을 바꾸면?**
- `vector(1024)`는 bge-m3 기준. 모델 변경 시 차원이 달라져 마이그레이션 필요 — 주석에 명시. (트레이드오프 인지)

**Q22. 임베딩 실패는 어떻게 처리하나요?**
- 배치(16건) 단위 격리(실패 배치 skip), 배치마다 커밋, embedding이 NULL로 남아 다음 실행에 재시도(자가 치유). 로컬이라 rate limit 없어 park 불필요.
- 한 실행은 `EMBED_BATCH_LIMIT`(기본 160)건까지만, **최신 요약부터** 임베딩한다. 상한이 없으면 jaccard → embedding 전환 직후 밀린 요약이 전부 한 잡에 실린다. 임베딩 단계는 `SCORING_STRATEGY=embedding`일 때만 돈다(쓰지 않을 벡터를 만들지 않음).
- 다이제스트 잡에서 관심사 임베딩이 실패하면(`EmbeddingError`) 발송 실패와 같은 결정론적 백오프로 잡을 재시도한다 — 삼키면 그날 다이제스트가 기록 없이 사라진다.

---

## G. 테스트 · CI

**Q23. 테스트 전략은?**
- 전체 1,111개 = 단위 986(순수 로직·API·잡의 재시도 변환은 가짜 주입, 실제 provider 클래스는 가짜 HTTP 응답으로) + 통합 125(실 Postgres). pytest 마커로 분리. (2026-12-10 리팩터링 직후에는 119개 = 93 + 26이었다. 이후 리뷰 라운드에서 실패·동시성·설정 검증 케이스가 붙으며 늘었다. 숫자는 `uv run pytest --collect-only -q`로 다시 센다.) 잡 본체(수집·요약·임베딩·발송)는 세션과 provider를 인자로 받는 함수라 Arq 없이 실 DB + 가짜 provider로 검증한다(`tests/integration/test_pipeline_jobs.py`) — 실패 처리 주장을 테스트로 증명하는 곳. 단위는 DB 없이 빠르게, 통합은 `TEST_DATABASE_URL`로. **실 LLM 호출 0회**(FakeProvider).

**Q24. 통합 테스트 격리는 어떻게?**
- 전용 `lede_test` DB(이름이 `_test`로 끝나지 않으면 실행을 중단 — 개발 DB를 TRUNCATE하는 사고 방지), 매 테스트 전 전 테이블 TRUNCATE. 스키마는 `create_all`이 아니라 **`alembic upgrade head`**로 테스트 세션당 한 번 만든다(`tests/conftest.py`) — 마이그레이션이 깨졌거나 모델과 어긋나면 테스트에서 드러난다. repo에 세션 주입해 실 SQL(ON CONFLICT·UNIQUE·advisory lock·`<=>`)을 검증.
- 같은 원칙이 실행 환경에도 있다: `docker compose up`에서는 `migrate` 단계가 `alembic upgrade head`를 돌린다(Q15·Q27). `create_all`로 스키마를 만드는 경로는 없다.

**Q25. CI 구성은?**
- GitHub Actions 3잡(`.github/workflows/ci.yml`). 의존성은 `uv.lock` 고정 버전으로 설치.
  - `test` — lock 파일 최신 여부 → ruff → mypy → 단위 테스트 → 이미지 빌드. **코드가 DB 없이 맞는지**를 본다.
  - `integration` — postgres 서비스(`pgvector/pgvector:pg16`), 마이그레이션 적용 → `alembic check` → 통합 테스트. **실 Postgres에서 SQL·제약·락이 주장대로 동작하는지**, 모델과 마이그레이션이 어긋나지 않는지를 본다.
  - `compose` — `.env.example` 그대로 `docker compose up -d --build --wait` → `/health`·`/health/ready` 호출 → worker를 멈춰 종료 코드 0 확인. **성공 기준 1("한 줄로 전체 스택 기동")과 worker 감시 스크립트의 정상 종료**를 머지 전에 본다. 이미지가 빌드되는 것만으로는 compose 파일·기동 순서가 깨져도 안 드러난다.
- mypy를 넣은 이유: Protocol은 상속이 없고 테스트는 Fake만 주입하므로, 실제 provider의 시그니처가 인터페이스와 어긋나도 테스트로는 안 드러난다. factory의 반환 타입이 검사 지점이다. 일부러 인자명을 바꿔 잡히는 것까지 확인했다.

---

## H. 운영 · 관측

**Q26. Flower 없이 어떻게 관측하나요?**
- stdlib JSON 포매터로 로그를 stdout에(토큰·지연·잡 결과 파싱 가능) + 결과 테이블(`digests`·`dead_letters`, `summaries.created_at`) + 잡 결과 dict. (DESIGN §2·§8 "관측", 처음 도입한 커밋 `42cf162`)
- **한 실행의 로그가 한 묶음으로 잡힌다.** 잡이 도는 동안 실행 문맥(`job`·`job_id`·`job_try`·`digest_date`)을 열어 두고, 그 안에서 남는 모든 줄에 자동으로 싣는다(`app/logging_config.py`의 `run_context`, `app/worker.py`의 `_in_run_context`). `job_id`로 거르면 그 실행의 줄만 나온다. Arq·APScheduler·uvicorn 로그도 같은 JSON 모양이다.
- **하루의 결과는 두 줄로 읽는다.** `run_pipeline`은 `pipeline_started`/`pipeline_done`(단계별 결과·소요 시간, 문제가 남았으면 WARNING + `problems`), 다이제스트 잡은 `digest_done`(`status`: `sent`·`already_sent`·`skipped_no_items`·`no_seed_user`). 다이제스트 잡은 결과를 Redis에 남기지 않으므로 이 줄이 "오늘 왜 메일이 안 왔는가"의 유일한 기록이다.
- **비용은 금액이 아니라 토큰으로 남긴다.** 호출마다 `llm_usage` 한 줄(`content_id`·`ok`·`provider`·`model`·`latency_ms`·토큰 4종), 실행 합계는 `pipeline_done`의 요약 단계 결과에. 단가는 공급자가 바꾸는 값이라 코드에 박아 두면 로그의 금액이 조용히 틀린다 — 금액은 읽는 쪽이 그날 단가를 곱한다.

**Q27. `docker compose up` 한 줄로 어떻게 다 뜨나요?**
- 한 번 돌고 끝나는 `migrate` 서비스가 마이그레이션+seed를 하고, app·worker는 `depends_on: service_completed_successfully`로 그 뒤에 뜬다(예전엔 worker가 겸해서 app이 테이블 생성 전에 요청을 받을 수 있었다). worker 컨테이너는 스케줄러와 arq를 함께 띄우고 `wait -n`으로 감시해, 둘 중 하나가 죽으면 컨테이너가 내려가 재시작된다(스케줄러만 조용히 죽는 상황 방지).
- restart 정책(`unless-stopped`)은 상시 서비스 넷(app·worker·postgres·redis) 모두에 있다 — app·worker에만 있으면 host 재부팅 뒤 저장소만 내려간 채로 남는다. Redis는 AOF + 이름 있는 볼륨으로 큐를 디스크에 남긴다(대기·재시도 중인 잡을 잃지 않게).
- health check: app은 `/health`(liveness — 프로세스가 살아 있는가, DB를 건드리지 않음), worker는 `arq --check`(워커가 Redis에 주기적으로 쓰는 키). DB까지 보는 `/health/ready`(readiness — `SELECT 1`, 못 닿으면 503)는 컨테이너 health check에 쓰지 않는다: DB가 잠깐 내려간 것은 API 프로세스의 문제가 아니다. health check는 재시작을 시키지 않고 상태 표시와 `up --wait`(CI)에 쓰인다.

---

## I. 스코프 · 설계 판단

**Q28. 왜 크롤링 없이 RSS만?**
- ToS·차단 리스크. MVP는 RSS로 못박고, 본문 없는 소스(너겟 헤드라인형)나 RSS 없는 소스(뉴닉)는 스크래핑하지 않고 보류로 기록. (DESIGN §3-6, §11)

**Q29. 왜 seed 유저 1명? 인증은?**
- MVP는 단일 유저로 파이프라인 검증에 집중. 스키마는 멀티유저(`user_id` FK) 유지, 가입/JWT는 V2. 스코프 크리프 방지.

**Q29-1. 코드 리뷰에서 나온 가장 아픈 지적은? (2026-12 리뷰)**
- **기본 설정에서 파이프라인이 끝까지 안 돌았다.** 가짜 임베딩 provider가 8차원 벡터를 내는데 컬럼은 `vector(1024)`라, 임베딩 단계에서 DB 오류가 나 다이제스트까지 가지 못했다. 단계별 테스트는 다 통과했지만 전 단계를 이어서 돌리는 검증이 없어서 몰랐다. 교훈: 단위가 초록이어도 끝에서 끝까지 한 번은 돌려 봐야 한다.
- **다이제스트 날짜가 하루 밀렸다.** 컨테이너 시계는 UTC인데 `date.today()`를 썼다. KST 08:00은 UTC 전날 23:00. 날짜는 스케줄 타임존으로 계산하고 잡 인자로 넘기게 고쳤다(`app/clock.py`).
- **워커 잡에 테스트가 없었다.** 잡이 전역 세션 팩토리를 직접 써서 주입이 안 됐다. 본체를 `app/*/pipeline.py`로 빼고 잡은 얇게 만든 뒤에야 재시도·격리 분기를 검증할 수 있었다.

**Q30. 다시 만든다면 무엇을 바꾸겠나요? (열린 질문)**
- 예: run_pipeline이 배치 요약을 한 잡에서 처리 → 대량이면 콘텐츠 단위 잡으로 팬아웃; 임베딩 차원 하드코딩 대신 모델 메타 관리; 점수 threshold 관찰 트리거 자동화 등.

---

## J. 실전 트러블슈팅 (직접 겪은 것 — 강력 어필 포인트)

**Q31. 개발 중 겪은 까다로운 문제와 해결은?**
- **host 5432 포트 충돌**: 로컬 native PostgreSQL이 5432 점유 → Docker postgres 공개 포트를 5433으로 분리(원인을 프로세스로 규명 후).
- **arq job_timeout(300s) 초과**: run_pipeline이 콜드 Ollama 모델 로딩+배치 요약으로 300s 초과해 취소됨 → `job_timeout=1800` + Ollama `keep_alive`로 해결. (콜드/웜 차이를 실측으로 규명)
- **우아한형제들 RSS 403**: full-text지만 Cloudflare JS 챌린지로 봇 차단 → 헤드리스 우회는 스코프 밖이라 제외, 대신 토스·네이버 D2 채택. 브라우저형 UA로 다른 피드 차단 회피.
- **Postgres 이미지 교체 시 데이터**: alpine(musl)→pgvector(glibc) libc 차이로 collation 리스크 → dev 데이터라 볼륨 초기화 후 재부트스트랩(마이그레이션+seed 자동).

> 이 항목들은 "근본 원인을 규명하고 스코프를 지키며 해결"하는 태도를 보여주기 좋음.

---

## 한 줄 정리
> "기능 나열이 아니라 **비동기 파이프라인·실패 처리·비용 최적화**를 측정 가능한 형태로 증명했고, 설계 결정마다 이유와 트레이드오프를 문서(SSOT)에 남겼다."
