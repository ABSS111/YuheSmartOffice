"""智能体配置管理接口。"""

from django.core.paginator import Paginator
from django.db.models import Q
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view
from rest_framework.request import Request
from rest_framework.response import Response

from __001__rag.models import Knowledgebase
from __001__rag.ops import request_tenant_id, request_user_id, require_role
from __001__rag.utils.ids import get_uuid
from __001__rag.utils.responses import error_response, success_response
from __001__rag.utils.time import format_datetime

from ..catalog.common import set_resource_status
from ..models import Agent, AgentTool
from .serializers import (
    AgentIdSerializer,
    AgentListItemSerializer,
    AgentListQuerySerializer,
    AgentSaveSerializer,
    AgentStatusSerializer,
)
from .services import AgentResourceUnavailable, delete_agent, save_agent


def _agent_bindings(agent_ids: list[str]) -> dict[str, dict]:
    """汇总智能体在中间表里的工具与 Skill 绑定。"""
    mapping = {
        agent_id: {"tool_ids": [], "tool_names": [], "skill_ids": [], "skill_names": []}
        for agent_id in agent_ids
    }
    if not agent_ids:
        return mapping
    rows = AgentTool.objects.filter(agent_id__in=agent_ids).select_related("tool", "skill")
    for row in rows:
        entry = mapping.get(row.agent_id)
        if entry is None:
            continue
        if row.tool_id:
            entry["tool_ids"].append(row.tool_id)
            entry["tool_names"].append(row.tool.name)
        if row.skill_id:
            entry["skill_ids"].append(row.skill_id)
            entry["skill_names"].append(row.skill.name)
    return mapping


def _agent_row(agent: Agent, bindings: dict, kb_names: dict) -> dict:
    """把智能体和它的绑定整理成列表展示字段。"""
    entry = bindings.get(agent.agent_id) or {"tool_ids": [], "tool_names": [], "skill_ids": [], "skill_names": []}
    return {
        "agent_id": agent.agent_id,
        "name": agent.name,
        "model_id": agent.model_id or "",
        "kb_id": agent.kb_id or "",
        "kb_name": kb_names.get(agent.kb_id or "", ""),
        "kb_status": int(agent.kb_status or 0),
        "tool_ids": entry["tool_ids"],
        "tool_names": entry["tool_names"],
        "skill_ids": entry["skill_ids"],
        "skill_names": entry["skill_names"],
        "status": agent.status,
        "create_date": format_datetime(agent.create_date),
        "update_date": format_datetime(agent.update_date),
    }


@extend_schema(tags=["agent"], summary="分页查询智能体", parameters=[AgentListQuerySerializer], responses={200: None})
@api_view(["GET"])
def agent_list(request: Request) -> Response:
    """读取当前租户的智能体列表，包含绑定工具、Skill 和关联知识库。"""
    denied = require_role(request, "viewer")
    if denied is not None:
        return denied

    query = AgentListQuerySerializer(data=request.query_params)
    if not query.is_valid():
        return error_response(str(query.errors))
    params = query.validated_data
    agents = Agent.objects.filter(tenant_id=request_tenant_id(request))
    if keywords := params["keywords"].strip():
        agents = agents.filter(Q(name__icontains=keywords) | Q(agent_id__icontains=keywords))
    if "status" in params:
        agents = agents.filter(status=params["status"])

    paginator = Paginator(agents.order_by("-create_date", "-agent_id"), params["page_size"])
    page = paginator.get_page(params["page"])
    rows = list(page.object_list)
    bindings = _agent_bindings([row.agent_id for row in rows])
    kb_ids = {row.kb_id for row in rows if row.kb_id}
    kb_names = dict(Knowledgebase.objects.filter(id__in=kb_ids).values_list("id", "name")) if kb_ids else {}
    items = AgentListItemSerializer(
        [_agent_row(row, bindings, kb_names) for row in rows], many=True,
    ).data
    return success_response({
        "agents": items,
        "total": paginator.count,
        "page": page.number,
        "page_size": paginator.per_page,
        "total_pages": paginator.num_pages,
    })


@extend_schema(tags=["agent"], summary="创建或修改智能体", request=AgentSaveSerializer, responses={200: None})
@api_view(["POST"])
def agent_save(request: Request) -> Response:
    """创建或修改智能体，并整体替换它的工具与 Skill 绑定。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = AgentSaveSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))
    params = serializer.validated_data
    tenant_id = request_tenant_id(request)
    agent_id = (params.get("id") or "").strip() or f"agt_{get_uuid()}"
    try:
        agent = save_agent(
            tenant_id=tenant_id, user_id=request_user_id(request), agent_id=agent_id,
            name=params["name"].strip(), model_id=(params.get("model_id") or "").strip(),
            system_prompt=params.get("system_prompt") or "", kb_id=params.get("kb_id"),
            kb_status=params.get("kb_status") or 0, tool_ids=params.get("tool_ids") or [],
            skill_ids=params.get("skill_ids") or [], status=params.get("status") or "1",
        )
    except AgentResourceUnavailable as exc:
        return error_response(str(exc), code=409)
    bindings = _agent_bindings([agent.agent_id])
    kb_names = {}
    if agent.kb_id:
        kb_names = dict(Knowledgebase.objects.filter(id=agent.kb_id).values_list("id", "name"))
    return success_response(AgentListItemSerializer(_agent_row(agent, bindings, kb_names)).data)


@extend_schema(tags=["agent"], summary="删除智能体", request=AgentIdSerializer, responses={200: None})
@api_view(["POST"])
def agent_delete(request: Request) -> Response:
    """删除当前租户的智能体及其绑定记录。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = AgentIdSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))
    agent_id = serializer.validated_data["agent_id"]
    try:
        delete_agent(tenant_id=request_tenant_id(request), user_id=request_user_id(request), agent_id=agent_id)
    except Agent.DoesNotExist:
        return error_response("智能体不存在。", code=404)
    return success_response(True)


@extend_schema(tags=["agent"], summary="启用或禁用智能体", request=AgentStatusSerializer, responses={200: None})
@api_view(["POST"])
def agent_set_status(request: Request) -> Response:
    """设置当前租户智能体的启用状态。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = AgentStatusSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))
    params = serializer.validated_data
    try:
        set_resource_status(
            Agent, tenant_id=request_tenant_id(request), user_id=request_user_id(request),
            resource_id=params["agent_id"], status=params["status"],
        )
    except Agent.DoesNotExist:
        return error_response("智能体不存在。", code=404)
    return success_response(True)
