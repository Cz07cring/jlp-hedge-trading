"""Executor build/version metadata."""

from __future__ import annotations

import os


APP_VERSION = os.getenv("APP_VERSION", "dev")
GIT_COMMIT = os.getenv("GIT_COMMIT", "unknown")
# 未设置时报告 unknown，避免把未知镜像误报为 latest
DOCKER_IMAGE = os.getenv("DOCKER_IMAGE", "unknown")
# 生产默认关闭自动更新（固定版本镜像）
AUTO_UPDATE = os.getenv("AUTO_UPDATE", "false").lower() == "true"


def get_version_info() -> dict[str, str | bool]:
    """Return metadata sent to the SaaS API and printed at startup."""
    return {
        "version": APP_VERSION,
        "commit": GIT_COMMIT,
        "docker_image": DOCKER_IMAGE,
        "auto_update": AUTO_UPDATE,
    }
