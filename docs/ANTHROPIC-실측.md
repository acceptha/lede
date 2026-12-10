# Anthropic(Claude Haiku) 경로 실측 — 2026-10-28

> README "측정된 숫자"의 Ollama 표와 같은 형식으로, **같은 코드 경로**(`AnthropicProvider`)를 실제 호출해 얻은 숫자.
> 이전까지 이 경로는 `400 (credit balance too low)`로 한 번도 성공한 적이 없었다([OLLAMA.md](./OLLAMA.md) §1).

## 측정 조건

| 항목 | 값 |
|---|---|
| 일시 | 2026-10-28 15:21 KST |
| 모델 | `claude-haiku-4-5` (`ANTHROPIC_MODEL` 기본값, `app/config.py`) |
| SDK | `anthropic` 1.15.0 (Python 3.13, `uv run`) |
| 호출 코드 | `app/llm/providers/anthropic.py` — 강제 tool use(`emit_summary`) 구조화 출력, `max_retries=0`, 시스템 프롬프트 `cache_control` |
| 입력 | 어피티 RSS(`https://uppity.co.kr/feed`) 최신 3건 — `app/collect/rss.py`로 수집, `html_to_text` 후 전달 |
| 실행 경로 | **스크립트 `scripts/measure_anthropic.py`** (아래 "왜 파이프라인이 아닌가") |
| 단가 | input $1 / output $5 per 1M tok (Haiku 4.5 공시가, provider 상수와 동일) |

### 왜 파이프라인(`summarize_pending`)이 아니라 스크립트인가
측정 시점에 Docker 데몬이 꺼져 있었고 `.env`의 Postgres(5433)도 응답하지 않아 `docker compose` 스택을 띄울 수 없었다.
스크립트는 워커와 **동일한 호출 경로**를 쓴다: `fetch_feed/parse_feed → summarize_content → provider.summarize`.
차이는 캐시뿐 — DB의 `contents.content_hash` UNIQUE 대신, 같은 해시 함수(`compute_content_hash`)를 키로 한 메모리 집합으로 "이미 요약된 글은 provider를 부르지 않는다"를 재현했다.
Docker가 살아 있으면 `LLM_PROVIDER=anthropic`으로 `run_pipeline`을 두 번 돌려 같은 표를 얻을 수 있다.

## 결과

### 건별 (1차 실행 — 캐시 미적용)

| 기사 | input tok | cache read | output tok | 지연 |
|---|---:|---:|---:|---:|
| 우리 집 강아지는 진짜 사람 같아! 내돈내산, ‘개호강’ 시켜준 후기 | 3,878 | 0 | 364 | 4.74s |
| 거제 홍포 망산에서 ‘야~호!’ 반현지인이 알려주는 진짜 거제의 반전 매력 | 5,749 | 0 | 408 | 5.25s |
| K-뷰티는 되는데, K-푸드는 왜 안 되나 | 4,490 | 0 | 389 | 4.97s |
| **합계** | **14,117** | **0** | **1,161** | **14.96s** |

- 재시도 0회 (429 없음), dead-letter 0건.
- 비용(공시 단가 기준): **$0.0199 / 3건 ≈ $0.0066 / 건** (`cost_usd` 로그 합계 0.019922).
- `cache_read`는 0 — 시스템 프롬프트가 Haiku의 최소 캐시 prefix보다 짧아 프롬프트 캐시는 걸리지 않는다(provider 주석 그대로). 비용 레버는 `content_hash` 캐싱이다.

### 캐시 전/후 (README의 Ollama 표와 같은 형식)

| | LLM 호출 | 토큰 | 시간 |
|---|:---:|:---:|:---:|
| 캐시 미적용(재요약) | 3 | 15,278 | 14.96s |
| **캐시 적용(재실행)** | **0** | **0** | ~0s (0.5ms) |

### Ollama(EXAONE 3.5 2.4b, 로컬)와 나란히

| | 호출 | 토큰 | 시간 | 비용 |
|---|:---:|:---:|:---:|:---:|
| Ollama EXAONE 3.5 2.4b (2026-07, 3건) | 3 | 4,229 | 79.7s | $0 |
| Anthropic Claude Haiku 4.5 (2026-10-28, 3건) | 3 | 15,278 | 14.96s | $0.0199 |

> 토큰 수는 토크나이저가 달라 직접 비교 대상이 아니다(같은 3건도 아님). 비교 가능한 것은 **건당 지연(~26s → ~5s)** 과 **비용($0 → 건당 ~$0.0066)**.

### 원본 `llm_usage` 로그 (JSON 구조화 로그, `app/logging_config.py`)
```json
{"ts": "2026-10-28T15:21:22+0900", "level": "INFO", "logger": "lede.llm.anthropic", "msg": "llm_usage", "event": "llm_usage", "provider": "anthropic", "model": "claude-haiku-4-5", "input_tokens": 3878, "cache_read": 0, "output_tokens": 364, "cost_usd": 0.005698}
{"ts": "2026-10-28T15:21:27+0900", "level": "INFO", "logger": "lede.llm.anthropic", "msg": "llm_usage", "event": "llm_usage", "provider": "anthropic", "model": "claude-haiku-4-5", "input_tokens": 5749, "cache_read": 0, "output_tokens": 408, "cost_usd": 0.007789}
{"ts": "2026-10-28T15:21:32+0900", "level": "INFO", "logger": "lede.llm.anthropic", "msg": "llm_usage", "event": "llm_usage", "provider": "anthropic", "model": "claude-haiku-4-5", "input_tokens": 4490, "cache_read": 0, "output_tokens": 389, "cost_usd": 0.006435}
```

## 품질 관찰 (요약·키워드)
- 3줄 요약은 세 건 모두 한국어 3문장, 스키마(`summary_lines`/`keywords`) 검증 통과.
- 키워드는 프롬프트가 "영문 소문자 canonical"을 요구하지만 1건(강아지)은 한국어 키워드(`반려견`, `펫 호텔` …)로 나왔다. 나머지 2건은 영문(`geoje`, `k-beauty` …). `normalize_keywords`(소문자+별칭)만으로는 한/영이 같은 공간에 놓이지 않으므로, 관심사 매칭(Jaccard)에는 통제 어휘 보강이 필요하다 — DESIGN §11 "통제 어휘" 미해결 항목 그대로.

## 재현
```bash
# 호스트에서 직접 실행할 때는 키를 process env로 export해야 한다
# (pydantic-settings는 .env를 읽지만 SDK가 읽는 os.environ에 넣지는 않는다; compose는 env_file로 주입)
export ANTHROPIC_API_KEY=...
LLM_PROVIDER=anthropic uv run python scripts/measure_anthropic.py            # 어피티 3건
LLM_PROVIDER=anthropic uv run python scripts/measure_anthropic.py <feed> <n> # 다른 피드·건수
```
크레딧/결제 오류(400/402)는 재시도 없이 즉시 종료하고 오류 본문을 출력한다. 429만 full jitter로 최대 2회 재시도(워커와 같은 정책).
