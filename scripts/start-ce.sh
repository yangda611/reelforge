#!/usr/bin/env bash
# Start the ReelForge CE API and bundled frontend locally.
set -euo pipefail

root_dir="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root_dir"

api_pid=""
api_pgid=""
fe_pid=""
fe_pgid=""
cleanup_ran=0
shutdown_grace_seconds=15

cli_api_host=""
cli_api_port=""
cli_fe_host=""
cli_fe_port=""
cli_api_ready_timeout=""
cli_backend=""
cli_env_file=""
dry_run=0

usage() {
  cat <<'EOF'
Usage: scripts/start-ce.sh [OPTIONS]

Start the ReelForge CE API and Vite frontend locally.
Precedence: CLI arguments > process environment > .env file > built-in defaults.

Options:
  --api-host HOST            API bind address (localhost or bare IPv4/IPv6; default: 127.0.0.1)
  --api-port PORT            API listen port (1-65535; default: 8780)
  --fe-host, --frontend-host HOST
                             Frontend bind address (default: 127.0.0.1)
  --fe-port, --frontend-port PORT
                             Frontend listen port (1-65535; default: 5173)
  --api-ready-timeout SEC    Seconds to wait for API readiness (default: 90)
  --backend hermes|codex     Agent backend override (default: hermes)
  --env-file PATH            Dotenv file path (default: .env)
  --dry-run                  Validate and print resolved configuration without starting services
  -h, --help                 Show this help message
EOF
}

require_opt_value() {
  if [ "$#" -lt 2 ] || [ -z "$2" ]; then
    echo "Option $1 requires a non-empty value." >&2
    exit 2
  fi
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --api-host)
      require_opt_value "$1" "${2:-}"
      cli_api_host="$2"
      shift 2
      ;;
    --api-host=*)
      cli_api_host="${1#*=}"
      [ -n "$cli_api_host" ] || { echo "Option --api-host requires a non-empty value." >&2; exit 2; }
      shift
      ;;
    --api-port)
      require_opt_value "$1" "${2:-}"
      cli_api_port="$2"
      shift 2
      ;;
    --api-port=*)
      cli_api_port="${1#*=}"
      [ -n "$cli_api_port" ] || { echo "Option --api-port requires a non-empty value." >&2; exit 2; }
      shift
      ;;
    --fe-host|--frontend-host)
      require_opt_value "$1" "${2:-}"
      cli_fe_host="$2"
      shift 2
      ;;
    --fe-host=*|--frontend-host=*)
      cli_fe_host="${1#*=}"
      [ -n "$cli_fe_host" ] || { echo "Option ${1%%=*} requires a non-empty value." >&2; exit 2; }
      shift
      ;;
    --fe-port|--frontend-port)
      require_opt_value "$1" "${2:-}"
      cli_fe_port="$2"
      shift 2
      ;;
    --fe-port=*|--frontend-port=*)
      cli_fe_port="${1#*=}"
      [ -n "$cli_fe_port" ] || { echo "Option ${1%%=*} requires a non-empty value." >&2; exit 2; }
      shift
      ;;
    --api-ready-timeout)
      require_opt_value "$1" "${2:-}"
      cli_api_ready_timeout="$2"
      shift 2
      ;;
    --api-ready-timeout=*)
      cli_api_ready_timeout="${1#*=}"
      [ -n "$cli_api_ready_timeout" ] || { echo "Option --api-ready-timeout requires a non-empty value." >&2; exit 2; }
      shift
      ;;
    --backend)
      require_opt_value "$1" "${2:-}"
      cli_backend="$2"
      shift 2
      ;;
    --backend=*)
      cli_backend="${1#*=}"
      [ -n "$cli_backend" ] || { echo "Option --backend requires a non-empty value." >&2; exit 2; }
      shift
      ;;
    --env-file)
      require_opt_value "$1" "${2:-}"
      cli_env_file="$2"
      shift 2
      ;;
    --env-file=*)
      cli_env_file="${1#*=}"
      [ -n "$cli_env_file" ] || { echo "Option --env-file requires a non-empty value." >&2; exit 2; }
      shift
      ;;
    --dry-run)
      dry_run=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1 (use --help for usage)" >&2
      exit 2
      ;;
  esac
done

