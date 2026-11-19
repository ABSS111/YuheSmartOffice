"""Agent、Skill 与工具目录共享的管理操作。"""

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from rest_framework import serializers
from rest_framework.response import Response

from __001__rag.ops import write_audit
from __001__rag.utils.responses import success_response

from ..models import STATUS_CHOICES, Agent, Skill, Tool


class ResourceListQuerySerializer(serializers.Serializer):
    """校验工具和 Skill 列表共用的分页和筛选条件。"""

    page = serializers.IntegerField(default=1, min_value=1)
    page_size = serializers.IntegerField(default=10, min_value=1, max_value=100)
    keywords = serializers.CharField(default="", allow_blank=True, max_length=80)
    status = serializers.ChoiceField(choices=STATUS_CHOICES, required=False)


class ResourceBoundError(Exception):
    """工具或 Skill 仍被智能体绑定。"""


def list_resources(queryset, params, item_serializer, list_key: str, search_fields: Q) -> Response:
    """应用工具和 Skill 共用的搜索、状态筛选和分页规则。"""
    if keywords := params["keywords"]:
        if keywords.isascii() and keywords.isdecimal():
            search_fields |= Q(pk=int(keywords))
        queryset = queryset.filter(search_fields)
    if "status" in params:
        queryset = queryset.filter(status=params["status"])

    rows = queryset.only(*item_serializer.Meta.fields).order_by("-pk")
    paginator = Paginator(rows, params["page_size"])
    page = paginator.get_page(params["page"])
    return success_response({
        list_key: item_serializer(page.object_list, many=True).data,
        "total": paginator.count,
        "page": page.number,
        "page_size": paginator.per_page,
        "total_pages": paginator.num_pages,
    })


def set_resource_status(
    model: type[Skill] | type[Tool] | type[Agent],
    *, tenant_id: str, user_id: str, resource_id: int | str, status: str,
) -> None:
    """锁定资源后更新其状态，重复提交同一状态时只写一次审计。"""
    with transaction.atomic():
        resource = model.objects.select_for_update().only("status").get(
            tenant_id=tenant_id, pk=resource_id,
        )
        if resource.status == status:
            return

        previous_status = resource.status
        resource.status = status
        resource.save(update_fields=["status", "update_date"])
        write_audit(
            tenant_id=tenant_id, user_id=user_id, action="set_status", resource_type=model._meta.model_name,
            resource_id=str(resource_id), detail={"previous_status": previous_status, "status": status},
        )


def ensure_resource_is_unbound(resource: Skill | Tool) -> None:
    """检查默认资源和中间表绑定，调用方须在同一个事务内锁定资源。"""
    if resource.default_for_agents.exists() or resource.agent_bindings.exists():
        raise ResourceBoundError
