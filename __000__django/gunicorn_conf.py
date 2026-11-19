"""Warm visual indexes in each request worker after Gunicorn forks."""


def post_worker_init(worker):
    from django.conf import settings

    enabled = settings.VISION_PREWARM_ON_STARTUP
    # Each worker holds its own GPU copy. Require explicit opt-in for multiple workers.
    if enabled is True or (enabled is None and worker.cfg.workers == 1):
        from __010__colpali.index.vision_index import prewarm_vision_indexes

        prewarm_vision_indexes()
