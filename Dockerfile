# syntax=docker/dockerfile:1
#
# GaoClaw 运行镜像
#   - 多阶段构建：builder 装依赖，runtime 只带 venv + 配置
#   - 非 root（UID/GID = 10001，便于绑定挂载的卷对上权限）
#   - 默认只启动 HTTP API 服务（gaoclaw-api，来自 [api] extra）
#   - 状态全在本地文件：工作区 /workspace，全局账本 /home/gaoclaw
#   - 单实例：本地文件状态，不要水平扩容（见 docs/DEPLOY.md）
#
# 详细部署步骤见 docs/DEPLOY.md。

# ============================================================
# Stage 1 — builder：只负责把依赖装进一个干净的 venv
# ============================================================
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

# pyproject.toml 的 readme 字段指向 README.md，打包时必须一起 COPY。
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src/ ./src/

# 非 editable 安装（镜像里不需要开发时的源码热链接）。
# 装到独立 venv，运行时整目录复制过去，镜像里不留 setuptools 中间产物。
# 注意：缺 [api] extra 时 pip 只给 WARNING 不报错，镜像仍会构建成功；
#       docs/DEPLOY.md 的「故障排查」里写了怎么确认 extra 是否真的装上了。
RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --upgrade pip \
    && /opt/venv/bin/pip install ".[api]"

# ============================================================
# Stage 2 — runtime：只带 venv、配置和一个普通用户
# ============================================================
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:$PATH" \
    HOME=/home/gaoclaw \
    GAOCLAW_MODELS_FILE=/app/models.yaml \
    GAOCLAW_WORKSPACE=/workspace

# 固定 UID/GID：宿主机的 ./data 目录用 chown -R 10001:10001 就能对上。
RUN groupadd --gid 10001 gaoclaw \
    && useradd --uid 10001 --gid 10001 --create-home \
       --home-dir /home/gaoclaw --shell /bin/bash gaoclaw

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

# models.yaml 不是 package data，普通安装不会进 site-packages，
# 所以显式放到 /app/models.yaml，并由 GAOCLAW_MODELS_FILE 指过去
# （model_catalog.resolve_config_path() 的优先级：环境变量 > 项目根 > cwd）。
COPY models.yaml ./models.yaml

# 预建状态目录并交给 10001，避免命名卷首次创建时属主是 root。
RUN mkdir -p /workspace /home/gaoclaw/.gaoclaw \
    && chown -R 10001:10001 /workspace /home/gaoclaw /app

USER 10001:10001

EXPOSE 8000

# 只用标准库打健康检查，不额外装 curl/wget。
# 非 200 或连不上时 python 以非零码退出，即 unhealthy。
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"]

# 不设 ENTRYPOINT，只给 CMD：方便 `docker run <image> gaoclaw-usage --help`
# 这类一次性调试命令直接覆盖，也方便 compose 改启动命令。
CMD ["gaoclaw-api"]
