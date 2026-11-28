import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from tiktokpars import service
from tiktokpars.config import Settings
from tiktokpars.db.models import LLMCall, QuotaSnapshot
from tiktokpars.distill import llm

FIXTURES = Path(__file__).parent / "fixtures"
LEAN_FLAGS = ["-p", "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
              "--no-session-persistence"]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """A Store whose claude is fixtures/fake_claude.py; returns (store, dump dir)."""
    dump = tmp_path / "calls"
    dump.mkdir()
    wrapper = tmp_path / "claude"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FIXTURES / "fake_claude.py"}" "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(dump))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-must-not-leak")
    settings = Settings(
        TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}", TT_DATA_DIR=str(tmp_path),
        TT_CLAUDE_BIN=str(wrapper), TT_LLM_CWD=str(tmp_path / "llm-cwd"))
    return service.Store(settings), dump


def _calls(dump: Path) -> list[dict]:
    return [json.loads((dump / f"call-{i}.json").read_text())
            for i in range(1, len(list(dump.glob("call-*.json"))) + 1)]


def _rows(store, model):
    with store.sessions() as session:
        return list(session.scalars(select(model).order_by(model.id)))


def _flag(argv, name):
    return argv[argv.index(name) + 1]


# --- argv -------------------------------------------------------------------------


def _preset_argv(stage):
    p = llm.STAGES[stage]
    return llm.build_argv(stage, p.model, "SYS", tools=p.tools, max_turns=p.max_turns,
                          restricted=p.restricted, claude_bin="/bin/claude")


@pytest.mark.parametrize("stage", list(llm.STAGES))
def test_argv_lean_flags_every_stage(stage):
    argv = _preset_argv(stage)
    assert argv[0] == "/bin/claude"
    for flag in LEAN_FLAGS:
        assert flag in argv
    assert _flag(argv, "--setting-sources") == ""
    assert _flag(argv, "--permission-prompts") == "none"
    assert _flag(argv, "--system-prompt") == "SYS"
    assert _flag(argv, "--model") == llm.STAGES[stage].model


def test_argv_text_stages_have_no_tools():
    for stage in ("triage", "distill"):
        argv = _preset_argv(stage)
        assert _flag(argv, "--tools") == ""
        assert "--allowedTools" not in argv and "--restricted" not in argv
        assert "--max-turns" not in argv
    assert _flag(_preset_argv("triage"), "--model") == "haiku"
    assert _flag(_preset_argv("distill"), "--model") == "sonnet"


def test_argv_dig_has_tools_and_allowed_tools():
    argv = _preset_argv("dig")
    assert _flag(argv, "--model") == "opus"
    assert _flag(argv, "--tools") == "WebSearch,WebFetch"
    assert _flag(argv, "--allowedTools") == "WebSearch,WebFetch"
    assert _flag(argv, "--max-turns") == "12"
    assert "--restricted" not in argv


def test_argv_poc_restricted_without_bash():
    argv = _preset_argv("poc")
    assert "--restricted" in argv
    assert _flag(argv, "--tools") == "Read,Write,Edit"
    assert _flag(argv, "--allowedTools") == "Read,Write,Edit"
    assert _flag(argv, "--max-turns") == "40"
    assert not any("bash" in a.lower() for a in argv)


def test_argv_rejects_bash_and_unknown_stage():
    with pytest.raises(ValueError):
        llm.build_argv("poc", "opus", "S", tools=("Read", "Bash(ls *)"))
    with pytest.raises(ValueError):
        llm.build_argv("nope", "haiku", "S")


def test_argv_json_schema():
    argv = llm.build_argv("triage", "haiku", "S", json_schema={"type": "object"})
    assert json.loads(_flag(argv, "--json-schema")) == {"type": "object"}


# --- parsing ----------------------------------------------------------------------


def test_parse_real_stream_sample():
    result, quota = llm.parse_stream((FIXTURES / "stream_lean_haiku.jsonl").read_text())
    assert result["result"] == '{"ok": true}' and result["is_error"] is False
    assert quota["five_hour"] == 0.77 and quota["seven_day"] == 0.53
    assert quota["five_hour_resets_at"] == datetime.fromtimestamp(1792674000, tz=UTC)
    assert quota["seven_day_resets_at"] == datetime.fromtimestamp(1793174400, tz=UTC)


