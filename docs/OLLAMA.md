# Ollama 도입 가이드 — 로컬 LLM provider

> `lede`의 요약 단계에서 쓰는 LLM을 **로컬·무료**로 돌리기 위한 Ollama 설정 문서.
> 작성: 2026-06 / 대상: 로컬 개발 환경(Windows)

---

## 1. 왜 Ollama인가 (선택 이유)

### 배경
- 요약 품질·비용 측정을 위해 실제 LLM provider가 필요했고, 1순위로 **Anthropic(Claude Haiku)** 을 붙였다.
- 그러나 **Anthropic API 결제가 막혀**(크레딧 충전 불가) 실제 호출이 `400 (credit balance too low)`로 차단됐다. (→ 2026-10-28 크레딧 확보 후 같은 코드로 실측 완료: [ANTHROPIC-실측.md](./ANTHROPIC-실측.md))
- 결제 없이 쓸 수 있는 대안을 검토했다.

### 검토한 선택지

| 옵션 | 비용 | 키/결제 | 한국어 | 특징 |
|------|------|---------|--------|------|
| Anthropic (Claude) | 유료 | 크레딧 필요 | 우수 | 당시 결제 막혀 보류 → 2026-10 실측([ANTHROPIC-실측.md](./ANTHROPIC-실측.md)) |
| Gemini 무료 티어 | $0(한도) | 무료 키(카드 불필요) | 우수 | 클라우드, 키 발급 필요 |
| **Ollama (로컬)** | **$0** | **불필요** | 양호(모델 따라) | **완전 로컬 API**, 결제·키 없음 |

### 채택: Ollama
1. **비용 $0 · 결제/키 불필요** — 내 PC에서 모델이 직접 돌아간다.
2. **로컬 API** — `localhost:11434`에 REST 서버를 띄우므로, 기존에 Anthropic API로 보내던 요청을 **내 PC 안 서버로 보내는 것**으로 바뀔 뿐이다. (사용자가 원했던 "로컬에서 api 쓰는 방법"이 정확히 이것)
3. **LLM 추상화의 값어치 증명** — 파이프라인 코드는 `LLMProvider` 프로토콜만 알기 때문에, provider만 갈아끼우면 **코드 0줄 수정**으로 전환된다 (절대규칙 1).
4. **재현성** — docker-compose 재현 철학과도 맞고, 인터넷 없이도(모델 다운로드 후) 동작한다.
5. **데이터 로컬** — 본문이 외부로 나가지 않는다.

> 비유: docker가 컨테이너를 로컬에서 돌리듯, Ollama는 LLM을 로컬에서 돌린다.

### 모델 선택: EXAONE 3.5 (한국어 특화)
수집 콘텐츠(어피티 등)가 **한국어**라, 한국어 능력이 요약 품질을 좌우한다.

| 모델 | 크기 | 한국어 | 비고 |
|------|------|--------|------|
| **`exaone3.5:2.4b`** | ~1.6GB | 최상 | LG 한국어 특화. **기본 채택** |
| `exaone3.5:7.8b` | ~4.8GB | 최상 | 품질↑, 사양 여유 있으면 |
| `qwen2.5:3b` | ~2GB | 양호 | 범용 다국어 대안 |

→ 한국어 뉴스 요약이라 **EXAONE 3.5 2.4b**를 기본값으로 둔다. `OLLAMA_MODEL` 환경변수로 교체 가능.

---

## 2. 설치 방법 (Windows)

### 2-1. Ollama 설치
```powershell
winget install Ollama.Ollama
```
- `winget`이 없으면 https://ollama.com/download/windows 에서 설치 프로그램 사용.
- 설치 후 Ollama는 **백그라운드 서비스 + 트레이 아이콘**으로 자동 실행되며 `localhost:11434`에서 서빙한다.
- ⚠️ 설치 직후 **새 터미널 창**을 열어야 `ollama` 명령이 PATH에 잡힌다.

### 2-2. 한국어 모델 다운로드 (~1.6GB)
```powershell
ollama pull exaone3.5:2.4b
```
- 진행률 바가 끝까지 가고 `success`가 떠야 완료.

