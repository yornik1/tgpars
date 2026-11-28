# AGENTS.md: tgpars

The single source of truth for coding agents (Claude Code, Mistral Vibe, Codex).
`CLAUDE.md` only points here. `README.md` is the description for people; `docs/` holds the
details for each app.

## What this is

One repo, one `.venv`, one `pyproject.toml`, three separate apps in `src/`. Each app has its own DB and data:

| Package | What it does | Status |
|---|---|---|
| `tiktokpars` | TikTok + YouTube library and the "useful feed": list videos (yt-dlp), download, transcripts (subtitles or local whisper), LLM cards, digs, scouting, web UI | main app, runs daily on the Mac |
| `tgpars` | Telethon collector for **closed** Telegram crypto-signal groups: catches deleted and edited posts, scores fake winrates | separate product, runs on a VPS |
| `claimcheck` | a blogger's claims from their videos, fact-checked with a quote for each verdict | prototype |

`tiktokpars` is also a **library for global skills** (`video-transcript`, `video-research`,
`/last30days`), which call its console scripts from `.venv/bin/`. Keep these entry points
and their flags working: `tiktokpars-search`, `tiktokpars-research`,
`tiktokpars-transcript`, `tiktokpars-download`, `tiktokpars-collect`, `tiktokpars-export`,
`tiktokpars-web`, `tiktokpars-pipeline`, `tiktokpars-scout` (see `[project.scripts]` in
`pyproject.toml`).

## Layout

```
src/tiktokpars/   service.py backends/ media.py (videos, text), distill/ (pipeline, queue,
                  llm.py = `claude -p` calls, prompts, dig, scout, poc, burn, notify), web/ (FastAPI + one page)
src/tgpars/       collector/ (Telethon daemon), analysis/ (export, metrics, verify, explain), db/, scripts/
src/claimcheck/   cli.py, llm.py (provider adapters), config.toml (roles → models), web/
tests/            test_claimcheck*.py, tiktokpars/ (pytest)
deploy/           launchd plists, systemd units, deploy/README.md
docs/             tiktokpars.md, tgpars.md, claimcheck.md
data/  sessions/  .env   local state, gitignored, never touch (see below)
```

## Install, run, test

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[tiktok,analysis,dev]"
.venv/bin/python -m playwright install chromium   # only for the TikTok-Api backend
```

Tests (no network, no LLM calls). Run them before every commit that touches code:

```bash
.venv/bin/python -m pytest -q
```

State on 2026-11-25: 336 pass, 5 fail in `tests/test_claimcheck_web.py` (the
claimcheck page no longer shows the expected text). These failures already exist on
`main`; do not take them for a regression of your own.
Only one app: `.venv/bin/python -m pytest -q tests/tiktokpars` or `tests/test_claimcheck*.py`.
Lint: `.venv/bin/ruff check src tests`.

Web UIs (these ports are fixed, do not use any others):

| App | Command | URL |
|---|---|---|
| tiktokpars feed | `.venv/bin/tiktokpars-web` (always running as LaunchAgent `com.tiktokpars.web`) | http://127.0.0.1:8765 |
| claimcheck | `.venv/bin/python -m claimcheck.web --port 8794 --worker` | http://127.0.0.1:8794 |

Port 8765 is normally already taken by the LaunchAgent. To restart it:
`launchctl kickstart -k gui/$(id -u)/com.tiktokpars.web`. The pipeline daemon is
`com.tiktokpars.pipeline`; check it with `.venv/bin/tiktokpars-pipeline status`.

Test against a scratch DB, never the real one:
`TT_DATABASE_URL=sqlite:///<tmp>/db.sqlite TT_DATA_DIR=<tmp> ...`. The person curates
`data/tiktok.db` by hand (channels, ratings).

## LLM calls

