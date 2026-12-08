"""智能体配置管理接口的路由。"""

from django.urls import path

from .catalog.skills.views import skill_create, skill_delete, skill_list, skill_set_status
from .catalog.tools.views import tool_create, tool_delete, tool_list, tool_set_status
from .configuration.views import agent_delete, agent_list, agent_save, agent_set_status


urlpatterns = [
    path("agents/list", agent_list, name="agent-list"),
    path("agents/save", agent_save, name="agent-save"),
    path("agents/rm", agent_delete, name="agent-delete"),
    path("agents/set_status", agent_set_status, name="agent-set-status"),
    path("tools/create", tool_create, name="agent-tool-create"),
    path("tools/list", tool_list, name="agent-tool-list"),
    path("tools/rm", tool_delete, name="agent-tool-delete"),
    path("tools/set_status", tool_set_status, name="agent-tool-set-status"),
    path("skills/create", skill_create, name="agent-skill-create"),
    path("skills/list", skill_list, name="agent-skill-list"),
    path("skills/rm", skill_delete, name="agent-skill-delete"),
    path("skills/set_status", skill_set_status, name="agent-skill-set-status"),
]
