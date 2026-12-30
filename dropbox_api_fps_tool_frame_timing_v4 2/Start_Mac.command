#!/bin/zsh
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v ffmpeg >/dev/null; then
  echo 'FFmpeg missing. Run: brew install ffmpeg'
  read -k 1 '?Press a key to exit...'
  exit 1
fi
if [ ! -d .venv ]; then
  echo 'Installing Dropbox SDK into local virtual environment (first run only)...'
  python3 -m venv .venv || exit 1
  .venv/bin/python -m pip install --upgrade pip dropbox || exit 1
fi
# Defaults to existing cloud folder; accepts command-line overrides.
.venv/bin/python -u dropbox_api_fps.py "$@"
echo 'Tool finished.'
read -k 1 '?Press a key to exit...'
