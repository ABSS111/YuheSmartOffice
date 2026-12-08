"""智能体管理应用的 Django 配置。"""

from django.apps import AppConfig


class AgentsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.agents"
    verbose_name = "智能体管理"

    def ready(self):
        from .configuration.signals import connect_agent_cache_signals

        connect_agent_cache_signals()