def test_parse_quota_from_spec_sample():
    event = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "resetsAt": 1792674000, "rateLimitType": "five_hour",
        "unifiedWindows": {"five_hour": {"utilization": 0.53, "resetsAt": 1792674000},
                           "seven_day": {"utilization": 0.49, "resetsAt": 1793174400}}}}
    q = llm.parse_quota(event)
    assert (q["status"], q["five_hour"], q["seven_day"]) == ("allowed", 0.53, 0.49)


def test_structured_output_used_with_json_schema():
    result, _ = llm.parse_stream((FIXTURES / "stream_json_schema_haiku.jsonl").read_text())
    res = llm.LLMResult(ok=False)
    llm._fill_from_result(res, result)
    assert res.data["answer"] is True and res.input_tokens == 2


@pytest.mark.parametrize("text, expected", [
    ('{"a": 1}', {"a": 1}),
    ('Here:\n```json\n{"a": {"b": "}"}}\n```\nbye', {"a": {"b": "}"}}),
    ('Answer: {"a": [1, 2], "s": "x{y"} trailing {junk', {"a": [1, 2], "s": "x{y"}),
    ("{not json} then {\"ok\": true}", {"ok": True}),
    ("no json here", None),
    ("[1, 2]", None),
    # broken card (unescaped quote): its inner tool object is not the answer
    ('{"headline": "Скилл "Stitch"", "tools": [{"name": "Stitch Skills", "url": ""}]}', None),
    ('{"headline": "обрезано", "tools": [{"name": "S", "url": ""}', None),
])
def test_extract_json(text, expected):
    assert llm.extract_json(text) == expected


@pytest.mark.parametrize("stderr, text, rc, expected", [
    ("", "Not logged in · Please run /login", 1, True),
    ("", "Invalid API key · Please run /login", 1, True),
    ("API Error: 401 authentication_error", "", 1, True),
    ("error: unknown option '--frobnicate'", "", 1, True),
    ("error: option '--model <model>' argument missing", "", 1, True),
    ("getaddrinfo ENOTFOUND api.anthropic.com", "", 1, True),
    ("read ECONNRESET", "", 1, True),
    ("", "API Error: 429 rate_limit_error", 1, True),
    ("", "error_max_turns", 1, False),
    ("", "invalid json", 0, False),
    ("", "Not logged in", None, False),  # our own timeout kill: item error
])
def test_classify_error(stderr, text, rc, expected):
    assert llm.classify_error(stderr, text, rc) is expected


# --- run_claude with the fake CLI ------------------------------------------------


def test_good_call_parses_and_logs(fake, monkeypatch):
    store, dump = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "good")
    res = llm.run_claude(store, "triage", "ПРОМПТ " * 5000, system="SYS", video_id="v1")
    assert res.ok and res.data == {"ok": True} and not res.system_error
    assert (res.input_tokens, res.output_tokens, res.cache_create, res.cache_read) == (2, 9, 574, 0)
    assert res.cost_usd == pytest.approx(0.0001195) and res.duration_ms == 1368
    assert res.quota["five_hour"] == 0.77

    [call] = _calls(dump)
    assert "ANTHROPIC_API_KEY" not in call["env"] and "ANTHROPIC_AUTH_TOKEN" not in call["env"]
    assert call["stdin"] == "ПРОМПТ " * 5000  # prompt via stdin, not argv
    assert not any("ПРОМПТ" in a for a in call["argv"])
    assert _flag(call["argv"], "--model") == "haiku"
    assert Path(call["cwd"]).resolve() == Path(store.settings.llm_cwd).resolve()

    [row] = _rows(store, LLMCall)
    assert (row.stage, row.model, row.video_id, row.ok, row.error) == ("triage", "haiku", "v1",
                                                                       True, None)
    assert (row.input_tokens, row.output_tokens, row.cache_create) == (2, 9, 574)
    assert row.cost_usd == pytest.approx(0.0001195) and row.duration_ms == 1368
    [snap] = _rows(store, QuotaSnapshot)
    assert (snap.five_hour, snap.seven_day) == (0.77, 0.53)
    assert snap.five_hour_resets_at.replace(tzinfo=UTC) == datetime.fromtimestamp(
        1792674000, tz=UTC)


def test_model_override_and_text_mode(fake, monkeypatch):
    store, dump = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad")
    res = llm.run_claude(store, "distill", "p", system="S", model="haiku", expect_json=False)
    assert res.ok and res.data is None and res.text.startswith("Sure!")
    assert _flag(_calls(dump)[0]["argv"], "--model") == "haiku"
    assert len(_rows(store, LLMCall)) == 1


