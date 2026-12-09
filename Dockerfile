# ===========================================
# JLP Hedge Executor
# Delta Neutral Hedging for JLP Token
# ===========================================
#
# Build:
#   docker build -t ring07c/jlphedge:1.2.7 .
#
# Run (data/accounts.json: chain "evm", owned by UID 1000, mode 600):
#   docker run -d --name jlp-hedge \
#     -e LICENSE_KEY=JLP-XXXX-XXXX-XXXX-XXXX \
#     -e DOCKER_IMAGE=ring07c/jlphedge:1.2.7 \
#     -v $(pwd)/data:/app/data \
#     -v $(pwd)/logs:/app/logs \
#     ring07c/jlphedge:1.2.7

FROM python:3.11-slim AS builder

# 安装构建依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libffi-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 依赖装进独立 venv (不用 --user, 运行用户 hedge 的家目录不会被搜索)
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


# ===========================================
# Production Stage
# ===========================================
FROM python:3.11-slim

# pgrep 供 HEALTHCHECK 使用 (slim 镜像默认不带 procps)
RUN apt-get update && apt-get install -y --no-install-recommends procps \
    && rm -rf /var/lib/apt/lists/*

ARG APP_VERSION=dev
ARG GIT_COMMIT=unknown
ARG BUILD_DATE=unknown

# 标签
LABEL maintainer="JLP Hedge <support@jlp.finance>"
LABEL version="${APP_VERSION}"
LABEL org.opencontainers.image.version="${APP_VERSION}"
LABEL org.opencontainers.image.revision="${GIT_COMMIT}"
LABEL org.opencontainers.image.created="${BUILD_DATE}"
LABEL description="JLP Delta Neutral Hedge Executor"

# 设置环境变量
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_VERSION="${APP_VERSION}" \
    GIT_COMMIT="${GIT_COMMIT}" \
    # 实际镜像标签由部署时的 .env / compose 传入；生产默认不自动更新
    DOCKER_IMAGE="unknown" \
    AUTO_UPDATE="false" \
    # 默认配置
    LOG_LEVEL=INFO \
    TZ=Asia/Shanghai

# 创建非 root 用户
RUN useradd -m -u 1000 hedge

# 设置工作目录
WORKDIR /app

# 从 builder 复制已安装的依赖 venv
COPY --from=builder /opt/venv /opt/venv

# 复制应用代码（排除 .dockerignore 中的文件）
COPY --chown=hedge:hedge . .

# 创建运行时目录
RUN mkdir -p /app/config /app/data /app/logs && \
    chown -R hedge:hedge /app

# 切换到非 root 用户
USER hedge

# 健康检查 - 检查主进程是否在运行
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD pgrep -f "python main.py" > /dev/null || exit 1

# 暴露可能的监控端口（可选）
# EXPOSE 8080

# 默认命令
CMD ["python", "main.py"]
