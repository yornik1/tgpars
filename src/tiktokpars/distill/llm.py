"""One agent-CLI call per pipeline stage, with its cost in the ledger.

Backend ``claude`` (default): ``claude -p`` on the Claude subscription.
Backend ``vibe`` (``TT_LLM_BACKEND=vibe``): ``vibe -p --output json`` on the Mistral
Vibe subscription; stage tiers (haiku/sonnet/opus) map to Vibe aliases through
``TT_VIBE_MODELS``, tokens come from Vibe's ``export.json``, there is no quota event.

The CLI runs lean (no settings, no MCP, no session file, a neutral cwd outside
the repo) so a call carries ~600 tokens of overhead instead of ~31k. The prompt
goes through stdin, not argv, so a 60k-character transcript never hits the
argument-length limit. ``--output-format stream-json --verbose`` gives us the
``result`` event (text, usage, cost) and the ``rate_limit_event`` (how much of
the 5-hour / 7-day subscription windows is used).

Ledger rule: every *invocation* of the CLI writes exactly one ``llm_calls`` row,
whatever happened (timeout, crash, unparsable answer). The single JSON retry is
a second invocation, so it writes a second row with the same ``stage``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..db.models import LLMCall, QuotaSnapshot
from . import vibe_quota

log = logging.getLogger("tiktokpars.distill.llm")

JSON_RETRY_INSTRUCTION = "Ответь ТОЛЬКО валидным JSON-объектом без пояснений"
_SCRUBBED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# Vibe keeps its login in the Keychain; a key in the env would switch it to the API plan.
_SCRUBBED_ENV_VIBE = ("MISTRAL_API_KEY",)


@dataclass(frozen=True)
class StagePreset:
    model: str
    tools: tuple[str, ...]
    max_turns: int | None
    restricted: bool
    timeout: int  # seconds


# poc writes files but never runs them: no Bash, ever (the person starts the prototype).
STAGES: dict[str, StagePreset] = {
    "triage": StagePreset("haiku", (), None, False, 120),
    "distill": StagePreset("sonnet", (), None, False, 300),
    "dig": StagePreset("opus", ("WebSearch", "WebFetch"), 12, False, 900),
    "poc": StagePreset("opus", ("Read", "Write", "Edit"), 40, True, 1800),
    # Раскопка: Haiku finds the author's Telegram post about the video / reads frames.
    "dig_match": StagePreset("haiku", (), None, False, 180),
    "dig_frames": StagePreset("haiku", ("Read",), 60, True, 600),
    # «Разведка»: find channels by web search; trial cards use the distill prompt.
    "scout": StagePreset("sonnet", ("WebSearch",), 14, False, 900),
    "scout_card": StagePreset("sonnet", (), None, False, 300),
    # «Прототипы»: an honest plain-language report on a built prototype (reads its code).
    "poc_report": StagePreset("sonnet", (), None, False, 300),
}


@dataclass
class LLMResult:
    ok: bool
    text: str = ""
    data: dict[str, Any] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_create: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    quota: dict[str, Any] | None = None
    error: str | None = None
    # True = the CLI/account/network is broken, not this item: the caller must not
    # spend an attempt and should pause the lane.
    system_error: bool = False


def build_argv(
    stage: str,
    model: str,
    system_prompt: str,
    *,
    tools: tuple[str, ...] | list[str] = (),
    max_turns: int | None = None,
    restricted: bool = False,
    json_schema: dict[str, Any] | str | None = None,
    claude_bin: str = "claude",
) -> list[str]:
    """The lean ``claude -p`` command line; the prompt itself goes to stdin."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}; expected one of {sorted(STAGES)}")
    if any(t.split("(")[0].strip() == "Bash" for t in tools):
        raise ValueError("Bash is never allowed for pipeline calls")
    argv = [
        claude_bin, "-p",
        "--model", model,
        "--output-format", "stream-json", "--verbose",
        "--setting-sources", "",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--permission-prompts", "none",
        "--system-prompt", system_prompt,
    ]
    if tools:
        # --tools = what exists, --allowedTools = what runs without a prompt; both needed.
        joined = ",".join(tools)
        argv += ["--tools", joined, "--allowedTools", joined]
    else:
        argv += ["--tools", ""]
    if restricted:
        argv.append("--restricted")
    if max_turns is not None:
        argv += ["--max-turns", str(max_turns)]
    if json_schema is not None:
        schema = json_schema if isinstance(json_schema, str) else json.dumps(json_schema)
        argv += ["--json-schema", schema]
    return argv


