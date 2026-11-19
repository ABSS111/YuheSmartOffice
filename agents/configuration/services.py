"""智能体配置及其工具、Skill 绑定的写入操作。"""

from django.db import transaction

from __001__rag.models import Knowledgebase
from __001__rag.ops import write_audit

from ..models import Agent, AgentTool, Skill, Tool


class AgentResourceUnavailable(Exception):
    """智能体引用的工具、Skill 或知识库不可用。"""


def _resolve_agent_tools(tenant_id: str, tool_ids: list[int]) -> list[Tool]:
    """校验工具编号属于当前租户且全部存在。"""
    if not tool_ids:
        return []
    tools = list(Tool.objects.filter(tenant_id=tenant_id, tool_id__in=tool_ids).order_by("tool_id"))
    if len(tools) != len(set(tool_ids)):
        raise AgentResourceUnavailable("绑定的工具不存在或不属于当前租户。")
    return tools


def _resolve_agent_skills(tenant_id: str, skill_ids: list[int]) -> list[Skill]:
    """校验 Skill 编号属于当前租户且全部存在。"""
    if not skill_ids:
        return []
    skills = list(Skill.objects.filter(tenant_id=tenant_id, skill_id__in=skill_ids).order_by("skill_id"))
    if len(skills) != len(set(skill_ids)):
        raise AgentResourceUnavailable("绑定的 Skill 不存在或不属于当前租户。")
    return skills


def save_agent(
    *, tenant_id: str, user_id: str, agent_id: str, name: str, model_id: str = "",
    system_prompt: str = "", kb_id: str | None = None, kb_status: int = 0,
    tool_ids: list[int] | None = None, skill_ids: list[int] | None = None,
    status: str = "1",
) -> Agent:
    """创建或修改智能体，并整体替换它的工具与 Skill 绑定。"""
    tool_ids = tool_ids or []
    skill_ids = skill_ids or []
    with transaction.atomic():
        if kb_status == 1:
            if not kb_id:
                raise AgentResourceUnavailable("启用知识库检索时必须选择知识库。")
            if not Knowledgebase.objects.filter(id=kb_id, tenant_id=tenant_id, status="1").exists():
                raise AgentResourceUnavailable("知识库不存在或未启用。")
        tools = _resolve_agent_tools(tenant_id, tool_ids)
        skills = _resolve_agent_skills(tenant_id, skill_ids)

        agent, created = Agent.objects.select_for_update().get_or_create(
            agent_id=agent_id,
            defaults={"tenant_id": tenant_id, "name": name, "status": status},
        )
        agent.tenant_id = tenant_id
        agent.name = name
        agent.model_id = model_id or None
        agent.system_prompt = system_prompt or ""
        agent.kb_id = kb_id or None
        agent.kb_status = 1 if (kb_status == 1 and kb_id) else 0
        agent.status = status or agent.status
        # 默认工具和 Skill 取绑定列表的第一项，其余绑定写入中间表。
        agent.tool = tools[0] if tools else None
        agent.skill = skills[0] if skills else None
        agent.save()

        # 整体替换绑定关系，避免残留已解绑的工具或 Skill。
        AgentTool.objects.filter(agent=agent).delete()
        for tool in tools:
            AgentTool.objects.create(agent=agent, tool=tool)
        for skill in skills:
            AgentTool.objects.create(agent=agent, skill=skill)

        write_audit(
            tenant_id=tenant_id, user_id=user_id, action="create" if created else "save",
            resource_type="agent", resource_id=agent.agent_id,
            detail={"name": name, "tool_count": len(tools), "skill_count": len(skills), "kb_id": agent.kb_id},
        )
        return agent


def delete_agent(*, tenant_id: str, user_id: str, agent_id: str) -> None:
    """删除智能体及其绑定记录，并记录审计。"""
    with transaction.atomic():
        agent = Agent.objects.select_for_update().only("name").get(
            tenant_id=tenant_id, agent_id=agent_id,
        )
        # agent_tool 上的绑定随智能体级联删除。
        agent.delete()
        write_audit(
            tenant_id=tenant_id, user_id=user_id, action="delete", resource_type="agent",
            resource_id=agent_id, detail={"name": agent.name},
        )
