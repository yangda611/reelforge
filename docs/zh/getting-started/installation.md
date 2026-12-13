<!-- lang-switch -->
[English](../../en/getting-started/installation.md) · **简体中文**

# 安装指南

> 在 macOS / Windows / Linux 上装好 ReelForge CE 的运行环境。只想最快跑起来,直接看 [快速开始](quickstart.md);本篇覆盖各平台前置与本地开发两种装法。

ReelForge CE 是单机服务,**无需 PostgreSQL / Redis**。Docker 起 `api` + `web` 两个服务,模型采用直连多渠道架构,在设置页直接配置中转站或模型供应商渠道,无需部署内置网关容器。本机不跑模型,普通机器即可。

## 两种装法选一

| 方式 | 适合 | 前置 |
|---|---|---|
| **Docker(推荐)** | 部署、试用、生产自托管 | 只需 Docker;ffmpeg 等都在镜像里 |
| **本地开发(uv)** | 改代码、调试 | Python 3.11–3.12、uv、Node.js/pnpm、ffmpeg(自行安装) |

> ffmpeg/ffprobe 是**系统依赖**,CE 不分发其二进制(原因见 [ADR-0002](../../adr/0002-ffmpeg-system-dependency.md))。Docker 镜像已自带;本地开发需自己装,见 [ffmpeg 指南](../guides/ffmpeg.md)。

---

## A. Docker(推荐)

前置:Docker + `docker compose`。

