# =============================================================================
# 应用镜像：Python 3.10 + 项目依赖 + 应用代码（多阶段构建，无需单独基础镜像）
# NLTK 数据 + MacBERT 模型通过 Docker 卷挂载，不打包进镜像
#
# 构建命令：docker compose -f docker-compose-test.yml build
# =============================================================================

# ---- 阶段 1：构建 Python 依赖（构建工具不进最终镜像） ----
FROM ghcr.io/astral-sh/uv:0.11.17-python3.10-trixie-slim AS builder

# 替换 Debian 镜像源为清华（加速国内 apt 下载）
RUN sed -i 's|deb.debian.org|mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list.d/debian.sources

# 安装编译依赖（仅 builder 阶段需要）
RUN apt-get update && apt-get install -y --no-install-recommends --fix-missing \
        build-essential \
        gcc \
        g++ \
        pkg-config \
        libmariadb-dev-compat \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 同步 Python 依赖（pyproject.toml 已配置清华 PyPI + pytorch-cpu 索引）
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# ---- 阶段 2：运行时镜像 ----
FROM ghcr.io/astral-sh/uv:0.11.17-python3.10-trixie-slim

# 替换 Debian 镜像源为清华
RUN sed -i 's|deb.debian.org|mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list.d/debian.sources

# 安装运行时依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        libmariadb-dev-compat \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/code

# 从 builder 阶段复制 Python 虚拟环境
COPY --from=builder /app/.venv /app/.venv

# 环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

# ---- 复制项目代码 ----
COPY . ./

# 启动脚本
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 \
    CMD curl -sf http://localhost:9380/api/schema/ || exit 1

EXPOSE 9380

ENTRYPOINT ["/entrypoint.sh"]
CMD ["django"]
