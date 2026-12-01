"""Retrieve active Dify text segments through a read-only pgvector connection."""

import json
import math
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agent.translator_token_provider import TranslatorTokenProvider
from config.knowledge_settings import KnowledgeSettings


class KnowledgeService:
    def __init__(
        self,
        settings: KnowledgeSettings,
        engine: AsyncEngine,
        client: httpx.AsyncClient,
        token_provider: TranslatorTokenProvider,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._client = client
        self._token_provider = token_provider
        # The configured table is validated as one PostgreSQL identifier.
        self._statement = text(f"""
            SELECT CAST(s.id AS text) AS segment_id,
                   CAST(d.id AS text) AS document_id,
                   d.name AS document_name,
                   s.content,
                   1 - (v.embedding <=> CAST(CAST(:query_vector AS text) AS vector)) AS score
            FROM public."{settings.vector_table}" AS v
            JOIN public.document_segments AS s
              ON s.index_node_id = v.meta->>'doc_id' AND s.dataset_id = :dataset_id
            JOIN public.documents AS d
              ON d.id = s.document_id AND d.dataset_id = s.dataset_id
            WHERE s.enabled IS TRUE AND s.status = 'completed'
              AND d.enabled IS TRUE AND d.archived IS FALSE AND d.indexing_status = 'completed'
            ORDER BY v.embedding <=> CAST(CAST(:query_vector AS text) AS vector)
            LIMIT :top_k
        """)

    async def search(self, query: str) -> list[dict[str, Any]]:
        vector = await self._embed_query(query)
        async with self._engine.connect() as connection:
            result = await connection.execute(
                self._statement,
                {
                    "query_vector": json.dumps(vector, allow_nan=False),
                    "dataset_id": self._settings.dataset_id,
                    "top_k": self._settings.top_k,
                },
            )
            return [dict(row) for row in result.mappings()]

    async def _embed_query(self, query: str) -> list[float]:
        payload: dict[str, object] = {"model": "text-embedding-3-large", "input": query}
        dimensions = self._settings.embedding_dimensions
        if dimensions is not None:
            payload["dimensions"] = dimensions
        token = await self._token_provider.get_token()
        response = await self._client.post(
            str(self._settings.embedding_url),
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        response.raise_for_status()
        try:
            vector = response.json()["data"][0]["embedding"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ValueError("Invalid embedding response") from None
        if (
            not isinstance(vector, list)
            or not vector
            or (dimensions is not None and len(vector) != dimensions)
            or any(type(value) not in (float, int) or not math.isfinite(value) for value in vector)
            or not any(vector)
        ):
            raise ValueError("Invalid embedding vector")
        return vector