bind_url_host() {
  # Validate the bind address and find a usable local URL for wildcard listeners.
  node -e '
    const { isIP } = require("node:net");
    const [variable, host] = process.argv.slice(1);
    if (!host || /\s/.test(host)) {
      console.error(`${variable} must be localhost or a bare IPv4 or IPv6 address.`);
      process.exit(2);
    }
    if (host.toLowerCase() === "localhost") {
      console.log("localhost");
      process.exit(0);
    }
    const family = host.includes("%") ? 0 : isIP(host);
    if (!family) {
      console.error(`${variable} must be localhost or a bare IPv4 or IPv6 address.`);
      process.exit(2);
    }
    const address = family === 6 ? new URL(`http://[${host}]`).hostname : host;
    if (!address.startsWith("127.") && address !== "[::1]") {
      console.error(`WARNING: ${variable}=${host} exposes ReelForge CE beyond loopback.`);
      console.error("CE local-owner has no remote authentication. Require a trusted boundary with authentication, TLS, and network access controls before exposing it.");
    }
    if (address === "0.0.0.0") console.log("127.0.0.1");
    else if (address === "[::]") console.log("[::1]");
    else console.log(address);
  ' -- "$1" "$2"
}

validate_port() {
  local variable="$1"
  local value="$2"
  if [[ ! "$value" =~ ^[0-9]+$ ]] || [ "$value" -lt 1 ] || [ "$value" -gt 65535 ]; then
    echo "${variable} must be an integer between 1 and 65535 (got: '${value}')." >&2
    exit 2
  fi
}

validate_positive_int() {
  local variable="$1"
  local value="$2"
  if [[ ! "$value" =~ ^[0-9]+$ ]] || [ "$value" -lt 1 ]; then
    echo "${variable} must be a positive integer (got: '${value}')." >&2
    exit 2
  fi
}

check_port_available() {
  local label="$1"
  local host="$2"
  local port="$3"
  local override_hint="$4"
  node -e '
    const net = require("node:net");
    const [label, host, portStr, hint] = process.argv.slice(1);
    const port = Number(portStr);
    const server = net.createServer();
    server.unref();
    server.once("error", (err) => {
      if (err && err.code === "EADDRINUSE") {
        console.error(`Error: ${label} port ${host}:${port} is already in use. Free the port or override it (${hint}).`);
      } else {
        console.error(`Error: Cannot bind ${label} on ${host}:${port} (${err ? err.code || err.message : "unknown error"}).`);
      }
      process.exit(1);
    });
    server.listen({ host, port, exclusive: true }, () => {
      server.close(() => process.exit(0));
    });
  ' -- "$label" "$host" "$port" "$override_hint"
}

