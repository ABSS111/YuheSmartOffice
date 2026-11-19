"""Agent 及关联资源变更后，在数据库事务提交时清除配置缓存。"""

from functools import partial

from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save, pre_delete

from __001__rag.cache.manager import CacheManager

from ..models import Agent, AgentTool, Skill, Tool


def _invalidate_after_commit(agents, using):
    # 事务回滚时保留原缓存，提交后再让后续配置读取加载完整的关联关系。
    for tenant_id, agent_id in agents:
        transaction.on_commit(
            partial(CacheManager.invalidate_agent_config, tenant_id, agent_id), using=using,
        )


def _on_agent_changed(sender, instance, using, **kwargs):
    # 删除前读取可能延迟加载的租户字段，避免删除后再回查已经不存在的记录。
    _invalidate_after_commit([(instance.tenant_id, instance.agent_id)], using)


def _on_binding_changed(sender, instance, using, **kwargs):
    agents = Agent.objects.using(using).filter(agent_id=instance.agent_id).values_list("tenant_id", "agent_id")
    _invalidate_after_commit(agents, using)


def _on_resource_changed(sender, instance, using, **kwargs):
    field = "tool_id" if sender is Tool else "skill_id"
    agents = Agent.objects.using(using).filter(
        Q(**{field: instance.pk}) | Q(**{f"resource_bindings__{field}": instance.pk}),
    ).values_list("tenant_id", "agent_id").distinct()
    _invalidate_after_commit(agents, using)


def connect_agent_cache_signals() -> None:
    """注册普通保存和删除的缓存失效处理器，多次调用也只注册一次。"""
    handlers = (
        (Agent, _on_agent_changed),
        (AgentTool, _on_binding_changed),
        (Tool, _on_resource_changed),
        (Skill, _on_resource_changed),
    )
    for model, handler in handlers:
        for signal in (post_save, pre_delete):
            signal.connect(handler, sender=model)
