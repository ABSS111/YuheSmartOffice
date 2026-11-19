"""工具目录管理接口。"""

from django.db.models import Q
from django.db.models.deletion import RestrictedError
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view
from rest_framework.request import Request
from rest_framework.response import Response

from __001__rag.models import Tenant
from __001__rag.ops import request_tenant_id, request_user_id, require_role
from __001__rag.utils.responses import error_response, success_response

from ...models import Tool
from ..common import ResourceBoundError, list_resources, set_resource_status
from .serializers import (
    McpToolCreateSerializer,
    ToolIdSerializer,
    ToolListItemSerializer,
    ToolListQuerySerializer,
    ToolStatusSerializer,
)
from .services import ToolRegistrationConflict, delete_tool, register_mcp_tool


@extend_schema(tags=["tool"], summary="分页查询工具", parameters=[ToolListQuerySerializer], responses={200: None})
@api_view(["GET"])
def tool_list(request: Request) -> Response:
    """读取当前租户的工具列表。"""
    denied = require_role(request, "viewer")
    if denied is not None:
        return denied

    query = ToolListQuerySerializer(data=request.query_params)
    if not query.is_valid():
        return error_response(str(query.errors))
    params = query.validated_data
    tools = Tool.objects.filter(tenant_id=request_tenant_id(request))
    if "tool_type" in params:
        tools = tools.filter(tool_type=params["tool_type"])
    keywords = params["keywords"]
    return list_resources(
        tools, params, ToolListItemSerializer, "tools",
        Q(name__icontains=keywords) | Q(identifier__icontains=keywords),
    )


@extend_schema(tags=["tool"], summary="登记 MCP 工具", request=McpToolCreateSerializer, responses={200: None})
@api_view(["POST"])
def tool_create(request: Request) -> Response:
    """登记当前租户的 MCP 工具，并将重复登记返回为业务冲突。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = McpToolCreateSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))

    try:
        tool = register_mcp_tool(
            tenant_id=request_tenant_id(request), user_id=request_user_id(request),
            **serializer.validated_data,
        )
    except Tenant.DoesNotExist:
        return error_response("当前租户不存在。", code=404)
    except ToolRegistrationConflict as exc:
        return error_response(str(exc), code=409)
    return success_response(ToolListItemSerializer(tool).data)


@extend_schema(tags=["tool"], summary="删除工具", request=ToolIdSerializer, responses={200: None})
@api_view(["POST"])
def tool_delete(request: Request) -> Response:
    """删除当前租户的工具，并记录操作审计。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = ToolIdSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))
    try:
        delete_tool(
            tenant_id=request_tenant_id(request), user_id=request_user_id(request),
            **serializer.validated_data,
        )
    except Tool.DoesNotExist:
        return error_response("工具不存在。", code=404)
    except (ResourceBoundError, RestrictedError):
        return error_response("该工具已被智能体绑定，请先解除绑定后再删除。", code=409)
    return success_response(True)


@extend_schema(tags=["tool"], summary="启用或禁用工具", request=ToolStatusSerializer, responses={200: None})
@api_view(["POST"])
def tool_set_status(request: Request) -> Response:
    """设置当前租户工具的启用状态。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = ToolStatusSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))
    params = serializer.validated_data
    try:
        set_resource_status(
            Tool, tenant_id=request_tenant_id(request), user_id=request_user_id(request),
            resource_id=params["tool_id"], status=params["status"],
        )
    except Tool.DoesNotExist:
        return error_response("工具不存在。", code=404)
    return success_response(True)
