"""项目 URL 配置。"""

from __future__ import annotations

from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path
from django.views.generic import TemplateView
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from django.views.static import serve as static_serve

from apps.colpali.paths import PAGE_IMAGE_DIR
from apps.agents.runtime.views import agent_chat, agent_conversation, agent_conversations


def _serve_page_images(request, filename: str):
    return static_serve(request, filename, document_root=PAGE_IMAGE_DIR)


urlpatterns = [
    path("", TemplateView.as_view(template_name="index.html"), name="frontend"),
    path("v1/auth/", include("apps.auth.urls")),
    path("v1/kb/", include("apps.kb.urls")),
    path("v1/agents/", include("apps.agents.urls")),
    path("v1/internal/agents/<str:agent_id>/chat", agent_chat, name="agent-test-chat"),
    path("v1/internal/agents/<str:agent_id>/conversations", agent_conversations, name="agent-conversations"),
    path("v1/internal/agents/<str:agent_id>/conversations/detail", agent_conversation, name="agent-conversation"),
    path("v1/document/", include("apps.document.urls")),
    path("v1/chunk/", include("apps.chunker.urls.document")),
    path("v1/custom_chunk/", include("apps.chunker.urls.custom")),
    path("v1/assistant/", include("apps.rag_conf.urls.assistant")),
    path("v1/prompt/", include("apps.rag_conf.urls.prompt")),
    path("v1/retrieval/", include("apps.rag_conf.urls.retrieval")),
    path("v1/conversation/", include("apps.conversation.urls")),
    path("v1/llm/", include("apps.llm.urls")),
    path("v1/tenant/", include("apps.tenant.urls")),
    path("v1/ops/", include("apps.ops.urls")),
    path("v1/evaluation/", include("apps.evaluation.urls")),
    path("v1/intention_type/", include("apps.intention_type.urls")),
    path("v1/ner_dict/", include("apps.ner_dict.urls")),
    path("v1/document-method/", include("apps.rag_conf.urls.document_method")),
    path("v1/support-files/", include("apps.rag_conf.urls.support_file")),
    path("media/pages/<path:filename>", _serve_page_images, name="page_image"),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
