"""Provider-agnostic LLM layer: roles -> provider:model, daily limits, JSON + schema validation."""

from __future__ import annotations

import os
import tempfile
import time
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from tiktokpars.distill.llm import (
    JSON_RETRY_INSTRUCTION,
    _invoke,
    build_argv,
    extract_json,
)

from .jobs import refresh_totals
from .models import LLMCall

CONFIG_PATH = Path(__file__).with_name("config.toml")
T = TypeVar("T", bound=BaseModel)


@dataclass
class RawResult:
    """What an adapter returns: text and accounting, no parsing."""

    ok: bool
    text: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    error: str | None = None
    system_error: bool = False


@dataclass
class LLMResult:
    ok: bool
    data: BaseModel | None = None
    text: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    provider: str = ""
    model: str = ""
    error: str | None = None
    system_error: bool = False


class Adapter(Protocol):
    def complete(
        self,
        model: str,
        system: str,
        prompt: str,
        *,
        tools: tuple[str, ...] = (),
        max_turns: int | None = None,
        timeout: float,
        effort: str | None = None,
    ) -> RawResult: ...


class ClaudeCliAdapter:
    """``claude -p`` on the Claude subscription, via the tiktokpars helpers.

    Runs in an empty temp dir (no CLAUDE.md or repo context leaks in) and with no tools
    unless ``tools`` is given.
    """

    name = "claude_cli"

    def __init__(self, claude_bin: str | None = None) -> None:
        import shutil

        self.claude_bin = claude_bin or shutil.which("claude") or "claude"

    def complete(
        self,
        model: str,
        system: str,
        prompt: str,
        *,
        tools: tuple[str, ...] = (),
        max_turns: int | None = None,
        timeout: float,
        effort: str | None = None,
    ) -> RawResult:
        argv = build_argv(
            "distill", model, system, tools=tools, max_turns=max_turns,
            claude_bin=self.claude_bin,
        )
        if effort:  # the CLI always thinks; a low effort cuts the hidden thinking tokens
            argv += ["--effort", effort]
        with tempfile.TemporaryDirectory(prefix="claimcheck-llm-") as cwd:
            res = _invoke(argv, prompt, cwd=cwd, timeout=timeout)
        return RawResult(
            ok=res.ok, text=res.text,
            tokens_in=res.input_tokens + res.cache_create + res.cache_read,
            tokens_out=res.output_tokens, cost_usd=res.cost_usd,
            duration_ms=res.duration_ms, error=res.error, system_error=res.system_error,
        )


