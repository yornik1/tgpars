#!/usr/bin/env python3
"""Stand-in for the ``claude`` CLI in tests (selected through TT_CLAUDE_BIN).

Replays the real stream-json sample ``stream_lean_haiku.jsonl`` with the answer
text swapped. FAKE_CLAUDE_MODE picks the behaviour:

  good           answer {"ok": true}
  bad_then_good  1st call prose, 2nd call {"ok": true} (counter in FAKE_CLAUDE_DIR)
  bad            always prose
  sleep          never answers (pid written to FAKE_CLAUDE_DIR/pid)
  nologin        is_error result "Not logged in · Please run /login", exit 1
  badflag        "error: unknown option '--frobnicate'" on stderr, exit 1

Each call dumps its argv, env and stdin to FAKE_CLAUDE_DIR/call-N.json.
"""

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = Path(os.environ["FAKE_CLAUDE_DIR"])
MODE = os.environ.get("FAKE_CLAUDE_MODE", "good")

n = len(list(OUT.glob("call-*.json"))) + 1
(OUT / f"call-{n}.json").write_text(json.dumps({
    "argv": sys.argv,
    "env": dict(os.environ),
    "stdin": sys.stdin.read(),
    "cwd": os.getcwd(),
}))

if MODE == "sleep":
    (OUT / "pid").write_text(str(os.getpid()))
    time.sleep(3600)
if MODE == "badflag":
    print("error: unknown option '--frobnicate'", file=sys.stderr)
    sys.exit(1)

answer = '{"ok": true}'
if MODE == "bad" or (MODE == "bad_then_good" and n == 1):
    answer = "Sure! The video is about trading, it looks useful."
is_error = MODE == "nologin"
if is_error:
    answer = "Not logged in · Please run /login"

for line in (HERE / "stream_lean_haiku.jsonl").read_text().splitlines():
    event = json.loads(line)
    if event["type"] == "assistant":
        event["message"]["content"] = [{"type": "text", "text": answer}]
    elif event["type"] == "result":
        event["result"] = answer
        event["is_error"] = is_error
        event["subtype"] = "success"
    print(json.dumps(event, ensure_ascii=False), flush=True)
sys.exit(1 if is_error else 0)
