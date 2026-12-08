#!/usr/bin/env bash
# Install (first run only) and start once. Linux or macOS, Python 3.10 or newer.
#   ./run.sh           start on http://127.0.0.1:8011
#   ./run.sh 9000      another port
# With no API key it runs on the recorded answers that ship with the repository: no account, no network, no cost.
set -euo pipefail
cd "$(dirname "$0")"
PORT="${1:-${PORT:-8011}}"

PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "once needs Python 3.10 or newer."
  echo "  Ubuntu / Debian:  sudo apt install python3 python3-venv"
  echo "  Fedora:           sudo dnf install python3"
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up in .venv ..."
  if "$PY" -m venv .venv >/dev/null 2>&1; then
    .venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements.txt \
      || echo "note: the Anthropic SDK could not be installed (offline?). once still runs on its recorded answers."
  else
    rm -rf .venv
    echo "note: this Python has no venv module (Ubuntu / Debian: sudo apt install python3-venv)."
    echo "      Continuing with the system Python, on recorded answers."
  fi
fi
RUN="$PY"
[ -x .venv/bin/python ] && RUN=".venv/bin/python"

if [ ! -f .env ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
  if command -v claude >/dev/null 2>&1 && [ -z "${ONCE_PROVIDER:-}" ] && [ -z "${ONCE_MODE:-}" ]; then
    echo "No API key, but Claude Code is installed: live answers go through it."
    echo "To use only the recorded answers instead:  ONCE_MODE=replay ./run.sh"
  else
    echo "No API key: running on recorded answers (the page shows REPLAY)."
    echo "For live answers: cp .env.example .env, put your Anthropic API key in it, and start again."
  fi
fi

"$RUN" app.py preflight --offline --port "$PORT" || { echo; echo "The check above found a problem. Nothing was started."; exit 1; }
echo
echo "once is starting.  Console: http://127.0.0.1:$PORT    Pitch: http://127.0.0.1:$PORT/#pitch    Ctrl+C stops it."
exec "$RUN" app.py serve --port "$PORT"