class OpenAIHttpAdapter:
    """Any OpenAI-compatible ``/chat/completions`` endpoint. No tool (web) support."""

    name = "openai_http"

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def complete(
        self,
        model: str,
        system: str,
        prompt: str,
        *,
        tools: tuple[str, ...] = (),
        max_turns: int | None = None,
        timeout: float,
        effort: str | None = None,
    ) -> RawResult:
        import httpx

        if tools:
            raise ValueError("openai_http adapter does not support tools (web search/fetch)")
        started = time.monotonic()
        try:
            resp = httpx.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                },
                timeout=timeout,
            )
        except httpx.TimeoutException:
            return RawResult(ok=False, error="timeout",
                             duration_ms=int((time.monotonic() - started) * 1000))
        except httpx.HTTPError as exc:
            return RawResult(ok=False, error=f"network: {exc}", system_error=True,
                             duration_ms=int((time.monotonic() - started) * 1000))
        elapsed = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            body = resp.text[:500]
            system_error = resp.status_code in (401, 403, 429) or resp.status_code >= 500
            return RawResult(ok=False, error=f"http {resp.status_code}: {body}",
                             system_error=system_error, duration_ms=elapsed)
        try:
            payload = resp.json()
            text = payload["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            return RawResult(ok=False, error=f"bad response: {exc}", duration_ms=elapsed)
        usage = payload.get("usage") or {}
        return RawResult(
            ok=True, text=text, duration_ms=elapsed,
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
        )


def load_config(path: Path | None = None) -> dict[str, Any]:
    with (path or CONFIG_PATH).open("rb") as fh:
        return tomllib.load(fh)


def make_adapter(provider: str, config: dict[str, Any]) -> Adapter:
    if provider == "claude_cli":
        return ClaudeCliAdapter()
    if provider == "openai_http":
        cfg = (config.get("providers") or {}).get("openai_http") or {}
        base_url = cfg.get("base_url")
        key_env = cfg.get("api_key_env", "OPENAI_API_KEY")
        if not base_url:
            raise ValueError("config.toml: [providers.openai_http] base_url is not set")
        return OpenAIHttpAdapter(base_url, os.environ.get(key_env, ""))
    raise ValueError(f"unknown provider {provider!r}")


def _day_start() -> datetime:
    """Start of the current UTC day, naive (SQLite stores datetimes without a zone)."""
    now = datetime.now(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)


def calls_today(sessions: sessionmaker, provider: str, model: str) -> int:
    with sessions() as session:
        return session.scalar(
            select(func.count()).select_from(LLMCall).where(
                LLMCall.provider == provider, LLMCall.model == model,
                LLMCall.created_at >= _day_start(),
            )
        ) or 0


def _call(
    sessions: sessionmaker, adapter: Adapter, role: str, provider: str, model: str,
    job_id: int | None, system: str, prompt: str, tools: tuple[str, ...],
    max_turns: int | None, timeout: float, effort: str | None = None,
) -> RawResult:
    """One adapter call plus its llm_calls row."""
    try:
        extra = {"effort": effort} if effort else {}
        raw = adapter.complete(model, system, prompt, tools=tools, max_turns=max_turns,
                               timeout=timeout, **extra)
    except Exception as exc:  # noqa: BLE001 - adapter bug or misuse: report it, never crash the worker
        raw = RawResult(ok=False, error=f"{type(exc).__name__}: {exc}")
    with sessions() as session:
        session.add(LLMCall(
            role=role, provider=provider, model=model, job_id=job_id, ok=raw.ok,
            tokens_in=raw.tokens_in, tokens_out=raw.tokens_out, cost_usd=raw.cost_usd,
            duration_ms=raw.duration_ms, error=raw.error,
        ))
        session.commit()
    refresh_totals(sessions, job_id)
    return raw


def _parse(raw: RawResult, schema: type[T]) -> tuple[T | None, str | None]:
    obj = extract_json(raw.text)
    if obj is None:
        return None, "the answer contains no JSON object"
    try:
        return schema.model_validate(obj), None
    except ValidationError as exc:
        return None, f"JSON does not match the schema: {exc}"


def run(
    sessions: sessionmaker,
    role: str,
    system: str,
    prompt: str,
    schema: type[T],
    *,
    job_id: int | None = None,
    tools: tuple[str, ...] = (),
    max_turns: int | None = None,
    timeout: float = 300,
    effort: str | None = None,
    adapters: dict[str, Adapter] | None = None,
    config: dict[str, Any] | None = None,
) -> LLMResult:
    """Call the first provider:model of ``role`` that is under its daily limit.

    A schema failure gets one retry with the error appended. A system failure (auth, network,
    rate limit) moves on to the next provider of the role; the last one is returned as is.
    """
    config = config if config is not None else load_config()
    specs = (config.get("roles") or {}).get(role)
    if not specs:
        raise ValueError(f"role {role!r} is not configured")
    limits = (config.get("limits") or {}).get("per_day") or {}
    last = LLMResult(ok=False, error=f"daily limit reached for every model of role {role!r}",
                     system_error=True)
    for spec in specs:
        provider, _, model = spec.partition(":")
        limit = limits.get(spec)
        if limit is not None and calls_today(sessions, provider, model) >= limit:
            continue
        adapter = (adapters or {}).get(provider) or make_adapter(provider, config)
        result = LLMResult(ok=False, provider=provider, model=model)
        attempt_prompt = prompt
        for attempt in range(2):
            raw = _call(sessions, adapter, role, provider, model, job_id, system,
                        attempt_prompt, tools, max_turns, timeout, effort)
            result.text = raw.text
            result.tokens_in += raw.tokens_in
            result.tokens_out += raw.tokens_out
            result.cost_usd += raw.cost_usd
            result.duration_ms += raw.duration_ms
            if not raw.ok:
                result.error, result.system_error = raw.error, raw.system_error
                break
            data, problem = _parse(raw, schema)
            if data is not None:
                result.ok, result.data, result.error = True, data, None
                return result
            result.error = problem
            attempt_prompt = (
                f"{prompt}\n\n---\nТвой предыдущий ответ:\n{raw.text}\n---\n"
                f"Проблема: {problem}\n{JSON_RETRY_INSTRUCTION}, строго по схеме из инструкции."
            )
        last = result
        if not result.system_error:
            return result
    return last


__all__ = [
    "Adapter", "ClaudeCliAdapter", "LLMResult", "OpenAIHttpAdapter", "RawResult",
    "calls_today", "load_config", "run",
]