# --- errors ---------------------------------------------------------------------

_SYSTEM_ERROR_PATTERNS = [
    # not logged in / auth
    r"not logged in", r"/login", r"\b401\b", r"authenticat", r"invalid api key",
    r"oauth token",
    # the CLI changed under us
    r"unknown option", r"error: option", r"unknown (flag|argument)", r"unrecognized option",
    # network
    r"ENOTFOUND", r"ECONNRESET", r"ETIMEDOUT", r"ECONNREFUSED", r"EAI_AGAIN", r"\bnetwork\b",
    # subscription / API rate limits
    r"\b429\b", r"rate.?limit", r"usage limit", r"hit your limit", r"overloaded",
    r"quota", r"too many requests",
    # subscription not paid / expired (notify.error_kind -> "billing": the lane stops)
    r"\b402\b", r"payment required", r"billing", r"insufficient (credit|fund|balance)",
    r"credit balance", r"subscription (has )?(expired|ended)", r"no active (subscription|plan)",
]
_SYSTEM_ERROR_RE = re.compile("|".join(_SYSTEM_ERROR_PATTERNS), re.IGNORECASE)


def classify_error(stderr: str, result_text: str, returncode: int | None) -> bool:
    """True when a FAILED call failed for a system reason (auth, CLI flags, network,
    rate limit) rather than because of this item. Only call it for failed calls:
    a normal answer may well mention "network"."""
    if returncode is None:  # killed by our own timeout: the item's problem
        return False
    return bool(_SYSTEM_ERROR_RE.search(f"{stderr or ''}\n{result_text or ''}"))


# --- JSON extraction ------------------------------------------------------------

_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.DOTALL | re.IGNORECASE)


def _balanced_objects(text: str):
    """Yield every top-level balanced ``{...}`` substring, in order of its start.

    Objects nested inside one already yielded are skipped, and an unclosed ``{`` ends
    the scan: when the whole card is broken JSON (an unescaped quote), one of its
    inner objects (a tool's ``{"name", "url"}``) must not pass for the card. A live
    distill on Vibe stored exactly that; None makes the caller ask again for JSON."""
    resume = 0
    for start, ch in enumerate(text):
        if start < resume or ch != "{":
            continue
        depth, in_str, escaped = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    resume = i + 1
                    yield text[start : i + 1]
                    break
        else:
            return  # unclosed: everything after it is nested in it


