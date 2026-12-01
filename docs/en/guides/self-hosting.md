<!-- lang-switch -->
**English** · [简体中文](../../zh/guides/self-hosting.md)

# Self-Hosting Handbook (Docker)

> Deploy, configure, upgrade, and back up ReelForge CE with Docker.

CE ships two containers: `api` + `web`, with **no PostgreSQL / no Redis / no Celery** (`ST_EDITION=ce`; tasks run inline within the process). Model calls use direct multi-channel routing configured in the web UI — no bundled `reelforge-gateway` / `newapi` container is deployed.

Two compose files ship in the repo: `docker-compose.yml` builds `api` and `web` from source (the default entry point — `docker compose up -d --build`), and `docker-compose.release.yml` only pulls published images (`docker compose -f docker-compose.release.yml up -d`). `docker-compose.yml` extends `docker-compose.release.yml` for the shared runtime definition (env / ports / volumes / healthchecks), adding local builds and local image names.

## 1. Prerequisites

- Docker + `docker compose`.
- Docker Compose ≥ 2.24 (`docker compose version`).
- Resources: ≥ 2 vCPU / 4GB recommended (excluding model inference, which runs on your external relay or provider).
- One or more API keys for your relay or model providers (configured in the web UI).

## 2. Get the compose file and configuration

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge
cp .env.example .env
```

Choose one of the two files; configure the release version in `.env` if using image mode:

| File | Mode | Command |
|---|---|---|
| `docker-compose.yml` | Source build (default) — builds `api` and `web` from this checkout | `docker compose up -d --build` |
| `docker-compose.release.yml` | Image only — pulls published images, never builds | `docker compose -f docker-compose.release.yml up -d` |

Key points shared by both (defined once in `docker-compose.release.yml`, reused by `docker-compose.yml` via `extends`):

| Item | Value | Notes |
|---|---|---|
| Services | `api` + `web` | No PG/Redis and no bundled gateway container |
| Images (release) | `${DRAMACLAW_IMAGE_PREFIX:-reelforge}/...` | Pulled from Docker Hub; set `DRAMACLAW_IMAGE_PREFIX` in `.env` to use the ACR mirror (pinned tags only) |
| Version (release) | `DRAMACLAW_VERSION` (api/web) | For this release, explicitly set `2.1.1` in `.env` |
| Agent backend | `DRAMACLAW_CHAT_BACKEND` | Both source and release Compose default to `hermes` |
| Ports | `8780:8780` (API), `8080:80` (Web) | Override host ports via `ST_API_PORT` / `ST_WEB_PORT` |
| Enforced environment | `ST_EDITION=ce`, control-plane/Redis/Celery cleared | CE mode cannot be downgraded |
| Data volume | `ce-data:/data` (output at `/data/output`) | Persists project databases, settings, and generated media |

## 3. Configure `.env`

> ⚠️ **Secret-type defaults (such as `PROMPT_EXPORT_PASSWORD=change_me`) must be changed.** For model channels, see [Model Configuration](#model-configuration).

Groups (each item is commented inline in `.env.example`): image build options, reference-media OSS relay (OSS_RELAY_*), Cognee knowledge graph, text/image/video/audio models, image and video base parameters, UI, and output directories. Model channels, endpoints, API keys, and custom model IDs are saved from the web UI to `settings.db`.

### Release versions and Agent backend

For the **v2.1.1 published images**, add or update this entry in `.env`:

```dotenv
DRAMACLAW_VERSION=2.1.1
```

This is also the current release Compose default. Explicit pins make the selected
version clear. Check the resolved images without starting anything:

```bash
docker compose -f docker-compose.release.yml config --images
```

Both release and source Compose default to the bundled ReelForge Hermes fork.
An existing `DRAMACLAW_CHAT_BACKEND=codex` in the shell or `.env` still overrides
the default. Set it to `hermes` to migrate and recreate the API container.
Agent backend selection
does not select your Official/Custom/Hybrid model gateway mode; configure that in the UI.

Source builds use the local checkout's Dockerfile and code. Setting `DRAMACLAW_VERSION`
does not upgrade a source build or change its Codex pin; pull the desired code and rebuild.

### Model Configuration

Recommended and alternative options (see [Configuring Model Providers](../getting-started/configuring-models.md) for details):

- **A. Your own relay key (recommended)**: after bringing the stack up, open `http://localhost:8080` → Settings → Model Configuration → Official Channel → enter your relay's Base URL and API key and save to start using it, **no model mapping required**.
- **B. Local NewAPI**: the bundled gateway is already running; open Settings → Model Configuration → Custom, click Initialize, then configure upstream channels and model mappings from the Local NewAPI page.

