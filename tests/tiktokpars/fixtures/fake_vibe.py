#!/usr/bin/env python3
"""Stand-in for the ``vibe`` CLI in tests (selected through TT_VIBE_BIN).

Mimics ``vibe -p --output json --output-dir DIR``: prints the session journal (a JSON
list of entries) and writes DIR/export.json with usage and the outcome, in the shape
Vibe 3.1.5 produces. FAKE_VIBE_MODE picks the behaviour:

  good           answer {"ok": true}
  bad_then_good  1st call prose, 2nd call {"ok": true} (counter in FAKE_CLAUDE_DIR)
  badmodel       "Error: Unknown model" on stderr, outcome usage_error, exit 1
  infra          the model API failed after retries: outcome infrastructure_failure, exit 2
  sleep          never answers

Each call dumps its argv, env, stdin, cwd and the system prompt file to
FAKE_CLAUDE_DIR/call-N.json.
"""

import json
import os
import sys
import time
from pathlib import Path

OUT = Path(os.environ["FAKE_CLAUDE_DIR"])
MODE = os.environ.get("FAKE_VIBE_MODE", "good")
argv = sys.argv


def flag(name):
    return argv[argv.index(name) + 1] if name in argv else None


n = len(list(OUT.glob("call-*.json"))) + 1
STDIN = sys.stdin.read()
system_file = flag("--system-prompt-file")
(OUT / f"call-{n}.json").write_text(json.dumps({
    "argv": argv,
    "env": dict(os.environ),
    "stdin": STDIN,
    "cwd": os.getcwd(),
    "system": Path(system_file).read_text() if system_file else None,
}))

out_dir = Path(flag("--output-dir"))
out_dir.mkdir(parents=True, exist_ok=True)


def export(outcome, usage=None, error=None):
    (out_dir / "export.json").write_text(json.dumps({
        "outcome": outcome, "stop_reason": None, "error": error, "session_id": "s1",
        "usage": usage, "cost_usd": 0.0 if usage else None, "steps": 1,
    }))


if MODE == "sleep":
    time.sleep(3600)
if MODE == "badmodel":
    msg = f"Unknown model: {flag('--model')}. Available: deepseek-v4-1-flash-1017"
    export("usage_error", error={"message": msg, "code": None})
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)

if MODE == "infra":
    msg = "vibe -p: the Mistral API could not be reached. Try again in a moment."
    export("infrastructure_failure", error={"message": msg, "code": None})
    print(msg, file=sys.stderr)
    sys.exit(2)

answer = '{"ok": true}'
if MODE == "bad_then_good" and n == 1:
    answer = "Вот мой ответ без JSON."

journal = [
    {"type": "message", "role": "user", "content": [{"type": "text", "text": STDIN}]},
    {"type": "reasoning", "text": "thinking"},
    {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "Ищу…"}]},
    {"type": "tool_call", "name": "web_search"},
    {"type": "message", "role": "assistant", "content": [{"type": "text", "text": answer}]},
]
print("Reading API keys from the macOS Keychain", file=sys.stderr)
print(json.dumps(journal, ensure_ascii=False))
export("finished", usage={"input_tokens": 5620, "output_tokens": 47,
                          "cached_input_tokens": 1280, "total_tokens": 5667})
