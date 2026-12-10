"""Anthropic 경로 실측 스크립트 — docker/Postgres 없이 provider 경로만 측정.

파이프라인(`summarize_pending`)과 동일한 호출 경로를 쓴다:
    RSS fetch/parse(app.collect.rss) → html_to_text → provider.summarize (AnthropicProvider)
단, DB가 없으므로 `contents.content_hash` UNIQUE 기반 캐시는 같은 해시 함수
(`compute_content_hash`)를 키로 한 메모리 집합으로 흉내 낸다 (2차 실행 = 호출 0회 확인).

실행 (키는 SDK가 env에서 읽음 — 출력하지 않는다):
    LLM_PROVIDER=anthropic uv run python scripts/measure_anthropic.py [feed_url] [n]

출력: provider가 남기는 `llm_usage` JSON 로그 + 건별 토큰·지연 표(markdown).
크레딧/결제 오류(400/402 등 LLMError)는 재시도하지 않고 즉시 종료한다. 429만 full jitter로
최대 2회 재시도 — 워커(`app/worker.py`)와 같은 정책.
"""

import asyncio
import logging
import sys
import time

import httpx

from app.collect.hashing import compute_content_hash
from app.collect.rss import DEFAULT_TIMEOUT, USER_AGENT, fetch_feed, parse_feed
from app.config import get_settings
from app.llm.factory import get_provider
from app.llm.provider import LLMError, LLMRateLimitError
from app.logging_config import setup_logging
from app.retry import full_jitter
from app.summarize.service import summarize_content

DEFAULT_FEED = "https://uppity.co.kr/feed"  # seed 1순위 소스 (DESIGN §11)
DEFAULT_N = 3  # README의 Ollama 실측과 같은 건수
MAX_RATE_LIMIT_RETRIES = 2


class _UsageCapture(logging.Handler):
    """provider의 llm_usage 로그 레코드를 모아 표로 만든다."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "event", None) == "llm_usage":
            self.records.append(record.__dict__)


async def _summarize_with_retry(provider, *, title: str, body: str, chars_per_min: int):
    attempt = 1
    while True:
        try:
            return await summarize_content(
                title=title, body=body, provider=provider, chars_per_min=chars_per_min
            )
        except LLMRateLimitError:
            if attempt > MAX_RATE_LIMIT_RETRIES:
                raise
            delay = full_jitter(attempt)
            print(
                f"  429 → full jitter {delay:.2f}s 후 재시도 ({attempt}/{MAX_RATE_LIMIT_RETRIES})"
            )
            await asyncio.sleep(delay)
            attempt += 1


async def main(feed_url: str, n: int) -> int:
    settings = get_settings()
    if settings.llm_provider != "anthropic":
        print(f"LLM_PROVIDER={settings.llm_provider!r} — anthropic으로 실행하세요.")
        return 2

    setup_logging()
    capture = _UsageCapture()
    logging.getLogger("lede").addHandler(capture)
    provider = get_provider(settings)

    async with httpx.AsyncClient(
        timeout=DEFAULT_TIMEOUT, follow_redirects=True, headers={"User-Agent": USER_AGENT}
    ) as client:
        entries = parse_feed(await fetch_feed(feed_url, client))[:n]
    print(f"feed={feed_url} entries={len(entries)} model={settings.anthropic_model}\n")

    cache: set[str] = set()  # contents.content_hash UNIQUE 대역
    rows: list[tuple[str, int, int, int, float]] = []

    # 1차: 캐시 미적용(모두 요약)
    for entry in entries:
        content_hash = compute_content_hash(entry.body)
        before = len(capture.records)
        started = time.perf_counter()
        try:
            data = await _summarize_with_retry(
                provider, title=entry.title, body=entry.body, chars_per_min=settings.chars_per_min
            )
        except LLMError as exc:
            print(f"\n중단 — LLM 오류(재시도 안 함): {exc}")
            return 1
        elapsed = time.perf_counter() - started
        cache.add(content_hash)
        usage = capture.records[before]
        rows.append(
            (
                entry.title,
                usage["input_tokens"],
                usage["cache_read"],
                usage["output_tokens"],
                elapsed,
            )
        )
        print(f"  [{entry.title}] {elapsed:.2f}s keywords={data.keywords}")
        for line in data.summary.splitlines():
            print(f"    - {line}")

    first_calls = len(capture.records)

    # 2차: 캐시 적용(같은 콘텐츠 재실행) → content_hash가 있으면 provider를 부르지 않는다
    started = time.perf_counter()
    for entry in entries:
        if compute_content_hash(entry.body) in cache:
            continue
        await _summarize_with_retry(
            provider, title=entry.title, body=entry.body, chars_per_min=settings.chars_per_min
        )
    second_elapsed = time.perf_counter() - started
    second_calls = len(capture.records) - first_calls

    total_in = sum(r[1] for r in rows)
    total_cache = sum(r[2] for r in rows)
    total_out = sum(r[3] for r in rows)
    total_s = sum(r[4] for r in rows)
    total_cost = sum(r["cost_usd"] for r in capture.records)

    print("\n| 기사 | input tok | cache read | output tok | 지연 |")
    print("|---|---:|---:|---:|---:|")
    for title, tin, tcache, tout, sec in rows:
        print(f"| {title} | {tin:,} | {tcache:,} | {tout:,} | {sec:.2f}s |")
    print(
        f"| **합계** | **{total_in:,}** | **{total_cache:,}** | **{total_out:,}** "
        f"| **{total_s:.2f}s** |"
    )
    total_tokens = total_in + total_cache + total_out
    print(
        f"\n1차(캐시 미적용): LLM 호출 {first_calls}회, 총 토큰 {total_tokens:,}, "
        f"비용 ${total_cost:.6f}"
    )
    print(f"2차(캐시 적용):   LLM 호출 {second_calls}회, 토큰 0, {second_elapsed * 1000:.1f}ms")
    return 0


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_FEED
    count = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_N
    raise SystemExit(asyncio.run(main(url, count)))
