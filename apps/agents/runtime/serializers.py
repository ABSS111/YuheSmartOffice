"""智能体测试对话的请求格式。"""

from rest_framework import serializers


class AgentChatMessageSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=("user", "assistant"))
    content = serializers.JSONField()

    def validate_content(self, content) -> str:
        if not isinstance(content, str) or not content.strip():
            raise serializers.ValidationError("消息内容必须是非空文本。")
        if len(content) > 32768:
            raise serializers.ValidationError("单条消息不能超过 32768 个字符。")
        return content


class AgentChatRequestSerializer(serializers.Serializer):
    """接收会话编号和本轮消息，同时兼容回传完整历史的旧请求。"""
    tenant_id = serializers.CharField(max_length=64, required=False)
    conversation_id = serializers.CharField(max_length=64, required=False)
    messages = AgentChatMessageSerializer(many=True, allow_empty=False)

    def validate_messages(self, messages: list[dict]) -> list[dict]:
        if messages[-1]["role"] != "user":
            raise serializers.ValidationError("最后一条消息必须是用户提问。")
        return messages


class AgentConversationQuerySerializer(serializers.Serializer):
    tenant_id = serializers.CharField(max_length=64, required=False)


class AgentConversationDetailSerializer(AgentConversationQuerySerializer):
    conversation_id = serializers.CharField(max_length=64)