| 平台 | 安装 |
|---|---|
| **macOS** | [Docker Desktop](https://www.docker.com/products/docker-desktop/)(Apple Silicon 与 Intel 均可) |
| **Windows** | Docker Desktop,启用 **WSL2** 后端(Settings → General → Use WSL2) |
| **Linux** | Docker Engine + `docker-compose-plugin`(各发行版包管理器) —— Docker Compose **≥ 2.24**(`docker compose version` 确认;compose 文件用了 `env_file` 长语法) |

装好后，选择**官方镜像**或**源码构建**。使用 v2.1.1 官方镜像可按[快速开始的方式 A](quickstart.md)指定 `DRAMACLAW_VERSION=2.1.1`。

需要构建本地代码时：

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge
cp .env.example .env        # 至少把 PROMPT_EXPORT_PASSWORD 改成非默认值
docker compose up -d --build    # 从本仓库源码构建 api 与 web
```

源码 Docker 不是热更新。修改代码后用 `docker compose up -d --build` 重新构建。

浏览器打开 **`http://127.0.0.1:8080`** 进入应用界面，REST API 地址为 `http://127.0.0.1:8780`。源码和发布版 Compose 默认都将两个宿主端口绑定到回环地址。进入设置 → 模型配置 → 官方渠道，填写自备中继的 Base URL 和 API key 并保存。参见[快速开始](quickstart.md)和[自托管手册](../guides/self-hosting.md#宿主绑定与远程访问)。

> Windows 用户在 **WSL2 终端**里 clone 与运行(放到 Linux 文件系统下,别放 `/mnt/c/...`),避免卷挂载性能与换行问题。

---

## B. 本地开发(uv + Python 3.11–3.12)

### 1. 装前置

| 平台 | Python 3.11/3.12 | uv | ffmpeg |
|---|---|---|---|
| **macOS** | `brew install python@3.12` | `brew install uv` | `brew install ffmpeg` |
| **Windows** | [python.org](https://www.python.org/downloads/) 或 `winget install Python.Python.3.12` | `winget install astral-sh.uv` | `winget install Gyan.FFmpeg`(或用 WSL2 走 Linux 流程) |
| **Linux(Debian/Ubuntu)** | `apt install python3.12` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `apt install ffmpeg` |

> Python 必须落在 **3.11–3.12**(`requires-python = ">=3.11,<3.13"`)。uv 会按 `uv.lock` 锁定依赖版本。

前端还需要 Node.js 和 pnpm；pnpm 版本以 `frontend/package.json` 的声明为准。
只安装 Python 只能运行 API，不能启动 Vite 开发界面。

虾导默认使用 ReelForge 的 Hermes fork。`scripts/start-ce.sh` 会在独立环境中安装或验证它。
Windows 原生启动以及未配置 Hermes 沙箱的 Linux 环境建议使用 Docker。

### 2. 装依赖并启动

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge

cp .env.example .env && $EDITOR .env     # 修改 PROMPT_EXPORT_PASSWORD；模型渠道与 Key 通过网页设置

scripts/start-ce.sh
```

浏览器打开 `http://127.0.0.1:5173`，这是支持热更新的 Vite 开发界面。
API 地址为 `http://127.0.0.1:8780`。脚本安装依赖后同时启动前后端，Ctrl+C 停止二者。
已有 `.env` 中的 `DRAMACLAW_CHAT_BACKEND=codex` 仍是显式覆盖；切换时改成 `hermes`。
启动器不会同时安装或运行两套后端。

可通过 CLI 参数（`--api-host`、`--api-port`、`--fe-host`、`--fe-port`）、shell 环境变量或根目录 `.env` 设置 API 与 Vite 监听地址和端口，优先级严格为 **CLI 参数 > 进程环境变量 > `.env` > 默认值**（`.env` 采用安全逐行键值解析，不执行 shell 命令）。脚本会按 `frontend/pnpm-lock.yaml` 哈希指纹自动触发冻结安装，并在启动前检测端口占用；使用自定义 API 地址时，Vite 代理与健康探活统一从同一解析结果派生。使用默认 API 地址时，Vite 仍可读取 `frontend/.env`。

脚本接受 `localhost` 和不带方括号的 IPv4 或 IPv6 地址，绑定非回环地址时会警告。**CE local-owner 没有远程鉴权。** 对外开放任一服务前，必须在可信边界部署认证、TLS 和网络访问控制。

如果需要分开启动 API 和前端，可先准备 Hermes 再启动 API：

```bash
uv sync --group dev --no-install-package openai-codex-cli-bin
bash scripts/setup-hermes.sh
HERMES_CLI_PATH="$PWD/.cache/hermes-venv/bin/hermes" \
  DRAMACLAW_CHAT_BACKEND=hermes uv run --no-sync novelvideo api --host 127.0.0.1 --port 8780
```

在另一个终端进入仓库根目录，启动前端：

```bash
cd frontend && pnpm install && pnpm dev --host 127.0.0.1 --port 5173
```

Compose 使用 API 镜像内置的 Hermes fork，沙箱规则不变。如需显式回退，设置
`DRAMACLAW_CHAT_BACKEND=codex`；源码启动器会改为准备带凭据保护补丁的 Codex。

CE 默认 `ST_EDITION=ce`、免登录单本地用户、任务进程内 inline 执行(无 Ray/Redis/Celery)。

### 3. 验证

```bash
curl http://localhost:8780/api/v1/config   # 返回 200 即正常
```

### 4. 模型渠道配置

启动后直接在网页「设置 → 模型配置」添加你的中转站或模型供应商直连渠道即可，无需额外启动本地网关容器。模式与渠道配置见[配置模型供应商](configuring-models.md)。

---

## 可选:world 特性(3DGS / SHARP 深度)

体素/全景转 3D 等重特性在可选 `world` extra 里,**需 GPU 与额外工具链**,默认不装:

```bash
uv sync --extra world                       # 装 torch / ml-sharp / da2 等
npm install -g @playcanvas/splat-transform  # PLY→SOG 压缩工具
```

Docker:`INSTALL_WORLD=1 docker compose up -d --build`。slim base 为 CPU;GPU 加速需 CUDA base + nvidia runtime。模型权重运行时自动下载,不烤进镜像。

> 不做 3D/体素相关流程可忽略本节,纯文本→成片不需要它。

---

## 下一步

- 跑通第一个结果:[快速开始](quickstart.md)
- 接入自己的模型网关:[配置模型供应商](configuring-models.md)
- 装/校验 ffmpeg:[ffmpeg 指南](../guides/ffmpeg.md)
- 遇到问题:[排错](../guides/troubleshooting.md)
