"""Pipeline settings and runtime marks, stored in ``pipeline_settings`` (key -> text).

Both the web UI and the daemon read them on every use, so a change made in the
UI takes effect at the daemon's next step without a restart. A missing key
means its default; a value is parsed with the type of its default.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import PipelineSetting

Sessions = Callable[[], Session]

DEFAULTS: dict[str, Any] = {
    "dig_threshold": 7.0,  # distill score at/above which a card is dug (Opus)
    # A card whose TOPIC is this interesting (distill «interest») and whose dig_plan says
    # something is hidden or unchecked is dug too, whatever its score.
    "dig_interest_min": 6.0,
    "today_limit": 10,  # cards in «Новые находки»
    "today_min_score": 5.0,  # weaker new cards go to the archive only
    "burn_cap": 1.0,  # «🔥 Потратить остаток»: stop when the 5-hour window is this full (0-1)
    "burn_dig_min_score": 4.0,  # «🔥»: web-check only cards scored at least this
    # Night auto-burn: in these local hours, with no 5-hour window open (or one not
    # yet full), the daemon starts «🔥» by itself; its first call opens the window.
    "auto_burn": 1,  # 1 = on, 0 = off
    "auto_burn_from_hour": 0,  # local hour the night starts (inclusive)
    "auto_burn_to_hour": 8,  # local hour the night ends; an auto burn stops here
    "auto_burn_week_max": 0.8,  # skip while the weekly limit is at least this full (0-1)
    "triage_min_chars": 3000,  # longer texts get a Haiku triage first (0 = every text)
    "limit_dig": 10,  # daily ceilings on calls (0 = no limit)
    "limit_poc": 3,
    # 1 = prototypes are built (🧪 button and «🔥» auto-PoC); 0 = paused: nothing new
    # is queued and queued items are skipped.
    "poc_enabled": 1,
    "limit_distill": 150,
    "discover_every_min": 120,  # how often each watched channel is re-listed
    "notify_max_age_days": 3,  # Telegram gets digs of videos at most this old (0 = any age)
    # Cosine at/above which two cards are «the same». bge-m3 on hand-made pairs
    # (tests/tiktokpars/fixtures/dedup_pairs.json): duplicates 0.72-0.90, related but
    # different ideas 0.38-0.73 -> 0.75 = no false merges; recheck with calibrate_dedup.
    "dedup_threshold": 0.75,
    # Mistral Vibe backend only (TT_LLM_BACKEND=vibe), see distill/vibe_quota.py:
    # tokens (input + output) per calendar month, 0 = no limit; and how many even
    # shares of the month one 5-hour window may spend (burn and bursts). No budget by
    # default: Mistral's own allowance is the only ceiling (2026-11-28).
    "vibe_tokens_month": 0,
    "vibe_burst": 3.0,
}
# Runtime marks (ISO UTC timestamps), written by the daemon.
HEARTBEAT = "heartbeat"
LAST_DISCOVER_AT = "last_discover_at"


def _convert(key: str, raw: Any) -> Any:
    """Value of the default's type; ValueError when it does not parse."""
    default = DEFAULTS[key]
    if isinstance(default, int):
        number = float(raw)
        if number != int(number):
            raise ValueError(f"{key} must be a whole number, not {raw!r}")
        return int(number)
    return type(default)(raw)


MINIMUMS = {"discover_every_min": 10, "vibe_burst": 1.0}  # re-listing more often risks a TikTok ban
MAXIMUMS = {"dedup_threshold": 1.0, "dig_threshold": 10.0, "dig_interest_min": 10.0, "today_min_score": 10.0, "burn_cap": 1.0,
            "burn_dig_min_score": 10.0, "auto_burn": 1, "poc_enabled": 1, "auto_burn_from_hour": 23,
            "auto_burn_to_hour": 23, "auto_burn_week_max": 1.0}


def check(key: str, value: Any) -> None:
    """ValueError for NaN/inf, negatives and values outside the key's range."""
    if not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    low = MINIMUMS.get(key, 0)
    if value < low:
        raise ValueError(f"{key} must be at least {low}")
    if key in MAXIMUMS and value > MAXIMUMS[key]:
        raise ValueError(f"{key} must be at most {MAXIMUMS[key]}")


def _parse(key: str, raw: str) -> Any:
    try:
        return _convert(key, raw)
    except (TypeError, ValueError):
        return DEFAULTS[key]


def get(sessions: Sessions, key: str) -> Any:
    if key not in DEFAULTS:
        raise KeyError(f"unknown setting {key!r}; expected one of {sorted(DEFAULTS)}")
    with sessions() as session:
        row = session.get(PipelineSetting, key)
    return DEFAULTS[key] if row is None else _parse(key, row.value)


def get_all(sessions: Sessions) -> dict[str, Any]:
    with sessions() as session:
        stored = {row.key: row.value for row in session.scalars(select(PipelineSetting))}
    return {key: _parse(key, stored[key]) if key in stored else default
            for key, default in DEFAULTS.items()}


def get_raw(sessions: Sessions, key: str) -> str | None:
    """The stored text of any key (runtime marks too), None when absent."""
    with sessions() as session:
        row = session.get(PipelineSetting, key)
    return None if row is None else row.value


def put_raw(sessions: Sessions, key: str, value: str) -> None:
    """Store text under any key (runtime marks; settings go through ``set_value``)."""
    with sessions() as session:
        row = session.get(PipelineSetting, key)
        if row is None:
            session.add(PipelineSetting(key=key, value=value))
        else:
            row.value = value
        session.commit()


def set_value(sessions: Sessions, key: str, value: Any) -> Any:
    """Store a setting (validated against its default's type); returns the parsed value."""
    if key not in DEFAULTS:
        raise KeyError(f"unknown setting {key!r}; expected one of {sorted(DEFAULTS)}")
    parsed = _convert(key, value)
    check(key, parsed)
    put_raw(sessions, key, str(parsed))
    return parsed


def get_time(sessions: Sessions, key: str) -> datetime | None:
    with sessions() as session:
        row = session.get(PipelineSetting, key)
    if row is None:
        return None
    try:
        value = datetime.fromisoformat(row.value)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def set_time(sessions: Sessions, key: str, value: datetime | None = None) -> None:
    put_raw(sessions, key, (value or datetime.now(UTC)).astimezone(UTC).isoformat())
