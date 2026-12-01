<!-- lang-switch -->
**English** · [简体中文](../../zh/getting-started/quickstart.md)

# Quickstart

> Run ReelForge locally and produce your first result.

ReelForge is the Community Edition (CE): it runs on a single machine with no PostgreSQL / Redis required. By default `docker compose` brings up two services: `api` (the creation backend, :8780) and `web` (the browser UI, :8080). Model routing uses direct multi-channel connections configured in the web UI — no bundled `reelforge-gateway` container is required.

## Prerequisites

- Docker (Desktop or Engine) with `docker compose` support.
- One or more **relay / model provider API keys** (configured directly in the web UI).

## Option A: Published v2.1.1 images (no build)

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge
cp .env.example .env
```

Edit `.env`: change `PROMPT_EXPORT_PASSWORD` to a non-default value and add or update:

```dotenv
DRAMACLAW_VERSION=2.1.1
```

The release Compose file defaults to the bundled ReelForge Hermes fork.
Change any existing `DRAMACLAW_CHAT_BACKEND=codex` override to `hermes` to migrate.

```bash
docker compose -f docker-compose.release.yml config --images
docker compose -f docker-compose.release.yml pull
docker compose -f docker-compose.release.yml up -d
docker compose -f docker-compose.release.yml ps
```

This version is also the Compose default; explicit pins make upgrades predictable.
This mode needs no `--build`.

## Option B: Build your local source with Docker

```bash
# 1. Get the code
git clone https://github.com/yangda611/reelforge.git
cd reelforge

# 2. Prepare configuration
cp .env.example .env
#    Open .env and at minimum change PROMPT_EXPORT_PASSWORD to a non-default value.
#    Configure model channels and keys in the web UI, not in .env.

# 3. Start — brings up api and web
docker compose up -d --build   # builds api and web from this checkout

# 4. Confirm it's up
docker compose ps   # api and web should both be running
```

Source Compose defaults to Hermes. Builds use the code in your local checkout, not the
`DRAMACLAW_VERSION` image tag. Code changes require rebuilding; this is not hot reload:

```bash
docker compose up -d --build
```

For host-side Python/Vite development with hot reload, see the
[installation guide](installation.md#b-local-development-uv--python-311312).

## Configure model channels (one-time, required)

1. Open **`http://localhost:8080`** in your browser — this is the ReelForge UI.
2. Go to Settings → **Model Configuration** and add your relay or model provider channels (Base URL, API key, and model IDs).
3. Save and enable — settings are stored in local `settings.db`, not in `.env`.

> CE defaults to no-login, single local user (`ST_EDITION=ce`, enforced by compose). The REST API lives at `http://localhost:8780` (the browser only talks to `web`, which reverse-proxies to `api`).

## Multi-channel & custom models

You can configure multiple direct provider channels and custom model IDs. See [Configuring Model Providers](configuring-models.md).

## Next steps

- Full deployment/upgrade/backup: [Self-Hosting Handbook](../guides/self-hosting.md)
- Connect your own models: [Configuring Model Providers](configuring-models.md)
