"""智能体测试窗口使用的 Django 接口。"""

import asyncio

from asgiref.sync import async_to_sync
from django.db import DatabaseError
from drf_spectacular.utils import extend_schema
from loguru import logger
from openai import APITimeoutError, OpenAIError
from pymysql import MySQLError
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response

from __001__rag.llm.exceptions import LLMConfigError
from __001__rag.models import Tenant, UserRole
from __001__rag.ops import ROLE_LEVEL
from __001__rag.utils import error_response, success_response
from __001__rag.utils.ids import get_uuid
from __015__auth.views import read_token

from ..configuration.snapshots import AgentConfigError, AgentNotFoundError
from .checkpoints import AgentSessionBusyError
from .conversations import (
    AgentConversationKey, AgentConversationNotFoundError, delete_conversation, get_conversation, list_conversations,
)
from .serializers import AgentChatRequestSerializer, AgentConversationDetailSerializer, AgentConversationQuerySerializer
from .workflow import AgentAnswerConfigError, AgentChatError, run_agent_chat


def _chat_error(message: str, status: int) -> Response:
    response = error_response(message, code=status)
    response.status_code = status
    return response


def _agent_identity(request: Request) -> tuple[str, str] | None:
    # 对话和历史操作共用签名身份，忽略前端提交的 user_id 和 X-User-Id。
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    identity = read_token(token.strip()) if scheme.lower() == "bearer" else None
    if not isinstance(identity, dict) or not identity.get("tenant_id") or not identity.get("user_id"):
        return None
    return identity["tenant_id"], identity["user_id"]


def _agent_membership_error(tenant_id: str, user_id: str) -> Response | None:
    if tenant_id != "default" and not Tenant.objects.filter(id=tenant_id, status="1").exists():
        return _chat_error("租户不存在或已停用。", 403)
    if not UserRole.objects.filter(
        tenant_id=tenant_id, user_id=user_id, status="1", role__in=ROLE_LEVEL,
    ).exists():
        return _chat_error("当前用户无法访问该租户的智能体会话。", 403)
    return None


def _storage_error(tenant_id: str, agent_id: str, exc: Exception) -> Response:
    logger.error("智能体会话存储失败 tenant_id={} agent_id={} error={}", tenant_id, agent_id, type(exc).__name__)
    return _chat_error("智能体会话存储暂不可用，请稍后重试。", 503)


@extend_schema(tags=["agent"], summary="测试智能体对话", request=AgentChatRequestSerializer, responses={200: None})
@api_view(["POST"])
@parser_classes([JSONParser])
def agent_chat(request: Request, agent_id: str) -> Response:
    identity = _agent_identity(request)
    if identity is None:
        return _chat_error("请登录后再测试智能体。", 401)
    tenant_id, user_id = identity

    serializer = AgentChatRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return _chat_error("对话参数无效。请提供用户或助手的非空文本消息，最后一条须为用户提问。", 400)
    data = serializer.validated_data
    if data.get("tenant_id", tenant_id) != tenant_id:
        return _chat_error("请登录当前租户后再测试智能体。", 403)
    if len(agent_id) > 64:
        return _chat_error("智能体编号无效。", 400)

    conversation_id = data.get("conversation_id") or get_uuid()
    try:
        if error := _agent_membership_error(tenant_id, user_id):
            return error

        # 现有 Django/DRF 入口为同步视图，LangGraph 与 MCP 仍在同一个异步执行链上运行。
        result = async_to_sync(run_agent_chat)(tenant_id, user_id, agent_id, conversation_id, data["messages"])
    except (AgentNotFoundError, AgentConversationNotFoundError) as exc:
        return _chat_error(str(exc), 404)
    except AgentAnswerConfigError as exc:
        logger.warning(
            "智能体回答配置错误 tenant_id={} agent_id={} hits={} pages={}",
            tenant_id, agent_id, len(exc.evidence["references"]), len(exc.evidence["pages"]),
        )
        response = _chat_error(str(exc), 409)
        response.data["data"] = exc.evidence
        return response
    except (AgentConfigError, LLMConfigError) as exc:
        return _chat_error(str(exc), 409)
    except AgentSessionBusyError as exc:
        return _chat_error(str(exc), 409)
    except (MySQLError, DatabaseError) as exc:
        return _storage_error(tenant_id, agent_id, exc)
    except AgentChatError as exc:
        logger.warning("智能体测试模型输出无效 tenant_id={} agent_id={}", tenant_id, agent_id)
        return _chat_error(str(exc), 502)
    except (asyncio.TimeoutError, APITimeoutError):
        logger.warning("智能体测试超时 tenant_id={} agent_id={}", tenant_id, agent_id)
        return _chat_error("智能体测试处理超时，请重试。", 504)
    except OpenAIError as exc:
        logger.warning("智能体测试模型调用失败 tenant_id={} agent_id={} error={}", tenant_id, agent_id, type(exc).__name__)
        return _chat_error("调用智能体模型失败，请检查模型配置后重试。", 502)
    except Exception as exc:
        logger.error("智能体测试失败 tenant_id={} agent_id={} error={}", tenant_id, agent_id, type(exc).__name__)
        return _chat_error("智能体测试执行失败，请稍后重试。", 500)
    return success_response({**result, "conversation_id": conversation_id})


def _conversation_request(request: Request, agent_id: str, serializer_class) -> Response:
    identity = _agent_identity(request)
    if identity is None:
        return _chat_error("请登录后查看智能体会话。", 401)
    tenant_id, user_id = identity
    serializer = serializer_class(data=request.query_params)
    if len(agent_id) > 64 or not serializer.is_valid():
        return _chat_error("会话查询参数无效。", 400)
    data = serializer.validated_data
    if data.get("tenant_id", tenant_id) != tenant_id:
        return _chat_error("请登录当前租户后再访问智能体会话。", 403)
    try:
        if error := _agent_membership_error(tenant_id, user_id):
            return error
        if "conversation_id" not in data:
            return success_response(list_conversations(tenant_id, user_id, agent_id))
        key = AgentConversationKey(tenant_id, user_id, agent_id, data["conversation_id"])
        if request.method == "DELETE":
            async_to_sync(delete_conversation)(key)
            return success_response(True)
        return success_response(async_to_sync(get_conversation)(key))
    except AgentConversationNotFoundError as exc:
        return _chat_error(str(exc), 404)
    except AgentSessionBusyError as exc:
        return _chat_error(str(exc), 409)
    except (MySQLError, DatabaseError) as exc:
        return _storage_error(tenant_id, agent_id, exc)


@extend_schema(tags=["agent"], summary="查询智能体会话列表", parameters=[AgentConversationQuerySerializer])
@api_view(["GET"])
def agent_conversations(request: Request, agent_id: str) -> Response:
    return _conversation_request(request, agent_id, AgentConversationQuerySerializer)


@extend_schema(tags=["agent"], methods=["GET"], summary="读取智能体会话", parameters=[AgentConversationDetailSerializer])
@extend_schema(tags=["agent"], methods=["DELETE"], summary="删除智能体会话", parameters=[AgentConversationDetailSerializer])
@api_view(["GET", "DELETE"])
def agent_conversation(request: Request, agent_id: str) -> Response:
    return _conversation_request(request, agent_id, AgentConversationDetailSerializer)
