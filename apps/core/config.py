"""为独立评测脚本读取 DashScope 配置。"""

import os
from pathlib import Path

from dotenv import dotenv_values


class Config:
    def __init__(self) -> None:
        project_root = Path(__file__).resolve().parents[2]
        environment = os.environ.get("DJANGO_ENV", "local")

        # 复用项目的环境文件，允许系统环境变量覆盖文件配置。
        values = {
            **dotenv_values(project_root / ".env"),
            **dotenv_values(project_root / f".env.{environment}"),
            **os.environ,
        }

        self.LLM_MODEL = (
            values.get("LLM_MODEL") or values.get("DASHSCOPE_CHAT_MODEL") or "qwen-plus"
        )
        self.DASHSCOPE_API_KEY = values.get("DASHSCOPE_API_KEY") or ""
        self.DASHSCOPE_BASE_URL = (
            values.get("DASHSCOPE_BASE_URL") or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        )