def test_bad_then_good_retries_once(fake, monkeypatch):
    store, dump = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad_then_good")
    res = llm.run_claude(store, "distill", "TRANSCRIPT", system="SYS")
    assert res.ok and res.data == {"ok": True}
    _first, second = _calls(dump)
    assert _flag(second["argv"], "--system-prompt") == "SYS"
    assert second["stdin"].startswith("TRANSCRIPT")
    assert "Sure! The video is about trading" in second["stdin"]
    assert second["stdin"].rstrip().endswith(llm.JSON_RETRY_INSTRUCTION)
    rows = _rows(store, LLMCall)
    assert [(r.stage, r.ok, r.error) for r in rows] == [("distill", False, "invalid json"),
                                                        ("distill", True, None)]
    assert len(_rows(store, QuotaSnapshot)) == 2


def test_always_bad_json_gives_up_after_one_retry(fake, monkeypatch):
    store, dump = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad")
    res = llm.run_claude(store, "triage", "p", system="S")
    assert not res.ok and res.error == "invalid json" and not res.system_error
    assert len(_calls(dump)) == 2
    assert [(r.ok, r.error) for r in _rows(store, LLMCall)] == [(False, "invalid json")] * 2


def test_timeout_kills_process_and_logs(fake, monkeypatch):
    store, dump = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "sleep")
    started = time.monotonic()
    res = llm.run_claude(store, "dig", "p", system="S", timeout=1)
    assert time.monotonic() - started < 10
    assert not res.ok and res.error == "timeout" and not res.system_error
    pid = int((dump / "pid").read_text())
    with pytest.raises(ProcessLookupError):  # killed and reaped
        os.kill(pid, 0)
    [row] = _rows(store, LLMCall)
    assert (row.stage, row.model, row.ok, row.error) == ("dig", "opus", False, "timeout")
    assert row.duration_ms >= 1000
    assert _rows(store, QuotaSnapshot) == []


def test_not_logged_in_is_system_error(fake, monkeypatch):
    store, dump = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "nologin")
    res = llm.run_claude(store, "distill", "p", system="S")
    assert not res.ok and res.system_error and "Not logged in" in res.error
    assert len(_calls(dump)) == 1  # no JSON retry for a failed call
    [row] = _rows(store, LLMCall)
    assert not row.ok and "/login" in row.error


def test_unknown_option_is_system_error(fake, monkeypatch):
    store, _ = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "badflag")
    res = llm.run_claude(store, "triage", "p", system="S")
    assert not res.ok and res.system_error and "unknown option" in res.error
    [row] = _rows(store, LLMCall)
    assert not row.ok


def test_missing_binary_is_system_error(fake, tmp_path):
    store, _ = fake
    store.settings.claude_bin = str(tmp_path / "no-such-claude")
    res = llm.run_claude(store, "triage", "p", system="S")
    assert not res.ok and res.system_error and "cannot start claude" in res.error
    assert len(_rows(store, LLMCall)) == 1


def test_agentic_stage_retry_only_reformats_without_tools(fake, monkeypatch):
    store, dump = fake
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad_then_good")
    res = llm.run_claude(store, "dig", "CARD", system="SYS")
    assert res.ok
    first, second = _calls(dump)
    assert _flag(first["argv"], "--tools") == "WebSearch,WebFetch"
    # The retry must not redo the web search: no tools, no turn budget, answer only.
    assert _flag(second["argv"], "--tools") == ""
    assert "--allowedTools" not in second["argv"] and "--max-turns" not in second["argv"]
    assert not second["stdin"].startswith("CARD")
    assert "Sure! The video is about trading" in second["stdin"]


# --- vibe backend (TT_LLM_BACKEND=vibe) with the fake CLI ------------------------


@pytest.fixture
def fake_vibe(tmp_path, monkeypatch):
    """A Store on the vibe backend whose vibe is fixtures/fake_vibe.py."""
    dump = tmp_path / "calls"
    dump.mkdir()
    wrapper = tmp_path / "vibe"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FIXTURES / "fake_vibe.py"}" "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(dump))
    monkeypatch.setenv("MISTRAL_API_KEY", "mk-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-leak")
    settings = Settings(
        TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}", TT_DATA_DIR=str(tmp_path),
        TT_LLM_BACKEND="vibe", TT_VIBE_BIN=str(wrapper),
        TT_CLAUDE_BIN=str(tmp_path / "claude-must-not-run"),
        TT_LLM_CWD=str(tmp_path / "llm-cwd"))
    return service.Store(settings), dump


