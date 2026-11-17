"""What the pipeline tells the person, and where.

Telegram gets only results worth reading: a finished dig of a fresh video (short)
and a finished prototype -- plus one message a day if the ``claude`` login breaks,
because then nothing works until the person acts.

Service events (a lane paused by the subscription limit, a daily limit reached,
burn mode switched off) are not sent anywhere: they are stored as *notices* in
``pipeline_settings`` and the web page shows the live ones in its status panel.

Every Telegram message has an anti-spam key stored in ``notify_log`` (primary
key), so the same message is sent at most once even if two processes see it.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from ..db.models import NotifyLog, PipelineSetting
from . import settings as cfg

log = logging.getLogger("tiktokpars.notify")

Send = Callable[[str], bool]

NOTICES = "notices"  # pipeline_settings key: {kind: {"text", "at", "until"}}
DIG_TEXT_MAX = 280  # characters of the dig verdict in a Telegram message
STAGE_LANE = {"transcribe": "whisper", "triage": "fast", "distill": "fast", "dig": "opus", "poc": "opus"}

_ERROR_KINDS = (
    ("auth", re.compile(r"log ?in|/login|401|auth", re.IGNORECASE)),
    ("flag", re.compile(r"unknown option|error: option|unknown flag|not found: claude|no such file", re.IGNORECASE)),
    ("rate", re.compile(r"429|rate.?limit|usage limit|hit your limit|session limit|rejected|overloaded", re.IGNORECASE)),
    ("network", re.compile(r"ENOTFOUND|ECONN|ETIMEDOUT|EAI_AGAIN|network", re.IGNORECASE)),
)


def error_kind(error: str) -> str:
    """Stable category of a system error (the raw text may carry ids and times)."""
    for kind, pattern in _ERROR_KINDS:
        if pattern.search(error or ""):
            return kind
    return "other"


def _hm(dt: datetime) -> str:
    return dt.astimezone().strftime("%H:%M")


def _next_midnight(now: datetime) -> datetime:
    local = now.astimezone()
    return (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(UTC)


def _aware(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def short_text(text: str, limit: int = DIG_TEXT_MAX) -> str:
    """The first sentences of ``text`` that fit in ``limit`` characters."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= limit // 3:
        return cut[: end + 1]
    return cut[: cut.rfind(" ")].rstrip(",;:—-") + "…"


# --- notices for the web page ---------------------------------------------------


def _read_notices(sessions: Any) -> dict[str, dict[str, str]]:
    with sessions() as session:
        row = session.get(PipelineSetting, NOTICES)
        raw = row.value if row is not None else ""
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def set_notice(sessions: Any, kind: str, text: str, until: datetime,
               now: datetime | None = None) -> None:
    """Show ``text`` on the web page until ``until`` (one notice per kind, newest wins)."""
    now = now or datetime.now(UTC)
    data = _read_notices(sessions)
    data[kind] = {"text": text, "at": now.isoformat(), "until": until.astimezone(UTC).isoformat()}
    cfg._put(sessions, NOTICES, json.dumps(data, ensure_ascii=False))


def clear_notice(sessions: Any, kind: str) -> None:
    data = _read_notices(sessions)
    if data.pop(kind, None) is not None:
        cfg._put(sessions, NOTICES, json.dumps(data, ensure_ascii=False))


def active_notices(sessions: Any, now: datetime | None = None) -> list[dict[str, str]]:
    """Notices still to show, newest first."""
    now = now or datetime.now(UTC)
    rows = []
    for kind, n in _read_notices(sessions).items():
        until = _aware(n.get("until"))
        if until is not None and until > now:
            rows.append({"kind": kind, "text": n.get("text", ""), "at": n.get("at", "")})
    return sorted(rows, key=lambda r: r["at"], reverse=True)


_BURN_REASONS = {"cap": "окно заполнено до порога", "limit": "подписка упёрлась в лимит",
                 "window": "окно сбросилось", "manual": "остановлено вручную"}


