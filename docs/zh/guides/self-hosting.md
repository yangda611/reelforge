<!-- lang-switch -->
[English](../../en/guides/self-hosting.md) · **简体中文**

# 自托管手册（Docker）

> 用 Docker 部署、配置、升级、备份 ReelForge CE。

CE 两个容器：`api` + `web`，**无 PostgreSQL / 无 Redis / 无 Celery**（`ST_EDITION=ce`，任务在进程内 inline 执行）。模型采用直连多渠道架构，不再部署内置 `reelforge-gateway` / `newapi` 容器。

仓库里有两份 compose 文件：`docker-compose.yml` 从本仓库源码构建 `api` 和 `web`（默认入口 —— `docker compose up -d --build`），`docker-compose.release.yml` 只拉已发布镜像（`docker compose -f docker-compose.release.yml up -d`）。`docker-compose.yml` 通过 `extends` 复用 `docker-compose.release.yml` 里的运行定义（env / 端口 / 卷 / 健康检查），并添加本地构建与本地镜像名。

## 1. 前置

- Docker + `docker compose`。
- Docker Compose ≥ 2.24（`docker compose version` 确认）。
- 资源：建议 ≥ 2 vCPU / 4GB（不含模型推理，推理走外部中转站或模型供应商）。
- 一个或多个中转站 / 模型供应商 API key（在网页设置里配置）。