# Safe UTF-8 line-by-line dotenv loader (OPS-18).
# Never executes shell syntax ($(...), backticks, pipes, semicolons, redirects).
# Preserves process-environment precedence: non-empty existing env vars win.
load_dotenv_safe() {
  local env_path="$1"
  local tmp_parsed
  tmp_parsed="$(mktemp)"
  if ! REELFORGE_DOTENV_PWD="$PWD" node -e '
      const fs = require("node:fs");
      const envPath = process.argv[1];
      const pwd = process.env.REELFORGE_DOTENV_PWD || process.cwd();
      let raw;
      try {
        raw = fs.readFileSync(envPath, "utf8");
      } catch (err) {
        console.error(`Failed to read dotenv file ${envPath}: ${err.message}`);
        process.exit(2);
      }
      if (raw.charCodeAt(0) === 0xfeff) raw = raw.slice(1);
      const lines = raw.split(/\r?\n/);
      const keyRe = /^[A-Za-z_][A-Za-z0-9_]*$/;

      const expandPwdOnly = (text) =>
        text.replace(/(^|[^\\])(\$\{PWD\}|\$PWD(?![A-Za-z0-9_]))/g, (_, prefix) => prefix + pwd);

      for (let i = 0; i < lines.length; i += 1) {
        const lineNo = i + 1;
        const trimmed = lines[i].trim();
        if (!trimmed || trimmed.startsWith("#")) continue;

        let body = trimmed;
        if (body.startsWith("export ") || body.startsWith("export\t")) {
          body = body.slice(6).trimStart();
        }
        const eq = body.indexOf("=");
        if (eq <= 0) {
          console.error(`Invalid dotenv syntax in ${envPath}:${lineNo} (missing KEY=VALUE).`);
          process.exit(2);
        }
        const key = body.slice(0, eq).trim();
        if (!keyRe.test(key)) {
          console.error(`Invalid variable name "${key}" in ${envPath}:${lineNo}.`);
          process.exit(2);
        }
        let rawVal = body.slice(eq + 1).trimStart();
        let value = "";

        if (rawVal.startsWith("\x27")) {
          const end = rawVal.indexOf("\x27", 1);
          if (end < 0) {
            console.error(`Unterminated single-quoted value for ${key} in ${envPath}:${lineNo}.`);
            process.exit(2);
          }
          const tail = rawVal.slice(end + 1).trim();
          if (tail && !tail.startsWith("#")) {
            console.error(`Unexpected trailing characters after quoted value for ${key} in ${envPath}:${lineNo}.`);
            process.exit(2);
          }
          value = rawVal.slice(1, end);
        } else if (rawVal.startsWith("\"")) {
          let closed = false;
          let buf = "";
          let j = 1;
          for (; j < rawVal.length; j += 1) {
            const ch = rawVal[j];
            if (ch === "\\" && j + 1 < rawVal.length) {
              const next = rawVal[j + 1];
              if (next === "n") buf += "\n";
              else if (next === "r") buf += "\r";
              else if (next === "t") buf += "\t";
              else if (next === "\"") buf += "\"";
              else if (next === "\\") buf += "\\";
              else if (next === "$") buf += "\\$";
              else buf += "\\" + next;
              j += 1;
            } else if (ch === "\"") {
              closed = true;
              j += 1;
              break;
            } else {
              buf += ch;
            }
          }
          if (!closed) {
            console.error(`Unterminated double-quoted value for ${key} in ${envPath}:${lineNo}.`);
            process.exit(2);
          }
          const tail = rawVal.slice(j).trim();
          if (tail && !tail.startsWith("#")) {
            console.error(`Unexpected trailing characters after quoted value for ${key} in ${envPath}:${lineNo}.`);
            process.exit(2);
          }
          value = expandPwdOnly(buf).replace(/\\\$/g, "$");
        } else {
          // Strip inline comments preceded by whitespace, preserving values with `#` (e.g. URLs/colors).
          const commentIdx = rawVal.search(/\s+#/);
          const unquoted = (commentIdx >= 0 ? rawVal.slice(0, commentIdx) : rawVal).trim();
          value = expandPwdOnly(unquoted);
        }

        process.stdout.write(`${key}\0${value}\0`);
      }
    ' -- "$env_path" >"$tmp_parsed"; then
    rm -f -- "$tmp_parsed"
    exit 2
  fi

  local key=""
  local val=""
  while IFS= read -r -d '' key && IFS= read -r -d '' val; do
    case "$key" in
      BASH_ENV|ENV|IFS|LD_PRELOAD|LD_LIBRARY_PATH|DYLD_INSERT_LIBRARIES|DYLD_LIBRARY_PATH)
        echo "Warning: ignoring unsafe variable '${key}' in ${env_path}." >&2
        continue
        ;;
    esac
    if [ -z "${!key:-}" ]; then
      printf -v "$key" '%s' "$val"
      export "$key"
    fi
  done <"$tmp_parsed"
  rm -f -- "$tmp_parsed"
}

file_sha256() {
  node -e '
    const fs = require("node:fs");
    const crypto = require("node:crypto");
    const data = fs.readFileSync(process.argv[1]);
    process.stdout.write(crypto.createHash("sha256").update(data).digest("hex"));
  ' -- "$1"
}

is_valid_pgid() {
  [[ "${1:-}" =~ ^[0-9]+$ ]] && [ "$1" -gt 1 ]
}

stop_service_group() {
  local label="$1"
  local pid="$2"
  local pgid="$3"
  local grace="$4"

  [ -n "$pid" ] || return 0
  if ! kill -0 "$pid" >/dev/null 2>&1; then
    wait "$pid" 2>/dev/null || true
    return 0
  fi

  echo "Stopping ${label} (pid=${pid}, pgid=${pgid})..." >&2
  if is_valid_pgid "$pgid"; then
    kill -TERM -- "-${pgid}" >/dev/null 2>&1 || kill -TERM "$pid" >/dev/null 2>&1 || true
  else
    kill -TERM "$pid" >/dev/null 2>&1 || true
  fi

  local deadline=$((SECONDS + grace))
  while kill -0 "$pid" >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "${label} did not exit within ${grace}s; sending SIGKILL to process group..." >&2
      if is_valid_pgid "$pgid"; then
        kill -KILL -- "-${pgid}" >/dev/null 2>&1 || kill -KILL "$pid" >/dev/null 2>&1 || true
      else
        kill -KILL "$pid" >/dev/null 2>&1 || true
      fi
      break
    fi
    sleep 1
  done
  wait "$pid" 2>/dev/null || true
}

