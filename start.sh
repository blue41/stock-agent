#!/bin/bash
# Start the stock-agent web app: ./start.sh   (stats at http://localhost:8642, dashboard at /dashboard)
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "First run: creating virtualenv and installing…"
  python3 -m venv .venv && .venv/bin/pip install -q -e .
fi
exec .venv/bin/uvicorn stock_agent.web.app:app --port "${PORT:-8642}"
