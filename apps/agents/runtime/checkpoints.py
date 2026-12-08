"""使用项目 MySQL 持久化 LangGraph 会话状态。"""

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import aiomysql
from django.db import connections
from langgraph.checkpoint.mysql.aio import AIOMySQLSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer


class AgentSessionBusyError(Exception):
    """同一会话的上一轮仍在执行。"""


class AgentMySQLSaver(AIOMySQLSaver):
    """在同一事务内写入 Checkpoint 和会话索引。"""

    @asynccontextmanager
    async def _cursor(self, *, pipeline: bool = False) -> AsyncIterator[aiomysql.DictCursor]:
        # Saver 默认会为每次管道写入开启并提交事务。这里仍沿用它的游标锁，由外层提交。
        async with super()._cursor(pipeline=False) as cursor:
            yield cursor


def agent_thread_id(tenant_id: str, user_id: str, agent_id: str, conversation_id: str) -> str:
    """按已验证的租户、用户、Agent 和会话生成固定长度的线程标识。"""
    scope = json.dumps(["agent-chat", tenant_id, user_id, agent_id, conversation_id], ensure_ascii=False)
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()


@asynccontextmanager
async def open_agent_checkpointer(thread_id: str) -> AsyncIterator[AgentMySQLSaver]:
    """每次调用使用当前事件循环的连接，关闭时由 MySQL 释放会话锁。"""
    db = connections["default"].settings_dict
    host = db["HOST"] or "localhost"
    socket = host if host.startswith("/") else None
    async with aiomysql.connect(
        host="localhost" if socket else host, unix_socket=socket, port=int(db["PORT"] or 3306),
        user=db["USER"], password=db["PASSWORD"], db=db["NAME"],
        charset=db["OPTIONS"].get("charset", "utf8mb4"), autocommit=True, connect_timeout=5,
    ) as connection:
        # 命名锁跨 Django worker 生效，避免并发轮次同时读取并覆盖同一份历史。
        lock_name = hashlib.sha256(f"{db['NAME']}:{thread_id}".encode("utf-8")).hexdigest()
        async with connection.cursor() as cursor:
            await cursor.execute("SELECT GET_LOCK(%s, 0)", (lock_name,))
            result = await cursor.fetchone()
            if result[0] != 1:
                raise AgentSessionBusyError("此会话正在回复，请稍后重试。")
        await connection.begin()
        try:
            yield AgentMySQLSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=()))
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
