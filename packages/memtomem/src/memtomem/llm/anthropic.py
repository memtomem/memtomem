"""Anthropic LLM provider using httpx."""

from __future__ import annotations

import logging

import httpx

from memtomem._http_urls import open_client, raise_for_status
from memtomem.config import LLMConfig
from memtomem.embedding.retry import RateLimitError, parse_retry_after, with_retry
from memtomem.errors import LLMError
from memtomem.inference_endpoints import announce_url, llm_base_url, origin_of, split_query

logger = logging.getLogger(__name__)

# Hardcoded — users should never change this; incorrect values break the API.
_ANTHROPIC_VERSION = "2023-06-01"


class AnthropicLLM:
    def __init__(self, config: LLMConfig) -> None:
        self._config = config
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            # LLMConfig's default base_url is Ollama's; the resolver swaps it
            # for Anthropic's API.
            resolved = llm_base_url("anthropic", self._config.base_url)
            base, params = split_query(resolved)
            self._client = open_client(
                configured=self._config.base_url,
                base_url=base,
                params=params,
                headers={
                    "x-api-key": self._config.api_key,
                    "anthropic-version": _ANTHROPIC_VERSION,
                    "content-type": "application/json",
                },
                timeout=self._config.timeout,
            )
            # After the client: it refuses a URL that is no http(s) origin, and this names the host.
            announce_url("llm", "anthropic", resolved)
        return self._client

    @with_retry(
        max_attempts=3,
        base_delay=1.0,
        retryable_exceptions=(httpx.ConnectError, httpx.TimeoutException, RateLimitError),
    )
    async def _generate_with_retry(self, prompt: str, *, system: str, max_tokens: int) -> str:
        client = self._get_client()
        payload: dict = {
            "model": self._config.model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            payload["system"] = system
        resp = await client.post("/v1/messages", json=payload)
        if resp.status_code == 429:
            ra_val = parse_retry_after(resp.headers.get("retry-after"))
            raise RateLimitError(retry_after=ra_val)
        if resp.status_code == 401:
            raise LLMError("Anthropic authentication failed. Check your API key.")
        raise_for_status(resp)
        data = resp.json()
        content = data.get("content")
        if not content:
            raise LLMError(
                f"Anthropic API returned unexpected response (no content): {list(data.keys())}"
            )
        return content[0]["text"]

    async def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> str:
        try:
            return await self._generate_with_retry(prompt, system=system, max_tokens=max_tokens)
        except httpx.ConnectError as e:
            dialled = origin_of(llm_base_url("anthropic", self._config.base_url))
            raise LLMError(f"Cannot connect to Anthropic at {dialled}. Error: {e}") from e
        except httpx.TimeoutException as e:
            raise LLMError(f"Anthropic request timed out. Error: {e}") from e
        except RateLimitError as e:
            raise LLMError(
                "Anthropic rate limit exceeded after retries. "
                "Please wait before retrying or upgrade your plan."
            ) from e
        except httpx.HTTPError as e:
            raise LLMError(f"Anthropic generation failed: {e}") from e

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                logger.debug("Failed to close HTTP client", exc_info=True)
            self._client = None
