"""Token budget for the Mistral Vibe backend (``TT_LLM_BACKEND=vibe``).

Vibe reports no subscription windows (Claude's ``rate_limit_event``), so the quota is
computed here from our own ledger (``llm_calls`` rows with model ``vibe:<alias>``,
input + output tokens) against a monthly budget kept in ``pipeline_settings``:

  ``vibe_tokens_month``  tokens per calendar month (UTC), the hard ceiling;
  ``vibe_burst``         how many even shares of the month one 5-hour window may use.

It is written as an ordinary :class:`QuotaSnapshot`, so burn, night auto-burn, the
web page and ``tiktokpars-pipeline status`` work unchanged:

  ``five_hour``  tokens of the last 5 hours / (month budget × 5 h / month length × burst),
                 resets 5 h after the oldest call inside the window; a full window
                 "resets" when enough calls have left it to fall under the budget;
  ``seven_day``  carries the MONTH: tokens this month / month budget, resets at the
                 next month's start.

:func:`refusal` is checked before every Vibe call: a full month or a full 5-hour
window refuses the call as a system error ("rate limit"), so the lane pauses and a
running burn stops, the same way a Claude limit behaves.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from ..db.models import LLMCall, QuotaSnapshot, as_utc
from . import settings as cfg

WINDOW = timedelta(hours=5)
_VIBE = LLMCall.model.like("vibe:%")
_TOKENS = LLMCall.input_tokens + LLMCall.output_tokens


def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    return start, end


def snapshot(sessions: Any, now: datetime | None = None) -> dict[str, Any]:
    """The Vibe quota now, in the shape of a QuotaSnapshot, plus the raw numbers."""
    now = now or datetime.now(UTC)
    budget = cfg.get(sessions, "vibe_tokens_month")
    burst = cfg.get(sessions, "vibe_burst")
    m_start, m_end = month_bounds(now)
    since = now - WINDOW
    with sessions() as session:
        month_used = session.scalar(
            select(func.coalesce(func.sum(_TOKENS), 0)).where(_VIBE, LLMCall.ts >= m_start)) or 0
        window_used, oldest = session.execute(
            select(func.coalesce(func.sum(_TOKENS), 0), func.min(LLMCall.ts))
            .where(_VIBE, LLMCall.ts >= since)).one()
    window_budget = budget * (WINDOW / (m_end - m_start)) * burst if budget else 0
    resets = (as_utc(oldest) + WINDOW) if oldest else None
    if window_budget and window_used >= window_budget:
        resets = _frees_at(sessions, since, window_used, window_budget) or resets
    return {
        "five_hour": (window_used / window_budget) if window_budget else None,
        "seven_day": (month_used / budget) if budget else None,
        "five_hour_resets_at": resets,
        "seven_day_resets_at": m_end,
        "month_used": int(month_used),
        "month_budget": int(budget),
        "window_used": int(window_used or 0),
        "window_budget": int(window_budget),
    }


def _frees_at(sessions: Any, since: datetime, used: float, budget: float) -> datetime | None:
    """When a full window drops back under its budget: calls leave it 5 h after they ran,
    oldest first. "Oldest call + 5 h" alone can still leave the window over budget."""
    with sessions() as session:
        calls = session.execute(
            select(LLMCall.ts, _TOKENS).where(_VIBE, LLMCall.ts >= since).order_by(LLMCall.ts)).all()
    for ts, tokens in calls:
        used -= tokens or 0
        if used < budget:
            return as_utc(ts) + WINDOW
    return None


def record(sessions: Any, now: datetime | None = None) -> dict[str, Any]:
    """Write the current Vibe quota as a QuotaSnapshot row; returns it."""
    q = snapshot(sessions, now)
    with sessions() as session:
        session.add(QuotaSnapshot(
            five_hour=q["five_hour"], seven_day=q["seven_day"],
            five_hour_resets_at=q["five_hour_resets_at"],
            seven_day_resets_at=q["seven_day_resets_at"],
        ))
        session.commit()
    return q


def refusal(sessions: Any, now: datetime | None = None) -> str | None:
    """Why a Vibe call must not run now (None = go ahead). Budget 0 = no limit."""
    q = snapshot(sessions, now)
    if q["seven_day"] is not None and q["seven_day"] >= 1:
        return (f"vibe monthly token budget used: {q['month_used']:,} of "
                f"{q['month_budget']:,} (rate limit until {q['seven_day_resets_at']:%Y-%m-%d})")
    if q["five_hour"] is not None and q["five_hour"] >= 1:
        return (f"vibe 5-hour token window used: {q['window_used']:,} of "
                f"{q['window_budget']:,} (rate limit)")
    return None
