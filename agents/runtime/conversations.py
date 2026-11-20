"""查询智能体会话索引，并从 Checkpointer 读取或删除消息。"""

from dataclasses import dataclass
from datetime import timezone

from ..models import AgentConversation
from .checkpoints import AgentMySQLSaver, agent_thread_id, open_agent_checkpointer


class AgentConversationNotFoundError(LookupError):
    """当前会话不存在或已删除。"""

    def __init__(self):
        super().__init__("会话不存在或已删除。")


@dataclass(frozen=True)
class AgentConversationKey:
    tenant_id: str
    user_id: str
    agent_id: str
    conversation_id: str

    @property
    def thread_id(self) -> str:
        return agent_thread_id(self.tenant_id, self.user_id, self.agent_id, self.conversation_id)


def list_conversations(tenant_id: str, user_id: str, agent_id: str) -> list[dict]:
    rows = (
        AgentConversation.objects.filter(tenant_id=tenant_id, user_id=user_id, agent_id=agent_id, deleted=False)
        .order_by("-updated_at", "thread_id")
        .values("conversation_id", "name", "updated_at")
    )
    return [
        {**row, "updated_at": row["updated_at"].replace(tzinfo=timezone.utc).isoformat(timespec="seconds")}
        for row in rows
    ]


async def get_session_name(checkpointer: AgentMySQLSaver, thread_id: str) -> str | None:
    """读取标题，或者拒绝被删除的会话被旧页面继续写入。"""
    async with checkpointer.conn.cursor() as cursor:
        await cursor.execute("SELECT name, deleted FROM agent_conversation WHERE thread_id = %s", (thread_id,))
        row = await cursor.fetchone()
    if row is None:
        return None
    if row[1]:
        raise AgentConversationNotFoundError()
    return row[0]


async def save_session_index(checkpointer: AgentMySQLSaver, key: AgentConversationKey, name: str) -> None:
    async with checkpointer.conn.cursor() as cursor:
        await cursor.execute(
            """
            INSERT INTO agent_conversation
                (thread_id, tenant_id, user_id, agent_id, conversation_id, name, updated_at, deleted)
            VALUES (%s, %s, %s, %s, %s, %s, UTC_TIMESTAMP(6), 0)
            ON DUPLICATE KEY UPDATE updated_at = UTC_TIMESTAMP(6)
            """,
            (key.thread_id, key.tenant_id, key.user_id, key.agent_id, key.conversation_id, name),
        )


async def get_conversation(key: AgentConversationKey) -> dict:
    async with open_agent_checkpointer(key.thread_id) as checkpointer:
        name = await get_session_name(checkpointer, key.thread_id)
        if name is None:
            raise AgentConversationNotFoundError()
        checkpoint = await checkpointer.aget_tuple({"configurable": {"thread_id": key.thread_id}})
        if checkpoint is None:
            raise AgentConversationNotFoundError()
        return {
            "conversation_id": key.conversation_id,
            "name": name,
            "messages": checkpoint.checkpoint["channel_values"].get("messages", []),
        }


async def delete_conversation(key: AgentConversationKey) -> None:
    async with open_agent_checkpointer(key.thread_id) as checkpointer:
        if await get_session_name(checkpointer, key.thread_id) is None:
            raise AgentConversationNotFoundError()
        await checkpointer.adelete_thread(key.thread_id)
        # 保留删除标记，防止已载入该会话的其他页面用旧 ID 意外重建它。
        async with checkpointer.conn.cursor() as cursor:
            await cursor.execute(
                "UPDATE agent_conversation SET deleted = 1, name = '' WHERE thread_id = %s",
                (key.thread_id,),
            )
