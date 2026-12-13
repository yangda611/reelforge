#!/usr/bin/env bash
# Install or verify the Hermes fork ReelForge requires.
#
# Not from PyPI. A release keeps the same version string as the fork and then
# drops the `_meta` extension the per-turn credential travels in, so every turn
# fails closed and reports it as a connection error — with the gateway seeing
# no request at all. `hermes --version` cannot tell the two apart, which is why
# this checks behaviour instead.
#
# Not `uv tool install` either: upstream refuses to build a wheel or sdist on
# purpose ("distributed via the shell installer, Docker image, or Nix"), so an
# editable install from a clone is the supported path a pinned ref can use.
# This mirrors what the Dockerfile does, so a developer's environment and the
# image agree.
set -euo pipefail

root_dir="$(cd "$(dirname "$0")/.." && pwd)"
mode="${1:-install}"

# Use the same public repo as Docker so a fresh install needs no SSH key.
HERMES_REPO="${HERMES_REPO:-https://github.com/dramaclaw/hermes-agent.git}"
HERMES_REF="${HERMES_REF:-brainclaw/evidence-plane}"
HERMES_EXPECTED_SHA="${HERMES_EXPECTED_SHA:-}"
HERMES_SOURCE_DIR="${HERMES_SOURCE_DIR:-$root_dir/.cache/hermes-agent}"
HERMES_ENV_DIR="${HERMES_ENV_DIR:-$root_dir/.cache/hermes-venv}"
HERMES_PYTHON="${HERMES_PYTHON:-$HERMES_ENV_DIR/bin/python}"
explicit_base_python="${HERMES_BASE_PYTHON:-}"
HERMES_BASE_PYTHON="${HERMES_BASE_PYTHON:-$root_dir/.venv/bin/python}"
HERMES_CLI_PATH="${HERMES_CLI_PATH:-$HERMES_ENV_DIR/bin/hermes}"

# OPS-07: Only Python 3.11 and 3.12 match pyproject.toml (requires-python >=3.11,<3.13).
is_supported_python() {
  local py="${1:-}"
  [ -n "$py" ] && [ -x "$py" ] || return 1
  "$py" -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] < (3, 13) else 1)' >/dev/null 2>&1
}

python_version_label() {
  local py="${1:-}"
  "$py" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}")' 2>/dev/null || echo "unknown"
}

resolve_base_python() {
  if [ -n "$explicit_base_python" ]; then
    if is_supported_python "$explicit_base_python"; then
      printf '%s\n' "$explicit_base_python"
      return 0
    fi
    local actual="not executable"
    if [ -x "$explicit_base_python" ]; then
      actual="$(python_version_label "$explicit_base_python")"
    fi
    echo "HERMES_BASE_PYTHON=${explicit_base_python} is unsupported (${actual}); Python 3.11 or 3.12 is required." >&2
    return 2
  fi

  local candidate=""
  for candidate in \
    "$root_dir/.venv/bin/python" \
    "$root_dir/.venv/Scripts/python.exe" \
    "$(command -v python3.12 2>/dev/null || true)" \
    "$(command -v python3.11 2>/dev/null || true)" \
    "$(command -v python3 2>/dev/null || true)" \
    "$(command -v python 2>/dev/null || true)"; do
    if is_supported_python "$candidate"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done

  if command -v uv >/dev/null 2>&1; then
    candidate="$(uv python find '>=3.11,<3.13' 2>/dev/null || true)"
    if is_supported_python "$candidate"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  fi

  echo "Hermes requires Python 3.11 or 3.12 (requires-python >=3.11,<3.13), but no supported interpreter was found on PATH." >&2
  echo "Install Python 3.12 (e.g. 'uv python install 3.12') or set HERMES_BASE_PYTHON to a Python 3.11/3.12 binary." >&2
  return 2
}

# OPS-14: Verify the checked-out commit against HERMES_EXPECTED_SHA when configured.
verify_expected_sha() {
  local actual_sha="$1"
  [ -n "$HERMES_EXPECTED_SHA" ] || return 0
  case "$HERMES_EXPECTED_SHA" in
    *[!0-9a-fA-F]*)
      echo "Invalid HERMES_EXPECTED_SHA '${HERMES_EXPECTED_SHA}': expected hexadecimal commit SHA." >&2
      return 1
      ;;
  esac
  if [ "${#HERMES_EXPECTED_SHA}" -lt 7 ] || [ "${#HERMES_EXPECTED_SHA}" -gt 40 ]; then
    echo "Invalid HERMES_EXPECTED_SHA '${HERMES_EXPECTED_SHA}': expected 7-40 hex characters." >&2
    return 1
  fi
  local expected_lc actual_lc
  expected_lc="$(printf '%s' "$HERMES_EXPECTED_SHA" | tr '[:upper:]' '[:lower:]')"
  actual_lc="$(printf '%s' "$actual_sha" | tr '[:upper:]' '[:lower:]')"
  case "$actual_lc" in
    "$expected_lc"*) return 0 ;;
    *)
      echo "Hermes commit mismatch: expected '${expected_lc}', checked out '${actual_lc}' (ref=${HERMES_REF})." >&2
      return 1
      ;;
  esac
}

