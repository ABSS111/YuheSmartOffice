"""映射现有 MySQL 的 agent、tool、skill 和 agent_tool 表。"""

from django.db import models

from __001__rag.models import TimestampField


STATUS_CHOICES = (("0", "停用"), ("1", "启用"))


class Tool(models.Model):
    """内部函数和 MCP 工具的注册信息。"""

    class Type(models.IntegerChoices):
        INTERNAL = 0, "内部工具"
        MCP = 1, "MCP 工具"

    tool_id = models.AutoField(primary_key=True, verbose_name="工具 ID")
    tenant_id = models.CharField(max_length=64, verbose_name="租户 ID")
    identifier = models.CharField(max_length=64, verbose_name="工具标识")
    name = models.CharField(max_length=128, verbose_name="工具名称")
    tool_type = models.PositiveSmallIntegerField(choices=Type.choices, verbose_name="工具类型")
    description = models.CharField(max_length=1024, blank=True, default="", verbose_name="工具说明")
    function_name = models.CharField(max_length=128, null=True, blank=True, verbose_name="内部工具函数名")
    mcp_server_url = models.CharField(max_length=512, null=True, blank=True, verbose_name="MCP 服务地址")
    mcp_tool_name = models.CharField(max_length=128, null=True, blank=True, verbose_name="MCP 远端工具名称")
    input_schema = models.JSONField(null=True, blank=True, verbose_name="工具入参 JSON Schema")
    status = models.CharField(max_length=1, choices=STATUS_CHOICES, default="1", verbose_name="工具状态")
    create_date = TimestampField(auto_create=True, editable=False, verbose_name="创建时间")
    update_date = TimestampField(auto_update=True, editable=False, verbose_name="更新时间")

    class Meta:
        db_table = "tool"
        managed = False
        verbose_name = "工具"
        constraints = [
            models.UniqueConstraint(fields=["tenant_id", "identifier"], name="uk_tool_tenant_identifier"),
            models.CheckConstraint(
                condition=(
                    models.Q(tool_type=0, function_name__isnull=False)
                    | models.Q(tool_type=1, mcp_server_url__isnull=False, mcp_tool_name__isnull=False)
                ),
                name="chk_tool_type_config",
            ),
        ]


class Skill(models.Model):
    """Skill 的 Markdown 指令、版本和文件包引用。"""

    skill_id = models.AutoField(primary_key=True, verbose_name="Skill ID")
    tenant_id = models.CharField(max_length=64, verbose_name="租户 ID")
    name = models.CharField(max_length=128, verbose_name="Skill 名称")
    description = models.CharField(max_length=1024, blank=True, default="", verbose_name="Skill 说明")
    version = models.CharField(max_length=64, default="1.0.0", verbose_name="版本")
    content = models.TextField(verbose_name="Markdown 指令内容")
    package_ref = models.CharField(max_length=512, null=True, blank=True, verbose_name="文件包引用")
    status = models.CharField(max_length=1, choices=STATUS_CHOICES, default="1", verbose_name="Skill 状态")
    create_date = TimestampField(auto_create=True, editable=False, verbose_name="创建时间")
    update_date = TimestampField(auto_update=True, editable=False, verbose_name="更新时间")

    class Meta:
        db_table = "skill"
        managed = False
        verbose_name = "Skill"
        indexes = [models.Index(fields=["tenant_id", "status"], name="idx_skill_tenant_status")]


class Agent(models.Model):
    """智能体的模型、提示词、知识库和默认资源配置。"""

    class KnowledgeStatus(models.IntegerChoices):
        DISABLED = 0, "停用"
        ENABLED = 1, "启用"

    # 现有表使用字符串主键。创建智能体时由调用方提供编号。
    agent_id = models.CharField(max_length=64, primary_key=True, verbose_name="智能体编号")
    tenant_id = models.CharField(max_length=64, verbose_name="租户 ID")
    name = models.CharField(max_length=128, verbose_name="智能体名称")
    model_id = models.CharField(max_length=64, null=True, blank=True, verbose_name="对话模型 ID")
    system_prompt = models.TextField(blank=True, default="", verbose_name="系统提示词")
    tool = models.ForeignKey(
        Tool, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="default_for_agents", verbose_name="默认工具",
    )
    skill = models.ForeignKey(
        Skill, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="default_for_agents", verbose_name="默认 Skill",
    )
    kb_id = models.CharField(max_length=64, null=True, blank=True, verbose_name="关联知识库 ID")
    kb_status = models.PositiveSmallIntegerField(
        choices=KnowledgeStatus.choices, default=KnowledgeStatus.DISABLED, verbose_name="知识库检索状态",
    )
    status = models.CharField(max_length=1, choices=STATUS_CHOICES, default="1", verbose_name="智能体状态")
    create_date = TimestampField(auto_create=True, editable=False, verbose_name="创建时间")
    update_date = TimestampField(auto_update=True, editable=False, verbose_name="更新时间")

    class Meta:
        db_table = "agent"
        managed = False
        verbose_name = "智能体"
        indexes = [models.Index(fields=["tenant_id", "status"], name="idx_agent_tenant_status")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kb_status__in=(0, 1)) & (models.Q(kb_status=0) | models.Q(kb_id__isnull=False)),
                name="chk_agent_kb_binding",
            ),
        ]


class AgentTool(models.Model):
    """一条绑定关联一个工具或一个 Skill。"""

    id = models.BigAutoField(primary_key=True, verbose_name="绑定记录 ID")
    agent = models.ForeignKey(
        Agent, on_delete=models.CASCADE, related_name="resource_bindings", verbose_name="智能体",
    )
    tool = models.ForeignKey(
        Tool, on_delete=models.RESTRICT, null=True, blank=True,
        related_name="agent_bindings", verbose_name="关联工具",
    )
    skill = models.ForeignKey(
        Skill, on_delete=models.RESTRICT, null=True, blank=True,
        related_name="agent_bindings", verbose_name="关联 Skill",
    )
    create_date = TimestampField(auto_create=True, editable=False, verbose_name="绑定时间")

    class Meta:
        db_table = "agent_tool"
        managed = False
        verbose_name = "智能体资源绑定"
        constraints = [
            models.UniqueConstraint(fields=["agent", "tool"], name="uk_agent_tool"),
            models.UniqueConstraint(fields=["agent", "skill"], name="uk_agent_skill"),
            models.CheckConstraint(
                condition=(
                    models.Q(tool__isnull=False, skill__isnull=True)
                    | models.Q(tool__isnull=True, skill__isnull=False)
                ),
                name="chk_agent_tool_target",
            ),
        ]


class AgentConversation(models.Model):
    """智能体会话的归属与列表信息，消息由 Checkpointer 保存。"""

    thread_id = models.CharField(primary_key=True, max_length=64)
    tenant_id = models.CharField(max_length=64, db_collation="utf8mb4_bin")
    user_id = models.CharField(max_length=255, db_collation="utf8mb4_bin")
    agent_id = models.CharField(max_length=64, db_collation="utf8mb4_bin")
    conversation_id = models.CharField(max_length=64)
    name = models.CharField(max_length=80)
    updated_at = models.DateTimeField()
    deleted = models.BooleanField(default=False)

    class Meta:
        db_table = "agent_conversation"
        indexes = [
            models.Index(
                fields=["tenant_id", "user_id", "agent_id", "deleted", "-updated_at"],
                name="idx_agent_conv_scope",
            ),
        ]