- `tiktokpars` calls an agent CLI on a subscription, with no API keys (`distill/llm.py`,
  `run_claude`). Every call is logged in `llm_calls`. `TT_LLM_BACKEND` picks the CLI:
  - `claude` (the default): `claude -p` (`TT_CLAUDE_BIN`). It strips `ANTHROPIC_API_KEY`.
    It also writes `QuotaSnapshot` rows (the 5h/7d windows), which burn mode relies on.
  - `vibe`: `vibe -p --output json` (`TT_VIBE_BIN`) on the Mistral Vibe subscription,
    so calls use up the Vibe allowance. Stage tiers map to Vibe aliases through
    `TT_VIBE_MODELS` (default
    `haiku=deepseek-v4-1-flash-1017,sonnet=mistral-medium-3.5,opus=mistral-large-4`).
    The ledger model is `vibe:<alias>`. Tokens come from `export.json` and the cost is
    $0. `MISTRAL_API_KEY` is stripped so Vibe keeps using its own login.
    `VIBE_SESSION_LOGGING__ENABLED=false` is set for every call, so no session
    journal lands in `~/.vibe/logs` and no rows show up in the Vibe app.
  - **Vibe token budget** (`distill/vibe_quota.py`). Vibe reports no subscription
    windows, so the quota is computed from `llm_calls` (rows with model `vibe:%`,
    input + output tokens) and written as an ordinary `QuotaSnapshot`. Burn, night
    auto-burn, the web gauges and `status` all use that snapshot.
    - The "5 h" slot holds the last 5 hours against month budget × 5 h / month length × `vibe_burst`.
    - The "week" slot holds **the month**: the current UTC month against `vibe_tokens_month`.
    - A full window or a full month refuses the call before it starts. It counts as a
      system error ("rate limit"): the lane pauses for 10 minutes and burn stops. No row is written.
  - **When the person asks to change the Vibe limit, do it this way** (no config file or
    `.env` edit, no restart; the daemon reads the value at its next call):
    ```bash
    .venv/bin/tiktokpars-pipeline settings vibe_tokens_month 10000000   # tokens per month, 0 = no limit
    .venv/bin/tiktokpars-pipeline settings vibe_burst 3                  # ≥1; how fast one 5h window may spend
    .venv/bin/tiktokpars-pipeline settings                               # show all
    TT_LLM_BACKEND=vibe .venv/bin/tiktokpars-pipeline status             # month/window used vs budget
    ```
    The same fields are in the web UI under «Настройки» → «Mistral Vibe». The values
    live in the `pipeline_settings` table of `data/tiktok.db`. **Since 2026-11-28 there is
    no budget: `vibe_tokens_month = 0` (also the default).** The person said "no limits":
    the only ceiling is Mistral's own allowance, which stops calls by itself (pay-as-you-go
    is off). Do not bring a budget back unless asked. With 0 the web page and `status`
    show tokens spent instead of window percentages, and night auto-burn has no brake
    but the night's end. Burst 3 applies only when a budget is set.
    For sizing: on Vibe a card (distill) costs about 6–8k tokens, a web dig about
    35k. Vibe adds about 5.6k tokens of its own to every call. A Claude month here was
    about 10M tokens with burn and 2–4M without it. If the person names a monthly
    allowance in dollars, convert it at the current Vibe prices and say which
    figure you assumed.
  - **Current state (since 2026-11-25): the live pipeline runs on Vibe.** `.env` has
    `TT_LLM_BACKEND=vibe`. **Rollback:** change that line to `TT_LLM_BACKEND=claude`, then
    `launchctl kickstart -k gui/$(id -u)/com.tiktokpars.pipeline` and the same for
    `com.tiktokpars.web` (the web process runs the 🔎/🧪/scout calls). Say before you
    restart anything. Tests are pinned to `claude` by `tests/conftest.py`, so they never
    call the real CLI whatever `.env` says.
  - Measured on Vibe: a card (distill, `mistral-medium-3.5`) costs 8–13k tokens and
    takes 13–35 s. A dig (`mistral-large-4` + web) costs 90–170k tokens (70–80% of
    it cached input, which the budget counts in full) and takes 1–7 min, against
    about 26k on Claude. With a 10M budget one 5h window would fit 1–2 digs; a call
    that starts under budget may overshoot it. Tool stages get 2× `max_turns` plus an
    explicit step budget in the prompt, because Vibe counts every tool call as a turn;
    tool-less stages are told they have no tools (Vibe's tool discovery otherwise
    eats their turns).
  - Vibe 3.1.5 tool names (`VIBE_TOOLS`): the web is `connector_web_search_web_search`
    and `connector_web_search_open_url`, not `web_search`/`web_fetch` (those match
    nothing and the model runs blind). Files: `read_file`, `write_file`, `edit`.
    Bash is offered but denied by the approval policy. After a Vibe upgrade, probe the
    names again: `vibe -p ... --enabled-tools <name>` and look at the journal's
    `effect` entries.
