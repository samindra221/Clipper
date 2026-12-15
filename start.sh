#!/usr/bin/env bash
# One-command launcher for macOS and Linux:  bash start.sh
cd "$(dirname "$0")" || exit 1

command -v python3 >/dev/null 2>&1 || { echo "Python 3 was not found. Install it from https://www.python.org/downloads/"; exit 1; }
command -v ffmpeg  >/dev/null 2>&1 || { echo "ffmpeg was not found. macOS: brew install ffmpeg   Linux: sudo apt install ffmpeg"; exit 1; }

if [ ! -d .venv ]; then
  echo "First run: setting up a private Python environment..."
  python3 -m venv .venv || { echo "Could not create .venv (on Debian/Ubuntu: sudo apt install python3-venv)"; exit 1; }
fi
.venv/bin/python -c "import yt_dlp" >/dev/null 2>&1 || .venv/bin/python -m pip install -q -U -r requirements.txt || exit 1

echo "Starting Clipper... your browser will open. Press Ctrl+C here to stop."
exec .venv/bin/python webui.py "$@"
