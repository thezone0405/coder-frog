#!/usr/bin/env bash
# Provision the Linux virtualenv used for mutation testing (scripts/CLAUDE.md §8.5).
#
# mutmut needs os.fork, so on Windows it runs in WSL2 against this same
# checkout. This script creates ~/.venvs/coder-frog with the same Python
# version as the Windows .venv and installs exactly what poetry.lock pins.
# No sudo needed: uv installs per user. Safe to re-run; it re-syncs only when
# poetry.lock changed.
#
# From PowerShell:
#   wsl.exe -d Ubuntu --cd "/mnt/c/<path to repo>" --exec bash scripts/wsl_setup.sh
# From Git Bash, stop it rewriting the /mnt/c path first:
#   MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu --cd "/mnt/c/<path to repo>" --exec bash scripts/wsl_setup.sh
set -euo pipefail

# Must run inside WSL/Linux. Under Git Bash or MSYS it would install Windows
# binaries into the Windows profile instead.
if [ "$(uname -s)" != "Linux" ]; then
  echo "wsl_setup.sh must run inside WSL (Linux), but this shell is $(uname -s)." >&2
  echo "Run it through wsl.exe; see the commands at the top of this script." >&2
  exit 1
fi

UV_VERSION="0.13.10"
POETRY_VERSION="2.5.2"
PYTHON_VERSION="3.12.2"
VENV="${HOME}/.venvs/coder-frog"
STAMP="${VENV}/.poetry-lock.sha256"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO}"
export PATH="${HOME}/.local/bin:${PATH}"

if ! command -v uv >/dev/null || [ "$(uv --version | awk '{print $2}')" != "${UV_VERSION}" ]; then
  echo "==> Installing uv ${UV_VERSION} into ~/.local/bin"
  curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" | env UV_NO_MODIFY_PATH=1 sh
fi

echo "==> Python ${PYTHON_VERSION}"
uv python install "${PYTHON_VERSION}"

if [ ! -x "${VENV}/bin/python" ] || [ "$("${VENV}/bin/python" -c 'import platform; print(platform.python_version())')" != "${PYTHON_VERSION}" ]; then
  echo "==> Creating ${VENV}"
  rm -rf "${VENV}"
  uv venv --python "${PYTHON_VERSION}" "${VENV}"
fi

if ! uv tool list 2>/dev/null | grep -q "^poetry v${POETRY_VERSION}$"; then
  echo "==> Installing Poetry ${POETRY_VERSION} (uv tool)"
  uv tool install --force --python "${PYTHON_VERSION}" "poetry==${POETRY_VERSION}"
fi

LOCK_SHA="$(sha256sum poetry.lock | awk '{print $1}')"
if [ -f "${STAMP}" ] && [ "$(cat "${STAMP}")" = "${LOCK_SHA}" ]; then
  echo "==> ${VENV} already matches poetry.lock"
  exit 0
fi

echo "==> Installing locked dependencies into ${VENV}"
# Use the WSL venv, never the Windows .venv in the checkout. --no-root: an
# editable install would make tests import the original src/ instead of the
# mutated copy that mutmut builds under mutants/.
VIRTUAL_ENV="${VENV}" \
POETRY_VIRTUALENVS_CREATE=false \
POETRY_VIRTUALENVS_IN_PROJECT=false \
  poetry sync --with dev --no-root --no-interaction

"${VENV}/bin/python" -c "import importlib.metadata as m, mutmut, pytest, pytest_bdd; print('mutmut', m.version('mutmut'))"
echo "${LOCK_SHA}" > "${STAMP}"
echo "==> Done"
