#!/usr/bin/env sh
# Start CodeSkate on Mac or Linux:  ./start.sh   (needs Python 3.11+)
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "First run: setting things up, this takes a minute..."
  python3 -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -e .
fi
( sleep 2; (command -v open >/dev/null && open http://localhost:8000) || (command -v xdg-open >/dev/null && xdg-open http://localhost:8000) ) >/dev/null 2>&1 &
exec .venv/bin/python -m uvicorn app:app --app-dir web --port 8000