def extract_json(text: str) -> dict[str, Any] | None:
    """A JSON object from a model answer: a fenced ```json block, else the first
    balanced ``{...}`` that parses. None when there is none."""
    if not text:
        return None
    candidates = [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    candidates.append(text.strip())
    for cand in candidates:
        try:
            value = json.loads(cand)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    for cand in _balanced_objects(text):
        try:
            value = json.loads(cand)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


# --- stream parsing -------------------------------------------------------------


def _epoch(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_quota(event: dict[str, Any]) -> dict[str, Any]:
    info = event.get("rate_limit_info") or {}
    windows = info.get("unifiedWindows") or {}
    five = windows.get("five_hour") or {}
    seven = windows.get("seven_day") or {}
    return {
        "status": info.get("status"),
        "five_hour": five.get("utilization"),
        "seven_day": seven.get("utilization"),
        "five_hour_resets_at": _epoch(five.get("resetsAt")),
        "seven_day_resets_at": _epoch(seven.get("resetsAt")),
    }


def parse_stream(stdout: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(last ``result`` event, quota from the last ``rate_limit_event``)."""
    result = quota = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "rate_limit_event":
            quota = parse_quota(event)
    return result, quota


def _fill_from_result(res: LLMResult, event: dict[str, Any]) -> None:
    usage = event.get("usage") or {}
    res.input_tokens = int(usage.get("input_tokens") or 0)
    res.output_tokens = int(usage.get("output_tokens") or 0)
    res.cache_create = int(usage.get("cache_creation_input_tokens") or 0)
    res.cache_read = int(usage.get("cache_read_input_tokens") or 0)
    res.cost_usd = float(event.get("total_cost_usd") or 0.0)
    if event.get("duration_ms"):
        res.duration_ms = int(event["duration_ms"])
    res.text = event.get("result") or ""
    structured = event.get("structured_output")  # present with --json-schema
    if isinstance(structured, dict):
        res.data = structured


# --- running --------------------------------------------------------------------


def _child_env(extra_scrub: tuple[str, ...] = ()) -> dict[str, str]:
    """The subscription login lives in the Keychain; an API key in the env would
    silently switch the CLI to pay-per-token billing."""
    env = dict(os.environ)
    for key in _SCRUBBED_ENV + extra_scrub:
        env.pop(key, None)
    return env


def _run_cli(argv, prompt, *, cwd, timeout, env, label):
    """(proc, stdout, stderr, elapsed_ms), or an LLMResult when it could not finish."""
    started = time.monotonic()
    try:
        # No start_new_session: when launchd kills the daemon, its CLI children go too.
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd, env=env, text=True, encoding="utf-8", errors="replace",
        )
    except OSError as exc:
        return LLMResult(ok=False, error=f"cannot start {label}: {exc}", system_error=True)
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
        elapsed = int((time.monotonic() - started) * 1000)
        return LLMResult(ok=False, error="timeout", duration_ms=elapsed)
    return proc, stdout, stderr, int((time.monotonic() - started) * 1000)


def _invoke(argv: list[str], prompt: str, *, cwd: str, timeout: float) -> LLMResult:
    """Run the claude CLI once and parse what it printed. Writes nothing."""
    run = _run_cli(argv, prompt, cwd=cwd, timeout=timeout, env=_child_env(), label="claude")
    if isinstance(run, LLMResult):
        return run
    proc, stdout, stderr, elapsed = run
    res = LLMResult(ok=False, duration_ms=elapsed)
    event, res.quota = parse_stream(stdout)
    if event is not None:
        _fill_from_result(res, event)
    rejected = bool(res.quota and res.quota.get("status") == "rejected")
    if event is not None and proc.returncode == 0 and not event.get("is_error"):
        res.ok = True
        return res
    if event is None:
        tail = (stderr or stdout or "").strip()[-500:]
        res.error = f"exit {proc.returncode}: {tail}" if tail else f"exit {proc.returncode}"
    else:
        detail = res.text or event.get("subtype") or "error"
        res.error = f"{detail} (exit {proc.returncode})"
        status = event.get("api_error_status")
        if status:
            res.error += f" api_error_status={status}"
    res.system_error = rejected or classify_error(stderr, res.error, proc.returncode)
    return res


# --- vibe backend ----------------------------------------------------------------

# Claude tool names used in STAGES -> Vibe builtin tool names.
# Vibe 3.1.5 serves the web through its built-in connector: the plain names
# "web_search"/"web_fetch" match no tool, and a dig then ran with no web at all.
VIBE_TOOLS = {"WebSearch": "connector_web_search_web_search",
              "WebFetch": "connector_web_search_open_url", "Read": "read_file",
              "Write": "write_file", "Edit": "edit"}


# Tool stages on Vibe: turns = preset max_turns × this, and the prompt gets a step budget.
VIBE_TURNS_FACTOR = 2
VIBE_DEFAULT_STEPS = 12
VIBE_STEP_BUDGET = (
    "\n\nБюджет: не больше {steps} вызовов инструментов. Как только он исчерпан "
    "(или ответ уже ясен), прекрати поиск и сразу выдай итоговый ответ в нужном формате."
)

# Tool-less stages: even with --enabled-tools none Vibe offers its tool discovery
# (search_tool_functions); the flash model went looking for a way to "read the Telegram
# channel" instead of reading the posts already in the prompt and ran out of turns.
VIBE_NO_TOOLS = (
    "\n\nИнструментов у тебя нет, и искать их не нужно: все данные уже в сообщении. "
    "Сразу дай ответ в нужном формате."
)

# Vibe outcomes that are not this item's fault (vibe/app_server/run_export.py RunOutcome):
# it could not start as asked (exit 1), the model API failed after Vibe's own retries
# (exit 2: rate limit, no credit, outage), or the far end aborted the run (exit 4). They
# put the item back without burning an attempt and pause the lane; counted as the
# item's failure they would drop a video into `error` after three tries.
VIBE_SYSTEM_OUTCOMES = frozenset({"usage_error", "config_error", "infrastructure_failure",
                                  "aborted"})

# Extra seconds past --time-limit before we kill vibe ourselves.
VIBE_BACKSTOP_S = 30


def vibe_model(model: str, mapping: dict[str, str]) -> str:
    """The Vibe alias for a stage tier (haiku/sonnet/opus); other names pass through."""
    return mapping.get(model, model)


def build_vibe_argv(
    model: str,
    system_file: str,
    output_dir: str,
    *,
    tools: tuple[str, ...] | list[str] = (),
    max_turns: int | None = None,
    timeout: float | None = None,
    vibe_bin: str = "vibe",
) -> list[str]:
    """Headless ``vibe -p`` with JSON output; the prompt itself goes to stdin."""
    if any(t.split("(")[0].strip() == "Bash" for t in tools):
        raise ValueError("Bash is never allowed for pipeline calls")
    unknown = [t for t in tools if t not in VIBE_TOOLS]
    if unknown:
        raise ValueError(f"no Vibe tool for {unknown}")
    argv = [
        vibe_bin, "-p",
        "--output", "json",
        "--model", model,
        "--trust",
        "--system-prompt-file", system_file,
        "--output-dir", output_dir,
    ]
    if tools:
        # In headless mode --enabled-tools disables every other tool (shell included).
        for t in tools:
            argv += ["--enabled-tools", VIBE_TOOLS[t]]
        argv += ["--approval-policy", "auto-approve"]
    else:
        argv += ["--enabled-tools", "none"]
    # A text stage needs one turn, but the model sometimes spends one reaching for a
    # (disabled) tool and ends with outcome turn_limit; 3 leaves room for that.
    argv += ["--max-turns", str(max_turns if max_turns is not None else 3)]
    if timeout is not None:
        argv += ["--time-limit", str(max(1, int(timeout)))]
    return argv


def parse_vibe_output(stdout: str) -> str:
    """The text of the last assistant message in Vibe's ``--output json`` journal."""
    try:
        entries = json.loads(stdout)
    except ValueError:
        return ""
    if not isinstance(entries, list):
        return ""
    text = ""
    for e in entries:
        if not isinstance(e, dict) or e.get("type") != "message" or e.get("role") != "assistant":
            continue
        parts = [c.get("text") or "" for c in e.get("content") or []
                 if isinstance(c, dict) and c.get("type") == "text"]
        if "".join(parts).strip():
            text = "".join(parts)
    return text


def _vibe_env() -> dict[str, str]:
    """No API key (keeps the Vibe login) and no session journal: otherwise every
    pipeline call leaves a session in ~/.vibe/logs and the Vibe app lists them all.
    Tokens come from --output-dir export.json, which does not need the journal."""
    env = _child_env(_SCRUBBED_ENV_VIBE)
    env["VIBE_SESSION_LOGGING__ENABLED"] = "false"
    return env


def _invoke_vibe(argv: list[str], prompt: str, export_path: Path, *, cwd: str,
                 timeout: float) -> LLMResult:
    """Run the vibe CLI once; tokens and the outcome come from export.json."""
    # Vibe stops itself at --time-limit and still writes export.json; this is the backstop.
    run = _run_cli(argv, prompt, cwd=cwd, timeout=timeout + VIBE_BACKSTOP_S,
                   env=_vibe_env(), label="vibe")
    if isinstance(run, LLMResult):
        return run
    proc, stdout, stderr, elapsed = run
    res = LLMResult(ok=False, duration_ms=elapsed, text=parse_vibe_output(stdout))
    export: dict[str, Any] = {}
    try:
        export = json.loads(export_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    usage = export.get("usage") or {}
    res.input_tokens = int(usage.get("input_tokens") or 0)
    res.output_tokens = int(usage.get("output_tokens") or 0)
    res.cache_read = int(usage.get("cached_input_tokens") or 0)
    res.cost_usd = float(export.get("cost_usd") or 0.0)
    outcome = export.get("outcome")
    if proc.returncode == 0 and outcome in (None, "finished") and res.text.strip():
        res.ok = True
        return res
    err = (export.get("error") or {}).get("message") if isinstance(export.get("error"), dict) \
        else export.get("error")
    tail = (stderr or "").strip()[-500:]
    detail = err or (f"outcome {outcome}" if outcome and outcome != "finished" else "") or tail \
        or ("empty answer" if proc.returncode == 0 else "")
    res.error = f"{detail} (exit {proc.returncode})" if detail else f"exit {proc.returncode}"
    res.system_error = (outcome in VIBE_SYSTEM_OUTCOMES or "unknown model" in res.error.lower()
                        or classify_error(stderr, res.error, proc.returncode))
    return res


def _vibe_invoker(store, model: str, system: str):
    """A function (tools, max_turns, prompt, cwd, timeout) -> LLMResult for Vibe."""
    alias = vibe_model(model, store.settings.vibe_models)

    def invoke(tools, max_turns, prompt, cwd, timeout):
        text = system
        if tools:
            # Vibe counts every tool call as a turn (Claude's turns hold several), and
            # its model is not told about the limit: a 12-turn dig ran out of turns
            # before its JSON. Give it room and an explicit step budget.
            steps = max_turns or VIBE_DEFAULT_STEPS
            max_turns = steps * VIBE_TURNS_FACTOR
            text = system + VIBE_STEP_BUDGET.format(steps=steps)
        else:
            text = system + VIBE_NO_TOOLS
        tmp = Path(tempfile.mkdtemp(prefix="vibe-", dir=cwd))
        try:
            system_file = tmp / "system.txt"
            system_file.write_text(text, encoding="utf-8")
            argv = build_vibe_argv(alias, str(system_file), str(tmp / "out"), tools=tools,
                                   max_turns=max_turns, timeout=timeout,
                                   vibe_bin=store.settings.vibe_bin)
            return _invoke_vibe(argv, prompt, tmp / "out" / "export.json", cwd=cwd,
                                timeout=timeout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return f"vibe:{alias}", invoke


def _record(store, stage: str, model: str, video_id: str | None, res: LLMResult) -> None:
    with store.sessions() as session:
        session.add(LLMCall(
            video_id=video_id, stage=stage, model=model,
            input_tokens=res.input_tokens, output_tokens=res.output_tokens,
            cache_create=res.cache_create, cache_read=res.cache_read,
            cost_usd=res.cost_usd, duration_ms=res.duration_ms,
            ok=res.ok, error=res.error,
        ))
        session.commit()
        q = res.quota
        if q:
            session.add(QuotaSnapshot(
                five_hour=q.get("five_hour"), seven_day=q.get("seven_day"),
                five_hour_resets_at=q.get("five_hour_resets_at"),
                seven_day_resets_at=q.get("seven_day_resets_at"),
            ))
            session.commit()
    if model.startswith("vibe:"):
        # Vibe has no quota event: the quota is computed from the ledger just written.
        res.quota = vibe_quota.record(store.sessions)


def _call_once(store, stage, model, video_id, invoke, prompt, timeout, expect_json):
    res = invoke(prompt, timeout)
    if res.ok and expect_json and res.data is None:
        res.data = extract_json(res.text)
        if res.data is None:
            res.ok = False
            res.error = "invalid json"
    _record(store, stage, model, video_id, res)
    if not res.ok:
        log.warning("llm %s/%s failed: %s", stage, model, res.error)
    return res


def run_claude(
    store,
    stage: str,
    prompt: str,
    *,
    system: str,
    video_id: str | None = None,
    model: str | None = None,
    cwd: str | None = None,
    timeout: float | None = None,
    expect_json: bool = True,
    json_schema: dict[str, Any] | str | None = None,
) -> LLMResult:
    """Call the configured agent CLI (``TT_LLM_BACKEND``: claude | vibe) for one
    pipeline stage and log the call(s).

    With ``expect_json`` an answer without a JSON object gets ONE retry (same
    system prompt, the previous answer and a "JSON only" instruction appended);
    that retry is its own ``llm_calls`` row. Still no JSON -> ``error='invalid json'``.
    Vibe has no ``--json-schema``: there the schema is ignored and the JSON is
    extracted from the answer text.
    """
    preset = STAGES[stage]
    model = model or preset.model
    cwd = cwd or store.settings.llm_cwd
    Path(cwd).mkdir(parents=True, exist_ok=True)
    timeout = timeout if timeout is not None else preset.timeout

    if store.settings.llm_backend == "vibe":
        ledger_model, vibe_invoke = _vibe_invoker(store, model, system)
        refused = vibe_quota.refusal(store.sessions)
        if refused:
            # No call, no ledger row: the lane pauses as on a Claude limit.
            log.warning("llm %s/%s refused: %s", stage, ledger_model, refused)
            return LLMResult(ok=False, error=refused, system_error=True)

        def main(p, t):
            return vibe_invoke(preset.tools, preset.max_turns, p, cwd, t)

        def reformat(p, t):
            return vibe_invoke((), None, p, cwd, t)
    else:
        ledger_model = model
        argv = build_argv(
            stage, model, system, tools=preset.tools, max_turns=preset.max_turns,
            restricted=preset.restricted, json_schema=json_schema,
            claude_bin=store.settings.claude_bin,
        )
        retry_argv = build_argv(
            stage, model, system, tools=(), json_schema=json_schema,
            claude_bin=store.settings.claude_bin,
        )

        def main(p, t):
            return _invoke(argv, p, cwd=cwd, timeout=t)

        def reformat(p, t):
            return _invoke(retry_argv, p, cwd=cwd, timeout=t)

    res = _call_once(store, stage, ledger_model, video_id, main, prompt, timeout, expect_json)
    if res.error != "invalid json":
        return res
    if preset.tools:
        # An agentic stage (dig / poc) already did its work: only REFORMAT the answer,
        # without tools, instead of repeating the whole web search / build.
        retry_prompt = f"Твой ответ:\n{res.text}\n---\n\n{JSON_RETRY_INSTRUCTION}"
        return _call_once(store, stage, ledger_model, video_id, reformat, retry_prompt,
                          min(timeout, 300), True)
    retry_prompt = (
        f"{prompt}\n\n---\nТвой предыдущий ответ:\n{res.text}\n---\n\n{JSON_RETRY_INSTRUCTION}"
    )
    return _call_once(store, stage, ledger_model, video_id, main, retry_prompt, timeout, True)


# Seconds between tries of a call a person started from the web (a button that does
# not go through the queue, e.g. «Разведка»): about 18 min in all.
PRESSED_WAITS = (30, 60, 120, 300, 600)


def run_claude_pressed(store, stage: str, prompt: str, *, waits=PRESSED_WAITS,
                       sleep=time.sleep, **kwargs: Any) -> LLMResult:
    """:func:`run_claude` for a button press: rides out rate limits, network blips and
    a bad answer by trying again; gives up at once when the login or the subscription
    is broken (no retry fixes that, the error says what to do)."""
    from .notify import STOP_KINDS, error_kind

    res = run_claude(store, stage, prompt, **kwargs)
    for wait in waits:
        if res.ok or (res.system_error and error_kind(res.error or "") in STOP_KINDS):
            return res
        log.warning("%s failed (%s), trying again in %ss", stage, res.error, wait)
        sleep(wait)
        res = run_claude(store, stage, prompt, **kwargs)
    return res


def agent_cli_path(settings, base: str | None = None) -> str:
    """PATH that finds the logged-in ``claude`` and ``vibe`` CLIs. launchd's PATH lacks
    ~/.local/bin (vibe) and /opt/homebrew/bin, so prototypes calling them by name failed."""
    dirs = []
    for binary in (settings.claude_bin, settings.vibe_bin):
        found = shutil.which(binary) or binary
        if os.path.isabs(found):
            dirs.append(os.path.dirname(found))
    rest = (base if base is not None else os.environ.get("PATH", "")).split(os.pathsep)
    out: list[str] = []
    for d in [*dirs, *rest]:
        if d and d not in out:
            out.append(d)
    return os.pathsep.join(out)
