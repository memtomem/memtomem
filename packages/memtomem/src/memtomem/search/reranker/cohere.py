"""Cohere rerank provider."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from memtomem.inference_endpoints import announce_url, rerank_base_url

if TYPE_CHECKING:
    from httpx import AsyncClient

    from memtomem.config import RerankConfig
    from memtomem.models import SearchResult

logger = logging.getLogger(__name__)


class CohereReranker:
    """Cross-encoder reranking via Cohere Rerank API."""

    def __init__(self, config: RerankConfig):
        self._config = config
        self._client: AsyncClient | None = None
        self._closed = False

    def _get_client(self) -> AsyncClient:
        # A closed instance must not resurrect: re-creating the client here
        # would leak it — nothing ever closes a client born after close()
        # on a swapped-out instance (#1778).
        if self._closed:
            raise RuntimeError("CohereReranker is closed")
        if self._client is None:
            from memtomem._http_urls import open_client

            announce_url("rerank", "cohere", rerank_base_url("cohere"))
            self._client = open_client(timeout=30.0)
        return self._client

    async def rerank(
        self, query: str, results: list[SearchResult], top_k: int
    ) -> list[SearchResult]:
        from memtomem._http_urls import check_headers
        from memtomem.models import SearchResult as SR

        if not results:
            return results

        documents = [r.chunk.content for r in results]
        client = self._get_client()

        try:
            resp = await client.post(
                f"{rerank_base_url('cohere')}/v1/rerank",
                json={
                    "model": self._config.model,
                    "query": query,
                    "documents": documents,
                    "top_n": min(top_k, len(documents)),
                },
                headers=check_headers(
                    {
                        "Authorization": f"Bearer {self._config.api_key}",
                        "Content-Type": "application/json",
                    }
                ),
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("Cohere rerank failed, returning original order: %s", exc)
            return results[:top_k]

        reranked = []
        for i, item in enumerate(data.get("results", [])):
            idx = item["index"]
            orig = results[idx]
            reranked.append(
                SR(
                    chunk=orig.chunk,
                    score=item["relevance_score"],
                    rank=i + 1,
                    source="reranked",
                )
            )

        return reranked[:top_k]

    async def close(self) -> None:
        self._closed = True
        if self._client:
            await self._client.aclose()
            self._client = None
