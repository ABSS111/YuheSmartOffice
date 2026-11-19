"""Skill 目录管理接口。"""

from django.db.models import Q
from django.db.models.deletion import RestrictedError
from drf_spectacular.utils import extend_schema
from loguru import logger
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from __001__rag.models import Tenant
from __001__rag.ops import request_tenant_id, request_user_id, require_role
from __001__rag.utils.responses import error_response, success_response

from ...models import Skill
from ..common import ResourceBoundError, ResourceListQuerySerializer, list_resources, set_resource_status
from .serializers import SkillCreateSerializer, SkillDeleteSerializer, SkillListItemSerializer, SkillStatusSerializer
from .services import SkillDeleteConflict, SkillPackageDeleteError, SkillPackageUploadError, create_skill, delete_skill


@extend_schema(tags=["skill"], summary="分页查询 Skill", parameters=[ResourceListQuerySerializer], responses={200: None})
@api_view(["GET"])
def skill_list(request: Request) -> Response:
    """读取当前租户的 Skill 并按主键倒序分页。"""
    denied = require_role(request, "viewer")
    if denied is not None:
        return denied

    query = ResourceListQuerySerializer(data=request.query_params)
    if not query.is_valid():
        return error_response(str(query.errors))
    params = query.validated_data
    skills = Skill.objects.filter(tenant_id=request_tenant_id(request))
    keywords = params["keywords"]
    return list_resources(
        skills, params, SkillListItemSerializer, "skills",
        Q(name__icontains=keywords) | Q(description__icontains=keywords),
    )


@extend_schema(tags=["skill"], summary="新增 Skill 及其文件包", request=SkillCreateSerializer, responses={200: None})
@api_view(["POST"])
@parser_classes([MultiPartParser, FormParser])
def skill_create(request: Request) -> Response:
    """接收 Markdown 或文件夹，将基本信息和文件包分别持久化。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = SkillCreateSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))
    tenant_id = request_tenant_id(request)
    try:
        skill = create_skill(
            tenant_id=tenant_id, user_id=request_user_id(request), **serializer.validated_data,
        )
    except Tenant.DoesNotExist:
        return error_response("当前租户不存在。", code=404)
    except SkillPackageUploadError as exc:
        logger.exception("上传 Skill 文件包失败 tenant_id={}", tenant_id)
        return error_response(str(exc), code=503)
    return success_response({**SkillListItemSerializer(skill).data, "package_ref": skill.package_ref})


@extend_schema(tags=["skill"], summary="删除 Skill 及其文件包", request=SkillDeleteSerializer, responses={200: None})
@api_view(["POST"])
def skill_delete(request: Request) -> Response:
    """删除当前租户的 Skill，并记录操作审计。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = SkillDeleteSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))

    skill_id = serializer.validated_data["skill_id"]
    tenant_id = request_tenant_id(request)
    try:
        delete_skill(tenant_id=tenant_id, user_id=request_user_id(request), skill_id=skill_id)
    except Skill.DoesNotExist:
        return error_response("Skill 不存在。", code=404)
    except SkillDeleteConflict as exc:
        return error_response(str(exc), code=409)
    except (ResourceBoundError, RestrictedError):
        return error_response("该 Skill 已被智能体绑定，请先解除绑定后再删除。", code=409)
    except SkillPackageDeleteError as exc:
        logger.exception("删除 Skill 文件包失败 tenant_id={} skill_id={}", tenant_id, skill_id)
        return error_response(str(exc), code=503)
    return success_response(True)


@extend_schema(tags=["skill"], summary="启用或禁用 Skill", request=SkillStatusSerializer, responses={200: None})
@api_view(["POST"])
def skill_set_status(request: Request) -> Response:
    """设置当前租户 Skill 的启用状态。"""
    denied = require_role(request, "admin")
    if denied is not None:
        return denied

    serializer = SkillStatusSerializer(data=request.data)
    if not serializer.is_valid():
        return error_response(str(serializer.errors))

    params = serializer.validated_data
    try:
        set_resource_status(
            Skill, tenant_id=request_tenant_id(request), user_id=request_user_id(request),
            resource_id=params["skill_id"], status=params["status"],
        )
    except Skill.DoesNotExist:
        return error_response("Skill 不存在。", code=404)
    return success_response(True)