## 2. 拿到 compose 与配置

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge
cp .env.example .env
```

选择其中一种；镜像模式还需按下文在 `.env` 中指定发布版本：

| 文件 | 模式 | 命令 |
|---|---|---|
| `docker-compose.yml` | 源码构建（默认）—— 用本仓 checkout 构建 `api` 与 `web` | `docker compose up -d --build` |
| `docker-compose.release.yml` | 只拉镜像，不构建 | `docker compose -f docker-compose.release.yml up -d` |

两者共享的关键点（定义在 `docker-compose.release.yml` 里，`docker-compose.yml` 通过 `extends` 复用）：

| 项 | 值 | 说明 |
|---|---|---|
| 服务 | `api` + `web` | 无 PG/Redis，无需内置网关容器 |
| 镜像（release） | `${DRAMACLAW_IMAGE_PREFIX:-reelforge}/reelforge` 与 `.../reelforge-frontend` | 官方统一 Docker Hub 坐标；`.env` 可设 `DRAMACLAW_IMAGE_PREFIX` 切到镜像源（如 ACR，只有钉 tag） |
| 版本（release） | `DRAMACLAW_VERSION`（api/web） | 当前版本请在 `.env` 中显式指定 `2.1.1` |
| 虾导后端 | `DRAMACLAW_CHAT_BACKEND` | 源码和发布版 Compose 均默认 `hermes` |
| 宿主端口 | `127.0.0.1:8780`（API）、`127.0.0.1:8080`（Web） | 可通过 `ST_API_PORT` / `ST_WEB_PORT` 调整宿主端口 |
| 健康检查与停机宽限 | `api`: `/api/v1/config` + `35s`；`web`: `/healthz` + `15s` | `web` 等待 `api` 健康后启动；`35s` 宽限覆盖后端 SSE/uvicorn 优雅排空预算 |
| 强制环境 | `ST_EDITION=ce`、清空 control-plane/Redis/Celery | CE 模式不可降级 |
| 数据卷 | `ce-data:/data`（输出为 `/data/output`） | 持久化项目数据库、设置和生成媒体 |

## 3. 配置 `.env`

> ⚠️ **密钥类默认值（如 `PROMPT_EXPORT_PASSWORD=change_me`）必须改。** 模型渠道见 [模型配置](#模型配置)。

分组（`.env.example` 内有逐项注释）：镜像构建参数、参考媒体 OSS relay（OSS_RELAY_*）、Cognee 知识图谱、文本/图片/视频/音频各模型、图像与视频基础参数、UI、输出目录。模型渠道、地址、Key 和自定义模型 ID 通过网页保存到 `settings.db`。

### 宿主绑定与远程访问

两种 Compose 模式都通过 `REELFORGE_BIND_ADDRESS` 设置两个宿主发布端口的绑定地址，默认为 `127.0.0.1`。填写不带方括号的 IP 地址，IPv6 回环可用 `::1`。容器内 API 监听 `0.0.0.0:8780`，Nginx 通过 Compose 内部网络访问 `api:8780`。

**CE local-owner 没有远程鉴权。** 绑定非回环地址前，必须在可信边界部署认证、TLS 和网络访问控制。两个发布端口都需要保护，避免通过 API 直连绕过 Web 边界。也可以保留宿主回环绑定，由宿主反向代理提供受保护的远程访问。

根 Docker 构建上下文仅接收 `.dockerignore` 明确列出的应用与构建输入。Compose `.env`、其他本机环境文件、项目数据、运行状态、备份和私有覆盖目录均供本机使用。凭据应保存在运行时配置或密钥管理系统中。

### 发布版本与虾导后端

使用 **v2.1.1 官方镜像**时，在 `.env` 中添加或更新：

```dotenv
DRAMACLAW_VERSION=2.1.1
```

该版本也是发布版 Compose 当前的默认值；显式指定可明确实际使用的版本。
可以先检查解析出的镜像，此命令不会启动服务：

```bash
docker compose -f docker-compose.release.yml config --images
```

发布版和源码 Compose 均默认选择镜像内置的 ReelForge Hermes fork。
终端或旧 `.env` 显式设置的 `DRAMACLAW_CHAT_BACKEND=codex` 仍会覆盖默认值；
要迁移请改成 `hermes` 并重建 API 容器。
容器健康检查验证 API HTTP 就绪（`/api/v1/config`）与 Nginx 存活（`/healthz`）；Hermes Linux 沙箱能力依赖宿主机内核开启非特权 user namespaces 且显式设置 `SUPERTALE_LINUX_SANDBOX=1`，在单租户 CE Compose 中通过 `SUPERTALE_ALLOW_UNSANDBOXED=1` 作为降级阀，避免旧内核直接阻断启动。
虾导后端的选择不等于模型网关模式的选择，
「官方／自定义／混合」仍通过网页设置。

源码构建使用本地 checkout 的 Dockerfile 和代码；设置 `DRAMACLAW_VERSION`
不会更新源码或改变其 Codex 固定版本，需要拉取目标代码并重新构建。

### 模型配置

推荐与备选(详见 [配置模型供应商](../getting-started/configuring-models.md)):

- **A. 自备中继 key(推荐)**：起栈后开 `http://localhost:8080` → 设置 → 模型配置 → 官方渠道 → 填写中继 Base URL 和 API key,保存即用,**无需映射模型**。
- **B. 本地 NewAPI**：内置网关已在运行；到 设置 → 模型配置 → 自定义，点初始化，然后在「本地 NewAPI」页配置上游渠道和模型映射。

本地 NewAPI 需把 ReelForge 逻辑模型映射到真实上游模型。参考图功能需要 `OSS_RELAY_AK/SK`（纯文本流程可暂不配）。

## 4. 起停

源码构建：

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f api
docker compose down
```

官方镜像（先按上文指定版本）：

```bash
docker compose -f docker-compose.release.yml pull
docker compose -f docker-compose.release.yml up -d
docker compose -f docker-compose.release.yml ps
docker compose -f docker-compose.release.yml logs -f api
docker compose -f docker-compose.release.yml down
```

两种 Docker 方式的界面默认均为 `http://127.0.0.1:8080`，API 为 `http://127.0.0.1:8780`。
源码 Docker 不提供热更新，代码修改后需要重新构建。
需要在宿主机使用 Python/Vite 开发（界面为 `http://127.0.0.1:5173`）时，见[安装指南](../getting-started/installation.md)。

## 5. 数据在哪 / 备份、恢复与迁移

