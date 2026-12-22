@echo off
REM Double-click to start CodeSkate on Windows. Needs Python 3.11+ from python.org.
cd /d "%~dp0"
if not exist .venv (
  echo First run: setting things up, this takes a minute...
  py -3 -m venv .venv || python -m venv .venv
  .venv\Scripts\python -m pip install -q --upgrade pip
  .venv\Scripts\python -m pip install -q -e .
)
start "" http://localhost:8000
.venv\Scripts\python -m uvicorn app:app --app-dir web --port 8000
