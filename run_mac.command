#!/bin/bash
set -e
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
cd "$(dirname "$0")"

# Stop any previous instance of this project on port 8787
pids=$(lsof -ti tcp:8787 2>/dev/null || true)
if [ -n "$pids" ]; then
  kill $pids 2>/dev/null || true
  sleep 0.4
fi

if [ ! -d ".venv" ]; then
  echo "در حال ساخت محیط مجازی و نصب پیش‌نیازها..."
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt
fi

.venv/bin/python app.py