- 项目数据库、设置和生成媒体都在命名卷 `ce-data`（容器内 `/data`）；生成媒体固定写入 `/data/output`。删除或重建容器不会删除该卷，只有显式执行 `docker compose down -v` 才会删除。
- 备份数据卷：

```bash
docker run --rm -v reelforge_ce-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/ce-data-backup.tar.gz -C /data .
```

（卷名前缀随 compose 项目名，`docker volume ls` 确认实际名。）

- 恢复 / 搬到新机 —— 把 `ce-data-backup.tar.gz` 拷到目标机，反向解回数据卷（`-v` 挂载会在卷不存在时自动创建）：

```bash
docker run --rm -v reelforge_ce-data:/data -v "$PWD":/backup alpine \
  tar xzf /backup/ce-data-backup.tar.gz -C /data
```

然后照常起服务（`docker compose up -d`）。数据卷备份已包含生成媒体；`.env` 仍需单独备份。

## 6. 升级

源码构建：

```bash
git pull
docker compose up -d --build
```

镜像模式：

```bash
# 编辑 .env：DRAMACLAW_VERSION=2.1.1
docker compose -f docker-compose.release.yml pull
docker compose -f docker-compose.release.yml up -d
```

升级不会碰你的 `.env`；`ce-data` 卷原样复用。

发布准备时，`docker-compose.release.yml` 中 API/Web 默认版本与应用版本一起更新，
合入 main 后再打 tag；发布 GitHub Release 时从该 tag 构建镜像。
`.env` 中显式设置的版本仍优先于默认值，因此升级时也要同步调整这些覆盖值。

如果旧版本曾将媒体写入容器内 `/app/output`，请在启动新版本**之前**运行一次迁移（zip 用户没有 git 仓库，直接从 GitHub 下载 `scripts/migrate_docker_output.py`）：

```bash
git pull \
  && docker compose exec -T api python - < scripts/migrate_docker_output.py \
  && docker compose up -d
```

Windows PowerShell 使用（每步显式校验 `$LASTEXITCODE`，避免拉取或迁移失败后仍继续启动）：

```powershell
git pull
if ($LASTEXITCODE -ne 0) { throw "git pull failed with exit code $LASTEXITCODE" }
Get-Content scripts/migrate_docker_output.py -Raw | docker compose exec -T api python -
if ($LASTEXITCODE -ne 0) { throw "output migration failed with exit code $LASTEXITCODE; aborting docker compose up" }
docker compose up -d
if ($LASTEXITCODE -ne 0) { throw "docker compose up failed with exit code $LASTEXITCODE" }
```

脚本只复制缺失文件，不覆盖、不删除源文件，并在更新项目路径前备份 `projects.db`。只存在于已删除容器层里的文件无法从数据卷恢复。

### 从旧 checkout 升级

旧版内置 `reelforge-gateway` / `newapi` 容器已移除，现统一使用直连多渠道架构与 `api` + `web` 双服务，`ce-data` 数据卷不变，已有项目数据原样复用。

| 以前 | 现在 |
|---|---|
| `docker compose up -d --build`（需先 clone `../reelforge-gateway`） | 直接在仓库根目录运行 `docker compose up -d --build`，不再需要 `reelforge-gateway` |
| `docker compose -f docker-compose.release.yml up -d` | 同一命令，仅拉取并启动 `api` 与 `web` |
| `.env` 里的 `NEWAPI_BASE_URL` / `ST_*_PORT` / `INSTALL_WORLD` | 含义不变，继续生效 |

## 7. 排错

| 现象 | 排查 |
|---|---|
| 容器起不来 | `docker compose logs api`；检查 `.env` 或端口配置 |
| 8780 / 8080 端口占用 | 在 `.env` 中修改 `ST_API_PORT` / `ST_WEB_PORT` 后重新启动 |
| 模型调用报错 | 在网页「设置 → 模型配置」确认渠道地址、Key 与模型 ID 正确且可达 |

## 相关

- [快速开始](../getting-started/quickstart.md) ｜ [配置模型供应商](../getting-started/configuring-models.md)
