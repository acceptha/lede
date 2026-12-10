"""provider 선택 — 설정값으로 구현체를 고른다.

기본은 "fake"(비용 0). SDK import는 해당 구현체 안에서만 하고, 여기서는 lazy import로
쓰지 않는 공급자의 SDK를 로드하지 않는다.
"""

from app.config import Settings
from app.llm.provider import LLMProvider
from app.llm.providers.fake import FakeProvider


def get_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "fake":
        return FakeProvider()
    if settings.llm_provider == "anthropic":
        from app.llm.providers.anthropic import AnthropicProvider

        return AnthropicProvider(model=settings.anthropic_model)
    if settings.llm_provider == "ollama":
        from app.llm.providers.ollama import OllamaProvider

        return OllamaProvider(
            base_url=settings.ollama_base_url,
            model=settings.ollama_model,
            num_ctx=settings.ollama_num_ctx,
            num_gpu=settings.ollama_num_gpu,
        )
    raise ValueError(f"unknown llm_provider: {settings.llm_provider!r}")