cleanup_services() {
  if [ "$cleanup_ran" -eq 1 ]; then
    return 0
  fi
  cleanup_ran=1
  stop_service_group "frontend" "$fe_pid" "$fe_pgid" "$shutdown_grace_seconds"
  stop_service_group "API" "$api_pid" "$api_pgid" "$shutdown_grace_seconds"
}

cleanup_on_exit() {
  local exit_code=$?
  trap - INT TERM EXIT
  cleanup_services
  exit "$exit_code"
}

cleanup_on_signal() {
  local signal_code="$1"
  trap - INT TERM EXIT
  cleanup_services
  exit "$signal_code"
}

trap 'cleanup_on_signal 130' INT
trap 'cleanup_on_signal 143' TERM
trap 'cleanup_on_exit' EXIT

if ! command -v node >/dev/null 2>&1; then
  echo "Node.js is required. Install Node.js 22+ first." >&2
  exit 2
fi

if [ "$dry_run" -eq 0 ]; then
  if ! command -v uv >/dev/null 2>&1; then
    echo "uv is required. Install it first: https://docs.astral.sh/uv/" >&2
    exit 2
  fi

  if ! command -v pnpm >/dev/null 2>&1; then
    echo "Node.js and pnpm are required for the bundled frontend. With Node.js installed, enable pnpm with: corepack enable && corepack prepare pnpm@11.5.0 --activate" >&2
    exit 2
  fi

  if ! command -v curl >/dev/null 2>&1; then
    echo "curl is required for the local API health check." >&2
    exit 2
  fi
fi

env_file="${cli_env_file:-.env}"
if [ -n "$cli_env_file" ]; then
  if [ ! -f "$env_file" ]; then
    echo "Specified env file does not exist: ${env_file}" >&2
    exit 2
  fi
elif [ ! -f "$env_file" ] && [ "$dry_run" -eq 0 ]; then
  if [ -f ".env.example" ]; then
    cp .env.example .env
    echo "Created .env from .env.example."
    echo "Edit .env and set NEWAPI_BASE_URL / NEWAPI_API_KEY for generation features."
  else
    echo ".env.example is missing; continuing with shell environment only." >&2
  fi
fi

# Capture process-level overrides before safe dotenv loading.
env_backend_override="${DRAMACLAW_CHAT_BACKEND:-}"
env_legacy_backend_override="${SUPERTALE_CHAT_BACKEND:-}"

if [ -f "$env_file" ]; then
  load_dotenv_safe "$env_file"
fi

# Precedence: CLI argument > process environment > dotenv > built-in default.
api_host="${cli_api_host:-${NOVELVIDEO_API_HOST:-127.0.0.1}}"
api_port="${cli_api_port:-${NOVELVIDEO_API_PORT:-8780}}"
frontend_host="${cli_fe_host:-${SUPERTALE_FE_HOST:-127.0.0.1}}"
frontend_port="${cli_fe_port:-${SUPERTALE_FE_PORT:-5173}}"
api_ready_timeout="${cli_api_ready_timeout:-${NOVELVIDEO_API_READY_TIMEOUT:-90}}"
shutdown_grace_seconds="${SUPERTALE_SHUTDOWN_GRACE_SECONDS:-15}"

validate_port NOVELVIDEO_API_PORT "$api_port"
validate_port SUPERTALE_FE_PORT "$frontend_port"
validate_positive_int NOVELVIDEO_API_READY_TIMEOUT "$api_ready_timeout"
validate_positive_int SUPERTALE_SHUTDOWN_GRACE_SECONDS "$shutdown_grace_seconds"

api_url_host="$(bind_url_host NOVELVIDEO_API_HOST "$api_host")"
frontend_url_host="$(bind_url_host SUPERTALE_FE_HOST "$frontend_host")"

is_loopback_host() {
  case "${1:-}" in
    localhost|127.*|::1|"[::1]") return 0 ;;
    *) return 1 ;;
  esac
}