def test_backend_defaults_to_claude(tmp_path):
    s = Settings(TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}", TT_DATA_DIR=str(tmp_path))
    assert s.llm_backend == "claude"
    assert s.vibe_models == {"haiku": "deepseek-v4-1-flash-1017", "sonnet": "mistral-medium-3.5",
                             "opus": "mistral-large-4"}


def test_vibe_argv_text_and_tool_stages():
    argv = llm.build_vibe_argv("m1", "/s.txt", "/out", timeout=120, vibe_bin="/bin/vibe")
    assert argv[:2] == ["/bin/vibe", "-p"]
    assert _flag(argv, "--output") == "json" and _flag(argv, "--model") == "m1"
    assert _flag(argv, "--system-prompt-file") == "/s.txt" and _flag(argv, "--output-dir") == "/out"
    assert _flag(argv, "--enabled-tools") == "none" and "--approval-policy" not in argv
    assert _flag(argv, "--max-turns") == "3" and _flag(argv, "--time-limit") == "120"
    assert "--trust" in argv

    argv = llm.build_vibe_argv("m1", "/s", "/o", tools=("WebSearch", "WebFetch"), max_turns=12)
    enabled = [argv[i + 1] for i, a in enumerate(argv) if a == "--enabled-tools"]
    assert enabled == ["connector_web_search_web_search", "connector_web_search_open_url"]
    assert _flag(argv, "--approval-policy") == "auto-approve"
    assert _flag(argv, "--max-turns") == "12"
    with pytest.raises(ValueError):
        llm.build_vibe_argv("m", "/s", "/o", tools=("Bash",))


def test_vibe_model_map():
    m = {"haiku": "flash"}
    assert llm.vibe_model("haiku", m) == "flash" and llm.vibe_model("mistral-large-4", m) == \
        "mistral-large-4"


def test_parse_vibe_output_takes_last_assistant_text():
    journal = [{"type": "message", "role": "assistant", "content": [{"type": "text", "text": "a"}]},
               {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "b"}]},
               {"type": "message", "role": "assistant", "content": []}]
    assert llm.parse_vibe_output(json.dumps(journal)) == "b"
    assert llm.parse_vibe_output("not json") == ""


def test_vibe_good_call_parses_and_logs(fake_vibe, monkeypatch):
    store, dump = fake_vibe
    monkeypatch.setenv("FAKE_VIBE_MODE", "good")
    from tiktokpars.distill import settings as cfg
    cfg.set_value(store.sessions, "vibe_tokens_month", 10_000_000)
    res = llm.run_claude(store, "triage", "ПРОМПТ " * 5000, system="SYS", video_id="v1")
    assert res.ok and res.data == {"ok": True} and not res.system_error
    assert (res.input_tokens, res.output_tokens, res.cache_read) == (5620, 47, 1280)
    assert res.cost_usd == 0.0
    assert res.quota["seven_day"] == pytest.approx(5667 / 10_000_000)  # the month, not Claude

    [call] = _calls(dump)
    assert "MISTRAL_API_KEY" not in call["env"] and "ANTHROPIC_API_KEY" not in call["env"]
    assert call["env"]["VIBE_SESSION_LOGGING__ENABLED"] == "false"  # no journal spam
    assert call["stdin"] == "ПРОМПТ " * 5000 and not any("ПРОМПТ" in a for a in call["argv"])
    assert call["system"] == "SYS" + llm.VIBE_NO_TOOLS  # no hunting for tools it lacks
    assert _flag(call["argv"], "--model") == "deepseek-v4-1-flash-1017"
    assert Path(call["cwd"]).resolve() == Path(store.settings.llm_cwd).resolve()
    assert list(Path(store.settings.llm_cwd).iterdir()) == []  # temp files cleaned up

    [row] = _rows(store, LLMCall)
    assert (row.stage, row.model, row.ok, row.error) == ("triage", "vibe:deepseek-v4-1-flash-1017",
                                                         True, None)
    assert (row.input_tokens, row.output_tokens, row.cache_read, row.cost_usd) == (5620, 47,
                                                                                   1280, 0.0)
    [snap] = _rows(store, QuotaSnapshot)
    assert snap.seven_day == pytest.approx(5667 / 10_000_000) and snap.five_hour > 0