class Notifications:
    """Turns pipeline events into web notices and (a few) Telegram messages."""

    def __init__(self, sessions: Any, send: Send | None) -> None:
        self.sessions = sessions
        self.send = send

    @property
    def enabled(self) -> bool:
        return self.send is not None

    def _mark(self, key: str) -> bool:
        """Record ``key`` as sent; False when it already was (atomic via the PK)."""
        try:
            with self.sessions() as session:
                session.execute(insert(NotifyLog).values(key=key[:128]))
                session.commit()
        except IntegrityError:
            return False
        return True

    def _once(self, key: str, text: str) -> bool:
        """Send ``text`` unless ``key`` was already sent. Returns True if sent now."""
        if self.send is None or not self._mark(key):
            return False
        ok = self.send(text)
        if not ok:
            log.warning("notification %s was not delivered", key)
        return ok

    # --- service events -> web notices -------------------------------------------

    def notice(self, kind: str, now: datetime | None = None, **data: Any) -> bool:
        """Keep the web notice for a service event up to date; True when ``kind`` is one."""
        now = now or datetime.now(UTC)
        if kind == "system_error":
            err = str(data.get("error") or "ошибка")
            lane = data.get("lane", "?")
            what = {"rate": "лимит подписки Claude", "auth": "claude не залогинен — нужен /login",
                    "network": "нет сети"}.get(error_kind(err), err[:160])
            set_notice(self.sessions, f"system_error:{lane}",
                       f"⏸ Полоса «{lane}» ждёт с {_hm(now)}: {what}. Повтор каждые 10 мин.",
                       until=now + timedelta(minutes=12), now=now)
            return True
        if kind == "daily_limit":
            stage = data.get("stage", "?")
            set_notice(self.sessions, f"daily_limit:{stage}",
                       f"⏸ Дневной лимит «{stage}» ({data.get('limit', '?')}) исчерпан — дальше после полуночи.",
                       until=_next_midnight(now), now=now)
            return True
        if kind == "burn_done":
            reason = _BURN_REASONS.get(data.get("reason"), data.get("reason") or "")
            set_notice(self.sessions, "burn", f"🧯 «Жечь» выключен в {_hm(now)}: {reason}.",
                       until=now + timedelta(hours=1), now=now)
            return True
        if kind == "burn_started":
            clear_notice(self.sessions, "burn")  # the live burn line replaces it
            return True
        if kind == "item_processed":
            # Work went through, so the lane that was paused runs again.
            clear_notice(self.sessions, f"system_error:{STAGE_LANE.get(data.get('stage'), '?')}")
            return True
        return False

    # --- results -> Telegram -------------------------------------------------------

    def on_event(self, kind: str, **data: Any) -> bool:
        """Send the Telegram message for ``kind`` if it has one; True if sent now."""
        now = data.get("now") or datetime.now(UTC)
        if kind == "system_error" and error_kind(str(data.get("error"))) == "auth":
            day = now.astimezone().strftime("%Y%m%d")
            return self._once(f"sys:auth:{day}",
                              "🛑 Конвейер видео стоит: claude не залогинен. Запусти `claude` и сделай /login.")
        if kind == "dig_ready":
            posted = _aware(data.get("posted_at"))
            max_days = cfg.get(self.sessions, "notify_max_age_days")
            if posted is not None and max_days and now - posted > timedelta(days=max_days):
                return False  # an old video: its dig stays on the site only
            parts = (f"🔎 {data.get('headline') or ''}".rstrip(),
                     short_text(data.get("verdict") or ""), data.get("url") or "")
            return self._once(f"dig:{data.get('video_id', '?')}", "\n\n".join(p for p in parts if p))
        if kind == "poc_ready":
            return self._once(f"poc:{data.get('video_id', '?')}", (
                f"🧪 Прототип готов: {data.get('headline') or ''}\n"
                f"cd {data.get('path', '')} && python3 server.py"))
        return False

    def handle(self, kind: str, **data: Any) -> None:
        """The pipeline's ``on_event``: log, keep the web notices, send results."""
        log.info("event %s %s", kind, {k: v for k, v in data.items() if k != "now"})
        try:
            self.notice(kind, **data)
        except Exception as exc:  # noqa: BLE001 - a notice must never stop the pipeline
            log.warning("notice %s failed: %s", kind, exc)
        self.on_event(kind, **data)


def make_event_handler(store: Any) -> Callable[..., None]:
    """``on_event`` for the daemon: Telegram when TG_BOT_TOKEN/TG_ALERT_CHAT_ID are set."""
    settings = store.settings
    send = telegram_send(settings.tg_bot_token, settings.tg_alert_chat_id)
    if send is None:
        log.info("Telegram alerts are off (TG_BOT_TOKEN / TG_ALERT_CHAT_ID are empty)")
    return Notifications(store.sessions, send).handle


def telegram_send(token: str, chat_id: str) -> Send | None:
    """``Notifier.send`` from tgpars when both values are set, else None (silent)."""
    if not (token and chat_id):
        return None
    from tgpars.notify import Notifier

    return Notifier(token, chat_id).send
