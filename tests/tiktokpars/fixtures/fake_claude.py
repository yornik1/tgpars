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
  pipeline       a valid triage (haiku), distill (sonnet), dig (opus + WebSearch) or scout find
                 (sonnet + WebSearch) answer, steered by
                 markers in stdin: [[useless]] -> useful=false, [[score:N]],
                 [[headline:TEXT]]

Each call dumps its argv, env and stdin to FAKE_CLAUDE_DIR/call-N.json.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = Path(os.environ["FAKE_CLAUDE_DIR"])
MODE = os.environ.get("FAKE_CLAUDE_MODE", "good")

n = len(list(OUT.glob("call-*.json"))) + 1
STDIN = sys.stdin.read()
(OUT / f"call-{n}.json").write_text(json.dumps({
    "argv": sys.argv,
    "env": dict(os.environ),
    "stdin": STDIN,
    "cwd": os.getcwd(),
}))

if MODE == "sleep":
    (OUT / "pid").write_text(str(os.getpid()))
    time.sleep(3600)
if MODE == "badflag":
    print("error: unknown option '--frobnicate'", file=sys.stderr)
    sys.exit(1)

answer = '{"ok": true}'
if MODE == "pipeline":
    model = sys.argv[sys.argv.index("--model") + 1]
    SYSTEM = sys.argv[sys.argv.index("--system-prompt") + 1] if "--system-prompt" in sys.argv else ""
    useful = "[[useless]]" not in STDIN
    score = float(m.group(1)) if (m := re.search(r"\[\[score:([\d.]+)\]\]", STDIN)) else 8
    headline = m.group(1) if (m := re.search(r"\[\[headline:([^\]]+)\]\]", STDIN)) else "Идея"
    if model == "opus" and "--restricted" in sys.argv:
        # PoC: write the prototype into the working directory like the real model would.
        (Path.cwd() / "server.py").write_text("print('demo')\n")
        (Path.cwd() / "README.md").write_text("# demo\n")
        card = {"files": ["server.py", "README.md"], "run": "python3 server.py",
                "summary": "демо", "next": "доделать"}
    elif any("WebSearch" in a for a in sys.argv) and "Ты ищешь авторов" not in SYSTEM:
        # dig (Opus, or Sonnet when the cheap sources already found the reference)
        card = {"verdict": "Проверено: инструмент существует", "claims_checked": [],
                "scam_risk": "low", "links": [], "poc_worth": "[[poc]]" in STDIN,
                "poc_brief": "собрать демо" if "[[poc]]" in STDIN else "",
                "refs": [{"title": "веб-находка", "url": "https://example.org/web", "source": "web"}]}
    elif model == "haiku" and any("Read" in a for a in sys.argv[sys.argv.index("--tools"):][:2]):
        # dig_frames: what is written on the frames
        card = {"refs": [{"text": "catalog-site.dev", "kind": "url", "frame": "f002.jpg"},
                         {"text": "owner/repo", "kind": "repo", "frame": "f001.jpg"},
                         {"text": "просто слово", "kind": "other", "frame": "f001.jpg"}], "note": "ok"}
    elif model == "haiku" and "Telegram-канала того же автора" in SYSTEM:
        m = re.search(r"\[\[post:(\d+)\]\]", STDIN)
        post = int(m.group(1)) if m else None
        card = {"post_id": post, "refs": [{"text": "каталог", "url": "https://catalog.example/"}] if post else [],
                "why": "тест"}
    elif any("WebSearch" in a for a in sys.argv):
        # «Разведка» find: a mix of good, known, broken and link-only candidates.
        card = {"queries": ["claude code tiktok"], "candidates": [
            {"handle": "NewOne", "video_url": "https://www.tiktok.com/@NewOne/video/1",
             "lang": "ru", "why": "новые инструменты"},
            {"handle": "mine", "video_url": "", "why": "уже в ленте"},
            {"handle": "bad handle!!", "video_url": ""},
            {"handle": "", "video_url": "https://www.tiktok.com/@second.ch/video/2", "lang": "en"},
            {"handle": "newone", "video_url": "", "why": "повтор"}]}
    elif model == "haiku":
        card = {"useful": useful, "category": "ai_tools", "one_line": headline, "reason": "тест"}
    else:
        card = {"useful": useful, "category": "ai_tools", "headline": headline,
                "theses": ["тезис 1", "тезис 2", "тезис 3"], "actions": [], "tools": [],
                "timecodes": [], "novelty": "новое", "score": score, "why_score": "тест"}
        if "[[noheadline]]" in STDIN:  # a stray inner object instead of the card
            card = {"name": "Stitch Skills", "url": ""}
        im = re.search(r"\[\[interest:([\d.]+)\]\]", STDIN)
        card["interest"] = float(im.group(1)) if im else 5
        dm = re.search(r"\[\[dig:([a-z_,]+)\]\]", STDIN)
        card["dig_plan"] = ({"worth": True, "look_for": "каталог моделей", "query_en": "uncensored model catalog",
                             "sources": dm.group(1).split(","), "why": "ссылка спрятана"}
                            if dm else {"worth": False})
    answer = json.dumps(card, ensure_ascii=False)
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
