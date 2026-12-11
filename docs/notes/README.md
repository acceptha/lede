# notes — 개인 정리

포트폴리오 요약, 면접 준비, 학습 기록을 모아둔 곳이다. **설계 문서가 아니다** — 설계의 기준은 [../DESIGN.md](../DESIGN.md)다.

| 문서 | 내용 |
|------|------|
| [ONE_PAGER.md](./ONE_PAGER.md) · [PORTFOLIO.md](./PORTFOLIO.md) · [PORTFOLIO_STAR_T.md](./PORTFOLIO_STAR_T.md) | 포트폴리오 정리본 |
| [INTERVIEW.md](./INTERVIEW.md) | 예상 면접 질문과 답변 포인트 |
| [STUDY_CURRICULUM.md](./STUDY_CURRICULUM.md) · [STUDY_NOTES.md](./STUDY_NOTES.md) · [PRACTICE.md](./PRACTICE.md) | 코드 학습 커리큘럼·노트·실습 |

> **기준 (2026-12-11, DESIGN.md v1.10):** 이 폴더의 모든 문서를 이 날짜의 코드에 맞춰 다시 확인했다 — 잡 구조(잡 둘), 발송 멱등성(장치 넷), 오류 분류, dead-letter, 테스트 수·CI, 로그 형식, compose 구성. 잡 본체는 `app/collect/pipeline.py`, `app/summarize/pipeline.py`, `app/embedding/pipeline.py`, `app/digest/pipeline.py`에 있고 `app/worker.py`의 잡은 그것을 부르는 얇은 래퍼다. 무엇이 왜 바뀌었는지는 DESIGN.md 맨 위의 개정 항목(v1.4~v1.10) 참고.
>
> **노트를 코드와 다시 맞춰 보는 법:** 노트는 코드 위치를 줄 번호가 아니라 **파일 + 함수(클래스) 이름**으로 적는다. 의심스러운 문장이 있으면 그 이름을 검색한다(예: `grep -rn "def lock_user" app/`). 이름이 안 나오면 그 문장은 낡은 것이다. 숫자(테스트 수 등)는 `uv run pytest --collect-only -q`처럼 명령으로 다시 센다. 노트와 코드가 다르면 코드가 맞다.