- **A button press must end in a result** (the person's rule, 2026-11-28). ⭐/🧪/👍 put
  items in the queue with `bypass_limit`: they skip daily limits, get `PRESSED_ATTEMPTS`
  (6) tries instead of 3, and 🧪 builds even when `poc_enabled = 0` (that switch only holds
  back prototypes the system would queue). Rate limits and network errors never fail an
  item: it waits and retries. Only a broken login (`auth`) or an unpaid/expired
  subscription (`billing`, `notify.error_kind`) stops a lane for 30 min, with one
  Telegram message a day and a notice on the page. Calls the web runs directly
  («Разведка») go through `llm.run_claude_pressed` (retries for ~18 min, stops on
  auth/billing). Telegram also gets a pressed dig of any video age and a pressed
  dig/prototype that finally failed; an undelivered message is retried and unmarked.
- **Closed videos are never offered** (members-only, paid, private: the person does not
  buy channel memberships). yt-dlp listings mark them with `availability`
  (`subscriber_only`, …); `fetch_account` drops them, and `videos.availability` (filled
  from old snapshots on startup, or set when a download says members-only) hides the
  rest via `db.models.open_video()` in lists, backlog, burn and «Разведка».
- **Prototypes open on the site, never by a command** (the person's rule): tab «Прототипы»
  (`#protos/<slug>`) lists them, result first; `/p/<slug>/` on port 8765 runs the
  prototype's own `server.py` handler class in the web process (`web/protos.py`: imported
  once, in-memory socket, `Host`/`PORT` set to the site's, absolute paths in its page
  prefixed). No extra ports, no background servers. Telegram links to
  `http://127.0.0.1:8765/#protos/<slug>`; never put `cd … && python3 server.py` anywhere.
  The PoC prompt asks for `title`/`question`/`result`/`try` in plain words and a first screen
  of «question → answer → one button», real data only (models through the logged-in
  `claude -p` / `vibe -p`, public pages without keys), demo data labelled as demo.
- After every build `make_poc_report` (stage `poc_report`, reads README + code) writes an
  honest report into the «poc» analysis: question, status `real|partial|demo`, answer,
  how, what is real, what is made up. It leads the «Прототипы» card, the bar on top of
  `/p/<slug>/` and the Telegram message. A demo must say «Ответа нет: …», never pass
  made-up numbers off as a result (the person's rule, 2026-11-28).
- Prototypes run in their own lane `poc` with `LANE_WORKERS["poc"] = 3` parallel workers
  (the preset is `opus` = `mistral-large-4` on Vibe, not Sonnet); web checks keep the
  `opus` lane. Restarting the daemon kills running items (they restart from the queue):
  wait for an idle moment when you can.
- **Links from the video are always shown, with a safety verdict** (the person's rule,
  2026-11-29). The dig's `main` link is checked against the video by `distill/main_link.py`:
  the Mac's own OCR (`assets/ocr.swift`, compiled once with swiftc) reads the thumbnail and
  frames, the name must match letter by letter after look-alike digits (G0DM0D3 = GODMOD3),
  otherwise the repo is looked up on GitHub by the screen name. Mistral once took ClawGod for
  G0DM0D3 because speech said «cloud god mode». An unmatched link shows «⚠ не сверено с
  видео». `distill/safety.py`: `scan_code` (the prototype's own files, strings/comments
  ignored) and `check_repo` (GitHub age/stars, install hooks, «curl | sh»; via `gh api`).
  Feed card, prototype card, `/p/<slug>/` bar and Telegram show «🔗 Из видео» + verdicts.
- `dig_frames` (reading frames from the video) is skipped on Vibe: its `read_file` gives
  the model JPEGs as text, which cost 910k tokens for nothing on 2026-11-28.
- `claimcheck` maps roles to `provider:model` in `src/claimcheck/config.toml`. The providers
  are `claude_cli` and `openai_http` (any OpenAI-compatible endpoint, Mistral included;
  there is a commented example in the config). `openai_http` has no web tools, so the
  `checker` role must stay on `claude_cli`.
- `tgpars` has no LLM by design: an agent in a session analyses the exporter output.

## External tools

- Speech-to-text: `~/me/job/prepare/bin/whisper.sh` (whisper.cpp) with
  `~/.cache/whisper-models/ggml-large-v3.bin` (`TT_WHISPER_SCRIPT`). **Do not install
  other Whisper packages and do not download models.** Transcription is the slow step:
  estimate a batch (number of videos × length) before you start it.
- `ffmpeg`, `yt-dlp` (installed through the `tiktok` extra), the `claude` CLI logged in to
  the subscription.

## Deploy

- `tiktokpars` runs on the Mac (LaunchAgents in `deploy/*.plist`). A move to the VPS was
  prepared and then cancelled because whisper is too slow there. The systemd units
  `deploy/tiktokpars-*.service` are not installed.
- The `tgpars` collector runs on the VPS under systemd (`tgpars-collector`). The steps
  are in `deploy/README.md`. **One Telethon session means one writer.** Stop the
  service before a backfill, and never run the Mac agent and the VPS at the same time.

## Never touch

- `.env`, `sessions/` (`*.session`, Telegram account access), any keys or tokens. Do not
  read them into output and do not commit them.
- `data/` (SQLite DBs `tgpars.db`, `tiktok.db`, media, transcripts), `prototypes/`,
  `knowledge/`, `rag_*`. Do not delete anything from them and do not collect test data into them.
- Running `tgpars.scripts.login` or the collector touches the live Telegram session.
  Only do it on an explicit request.
- **`origin` is a public, anonymised GitHub repo.** The real `src/tgpars/*` files are
  kept as uncommitted local changes. Never commit `src/tgpars/*` and never put personal
  data in committed files.

## Working rules

- Reply to the person in **Russian**. Code, identifiers and commit messages stay in English.
- Work only on `main`: no branches, no worktrees. Each finished change is one commit
  containing only your files: `git add <files>`, never `git add -A`. Other sessions
  leave uncommitted edits in the checkout; do not touch them. Push only when asked.
- Before you start any server, check which ports are taken:
  `curl -s http://localhost:7777/api/state`. Use only this project's fixed ports
  (8765, 8794), never 3000/5000/8000/8080/8888.
- Before a long download, transcription batch, collection or backfill, estimate its
  duration in one line. If it is over ~15 minutes, ask first and offer a smaller
  sample.
- Verify before you say "done": passing tests are not the result. For anything outside
  the repo (web UI, Telegram, server, daemon), check the end state with a different
  tool: open the page, read the log, read the DB row. If you have not checked, say so.
- Project skill (local, gitignored): `.agents/skills/tgpars-explain/SKILL.md`. It walks
  through a Telegram channel's manipulation with quotes and message ids.

## Agent harness

The `.ai-harness` file sets which agent `ai` (the global launcher `~/.local/bin/ai`)
starts in this folder. Line 1 is `claude` or `vibe`; the optional line 2 is the model alias.

- Now: `claude` (Claude Code, subscription).
- Mistral Vibe: put `vibe` in `.ai-harness` and the model on the next line, for example
  `deepseek-v4-1-flash-1017`, `mistral-medium-3.5` or `mistral-large-4`.
- One-off override without editing the file: `AI_HARNESS=vibe ai`.
- Vibe reads `AGENTS.md`; Claude Code reads `CLAUDE.md`, which imports this file.
