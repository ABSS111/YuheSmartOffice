"""工具目录展示与 MCP 登记参数校验。"""

from rest_framework import serializers

from ...models import STATUS_CHOICES, Tool
from ..common import ResourceListQuerySerializer
from .mcp import normalize_mcp_server_url


class ToolListQuerySerializer(ResourceListQuerySerializer):
    """工具列表可按 tool_type 筛选。"""

    tool_type = serializers.ChoiceField(choices=Tool.Type.choices, required=False)


class ToolListItemSerializer(serializers.ModelSerializer):
    """只返回管理列表需要的工具字段。"""

    class Meta:
        model = Tool
        fields = ("tool_id", "name", "status", "tool_type")


class McpToolCreateSerializer(serializers.Serializer):
    """登记远端 MCP 工具所需的数据，工具类型由后端设置。"""

    identifier = serializers.RegexField(
        r"^[A-Za-z0-9][A-Za-z0-9_.-]*\Z", max_length=64,
        error_messages={"invalid": "工具标识须以字母或数字开头，可包含字母、数字、点、下划线或短横线。"},
    )
    name = serializers.CharField(max_length=128)
    description = serializers.CharField(max_length=1024, allow_blank=True, default="")
    mcp_server_url = serializers.CharField(max_length=512)
    mcp_tool_name = serializers.CharField(max_length=128)
    input_schema = serializers.DictField(allow_null=True, default=None)

    def validate_mcp_server_url(self, value: str) -> str:
        try:
            url = normalize_mcp_server_url(value)
        except ValueError as exc:
            raise serializers.ValidationError("请输入有效的 HTTP(S) 服务地址，地址不能包含登录凭证或片段。") from exc
        if len(url) > 512:
            raise serializers.ValidationError("MCP 服务地址不能超过 512 个字符。")
        return url


class ToolIdSerializer(serializers.Serializer):
    """删除工具时使用的主键。"""

    tool_id = serializers.IntegerField(min_value=1, max_value=2_147_483_647)


class ToolStatusSerializer(ToolIdSerializer):
    """启用或禁用工具的请求。"""

    status = serializers.ChoiceField(choices=STATUS_CHOICES)