### 2-3. 설치 확인
```powershell
ollama list                       # 목록에 exaone3.5:2.4b가 보이면 성공
curl http://localhost:11434/api/tags   # {"models":[...]} 에 모델이 있으면 정상
```
> `{"models":[]}` 이면 서버는 떠 있지만 모델이 아직 안 받아진 상태 → `ollama pull` 재실행.

---

## 3. 프로젝트 연동

코드는 이미 `app/llm/providers/ollama.py`에 구현돼 있다. **환경변수만 설정**하면 된다.

`.env` (gitignore됨):
```
LLM_PROVIDER=ollama
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=exaone3.5:2.4b
```

- **호스트(내 PC)에서 워커/스크립트 실행 시**: 위 그대로 (`localhost:11434`).
- **docker 컨테이너(worker)에서 host의 Ollama 사용 시**: 바꿀 것이 없다. 컨테이너 안에서는 `localhost`가 컨테이너 자신을 가리키므로, compose가 worker의 `OLLAMA_BASE_URL`을 `http://host.docker.internal:11434`로 덮어쓴다(`docker-compose.yml`).
- **컨테이너에서 다른 주소의 Ollama를 쓸 때**: `.env`의 `OLLAMA_DOCKER_BASE_URL`을 바꾼다. `OLLAMA_BASE_URL`을 바꿔도 컨테이너에는 효과가 없다 — worker는 그 값을 쓰지 않는다.
  ```
  OLLAMA_DOCKER_BASE_URL=http://다른-호스트:11434
  ```

### 동작 방식 (요약)
```
summarize_pending 잡
  └─ summarize_content(title, body, provider)
       └─ provider.summarize(title, text)   ← OllamaProvider
            └─ POST localhost:11434/api/chat
               { model, messages, format(JSON 스키마), stream:false }
            ← {"message":{"content": "<스키마에 맞는 JSON>"}, "prompt_eval_count": …, "eval_count": …}
       → LLMResult(summary=LLMSummary(summary_lines, keywords), usage=LLMUsage(토큰·지연))
```
- 구조화 출력은 Ollama의 `format`(JSON 스키마)으로 강제 → `LLMSummary`로 검증.
- 반환값은 `LLMResult`다 — 검증된 요약과 그 호출의 사용량(`LLMUsage`: `input_tokens`·`output_tokens`·`latency_ms`. 프롬프트 캐시가 없어 `cache_*`는 `null`). 로그(`llm_usage`)와 실행 합계는 요약 파이프라인이 낸다.
- 비용 $0. 밖으로 나가는 예외는 `LLMError` 계열뿐이고, Anthropic과 같은 분류표(`app/llm/provider.py`의 `classify_status`)로 나뉜다 — 처리 방식이 종류마다 다르다(DESIGN §5 "LLM 오류 분류"):

  | 상황 | 예외 | 파이프라인의 처리 |
  |------|------|-------------------|
  | 연결 실패·타임아웃·408·409·5xx | `LLMTransientError` | dead-letter에 쌓지 않고 다음 실행으로 미룸. 3회 연속이면 그 실행의 요약을 접음 |
  | 404(모델 미설치·이름 오타)·401·403 등 | `LLMConfigError` | dead-letter에 쌓지 않고 첫 건에서 그 실행의 요약을 접음 |
  | 429 | `LLMRateLimitError` | 잡 단위 full jitter 재시도. 로컬 Ollama는 보통 주지 않지만 앞단에 프록시를 두거나 원격 Ollama를 쓰면 올 수 있다 |
  | 400·413·422, 스키마에 맞지 않는 출력 | `LLMError` | 그 글의 실패 → dead-letter 기록 |

---

### 컨텍스트 창과 입력 길이 (실측 2026-12-10)

Ollama는 `num_ctx`(컨텍스트 창, 토큰)를 넘는 입력을 **오류 없이 잘라낸다.** 그래서 두 값을 명시한다.

- `OLLAMA_NUM_CTX`(기본 8192): 요청마다 `options.num_ctx`로 전달
- `SUMMARIZE_MAX_CHARS`(기본 12000): LLM에 보내는 본문 상한. 초과분은 잘라서 보낸다(읽기 시간은 원문 전체로 계산)