if [ "$api_port" = "$frontend_port" ] && {
  [ "$api_host" = "$frontend_host" ] \
    || [ "$api_url_host" = "$frontend_url_host" ] \
    || { is_loopback_host "$api_url_host" && is_loopback_host "$frontend_url_host"; } \
    || [ "$api_host" = "0.0.0.0" ] || [ "$frontend_host" = "0.0.0.0" ] \
    || [ "$api_host" = "::" ] || [ "$frontend_host" = "::" ];
}; then
  echo "API (${api_host}:${api_port}) and frontend (${frontend_host}:${frontend_port}) cannot share the same port." >&2
  exit 2
fi

# Force standalone CE mode. Empty strings intentionally override any .env values.
export ST_EDITION=ce
export ST_CONTROL_PLANE_DSN=
export ST_REDIS_URL=
export ST_CELERY_BROKER_URL=
export ST_CELERY_RESULT_BACKEND=
export NOVELVIDEO_API_HOST="$api_host"
export NOVELVIDEO_API_PORT="$api_port"
export NOVELVIDEO_API_URL="http://${api_url_host}:${api_port}"
export DRAMACLAW_API_URL="$NOVELVIDEO_API_URL"
export SUPERTALE_API_URL="$NOVELVIDEO_API_URL"
export SUPERTALE_FE_HOST="$frontend_host"
export SUPERTALE_FE_PORT="$frontend_port"
# Keep runtime downloads and project files inside the local CE storage roots.
export NOVELVIDEO_DATA_ROOT="${NOVELVIDEO_DATA_ROOT:-$root_dir}"
export NOVELVIDEO_STATE_DIR="${NOVELVIDEO_STATE_DIR:-$NOVELVIDEO_DATA_ROOT/state}"
export NOVELVIDEO_OUTPUT_DIR="${NOVELVIDEO_OUTPUT_DIR:-$NOVELVIDEO_DATA_ROOT/output}"
export NOVELVIDEO_RUNTIME_DIR="${NOVELVIDEO_RUNTIME_DIR:-$NOVELVIDEO_DATA_ROOT/runtime}"

backend="${cli_backend:-${env_backend_override:-${DRAMACLAW_CHAT_BACKEND:-${env_legacy_backend_override:-${SUPERTALE_CHAT_BACKEND:-hermes}}}}}"
backend="$(printf '%s' "$backend" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
export DRAMACLAW_CHAT_BACKEND="${backend:-hermes}"
case "$DRAMACLAW_CHAT_BACKEND" in
  hermes|codex) ;;
  *)
    echo "Set DRAMACLAW_CHAT_BACKEND to hermes or codex in .env or --backend (current: $backend)." >&2
    exit 2
    ;;
esac

# Derive Vite proxy target from the same resolved API URL unless explicitly set.
if [ "$NOVELVIDEO_API_URL" != "http://127.0.0.1:8780" ]; then
  export VITE_API_URL="${VITE_API_URL:-$NOVELVIDEO_API_URL}"
fi

if [ "$dry_run" -eq 1 ]; then
  printf 'NOVELVIDEO_API_HOST=%s\n' "$api_host"
  printf 'NOVELVIDEO_API_PORT=%s\n' "$api_port"
  printf 'NOVELVIDEO_API_URL=%s\n' "$NOVELVIDEO_API_URL"
  printf 'SUPERTALE_FE_HOST=%s\n' "$frontend_host"
  printf 'SUPERTALE_FE_PORT=%s\n' "$frontend_port"
  printf 'FRONTEND_URL=http://%s:%s\n' "$frontend_url_host" "$frontend_port"
  printf 'VITE_API_URL=%s\n' "${VITE_API_URL:-$NOVELVIDEO_API_URL}"
  printf 'DRAMACLAW_CHAT_BACKEND=%s\n' "$DRAMACLAW_CHAT_BACKEND"
  printf 'NOVELVIDEO_API_READY_TIMEOUT=%s\n' "$api_ready_timeout"
  exit 0
fi

case "$DRAMACLAW_CHAT_BACKEND" in
  hermes)
    export HERMES_CLI_PATH="${HERMES_CLI_PATH:-${HERMES_ENV_DIR:-$root_dir/.cache/hermes-venv}/bin/hermes}"
    bash "$root_dir/scripts/setup-hermes.sh"
    ;;
  codex)
    codex_bin="$(bash "$root_dir/scripts/setup-codex.sh")"
    export CODEX_BIN="$codex_bin"
    ;;
esac

if [ "${NEWAPI_API_KEY:-}" = "your_newapi_token" ] || [ -z "${NEWAPI_API_KEY:-}" ]; then
  echo "Warning: NEWAPI_API_KEY is not configured. API can start, but AI generation will fail." >&2
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Warning: ffmpeg is not on PATH. Video/audio processing may fail." >&2
fi

