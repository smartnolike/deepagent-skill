"""DeepAgent tool for querying the configured knowledge base."""

import logging
from typing import Annotated, Any

import httpx
from langchain_core.tools import StructuredTool, ToolException
from pydantic import StringConstraints
from sqlalchemy.exc import SQLAlchemyError

from services.knowledge_service import KnowledgeService

logger = logging.getLogger(__name__)


def create_search_knowledge_tool(service: KnowledgeService) -> StructuredTool:
    async def search_knowledge(
        query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)],
    ) -> list[dict[str, Any]]:
        try:
            return await service.search(query)
        except (httpx.HTTPError, SQLAlchemyError, ValueError, RuntimeError) as exc:
            logger.warning("knowledge_search_failed error_type=%s", type(exc).__name__)
            raise ToolException("KNOWLEDGE_SEARCH_UNAVAILABLE") from None

    return StructuredTool.from_function(
        coroutine=search_knowledge,
        name="search_knowledge",
        description="Search the configured knowledge base for relevant text passages and their sources.",
        handle_tool_error=True,
    )
