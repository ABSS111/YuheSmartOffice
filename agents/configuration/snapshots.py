"""读取可用于组装智能体的配置快照，支持 Redis 缓存和数据库回源。"""

from django.db.models import Prefetch
from django.forms.models import model_to_dict
from loguru import logger

from __001__rag.cache.manager import CacheManager

from ..models import Agent, AgentTool


_TOOL_FIELDS = (
    "tool_id", "identifier", "name", "tool_type", "description", "function_name",
    "mcp_server_url", "mcp_tool_name", "input_schema", "status",
)
_SKILL_FIELDS = ("skill_id", "name", "description", "version", "content", "package_ref", "status")


class AgentConfigError(ValueError):
    """智能体配置不存在或包含不合法的资源关联。"""


class AgentNotFoundError(AgentConfigError):
    """当前租户中没有该智能体。"""


def _agent_config_queryset():
    """批量读取默认资源和中间表绑定，避免逐个工具、Skill 查询。"""
    bindings = AgentTool.objects.select_related("tool", "skill").order_by("id")
    return Agent.objects.select_related("tool", "skill").prefetch_related(
        Prefetch("resource_bindings", queryset=bindings),
    )


def _config_from_agent(agent: Agent) -> dict:
    tools = {agent.tool_id: agent.tool} if agent.tool_id else {}
    skills = {agent.skill_id: agent.skill} if agent.skill_id else {}
    for binding in agent.resource_bindings.all():
        if binding.tool_id:
            tools[binding.tool_id] = binding.tool
        if binding.skill_id:
            skills[binding.skill_id] = binding.skill

    # 兼容只有默认外键的旧记录，默认项与中间表的同一资源合并为一项。
    for resource in (*tools.values(), *skills.values()):
        if resource.tenant_id != agent.tenant_id:
            raise AgentConfigError("智能体绑定的资源不属于当前租户。")

    config = model_to_dict(agent, exclude=("tool", "skill"))
    config.update({
        "tool_id": agent.tool_id,
        "skill_id": agent.skill_id,
        "tools": [model_to_dict(tool, fields=_TOOL_FIELDS) for tool in tools.values()],
        "skills": [model_to_dict(skill, fields=_SKILL_FIELDS) for skill in skills.values()],
    })
    return config


def iter_agent_configs():
    """启动时遍历全部 Agent 配置，保留启停状态供后续执行层判断。"""
    for agent in _agent_config_queryset().order_by("agent_id").iterator(chunk_size=100):
        try:
            yield _config_from_agent(agent)
        except AgentConfigError:
            logger.exception("跳过无效的 Agent 配置 tenant_id={} agent_id={}", agent.tenant_id, agent.agent_id)


def resolve_agent_config(tenant_id: str, agent_id: str) -> dict:
    """优先读取缓存，缓存过期或不可用时从 MySQL 加载并回填。"""
    if not tenant_id or not agent_id:
        raise AgentConfigError("tenant_id 和 agent_id 不能为空。")
    cached = CacheManager.get_agent_config(tenant_id, agent_id)
    if cached is not None:
        return cached

    agent = _agent_config_queryset().filter(tenant_id=tenant_id, agent_id=agent_id).first()
    if agent is None:
        raise AgentNotFoundError("智能体配置不存在。")
    config = _config_from_agent(agent)
    CacheManager.set_agent_config(tenant_id, agent_id, config)
    return config


def resolve_enabled_agent_config(tenant_id: str, agent_id: str) -> dict:
    """执行前统一校验智能体状态。"""
    config = resolve_agent_config(tenant_id, agent_id)
    if config["status"] != "1":
        raise AgentConfigError("智能体已停用。")
    return config
