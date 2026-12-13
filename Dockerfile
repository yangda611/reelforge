# Codex runtime pin — the single source of truth for every image that ships the
# credential-safe Codex App Server. The fork includes per-turn credential
# redaction and Responses authentication; the old 0.149 patch is historical.
# Pin the fork commit, upstream version and multi-arch index together.
# This published index provides native linux/amd64 and linux/arm64 binaries.
ARG CODEX_REF="27f7ff4d5c458953a9a54d48cc26ef93309cf8c9"
ARG CODEX_VERSION="0.164.0"
ARG CODEX_RUNTIME_IMAGE="docker.io/claymorelab/codex-dramaclaw:27f7ff4@sha256:a1c05773ea6c8449f258e3969fdfcd85649f58d62920f3c48c4fb6206114b856"

FROM rust:1.95-bookworm AS vtracer-builder
RUN cargo install --locked --version 1.0.0-alpha.3 vtracer-cli

# Node for the vendored OpenFilm Studio (the 「视频合成与剪辑」 editor). The distro's node is
# older than the vendored server expects; the binary is copied into the final image.
FROM node:22-bookworm-slim AS node-runtime

# Studio's one runtime dependency (playwright-core), installed from the vendored lockfile so
# the version and integrity hash match what was tested. npm is not needed at runtime.
FROM node:22-bookworm-slim AS openfilm-deps
WORKDIR /openfilm
COPY vendor/openfilm/package.json vendor/openfilm/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts

FROM ${CODEX_RUNTIME_IMAGE} AS codex-runtime

FROM python:3.12-slim
ARG CODEX_REF
ARG CODEX_VERSION
ARG TARGETARCH
COPY --from=vtracer-builder /usr/local/cargo/bin/vtracer /usr/local/bin/vtracer
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node

# 项目全程用 uv 管理(与 host 一致)。Dockerfile 也用 uv,使 uv.lock 锁版本 +
# [[tool.uv.dependency-metadata]] override(da2 的 torch==2.5.0 冲突、sharp 的 gsplat)
# 生效——pip 不认这些 override,会在 da2/world 解析冲突时 build 失败。
# 锁定引导工具 uv 版本，避免上游 CLI 升级导致镜像构建漂移（OPS-14）。
ARG UV_VERSION="0.13.13"
RUN pip install --no-cache-dir "uv==${UV_VERSION}"

ENV ST_EDITION=ce \
    ST_CONTROL_PLANE_DSN= \
    ST_REDIS_URL= \
    ST_CELERY_BROKER_URL= \
    ST_CELERY_RESULT_BACKEND= \
    NOVELVIDEO_DATA_ROOT=/data \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    HERMES_CLI_PATH=/usr/local/bin/hermes \
    CODEX_BIN=/usr/local/bin/codex-dramaclaw \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

COPY --from=codex-runtime /codex /usr/local/bin/codex-dramaclaw
COPY --from=codex-runtime /codex-runtime.sha /opt/codex-runtime.sha
COPY --from=codex-runtime /codex-runtime.json /opt/codex-runtime.json

