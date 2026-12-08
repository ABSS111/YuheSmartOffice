from __future__ import annotations

from django.apps import AppConfig


class NerDictConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.ner_dict"
    label = "ner_dict"
