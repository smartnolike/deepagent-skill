"""将应用自定义 Tool 注册给根 DeepAgent。"""

# 自定义 Tool 与 MCP Tool 分开注册，方便审计其网络访问和权限边界。

from langchain_core.tools import StructuredTool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config.tool_settings import ToolSettings
from common.httpx_client import HttpxClient
from tools.danaan_json_schema import get_danaan_json_schema
from tools.danaan_template import get_danaan_resource_template
from tools.knowledge import create_search_knowledge_tool
from tools.skill_memory import create_get_skill_memory_tool
from tools.user_form import request_user_form
from services.knowledge_service import KnowledgeService
from services.memory_service import MemoryService
from sandbox.gke_workspace_service import GkeWorkspaceService
from tools.workspace_artifact import create_publish_artifact_tool


class CustomToolRegistry:
    """根据 YAML 配置构建可供 Agent 使用的应用内 Tool。"""

    def __init__(
        self,
        settings: ToolSettings,
        client: HttpxClient | None,
        session_factory: async_sessionmaker[AsyncSession] | None,
        memory_service: MemoryService,
        gke_workspace_service: GkeWorkspaceService | None = None,
        knowledge_service: KnowledgeService | None = None,
    ) -> None:
        self._settings = settings
        self._client = client
        self._session_factory = session_factory
        self._memory_service = memory_service
        self._gke_workspace_service = gke_workspace_service
        self._knowledge_service = knowledge_service

    def build(self) -> list[StructuredTool]:
        """Build the application Tools for the configured resources."""
        tools: list[StructuredTool] = [
            request_user_form,
            create_get_skill_memory_tool(self._memory_service),
        ]
        if self._knowledge_service is not None:
            tools.append(create_search_knowledge_tool(self._knowledge_service))
        if (
            self._session_factory is not None
            and self._gke_workspace_service is not None
        ):
            tools.append(create_publish_artifact_tool(self._session_factory, self._gke_workspace_service))
        if self._session_factory is not None:
            async def get_template(resource_name: str, template_version: str) -> str:
                return await get_danaan_resource_template(self._session_factory, resource_name, template_version)

            tools.append(
                StructuredTool.from_function(
                    coroutine=get_template,
                    name="danaan_get_resource_template",
                    description="Read the Danaan resourceContent template by resourceName and exact template version.",
                )
            )
        if self._client is None or self._settings.danaan_json_schema_url is None:
            return tools

        async def invoke_danaan_json_schema(resourceVersion: str) -> str:
            return await get_danaan_json_schema(
                self._client,
                str(self._settings.danaan_json_schema_url),
                resourceVersion,
            )

        tools.append(
            StructuredTool.from_function(
                coroutine=invoke_danaan_json_schema,
                name="danaan_json_schema",
                description="Read the Danaan cloud-resource JSON Schema for a resourceVersion from the configured allowlisted API.",
            )
        )
        return tools