**실측** — seed 소스 3곳의 현재 피드 50건, EXAONE 3.5 2.4b, CPU 전용(`num_gpu=0`), Ollama 0.40.21.

본문 길이(HTML 제거 후): 최소 722자 · 중앙값 4,959자 · 상위 10% 14,048자 · 최대 26,655자. 12,000자를 넘는 글은 50건 중 6건.

| 보낸 본문 | `num_ctx` | prompt 토큰 | 소요 |
|---|---|---:|---:|
| 12,000자 (최장 글, 상한 적용) | 서버 기본값 | **2,050** | 18.8s |
| 12,000자 | 8192 | 5,560 | 45.2s |
| 12,000자 | 16384 | 5,560 | 45.9s |
| 4,488자 (중앙값 수준) | 서버 기본값 | 2,402 | 18.5s |
| 4,488자 | 8192 | 2,402 | 17.8s |

읽는 법:

- **기본값에 맡기면 긴 글은 실제로 잘린다.** 같은 12,000자인데 기본값에서는 2,050토큰만 들어갔다(전체는 5,560토큰). 오류도 경고도 없이 본문의 약 3분의 1만 보고 요약한 것이다.
- **8192면 상한 12,000자가 전부 들어간다.** 12,000자가 약 5,560토큰(글자당 약 0.46토큰)이라 여유가 있다. 16384로 올려도 토큰·시간이 같으므로 더 키울 이유가 없다.
- **비용은 긴 글에서만 든다.** 중앙값 수준의 글은 `num_ctx`와 무관하게 같은 시간이다. 긴 글은 제대로 읽는 만큼 18.8초 → 45.2초로 늘어난다.
- 상한 12,000자에 걸리는 글(50건 중 6건)은 뒷부분이 요약에 반영되지 않는다. 상한을 올리려면 `num_ctx`도 함께 올려야 한다.

## 4. 트러블슈팅

**`llama-server process has terminated ... CUDA error` (HTTP 500)** — VRAM이 작은 GPU에서 모델을 올리다 죽는 경우다(관측: GT 1030 2GB, Ollama 0.40.21, 2026-12-10 — `hi` 한 마디에도 재현). `.env`에 `OLLAMA_NUM_GPU=0`을 넣으면 CPU만 써서 동작한다. 이 오류는 5xx라 파이프라인에서는 일시 장애로 분류되어 dead-letter에 쌓이지 않고 다음 실행으로 미뤄진다 — 글이 park되지는 않지만 설정을 고치기 전까지 요약이 진행되지 않는다.

| 증상 | 원인 | 해결 |
|------|------|------|
| `curl_exit=7` / connection refused | Ollama 미실행 | 트레이 확인 또는 `ollama serve` |
| `{"models":[]}` | 모델 미다운로드 | `ollama pull exaone3.5:2.4b` |
| `404 model not found` | 모델명/태그 불일치 | `ollama list`의 이름과 `OLLAMA_MODEL` 일치. 설정 오류로 분류돼 글이 park되지 않고, 로그에 `summarize_config_error`가 남는다 |
| 첫 호출 타임아웃 | 모델 메모리 로딩(느림) | 타임아웃 여유(기본 120s) / 한 번 워밍업 |
| 컨테이너에서 연결 안 됨 | host의 Ollama가 꺼져 있거나, `OLLAMA_DOCKER_BASE_URL`을 컨테이너에서 닿지 않는 주소(`localhost` 등)로 바꿈 | host에서 `curl http://localhost:11434/api/tags` 확인. `OLLAMA_DOCKER_BASE_URL`은 비워 두면 `http://host.docker.internal:11434` |
| 한국어 요약 품질 아쉬움 | 작은 모델 한계 | `exaone3.5:7.8b` 등 상위 모델로 교체 |

---

## 5. 참고
- Ollama: https://ollama.com
- EXAONE 3.5 (LG AI Research): Ollama 라이브러리의 `exaone3.5` 태그
- 코드: `app/llm/providers/ollama.py`, 분기: `app/llm/factory.py`, 설정: `app/config.py`
- 설계상 LLM의 역할·추상화: [DESIGN.md](./DESIGN.md) §5
