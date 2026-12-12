#!/usr/bin/env bash
# Start the HT app if it isn't already running, then open it in the browser.
# Runs detached from any terminal, so closing VS Code / a terminal doesn't stop it. Output goes to app.log.
cd "$(dirname "$0")"
URL="http://127.0.0.1:8060/"
PY=/home/chris/micromamba/bin/python3
[ -x "$PY" ] || PY=python3   # new laptop: whatever python3 is on the PATH
if ! curl -s -o /dev/null "$URL"; then
    setsid nohup "$PY" app.py >> app.log 2>&1 < /dev/null &
    for i in $(seq 1 30); do curl -s -o /dev/null "$URL" && break; sleep 1; done
fi
xdg-open "$URL" >/dev/null 2>&1 &
