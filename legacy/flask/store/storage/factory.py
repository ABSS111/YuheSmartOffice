from __future__ import annotations

from common.path import UPLOAD_DIR
from store.storage.local import LocalObjectStorage
from store.storage.minio_store import DualObjectStorage

storage = DualObjectStorage(UPLOAD_DIR)


def get_storage() -> LocalObjectStorage:
    return storage
