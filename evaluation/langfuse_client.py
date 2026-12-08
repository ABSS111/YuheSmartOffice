"""为独立评测任务初始化 Langfuse 客户端。"""

import os
from functools import cache
from pathlib import Path

import langfuse
from dotenv import dotenv_values
from langfuse import Langfuse


@cache
def get_langfuse_client() -> Langfuse:
    """在首次调用时初始化客户端，供同一进程内的评测任务复用。"""
    env_file = Path(__file__).resolve().parents[1] / ".env.local"
    file_values = dotenv_values(env_file)

    # 系统环境变量优先，同时避免把文件中的其他配置写入进程环境。
    values = {
        name: (os.environ.get(name, file_values.get(name)) or "").strip()
        for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise RuntimeError(
            f"Langfuse 缺少配置项 {', '.join(missing)}，请检查 .env.local 或系统环境变量。"
        )
    return Langfuse(
        public_key=values["LANGFUSE_PUBLIC_KEY"],
        secret_key=values["LANGFUSE_SECRET_KEY"],
        base_url=values["LANGFUSE_BASE_URL"],
    )