if [ "$mode" = "--resolve-python" ]; then
  resolve_base_python
  exit $?
fi

# The property this deployment actually depends on: does `_meta` survive the
# ACP router? Probed in the interpreter that will run the worker.
fork_is_installed() {
  "$HERMES_PYTHON" - <<'PY' 2>/dev/null
import sys
try:
    from acp_adapter.server import _recover_turn_meta
    if _recover_turn_meta({"session_id": "s", "dramaclaw.probe": "v"}).get(
            "dramaclaw.probe") != "v":
        sys.exit(1)
    from agent.gateway_credential import apply_to_headers, refuse_foreign_endpoint  # noqa: F401
except Exception:
    sys.exit(1)
PY
}

freezone_runtime_is_ready() {
  "$HERMES_PYTHON" "$root_dir/deploy/verify_freezone_runtime.py"
}

install_freezone_dependencies() {
  uv pip install --python "$HERMES_PYTHON" -r "$root_dir/deploy/hermes-freezone-requirements.txt"
  freezone_runtime_is_ready
}

if [ ! -x "$HERMES_PYTHON" ]; then
  if [ "$mode" = "--check" ] || [ "$mode" = "check" ]; then
    echo "Hermes isolated environment is not installed: $HERMES_ENV_DIR" >&2
    exit 1
  fi
  command -v uv >/dev/null 2>&1 || {
    echo "uv is required: https://docs.astral.sh/uv/" >&2; exit 2; }
  HERMES_BASE_PYTHON="$(resolve_base_python)"
  echo "Creating isolated Hermes environment at $HERMES_ENV_DIR using ${HERMES_BASE_PYTHON} ($(python_version_label "$HERMES_BASE_PYTHON")) ..."
  uv venv --python "$HERMES_BASE_PYTHON" "$HERMES_ENV_DIR"
fi

if fork_is_installed; then
  if [ "$mode" = "--check" ] || [ "$mode" = "check" ]; then
    freezone_runtime_is_ready
  else
    install_freezone_dependencies
  fi
  echo "Hermes fork is installed ($("$HERMES_CLI_PATH" --version 2>/dev/null | head -n 1))."
  exit 0
fi

if [ "$mode" = "--check" ] || [ "$mode" = "check" ]; then
  if [ -x "$HERMES_CLI_PATH" ]; then
    echo "A Hermes is installed, but it is not the fork: it drops the _meta" >&2
    echo "extension the per-turn credential travels in, so every turn would" >&2
    echo "fail closed. Run: scripts/setup-hermes.sh" >&2
  else
    echo "Hermes is not installed. Run: scripts/setup-hermes.sh" >&2
  fi
  exit 1
fi

command -v git >/dev/null 2>&1 || { echo "git is required." >&2; exit 2; }
command -v uv  >/dev/null 2>&1 || {
  echo "uv is required: https://docs.astral.sh/uv/" >&2; exit 2; }
[ -n "$HERMES_REF" ] || { echo "HERMES_REF must not be empty." >&2; exit 2; }

if [ -d "$HERMES_SOURCE_DIR/.git" ]; then
  echo "Updating $HERMES_SOURCE_DIR to $HERMES_REF ..."
  git -C "$HERMES_SOURCE_DIR" fetch --quiet origin "$HERMES_REF"
  git -C "$HERMES_SOURCE_DIR" checkout --quiet FETCH_HEAD
else
  echo "Cloning $HERMES_REPO@$HERMES_REF ..."
  git clone --progress --branch "$HERMES_REF" "$HERMES_REPO" "$HERMES_SOURCE_DIR" \
    || { git clone --progress "$HERMES_REPO" "$HERMES_SOURCE_DIR"
         git -C "$HERMES_SOURCE_DIR" checkout --quiet "$HERMES_REF"; }
fi

installed_sha="$(git -C "$HERMES_SOURCE_DIR" rev-parse HEAD)"
verify_expected_sha "$installed_sha"
if [ -d "$HERMES_ENV_DIR" ]; then
  printf '%s\n' "$installed_sha" > "$HERMES_ENV_DIR/hermes-agent.sha"
  printf '%s\n' "$HERMES_REF" > "$HERMES_ENV_DIR/hermes-agent.ref"
fi

uv pip install --python "$HERMES_PYTHON" -e "$HERMES_SOURCE_DIR[acp]"
HERMES_SOURCE_DIR="$HERMES_SOURCE_DIR" "$HERMES_PYTHON" "$root_dir/deploy/patch_hermes_acp_toolsets.py"

if ! fork_is_installed; then
  echo "Install finished, but the result is not the fork — _meta does not" >&2
  echo "survive the ACP router. Check $HERMES_SOURCE_DIR@$installed_sha." >&2
  exit 1
fi

install_freezone_dependencies

echo "Hermes fork ready: ${installed_sha:0:12} ($("$HERMES_CLI_PATH" --version 2>/dev/null | head -n 1))"