# ffmpeg for media; bubblewrap (`bwrap`) for the Hermes Linux sandbox — the
# vendored codex-linux-sandbox binary's default pipeline execs system bwrap
# (Landlock is only its --use-legacy-landlock fallback, which we do not use).
# The binary itself is installed further down, per TARGETARCH.
ARG DEBIAN_APT_MIRROR=""
RUN set -eu; \
    if [ -n "$DEBIAN_APT_MIRROR" ]; then \
        sed -i -E "s@^URIs: https?://deb\.debian\.org/@URIs: ${DEBIAN_APT_MIRROR%/}/@" \
            /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg bubblewrap \
    && rm -rf /var/lib/apt/lists/*

# The identity check only needs the verifier from the checkout.
COPY deploy/codex/verify_runtime.py /tmp/codex-bom/verify_runtime.py

# Fail the build (not the container's preflight an hour later) if the prebuilt
# runtime has the wrong fork commit, version, architecture or binary hash.
# Also execute it to catch loader/shared-library failures on the target platform.
RUN set -eux; \
    python3 /tmp/codex-bom/verify_runtime.py \
        --ref "${CODEX_REF}" --version "${CODEX_VERSION}" --arch "${TARGETARCH}"; \
    test "$(codex-dramaclaw --version)" = "codex-cli ${CODEX_VERSION}"

WORKDIR /app

# OpenFilm Studio (the 「视频合成与剪辑」 editor) runs from this tree at request time: the Python
# backend spawns scripts/openfilm_studio/run.mjs with the vendored server and patched UI.
# node_modules comes from the lockfile stage, never from the build context.
COPY --from=openfilm-deps /openfilm/node_modules ./vendor/openfilm/node_modules

# Chromium draws the editor's thumbnails, covers and exports; --with-deps installs its shared
# libraries. The headless shell carries no fonts, so CJK titles and subtitles need Noto.
# PLAYWRIGHT_BROWSERS_PATH is in studio.py's env passthrough; without that the spawned Studio
# would look under $HOME/.cache and silently fall back to a system Chrome this image lacks.
# Kept before the vendor tree so a re-vendored UI does not re-download the browser.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends fonts-noto-cjk; \
    node vendor/openfilm/node_modules/playwright-core/cli.js install --with-deps --only-shell chromium; \
    rm -rf /var/lib/apt/lists/*

COPY vendor/openfilm/package.json vendor/openfilm/product.json vendor/openfilm/LICENSE vendor/openfilm/SPEC.md vendor/openfilm/README.md vendor/openfilm/THIRD_PARTY_NOTICES.md ./vendor/openfilm/
COPY vendor/openfilm/src ./vendor/openfilm/src
COPY vendor/openfilm/studio/server ./vendor/openfilm/studio/server
COPY vendor/openfilm/studio/client.mjs ./vendor/openfilm/studio/client.mjs
COPY vendor/openfilm/studio/ui/dist ./vendor/openfilm/studio/ui/dist
COPY scripts/openfilm_studio/run.mjs scripts/openfilm_studio/smoke.mjs ./scripts/openfilm_studio/

# Fail the build, not the feature: starts Chromium, boots the vendored Studio and checks that
# the served index loads Dramaclaw's patched chunk.
RUN node scripts/openfilm_studio/smoke.mjs

COPY pyproject.toml uv.lock README.md ./
# license 正文按 REUSE 惯例只存于 LICENSES/(pyproject license-files 指向它),
# hatchling 构建 wheel 时需要这份文件在上下文中。
COPY LICENSES ./LICENSES
COPY NOTICE ./NOTICE
COPY src/novelvideo ./src/novelvideo
COPY .hermes/plugins/dramaclaw ./.hermes/plugins/dramaclaw
COPY .hermes/plugins/freezone ./.hermes/plugins/freezone
COPY .hermes/plugins/websearch ./.hermes/plugins/websearch
COPY .hermes/skills/dramaclaw ./.hermes/skills/dramaclaw
COPY .hermes/skills/freezone ./.hermes/skills/freezone
COPY .hermes/skills/workflows ./.hermes/skills/workflows
COPY deploy/install_codex_sdk.py deploy/hermes-freezone-requirements.txt deploy/patch_hermes_acp_toolsets.py deploy/verify_hermes_fork.py deploy/verify_freezone_runtime.py ./deploy/
COPY deploy/codex/dramaclaw-model-catalog.json deploy/codex/dramaclaw-model-catalog-tool-search.json deploy/codex/dramaclaw-model-catalog-chat-compat.json ./deploy/codex/
COPY deploy/sandbox/linux-${TARGETARCH}/codex-linux-sandbox ./deploy/sandbox/linux-${TARGETARCH}/codex-linux-sandbox

# Hermes Linux sandbox binary: install the vendored codex-linux-sandbox for
# this image's target arch onto PATH, where sandbox_wrap._wrap_linux looks it
# up (`shutil.which` / /usr/local/bin). TARGETARCH is amd64|arm64 (BuildKit),
# matching deploy/sandbox/linux-{amd64,arm64}/. The `--help` smoke only proves
# the ELF loads (loader/arch OK); it creates no sandbox, so it does not need
# host user namespaces; the worker performs its cached functional probe before
# wrapping a Hermes command.
RUN set -eux; \
    sbx="deploy/sandbox/linux-${TARGETARCH}/codex-linux-sandbox"; \
    test -x "$sbx" || { echo "no vendored codex-linux-sandbox for TARGETARCH='${TARGETARCH}'" >&2; exit 1; }; \
    install -m 0755 "$sbx" /usr/local/bin/codex-linux-sandbox; \
    command -v bwrap; \
    codex-linux-sandbox --help >/dev/null

# 资产完整性兜底(等价原 wheel 检查):login 媒体须随 src 带入(.dockerignore 已 ! 放行)。
RUN test -f src/novelvideo/assets/login_bgm.mp3 \
    && test -f src/novelvideo/assets/login_bg_v1.mp4 \
    && test -f src/novelvideo/assets/login_bg_v2.mp4 \
    && test -f src/novelvideo/assets/login_bg_v3.mp4

# 可选 3DGS/SHARP「world」特性。默认精简镜像。INSTALL_WORLD=1 时:
#   - node + @playcanvas/splat-transform(PLY→SOG,MIT)装到 PATH
#   - uv sync --extra world(torch/sharp@apple/ml-sharp/da2/…;经 uv override 去 gsplat
#     + 化解 da2 torch 冲突,与 host `uv sync --extra world` 完全一致)
# 模型权重不烤进镜像:运行时自动下载到可写卷(Apple 研究许可,绝不再分发)。
# 注:slim base 为 CPU;GPU 加速需 CUDA base + nvidia runtime。
ARG INSTALL_WORLD=0
ARG SPLAT_TRANSFORM_VERSION="2.0.3"
ARG UV_DEFAULT_INDEX=""
ARG UV_HTTP_TIMEOUT="300"
ARG UV_HTTP_RETRIES="5"
# The SDK declares its stock runtime as a dependency. Exclude that unused
# binary so an operator cannot bypass CODEX_BIN and re-enable metadata logs.
# Skip uv's git clone of openai/codex.git (Debian git's GnuTLS backend often
# fails mid-transfer on that monorepo behind proxies) and install sdk/python
# from the exact uv.lock-pinned commit archive via deploy/install_codex_sdk.py.
# Keep git in this build layer for INSTALL_WORLD=1 git dependencies only.
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends git; \
    uv_index="${UV_DEFAULT_INDEX}"; \
    if [ -z "$uv_index" ]; then \
        case "${DEBIAN_APT_MIRROR}" in \
            *mirrors.tuna.tsinghua.edu.cn*) uv_index="https://pypi.tuna.tsinghua.edu.cn/simple" ;; \
            *mirrors.aliyun.com*) uv_index="https://mirrors.aliyun.com/pypi/simple/" ;; \
        esac; \
    fi; \
    if [ -n "$uv_index" ]; then export UV_DEFAULT_INDEX="$uv_index"; fi; \
    export UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT}" UV_HTTP_RETRIES="${UV_HTTP_RETRIES}"; \
    if [ "$INSTALL_WORLD" = "1" ]; then \
        apt-get install -y --no-install-recommends nodejs npm; \
        npm install -g "@playcanvas/splat-transform@${SPLAT_TRANSFORM_VERSION}"; \
        uv sync --frozen --no-dev --extra world \
          --no-install-package openai-codex-cli-bin \
          --no-install-package openai-codex; \
    else \
        uv sync --frozen --no-dev \
          --no-install-package openai-codex-cli-bin \
          --no-install-package openai-codex; \
    fi; \
    python3 deploy/install_codex_sdk.py --lock-file uv.lock --python /app/.venv/bin/python; \
    /app/.venv/bin/python -m novelvideo.ladybug_json_extension; \
    mkdir -p /data; \
    apt-get purge -y git; \
    apt-get autoremove -y; \
    rm -rf /var/lib/apt/lists/*

# Hermes comes from this project's own fork, always. A PyPI release cannot
# serve this image: it keeps the same version string as the fork and then drops
# the `_meta` extension the per-turn credential travels in, so every turn fails
# closed and reports it as a connection error. There is no version to pin here
# — which upstream release the fork carries is a property of the branch.
# Hermes comes from this project's own fork, cloned and installed editable.
#
# Not from PyPI: a release keeps the same version string as the fork and then
# drops the `_meta` extension the per-turn credential travels in, so every turn
# fails closed and reports it as a connection error. Not as a wheel either —
# upstream refuses to build one on purpose ("distributed via the shell
# installer, Docker image, or Nix"), and an editable install from a clone is
# the supported path that a pinned commit can actually use.
#
# HERMES_REF is a branch by default and resolves to whatever it points at when
# the image is built. Pass a commit SHA via HERMES_REF or enforce an exact
# resolved commit with HERMES_EXPECTED_SHA to make a build reproducible (OPS-14).
ARG HERMES_REPO="https://github.com/dramaclaw/hermes-agent.git"
ARG HERMES_REF="brainclaw/evidence-plane"
ARG HERMES_EXPECTED_SHA=""
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eux; \
    test -n "$HERMES_REF"; \
    apt-get update; \
    apt-get install -y --no-install-recommends git; \
    rm -rf /var/lib/apt/lists/*; \
    uv_index="${UV_DEFAULT_INDEX}"; \
    if [ -z "$uv_index" ]; then \
        case "${DEBIAN_APT_MIRROR}" in \
            *mirrors.tuna.tsinghua.edu.cn*) uv_index="https://pypi.tuna.tsinghua.edu.cn/simple" ;; \
            *mirrors.aliyun.com*) uv_index="https://mirrors.aliyun.com/pypi/simple/" ;; \
        esac; \
    fi; \
    if [ -n "$uv_index" ]; then export UV_DEFAULT_INDEX="$uv_index"; fi; \
    export UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT}" UV_HTTP_RETRIES="${UV_HTTP_RETRIES}"; \
    git clone --depth 1 --branch "$HERMES_REF" "$HERMES_REPO" /opt/hermes-agent \
      || { git clone "$HERMES_REPO" /opt/hermes-agent; git -C /opt/hermes-agent checkout "$HERMES_REF"; }; \
    HERMES_SHA="$(git -C /opt/hermes-agent rev-parse HEAD)"; \
    if [ -n "$HERMES_EXPECTED_SHA" ]; then \
        case "$HERMES_EXPECTED_SHA" in \
            *[!0-9a-fA-F]*) echo "Invalid HERMES_EXPECTED_SHA: $HERMES_EXPECTED_SHA" >&2; exit 1 ;; \
        esac; \
        expected_lc="$(printf '%s' "$HERMES_EXPECTED_SHA" | tr '[:upper:]' '[:lower:]')"; \
        case "$HERMES_SHA" in \
            "$expected_lc"*) ;; \
            *) echo "Hermes commit mismatch: expected prefix '$expected_lc', got '$HERMES_SHA'" >&2; exit 1 ;; \
        esac; \
    fi; \
    echo "$HERMES_SHA" > /opt/hermes-agent.sha; \
    echo "$HERMES_REF" > /opt/hermes-agent.ref; \
    rm -rf /opt/hermes-agent/.git; \
    uv pip install --system -e "/opt/hermes-agent[acp]"; \
    uv pip install --system -r deploy/hermes-freezone-requirements.txt; \
    python3 deploy/patch_hermes_acp_toolsets.py; \
    hermes --version; \
    python3 deploy/verify_hermes_fork.py; \
    python3 deploy/verify_freezone_runtime.py; \
    apt-get purge -y git; apt-get autoremove -y

ENV PATH="/app/.venv/bin:/usr/local/bin:$PATH"

EXPOSE 8780
# Graceful shutdown aligns with the API's SSE/uvicorn drain budget
# (SSE_SHUTDOWN_GRACE_SEC=15s, NOVELVIDEO_API_GRACEFUL_SHUTDOWN_TIMEOUT=20s);
# Compose sets stop_grace_period=35s so SIGKILL does not interrupt active drains.
STOPSIGNAL SIGTERM
# Readiness probe verifies the HTTP API is serving /api/v1/config. Hermes Linux
# sandbox usability depends on host user namespaces and explicit
# SUPERTALE_LINUX_SANDBOX=1 opt-in, so sandbox capability is probed per worker
# at runtime rather than gating unrelated HTTP health checks.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8780/api/v1/config', timeout=2).status == 200 else 1)"

CMD ["novelvideo", "api", "--host", "0.0.0.0", "--port", "8780"]
