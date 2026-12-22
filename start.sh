#!/usr/bin/env sh
# Start CodeSkate on Mac or Linux:  ./start.sh   (needs Python 3.11+)
set -e
cd "$(dirname "$0")"

# macOS ships Python 3.9, which is too old. Pick the newest 3.11+ available.
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.11 or newer is needed. Install it from https://www.python.org/downloads/ and run this again."
  exit 1
fi

if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  echo "First run: setting things up with $PY, this takes a minute..."
  rm -rf .venv
  "$PY" -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -e .
fi

echo "CodeSkate is running at http://localhost:8000  (close this window or press Ctrl+C to stop)"
( sleep 2; (command -v open >/dev/null && open http://localhost:8000) || (command -v xdg-open >/dev/null && xdg-open http://localhost:8000) ) >/dev/null 2>&1 &
exec .venv/bin/python -m uvicorn app:app --app-dir web --port 8000
