"""Exercise the configured Embedding gateway and the SQL-only retrieval boundary."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
from langgraph.store.memory import InMemoryStore
from pydantic import ValidationError
import pytest

from config.knowledge_settings import KnowledgeSettings
from config.tool_settings import ToolSettings
from services.knowledge_service import KnowledgeService
from services.memory_service import MemoryService
from tools.knowledge import create_search_knowledge_tool
from tools.registry import CustomToolRegistry


def knowledge_settings(**overrides) -> KnowledgeSettings:
    return KnowledgeSettings.model_validate(
        {
            "database_url": "postgresql+asyncpg://reader@localhost/dify",
            "dataset_id": "3f14c68a-424b-4d0a-846a-24eef5477611",
            "vector_table": "embedding_approved_dataset",
            "embedding_url": "https://embedding.example/v1/azure/text-embedding-3-large/embeddings",
            "embedding_dimensions": 2,
            **overrides,
        }
    )


async def test_search_passes_translator_token_and_binds_sql_values() -> None:
    settings = knowledge_settings()
    token_provider = SimpleNamespace(get_token=AsyncMock(return_value="test-translator-token"))
    expected_hit = {"segment_id": "segment-1", "content": "A passage", "score": 0.85}
    connection = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(mappings=lambda: [expected_hit])),
    )
    engine = MagicMock()
    engine.connect.return_value.__aenter__.return_value = connection

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == str(settings.embedding_url)
        assert request.headers["Authorization"] == "Bearer test-translator-token"
        assert json.loads(request.content) == {
            "model": "text-embedding-3-large",
            "input": "Cloud SQL",
            "dimensions": 2,
        }
        return httpx.Response(200, json={"data": [{"embedding": [0.3, -0.5]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        service = KnowledgeService(settings, engine, client, token_provider)
        tools = CustomToolRegistry(
            ToolSettings(knowledge=settings),
            client=None,
            session_factory=None,
            memory_service=MemoryService(InMemoryStore()),
            knowledge_service=service,
        ).build()
        tool = next(tool for tool in tools if tool.name == "search_knowledge")
        assert set(tool.args) == {"query"}
        assert await tool.ainvoke({"query": " Cloud SQL "}) == [expected_hit]

    token_provider.get_token.assert_awaited_once()
    statement, params = connection.execute.await_args.args
    assert 'FROM public."embedding_approved_dataset"' in str(statement)
    assert "s.dataset_id = :dataset_id" in str(statement)
    assert params == {"dataset_id": settings.dataset_id, "query_vector": "[0.3, -0.5]", "top_k": 5}


async def test_invalid_embedding_does_not_reach_database() -> None:
    settings = knowledge_settings()
    engine = MagicMock()
    token_provider = SimpleNamespace(get_token=AsyncMock(return_value="test-translator-token"))

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"embedding": [0.3]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        tool = create_search_knowledge_tool(KnowledgeService(settings, engine, client, token_provider))
        assert await tool.ainvoke({"query": "Cloud SQL"}) == "KNOWLEDGE_SEARCH_UNAVAILABLE"

    engine.connect.assert_not_called()


def test_rejects_arbitrary_sql_in_configured_table_name() -> None:
    with pytest.raises(ValidationError, match="vector_table"):
        knowledge_settings(vector_table='another_table" JOIN documents ON true --')