echo "Checking/installing dependencies with uv sync --group dev ..."
uv sync --group dev --no-install-package openai-codex-cli-bin

# OPS-15: track frontend/pnpm-lock.yaml SHA-256 fingerprint so lockfile changes
# automatically trigger a frozen reinstall instead of only checking node_modules.
fe_lockfile="frontend/pnpm-lock.yaml"
fe_lock_stamp="frontend/node_modules/.reelforge-pnpm-lock.sha256"
if [ -f "$fe_lockfile" ]; then
  fe_lock_hash="$(file_sha256 "$fe_lockfile")"
  installed_lock_hash=""
  if [ -f "$fe_lock_stamp" ]; then
    installed_lock_hash="$(tr -d '[:space:]' < "$fe_lock_stamp" 2>/dev/null || true)"
  fi
  if [ ! -d "frontend/node_modules" ] || [ "$installed_lock_hash" != "$fe_lock_hash" ]; then
    echo "Installing frontend dependencies with pnpm install --frozen-lockfile ..."
    (cd frontend && pnpm install --frozen-lockfile)
    if [ -d "frontend/node_modules" ]; then
      printf '%s\n' "$fe_lock_hash" > "$fe_lock_stamp"
    fi
  fi
elif [ ! -d "frontend/node_modules" ]; then
  echo "Installing frontend dependencies with pnpm install ..."
  (cd frontend && pnpm install)
fi

check_port_available "API" "$api_host" "$api_port" "--api-port / NOVELVIDEO_API_PORT"
check_port_available "Frontend" "$frontend_host" "$frontend_port" "--fe-port / SUPERTALE_FE_PORT"

api_ready_url="${NOVELVIDEO_API_URL}/api/v1/config"
echo "Starting ReelForge CE API at ${NOVELVIDEO_API_URL}/api/v1 (bind: ${api_host})"
echo "Health check: ${api_ready_url}"
# Launch each service in its own process group (PGID == PID) so cleanup only
# reaps processes started by this launcher (OPS-10).
set -m
uv run --no-sync novelvideo api --host "$api_host" --port "$api_port" </dev/null &
api_pid="$!"
api_pgid="$api_pid"
set +m

echo "Waiting for API readiness..."
api_ready_deadline=$((SECONDS + api_ready_timeout))
until curl -fsS --noproxy '*' --max-time 2 "$api_ready_url" >/dev/null 2>&1; do
  if ! kill -0 "$api_pid" >/dev/null 2>&1; then
    api_rc=0
    wait "$api_pid" 2>/dev/null || api_rc=$?
    [ "$api_rc" -eq 0 ] && api_rc=1
    api_pid=""
    api_pgid=""
    echo "API process exited before becoming ready (exit code: ${api_rc})." >&2
    exit "$api_rc"
  fi
  if [ "$SECONDS" -ge "$api_ready_deadline" ]; then
    echo "API did not become ready within ${api_ready_timeout}s: ${api_ready_url}" >&2
    exit 1
  fi
  sleep 1
done
echo "API is ready."

echo "Starting ReelForge CE frontend at http://${frontend_url_host}:${frontend_port} (bind: ${frontend_host})"
set -m
(
  cd frontend
  exec pnpm dev --host "$frontend_host" --port "$frontend_port"
) </dev/null &
fe_pid="$!"
fe_pgid="$fe_pid"
set +m

echo "Press Ctrl+C to stop."

while true; do
  if ! kill -0 "$api_pid" >/dev/null 2>&1; then
    first_exit_code=0
    wait "$api_pid" 2>/dev/null || first_exit_code=$?
    [ "$first_exit_code" -eq 0 ] && first_exit_code=1
    api_pid=""
    api_pgid=""
    echo "API process exited unexpectedly (exit code: ${first_exit_code}). Stopping frontend..." >&2
    exit "$first_exit_code"
  fi
  if ! kill -0 "$fe_pid" >/dev/null 2>&1; then
    first_exit_code=0
    wait "$fe_pid" 2>/dev/null || first_exit_code=$?
    [ "$first_exit_code" -eq 0 ] && first_exit_code=1
    fe_pid=""
    fe_pgid=""
    echo "Frontend process exited unexpectedly (exit code: ${first_exit_code}). Stopping API..." >&2
    exit "$first_exit_code"
  fi
  sleep 1
done