def test_vibe_agentic_retry_reformats_without_tools(fake_vibe, monkeypatch):
    store, dump = fake_vibe
    monkeypatch.setenv("FAKE_VIBE_MODE", "bad_then_good")
    res = llm.run_claude(store, "dig", "CARD", system="SYS")
    assert res.ok and res.data == {"ok": True}
    first, second = _calls(dump)
    assert _flag(first["argv"], "--model") == "mistral-large-4"
    assert "connector_web_search_web_search" in first["argv"]
    assert "connector_web_search_open_url" in first["argv"]
    assert _flag(first["argv"], "--max-turns") == str(llm.STAGES["dig"].max_turns * 2)
    assert first["system"].startswith("SYS") and "не больше 12 вызовов" in first["system"]
    assert second["system"] == "SYS" + llm.VIBE_NO_TOOLS
    assert _flag(second["argv"], "--max-turns") == "3"
    assert _flag(second["argv"], "--enabled-tools") == "none"
    assert "Вот мой ответ без JSON." in second["stdin"]
    rows = _rows(store, LLMCall)
    assert [(r.ok, r.error) for r in rows] == [(False, "invalid json"), (True, None)]


def test_vibe_api_failure_is_system_error_so_the_video_is_kept(fake_vibe, monkeypatch):
    """No credit / outage / 429 after Vibe's retries: requeue and pause, never burn attempts."""
    store, _ = fake_vibe
    monkeypatch.setenv("FAKE_VIBE_MODE", "infra")
    res = llm.run_claude(store, "distill", "p", system="S")
    assert not res.ok and res.system_error
    assert "could not be reached" in res.error and "(exit 2)" in res.error


def test_vibe_unknown_model_is_system_error(fake_vibe, monkeypatch):
    store, _ = fake_vibe
    monkeypatch.setenv("FAKE_VIBE_MODE", "badmodel")
    res = llm.run_claude(store, "distill", "p", system="S", model="nope")
    assert not res.ok and res.system_error and "Unknown model: nope" in res.error
    [row] = _rows(store, LLMCall)
    assert row.model == "vibe:nope" and not row.ok


def test_vibe_timeout_kills_and_logs(fake_vibe, monkeypatch):
    store, _ = fake_vibe
    monkeypatch.setenv("FAKE_VIBE_MODE", "sleep")
    monkeypatch.setattr(llm, "VIBE_BACKSTOP_S", 0)
    res = llm.run_claude(store, "triage", "p", system="S", timeout=0.5)
    assert not res.ok and res.error == "timeout" and not res.system_error
    assert len(_rows(store, LLMCall)) == 1


def test_vibe_refuses_when_month_budget_used(fake_vibe, monkeypatch):
    from tiktokpars.distill import settings as cfg
    store, dump = fake_vibe
    monkeypatch.setenv("FAKE_VIBE_MODE", "good")
    cfg.set_value(store.sessions, "vibe_tokens_month", 5000)
    first = llm.run_claude(store, "triage", "p", system="S")  # 5667 tokens: over budget
    assert first.ok
    res = llm.run_claude(store, "triage", "p", system="S")
    assert not res.ok and res.system_error and "monthly token budget" in res.error
    assert "rate limit" in res.error  # notify.error_kind -> "rate": burn stops
    assert len(_calls(dump)) == 1 and len(_rows(store, LLMCall)) == 1  # no call, no row


def test_pressed_call_retries_limits_but_stops_on_billing(monkeypatch):
    results = iter([
        llm.LLMResult(ok=False, error="429 rate limit", system_error=True),
        llm.LLMResult(ok=False, error="bad json"),
        llm.LLMResult(ok=True, text="{}"),
    ])
    monkeypatch.setattr(llm, "run_claude", lambda *a, **k: next(results))
    slept: list[float] = []
    res = llm.run_claude_pressed(None, "scout", "p", system="s", sleep=slept.append)
    assert res.ok and slept == [30, 60]

    calls = []
    monkeypatch.setattr(llm, "run_claude", lambda *a, **k: calls.append(1) or llm.LLMResult(
        ok=False, error="402 Payment Required", system_error=True))
    res = llm.run_claude_pressed(None, "scout", "p", system="s", sleep=slept.append)
    assert not res.ok and len(calls) == 1  # no retry can pay the subscription
    assert llm.classify_error("", "402 Payment Required", 1)
