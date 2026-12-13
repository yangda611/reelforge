<!-- lang-switch -->
**English** · [简体中文](../../zh/getting-started/installation.md)

# Installation Guide

> Set up the runtime environment for ReelForge CE on macOS / Windows / Linux. If you just want the fastest path to running it, go straight to [Quickstart](quickstart.md); this guide covers per-platform prerequisites and the two installation methods (Docker and local development).

ReelForge CE is a single-machine service that needs **no PostgreSQL / Redis**. Docker brings up `api` + `web` using direct multi-channel model routing configured in the web UI — no bundled gateway container is required. Nothing runs models on your machine, so an ordinary machine is enough.

## Pick one of two installation methods

| Method | Best for | Prerequisites |
|---|---|---|
| **Docker (recommended)** | Deployment, trials, production self-hosting | Just Docker; ffmpeg and friends are in the image |
| **Local development (uv)** | Editing code, debugging | Python 3.11–3.12, uv, Node.js/pnpm, ffmpeg (installed yourself) |

> ffmpeg/ffprobe are **system dependencies**; CE does not distribute their binaries (see [ADR-0002](../../adr/0002-ffmpeg-system-dependency.md) for the reasoning). The Docker image already bundles them; for local development you install them yourself — see the [ffmpeg guide](../guides/ffmpeg.md).

---

## A. Docker (recommended)

Prerequisites: Docker + `docker compose`.

| Platform | Install |
|---|---|
| **macOS** | [Docker Desktop](https://www.docker.com/products/docker-desktop/) (works on both Apple Silicon and Intel) |
| **Windows** | Docker Desktop with the **WSL2** backend enabled (Settings → General → Use WSL2) |
| **Linux** | Docker Engine + `docker-compose-plugin` (from your distro's package manager) — Docker Compose **≥ 2.24** (`docker compose version`; the compose file uses the `env_file` long syntax) |

Once installed, choose **published images** or a **source build**. For published
v2.1.1 images, follow [Quickstart option A](quickstart.md) to pin `DRAMACLAW_VERSION=2.1.1`.

To build your local code instead:

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge
cp .env.example .env        # at minimum, change PROMPT_EXPORT_PASSWORD to a non-default value
docker compose up -d --build    # builds api and web from this checkout
```

Source Docker is not hot-reloading. After changes, rebuild with `docker compose up -d --build`.

Open **`http://127.0.0.1:8080`** in your browser. The REST API is at `http://127.0.0.1:8780`. Both host ports default to loopback in source and release Compose. Go to Settings → Model Configuration → Official Channel, enter your relay's Base URL and API key, and save. See [Quickstart](quickstart.md) and the [Self-Hosting Handbook](../guides/self-hosting.md#host-binding-and-remote-access).

> Windows users should clone and run inside the **WSL2 terminal** (keep it on the Linux filesystem, not under `/mnt/c/...`) to avoid volume-mount performance and line-ending issues.

---

## B. Local development (uv + Python 3.11–3.12)

### 1. Install prerequisites

| Platform | Python 3.11/3.12 | uv | ffmpeg |
|---|---|---|---|
| **macOS** | `brew install python@3.12` | `brew install uv` | `brew install ffmpeg` |
| **Windows** | [python.org](https://www.python.org/downloads/) or `winget install Python.Python.3.12` | `winget install astral-sh.uv` | `winget install Gyan.FFmpeg` (or use WSL2 and follow the Linux flow) |
| **Linux (Debian/Ubuntu)** | `apt install python3.12` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `apt install ffmpeg` |

> Python must be in the **3.11–3.12** range (`requires-python = ">=3.11,<3.13"`). uv pins dependency versions according to `uv.lock`.

The frontend also needs Node.js and pnpm; use the pnpm version declared in
`frontend/package.json`. Python alone only provides the API, not the Vite dev server.

The Agent defaults to the ReelForge Hermes fork. `scripts/start-ce.sh` verifies
or installs it in a separate environment. Use Docker on Windows and for a
Linux setup without a configured Hermes sandbox.

### 2. Install dependencies and start

```bash
git clone https://github.com/yangda611/reelforge.git
cd reelforge

cp .env.example .env && $EDITOR .env     # change PROMPT_EXPORT_PASSWORD; configure the model channel/key in the UI

scripts/start-ce.sh
```

Open `http://127.0.0.1:5173` for the Vite development UI; the API is at
`http://127.0.0.1:8780`. The launcher installs dependencies and starts both services;
Ctrl+C stops them. An existing `DRAMACLAW_CHAT_BACKEND=codex` is an explicit
override; change it to `hermes` to migrate. The launcher never installs or
starts both runtimes.

Configure API and Vite bind addresses/ports via CLI flags (`--api-host`, `--api-port`, `--fe-host`, `--fe-port`), process environment variables, or the root `.env` file with strict precedence: **CLI flags > process environment > `.env` > defaults** (`.env` is parsed line-by-line without executing shell commands). The launcher tracks the `frontend/pnpm-lock.yaml` hash to trigger frozen reinstalls when dependencies change, fails early on occupied ports, and derives both the readiness probe and Vite proxy target from the same resolved API URL. With the default API URL, Vite can also read `frontend/.env` as usual.

The launcher accepts `localhost` and bare IPv4 or IPv6 addresses. It warns when either service binds to a non-loopback address. **CE local-owner has no remote authentication.** Configure authentication, TLS, and network access controls at a trusted boundary before exposing either service.

To launch the API separately with the default native runtime:

```bash
uv sync --group dev --no-install-package openai-codex-cli-bin
bash scripts/setup-hermes.sh
HERMES_CLI_PATH="$PWD/.cache/hermes-venv/bin/hermes" \
  DRAMACLAW_CHAT_BACKEND=hermes uv run --no-sync novelvideo api --host 127.0.0.1 --port 8780
```

In a second terminal, from the repository root:

```bash
cd frontend && pnpm install && pnpm dev --host 127.0.0.1 --port 5173
```

The supplied Compose files use the Hermes fork bundled in the API image.
Sandbox rules are unchanged. For an explicit rollback, set `DRAMACLAW_CHAT_BACKEND=codex`;
the native launcher will then provision the patched Codex build instead.

CE defaults to `ST_EDITION=ce`, no-login single local user, and in-process inline task execution
(no Ray/Redis/Celery).

### 3. Verify

```bash
curl http://localhost:8780/api/v1/config   # a 200 response means it's working
```

### 4. Model channel configuration

After startup, open Settings → Model Configuration in the web UI to add your relay or direct provider channels. No separate local gateway container is required. See [Configuring Models](configuring-models.md) for setup details.

---

## Optional: world features (3DGS / SHARP depth)

Heavy features such as voxel/panorama-to-3D live in the optional `world` extra; they **require a GPU and an extra toolchain** and are not installed by default:

```bash
uv sync --extra world                       # installs torch / ml-sharp / da2 and others
npm install -g @playcanvas/splat-transform  # PLY→SOG compression tool
```

Docker: `INSTALL_WORLD=1 docker compose up -d --build`. The slim base is CPU-only; GPU acceleration needs a CUDA base + nvidia runtime. Model weights are downloaded automatically at runtime, not baked into the image.

> If you're not doing any 3D/voxel workflows, you can ignore this section; plain text→finished video doesn't need it.

---

## Next steps

- Get your first result working: [Quickstart](quickstart.md)
- Connect your own model gateway: [Configuring Model Providers](configuring-models.md)
- Install/verify ffmpeg: [ffmpeg guide](../guides/ffmpeg.md)
- Running into problems: [Troubleshooting](../guides/troubleshooting.md)
