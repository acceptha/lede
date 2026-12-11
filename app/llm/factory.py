"""provider 선택 — 설정값으로 구현체를 고른다.

기본은 "fake"(비용 0). SDK import는 해당 구현체 안에서만 하고, 여기서는 lazy import로
쓰지 않는 공급자의 SDK를 로드하지 않는다.

고른 공급자에 필요한 설정이 빠졌으면 여기서 LLMConfigError로 멈춘다. 워커는 기동할 때
(app/worker.py startup) 이 함수를 부르므로, 빠진 설정은 첫 요약 잡이 아니라 기동 시점에
읽을 수 있는 문구로 드러난다. 네트워크는 타지 않는다 — 키가 "맞는지", 모델이 "받아져
있는지"는 첫 호출의 401·404가 알려 주고, 그것도 LLMConfigError가 되어 실행을 즉시 접는다.
- anthropic: 자격 증명(ANTHROPIC_API_KEY 등) — SDK가 해석한 결과로 provider가 확인한다.
- ollama: 서버 주소(http/https URL)와 모델 이름.
"""

from app.config import Settings
from app.llm.provider import LLMConfigError, LLMProvider
from app.llm.providers.fake import FakeProvider


def get_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "fake":
        return FakeProvider()
    if settings.llm_provider == "anthropic":
        from app.llm.providers.anthropic import AnthropicProvider

        return AnthropicProvider(model=settings.anthropic_model)
    if settings.llm_provider == "ollama":
        from app.llm.providers.ollama import OllamaProvider

        # 빈 값은 .env에 `OLLAMA_MODEL=`처럼 이름만 남긴 경우다. 그대로 두면 첫 호출에서
        # httpx의 URL 오류나 서버의 400으로 드러나는데, 400은 글 탓으로 분류되어 park된다.
        if not settings.ollama_base_url.startswith(("http://", "https://")):
            raise LLMConfigError(
                "LLM_PROVIDER=ollama인데 OLLAMA_BASE_URL이 http(s) URL이 아닙니다: "
                f"{settings.ollama_base_url!r} (예: http://localhost:11434)"
            )
        if not settings.ollama_model.strip():
            raise LLMConfigError(
                "LLM_PROVIDER=ollama인데 OLLAMA_MODEL이 비어 있습니다 (예: exaone3.5:2.4b)"
            )
        return OllamaProvider(
            base_url=settings.ollama_base_url,
            model=settings.ollama_model,
            num_ctx=settings.ollama_num_ctx,
            num_gpu=settings.ollama_num_gpu,
        )
    raise ValueError(f"unknown llm_provider: {settings.llm_provider!r}")
