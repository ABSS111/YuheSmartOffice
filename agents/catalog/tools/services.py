"""MCP 工具登记、查重与工具删除。"""

from django.db import transaction

from __001__rag.models import Tenant
from __001__rag.ops import write_audit

from ...models import Tool
from ..common import ensure_resource_is_unbound
from .mcp import normalize_mcp_server_url


class ToolRegistrationConflict(Exception):
    """当前租户已经登记相同的标识或远端工具。"""


def register_mcp_tool(
    *, tenant_id: str, user_id: str, identifier: str, name: str, description: str,
    mcp_server_url: str, mcp_tool_name: str, input_schema: dict | None,
) -> Tool:
    """在租户范围内查重后登记 MCP 工具。"""
    with transaction.atomic():
        # 锁住已有的租户记录，即使工具列表为空，同一租户的并发登记也会依次查重。
        tenant = Tenant.objects.select_for_update().only("id").get(pk=tenant_id)
        tools = Tool.objects.filter(tenant_id=tenant.pk)
        if tools.filter(identifier__iexact=identifier).exists():
            raise ToolRegistrationConflict("当前租户已存在相同的工具标识。")

        registered_tools = tools.filter(tool_type=Tool.Type.MCP, mcp_tool_name=mcp_tool_name)
        for stored_url, stored_name in registered_tools.values_list("mcp_server_url", "mcp_tool_name"):
            # MySQL 字符串比较忽略大小写，远端工具名及 URL 路径仍按原样比较。
            if stored_name != mcp_tool_name or not stored_url:
                continue
            try:
                registered_url = normalize_mcp_server_url(stored_url.strip())
            except ValueError:
                continue
            if registered_url == mcp_server_url:
                raise ToolRegistrationConflict("当前租户已登记该 MCP 服务下的同名工具。")

        tool = tools.create(
            identifier=identifier, name=name, tool_type=Tool.Type.MCP, description=description,
            mcp_server_url=mcp_server_url, mcp_tool_name=mcp_tool_name, input_schema=input_schema,
            tenant_id=tenant.pk,
        )
        write_audit(
            tenant_id=tenant.pk, user_id=user_id, action="create", resource_type="tool",
            resource_id=str(tool.pk), detail={"name": name, "identifier": identifier},
        )
        return tool


def delete_tool(*, tenant_id: str, user_id: str, tool_id: int) -> None:
    """删除未被智能体绑定的工具，并记录审计。"""
    with transaction.atomic():
        tool = Tool.objects.select_for_update().only("name").get(tenant_id=tenant_id, tool_id=tool_id)
        ensure_resource_is_unbound(tool)
        tool.delete()
        write_audit(
            tenant_id=tenant_id, user_id=user_id, action="delete", resource_type="tool",
            resource_id=str(tool_id), detail={"name": tool.name},
        )
