#!/usr/bin/env bash
# ./start.sh           start the player and open it in the browser
# ./start.sh --update  get the newest yt-dlp first (do this if songs stop playing)
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -q -r requirements.txt
elif [ "$1" = "--update" ]; then
  .venv/bin/python -m pip install -q -U -r requirements.txt
fi
(sleep 1; xdg-open http://127.0.0.1:8770 >/dev/null 2>&1) &
exec .venv/bin/python server.py
