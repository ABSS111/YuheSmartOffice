"""从租户的 Agent 配置快照组装可运行的 LangChain Agent。"""

import asyncio
import re
from collections.abc import Awaitable, Callable

from asgiref.sync import sync_to_async
from django.conf import settings
from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallRequest, wrap_tool_call
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_openai import ChatOpenAI
from langgraph.types import Command

from __001__rag.llm.factory import resolve_model_config

from ..catalog.tools.mcp import normalize_mcp_server_url
from ..configuration.snapshots import AgentConfigError, resolve_enabled_agent_config
from ..models import Tool
from .builtin_tools import INTERNAL_TOOLS
from .knowledge import AgentContext, build_knowledge_search

_KNOWLEDGE_HANDLERS = {"kb_search", "demo_knowledge_search"}


def _tool_model_name(identifier: str) -> str:
    # OpenAI 兼容模型的工具名只接受字母、数字、下划线和连字符。
    return re.sub(r"[^a-zA-Z0-9_-]", "_", identifier)


async def build_agent(agent_id: str, *, tenant_id: str):
    """优先从 Redis 取得配置，回源 MySQL 后也使用相同的组装逻辑。"""
    # Django ORM 可能在缓存未命中时执行，交给同步线程以兼容异步调用方。
    config = await sync_to_async(resolve_enabled_agent_config)(tenant_id, agent_id)
    return await build_agent_from_config(config, await build_agent_model(config))


async def build_agent_model(config: dict) -> ChatOpenAI:
    """统一模型连接参数，让意图分类和回答复用同一个模型。"""
    model_config = await sync_to_async(resolve_model_config)(
        config["model_id"] or None, "chat", tenant_id=config["tenant_id"],
    )
    return ChatOpenAI(
        model=model_config.model_name,
        base_url=model_config.api_base,
        api_key=model_config.api_key or "not-required",
        timeout=float(getattr(settings, "OPENAI_API_TIMEOUT", 120)),
        use_responses_api=False,
    )


async def build_agent_from_config(
    config: dict,
    model: ChatOpenAI,
    *,
    allow_knowledge_search: bool = True,
    response_instructions: str = "",
    on_tool_used: Callable[[str, str], None] | None = None,
):
    """用已经校验过的快照创建 Agent，支持由外层流程统一负责知识库检索。"""
    tools, tool_labels = await _resolve_tools(config, allow_knowledge_search=allow_knowledge_search)
    prompt_parts = [config["system_prompt"] or ""]
    for skill in config["skills"]:
        if skill["status"] == "1" and skill["content"].strip():
            prompt_parts.append(f"## Skill：{skill['name']}\n{skill['content']}")
    prompt_parts.append(response_instructions)

    middleware = []
    if on_tool_used is not None:
        @wrap_tool_call
        async def record_tool_use(
            request: ToolCallRequest,
            handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        ) -> ToolMessage | Command:
            # 模型发出的未知工具名没有对应的执行对象。
            if request.tool is not None:
                name = request.tool.name
                on_tool_used(*tool_labels.get(name, (name, name)))
            return await handler(request)

        middleware.append(record_tool_use)

    return create_agent(
        model=model,
        tools=tools,
        system_prompt="\n\n".join(filter(None, prompt_parts)) or None,
        context_schema=AgentContext,
        middleware=middleware,
        checkpointer=False,  # 会话历史由外层图保存。
    )


async def _resolve_tools(
    config: dict, *, allow_knowledge_search: bool,
) -> tuple[list[BaseTool], dict[str, tuple[str, str]]]:
    enabled = [tool for tool in config["tools"] if tool["status"] == "1"]
    knowledge_search = None
    if allow_knowledge_search and config["kb_status"] == 1 and config["kb_id"]:
        knowledge_search = build_knowledge_search(config["tenant_id"], config["kb_id"])

    discovered: dict[str, dict[str, BaseTool]] = {}
    tools = {}
    tool_labels = {}
    for entry in enabled:
        is_knowledge_tool = (
            entry["tool_type"] == Tool.Type.INTERNAL and entry["function_name"] in _KNOWLEDGE_HANDLERS
        )
        if is_knowledge_tool and not allow_knowledge_search:
            continue

        name = _tool_model_name(entry["identifier"])
        if not name or len(name) > 64 or name in tools:
            raise AgentConfigError(f"工具标识无效或有冲突：{entry['identifier']}。")
        tool_labels[name] = (entry["identifier"], entry.get("name") or entry["identifier"])

        if entry["tool_type"] == Tool.Type.INTERNAL:
            handler = entry["function_name"]
            if is_knowledge_tool:
                if knowledge_search is None:
                    raise AgentConfigError(f"工具 {name} 需要启用已绑定的知识库。")
                tools[name] = knowledge_search.model_copy(update={"name": name})
                continue
            function = INTERNAL_TOOLS.get(handler)
            if function is None:
                raise AgentConfigError(f"内部工具 {name} 未注册后端实现。")
            tools[name] = StructuredTool.from_function(function, name=name)
        elif entry["tool_type"] == Tool.Type.MCP:
            tools[name] = await _resolve_mcp_tool(entry, name, discovered)
        else:
            raise AgentConfigError(f"工具 {name} 的类型不受支持。")

    explicit_search = any(
        entry["tool_type"] == Tool.Type.INTERNAL and entry["function_name"] in _KNOWLEDGE_HANDLERS
        for entry in enabled
    )
    if knowledge_search is not None and not explicit_search:
        if knowledge_search.name in tools:
            raise AgentConfigError(f"工具标识与知识库检索工具冲突：{knowledge_search.name}。")
        tools[knowledge_search.name] = knowledge_search
    return list(tools.values()), tool_labels


async def _resolve_mcp_tool(entry: dict, name: str, discovered: dict[str, dict[str, BaseTool]]) -> BaseTool:
    try:
        url = normalize_mcp_server_url(entry["mcp_server_url"] or "")
    except ValueError as exc:
        raise AgentConfigError(f"MCP 工具 {name} 的服务地址无效。") from exc

    # 同一地址只发现一次工具，并且只向模型暴露本 Agent 明确绑定的远端工具。
    if url not in discovered:
        client = MultiServerMCPClient({"server": {"transport": "streamable_http", "url": url}})
        try:
            remote_tools = await asyncio.wait_for(client.get_tools(), timeout=10)
        except Exception as exc:
            raise AgentConfigError(f"无法从 MCP 服务加载工具 {name}。") from exc
        discovered[url] = {tool.name: tool for tool in remote_tools}

    remote = discovered[url].get(entry["mcp_tool_name"])
    if remote is None:
        raise AgentConfigError(f"MCP 服务未提供已绑定的工具 {name}。")
    return remote.model_copy(update={"name": name})