Local NewAPI must map ReelForge's logical models to real upstream models. The reference-image feature needs `OSS_RELAY_AK/SK` (you can skip it for a text-only workflow).

## 4. Start / Stop

Source build:

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f api
docker compose down
```

Published images (after setting the versions above):

```bash
docker compose -f docker-compose.release.yml pull
docker compose -f docker-compose.release.yml up -d
docker compose -f docker-compose.release.yml ps
docker compose -f docker-compose.release.yml logs -f api
docker compose -f docker-compose.release.yml down
```

Both Docker modes serve the UI at `http://localhost:8080` and API at
`http://localhost:8780`. Source Docker is not hot-reloading: rebuild after code changes.
For Python/Vite development outside Docker (UI at `http://localhost:5173`), see the
[installation guide](../getting-started/installation.md).

## 5. Where the data lives / Backup, restore & migrate

- Project databases, settings, and generated media live in the named volume `ce-data` (`/data` inside the container); generated media is written to `/data/output`. Removing or rebuilding a container keeps this volume. Only an explicit `docker compose down -v` removes it.
- Back up the data volume:

```bash
docker run --rm -v reelforge_ce-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/ce-data-backup.tar.gz -C /data .
```

(The volume name is prefixed with the compose project name; run `docker volume ls` to confirm the actual name.)

- Restore, or move to a new machine — copy `ce-data-backup.tar.gz` to the target host, then unpack it back into the data volume (the `-v` mount creates the volume if it does not exist yet):

```bash
docker run --rm -v reelforge_ce-data:/data -v "$PWD":/backup alpine \
  tar xzf /backup/ce-data-backup.tar.gz -C /data
```

Then bring the stack up as usual (`docker compose up -d`). The volume backup already includes generated media; back up `.env` separately.

## 6. Upgrades

Source build:

```bash
git pull
docker compose up -d --build
```

Image mode:

```bash
# edit .env: DRAMACLAW_VERSION=2.1.1
docker compose -f docker-compose.release.yml pull
docker compose -f docker-compose.release.yml up -d
```

Your `.env` is never touched by the upgrade. The `ce-data` volume is reused.

Release preparation updates the API/Web defaults in `docker-compose.release.yml`
together with the application version before merging to main and creating the tag.
Publishing the GitHub Release then triggers image builds from that tag. An explicit
version in your `.env` still overrides these defaults; update it for each upgrade.

If an older release wrote media to `/app/output` inside the container, run the one-time migration **before** starting the new version (zip users: download `scripts/migrate_docker_output.py` from GitHub instead of `git pull`):

```bash
git pull
docker compose exec -T api python - < scripts/migrate_docker_output.py
docker compose up -d
```

On Windows PowerShell:

```powershell
git pull
Get-Content scripts/migrate_docker_output.py -Raw | docker compose exec -T api python -
docker compose up -d
```

The script copies only missing files, never overwrites or deletes the source, and backs up `projects.db` before updating project paths. Files that existed only in an already-removed container layer cannot be recovered from the data volume.

### Upgrading from a previous checkout

The bundled `reelforge-gateway` / `newapi` container has been removed in favor of direct multi-channel routing (`api` + `web` only). The `ce-data` volume is unchanged, so existing project data carries over as-is.

| Before | Now |
|---|---|
| `docker compose up -d --build` (required a sibling `../reelforge-gateway` checkout) | Run `docker compose up -d --build` directly from this repo; no gateway checkout needed |
| `docker compose -f docker-compose.release.yml up -d` | Same command; pulls and starts `api` and `web` only |
| `.env`'s `NEWAPI_BASE_URL` / `ST_*_PORT` / `INSTALL_WORLD` | Unchanged, still effective |

## 7. Troubleshooting

| Symptom | What to check |
|---|---|
| Container won't start | `docker compose logs api`; check `.env` or port conflicts |
| Port 8780 / 8080 already in use | Override `ST_API_PORT` / `ST_WEB_PORT` in `.env` and restart |
| Model call errors | Confirm your channel Base URL, API key, and model IDs in Settings → Model Configuration |

## Related

- [Quickstart](../getting-started/quickstart.md) ｜ [Configuring Model Providers](../getting-started/configuring-models.md)
