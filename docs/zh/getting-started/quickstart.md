<!-- lang-switch -->
[English](../../en/getting-started/quickstart.md) · **简体中文**

# 快速开始

> 本地跑起 ReelForge,产出第一个结果。

ReelForge 是社区版(CE),单机运行、无需 PostgreSQL / Redis。默认 `docker compose` 起两个服务:`api`(创作后端,:8780) 与 `web`(浏览器界面,:8080);模型采用直连多渠道架构,启动后在网页设置里直接填写中转站或模型供应商渠道,无需部署内置 `reelforge-gateway`。

## 前置

- Docker(Desktop 或 Engine),支持 `docker compose`。
- 一个或多个 **中转站 / 模型供应商 API key**(在网页设置里直连配置)。

## 方式 A：使用 v2.1.1 官方镜像（免构建）

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge
cp .env.example .env
```

编辑 `.env`：将 `PROMPT_EXPORT_PASSWORD` 改成非默认值，并添加或更新：

```dotenv
DRAMACLAW_VERSION=2.1.1
```

发布版 Compose 默认使用镜像内置的 ReelForge Hermes fork。
旧配置若显式设置了 `DRAMACLAW_CHAT_BACKEND=codex`，请改成 `hermes`。

```bash
docker compose -f docker-compose.release.yml config --images
docker compose -f docker-compose.release.yml pull
docker compose -f docker-compose.release.yml up -d
docker compose -f docker-compose.release.yml ps
```

该版本也是 Compose 的默认值；显式指定版本可以明确每次升级的目标。
此方式不需要加 `--build`。

## 方式 B：用 Docker 构建本地源码

```bash
# 1. 取得代码
git clone https://github.com/yangda611/reelforge.git
cd reelforge

# 2. 准备配置
cp .env.example .env
#    打开 .env,至少把 PROMPT_EXPORT_PASSWORD 改成非默认值。
#    模型渠道和 key 在下一步通过网页配置，不写入 .env。

# 3. 启动 —— 起 api / web 两个服务
docker compose up -d --build   # 从本仓库源码构建 api 与 web

# 4. 确认已起
docker compose ps   # api 与 web 均应 running
```

源码版 Compose 默认使用 Hermes。构建使用本地 checkout 的代码，
不是 `DRAMACLAW_VERSION` 指定的发布镜像。修改代码后要重新构建，不是热更新：

```bash
docker compose up -d --build
```

需要在宿主机使用 Python/Vite 开发和前端热更新时，见[安装指南](installation.md)。

## 配置模型渠道(必做一次)

1. 浏览器打开 **`http://localhost:8080`** —— 这就是 ReelForge 的界面。
2. 进入设置 → **模型配置**，添加你的中转站或模型供应商渠道（填写 Base URL、API key 及所需模型 ID）。
3. 点击「保存并启用」，配置保存在本机 `settings.db` 中，不写入 `.env`。

> CE 默认免登录、单本地用户(`ST_EDITION=ce`,compose 已强制)。REST API 在 `http://localhost:8780`(浏览器只与 `web` 通信,它再反代到 `api`)。

## 多渠道与自定义模型

支持同时配置多个直连渠道与自定义模型 ID，详见[配置模型供应商](configuring-models.md)。

## 下一步

- 完整部署/升级/备份:[自托管手册](../guides/self-hosting.md)
- 接入自己的模型:[配置模型供应商](configuring-models.md)
