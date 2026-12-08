"""智能体配置的输入校验与列表响应字段。"""

from rest_framework import serializers

from ..catalog.common import ResourceListQuerySerializer
from ..models import STATUS_CHOICES


class AgentListQuerySerializer(ResourceListQuerySerializer):
    """智能体列表的检索条件。"""


class AgentListItemSerializer(serializers.Serializer):
    """智能体列表的展示字段。"""

    agent_id = serializers.CharField()
    name = serializers.CharField()
    model_id = serializers.CharField(allow_blank=True)
    kb_id = serializers.CharField(allow_blank=True)
    kb_name = serializers.CharField(allow_blank=True)
    kb_status = serializers.IntegerField()
    tool_ids = serializers.ListField(child=serializers.IntegerField())
    tool_names = serializers.ListField(child=serializers.CharField())
    skill_ids = serializers.ListField(child=serializers.IntegerField())
    skill_names = serializers.ListField(child=serializers.CharField())
    status = serializers.CharField()
    create_date = serializers.CharField(allow_blank=True)
    update_date = serializers.CharField(allow_blank=True)


class AgentSaveSerializer(serializers.Serializer):
    """创建或修改智能体的请求。"""

    id = serializers.CharField(max_length=64, required=False, allow_blank=True)
    name = serializers.CharField(max_length=128)
    model_id = serializers.CharField(max_length=64, required=False, allow_blank=True)
    system_prompt = serializers.CharField(max_length=8192, required=False, allow_blank=True)
    kb_id = serializers.CharField(max_length=64, required=False, allow_blank=True)
    kb_status = serializers.IntegerField(required=False, default=0, min_value=0, max_value=1)
    tool_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=2_147_483_647), required=False,
    )
    skill_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=2_147_483_647), required=False,
    )
    status = serializers.ChoiceField(choices=STATUS_CHOICES, required=False)

    def validate(self, attrs):
        """启用知识库检索时必须给出知识库编号。"""
        kb_id = (attrs.get("kb_id") or "").strip()
        kb_status = attrs.get("kb_status") or 0
        if kb_status == 1 and not kb_id:
            raise serializers.ValidationError({"kb_id": "启用知识库检索时必须选择知识库。"})
        attrs["kb_id"] = kb_id or None
        attrs["tool_ids"] = list(dict.fromkeys(attrs.get("tool_ids") or []))
        attrs["skill_ids"] = list(dict.fromkeys(attrs.get("skill_ids") or []))
        return attrs


class AgentIdSerializer(serializers.Serializer):
    """定位智能体的编号。"""

    agent_id = serializers.CharField(max_length=64)


class AgentStatusSerializer(AgentIdSerializer):
    """启用或禁用智能体的请求。"""

    status = serializers.ChoiceField(choices=STATUS_CHOICES)
