#!/bin/sh
# AC1 check for the pipeline LaunchAgent (manual, touches the real system):
#   1. install-agent (skip with --no-install),
#   2. launchctl print shows the agent and its state,
#   3. within 3 minutes `tiktokpars-pipeline status --json` shows a heartbeat
#      younger than 60 s and at least one distill item done.
# Exit 0 = OK, 1 = not reached in time.
set -eu
REPO=$(cd "$(dirname "$0")/.." && pwd)
BIN="$REPO/.venv/bin/tiktokpars-pipeline"
PY="$REPO/.venv/bin/python"
LABEL=com.tiktokpars.pipeline

if [ "${1:-}" != "--no-install" ]; then
    "$BIN" install-agent
fi

echo "--- launchctl print gui/$(id -u)/$LABEL"
launchctl print "gui/$(id -u)/$LABEL" | grep -E '^\s*(state|pid|last exit code) =' || {
    echo "агент не загружен"; exit 1; }

i=0
while [ $i -lt 18 ]; do
    if "$BIN" status --json | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
age = d["heartbeat_age_s"]
done = d["counts"].get("distill", {}).get("done", 0)
print(f"пульс: {age} с, distill done: {done}")
sys.exit(0 if age is not None and age < 60 and done >= 1 else 1)
'; then
        echo "OK"
        exit 0
    fi
    i=$((i + 1))
    sleep 10
done
echo "FAIL: за 3 мин нет пульса <60 с и/или готовой выжимки (см. data/logs/pipeline.log)"
exit 1
