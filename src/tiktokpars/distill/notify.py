"""Telegram notifications for the pipeline: quota thresholds, finished digs, problems.

Every message has an anti-spam key stored in ``notify_log`` (primary key), so the
same event is sent at most once even if two processes see it at the same time.
The quota never pauses anything -- these messages only inform.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from ..db.models import NotifyLog, QuotaSnapshot

log = logging.getLogger("tiktokpars.notify")

FIVE_HOUR_THRESHOLDS = (0.7, 0.9)
SEVEN_DAY_THRESHOLDS = (0.8,)
# "Use it or lose it": the weekly window resets within this time and is mostly unused.
BURN_HINT_WITHIN = timedelta(hours=24)
BURN_HINT_BELOW = 0.7

Send = Callable[[str], bool]


_ERROR_KINDS = (
    ("auth", re.compile(r"log ?in|/login|401|auth", re.IGNORECASE)),
    ("flag", re.compile(r"unknown option|error: option|unknown flag|not found: claude|no such file", re.IGNORECASE)),
    ("rate", re.compile(r"429|rate.?limit|usage limit|hit your limit|rejected|overloaded", re.IGNORECASE)),
    ("network", re.compile(r"ENOTFOUND|ECONN|ETIMEDOUT|EAI_AGAIN|network", re.IGNORECASE)),
)


def error_kind(error: str) -> str:
    """Stable category of a system error (the raw text may carry ids and times)."""
    for kind, pattern in _ERROR_KINDS:
        if pattern.search(error or ""):
            return kind
    return "other"


def _hour(dt: datetime | None) -> str:
    """Round a reset time to the hour: the CLI reports it with drifting seconds."""
    if dt is None:
        return "none"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    rounded = (dt + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    return rounded.astimezone(UTC).strftime("%Y%m%dT%H")


def _local(dt: datetime | None) -> str:
    if dt is None:
        return "?"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone().strftime("%d.%m %H:%M")


class Notifications:
    """Builds messages and sends each one once. ``send`` is e.g. ``Notifier.send``."""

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

    # --- quota ----------------------------------------------------------------

    def quota(self, snap: QuotaSnapshot, now: datetime | None = None) -> list[str]:
        """Check one snapshot against the thresholds; returns the keys sent."""
        now = now or datetime.now(UTC)
        sent: list[str] = []
        five, week = snap.five_hour, snap.seven_day
        if five is not None:
            crossed = [t for t in FIVE_HOUR_THRESHOLDS if five >= t]
            if crossed:
                window = _hour(snap.five_hour_resets_at)
                # Mark lower thresholds too, so a jump 50% -> 95% sends one message.
                for t in crossed[:-1]:
                    self._mark(f"quota:5h:{window}:{int(t * 100)}")
                key = f"quota:5h:{window}:{int(crossed[-1] * 100)}"
                text = (
                    f"⚠️ Квота Claude: 5-часовое окно заполнено на {five:.0%} "
                    f"(сброс {_local(snap.five_hour_resets_at)}). Фон продолжает работать — "
                    "если нужна квота для своей работы, удалите лишнее из очередей."
                )
                if self._once(key, text):
                    sent.append(key)
        if week is not None:
            for t in SEVEN_DAY_THRESHOLDS:
                if week >= t:
                    key = f"quota:7d:{_hour(snap.seven_day_resets_at)}:{int(t * 100)}"
                    text = (
                        f"⚠️ Квота Claude: недельный лимит заполнен на {week:.0%} "
                        f"(сброс {_local(snap.seven_day_resets_at)})."
                    )
                    if self._once(key, text):
                        sent.append(key)
            resets = snap.seven_day_resets_at
            if resets is not None:
                if resets.tzinfo is None:
                    resets = resets.replace(tzinfo=UTC)
                if timedelta(0) < resets - now <= BURN_HINT_WITHIN and week < BURN_HINT_BELOW:
                    key = f"quota:burn:{_hour(resets)}"
                    text = (
                        f"🔥 До сброса недельной квоты Claude меньше суток ({_local(resets)}), "
                        f"использовано {week:.0%}. Остаток сгорит — можно поставить ⭐ на карточки "
                        "для раскопки или 🧪 для прототипа."
                    )
                    if self._once(key, text):
                        sent.append(key)
        return sent

    # --- pipeline events --------------------------------------------------------

    def on_event(self, kind: str, **data: Any) -> bool:
        """Callback for the pipeline's ``on_event``; unknown kinds are ignored."""
        now = data.get("now") or datetime.now(UTC)
        hour = now.astimezone(UTC).strftime("%Y%m%dT%H")
        if kind == "system_error":
            err = str(data.get("error") or "ошибка")
            lane = data.get("lane", "?")
            key = f"sys:{lane}:{error_kind(err)}:{hour}"
            text = (
                f"🛑 Конвейер видео: системная ошибка в полосе «{lane}» — {err[:300]}. "
                "Полоса на паузе 10 мин, попытки не тратятся."
            )
            return self._once(key, text)
        if kind == "daily_limit":
            stage = data.get("stage", "?")
            day = now.astimezone().strftime("%Y%m%d")
            key = f"limit:{stage}:{day}"
            text = (
                f"⏸ Дневной лимит этапа «{stage}» исчерпан ({data.get('limit', '?')}). "
                "Остальное продолжится после полуночи; ⭐ и 🧪 лимит обходят."
            )
            return self._once(key, text)
        if kind == "dig_ready":
            video_id = data.get("video_id", "?")
            headline = data.get("headline") or ""
            verdict = data.get("verdict") or ""
            url = data.get("url") or ""
            text = f"🔎 Раскопка готова: {headline}\n\n{verdict[:1500]}\n\n{url}".strip()
            return self._once(f"dig:{video_id}", text)
        if kind == "burn_started":
            until = data.get("until") or ""
            auto = "🌙 Ночной автозапуск: " if data.get("auto") else ""
            return self._once(f"burn:start:{until}", (
                f"{auto}🔥 Режим «жечь» включён до {_local(datetime.fromisoformat(until)) if until else '?'}"
                f" или до {float(data.get('cap') or 1):.0%} 5-часового окна: раскопки Opus, "
                "старые видео каналов и прототипы без лимитов."))
        if kind == "burn_done":
            reason = {"cap": "окно заполнено до порога", "limit": "подписка упёрлась в лимит",
                      "window": "окно сбросилось", "manual": "остановлено вручную"}.get(
                          data.get("reason"), data.get("reason") or "")
            return self._once(f"burn:done:{hour}", f"🧯 Режим «жечь» выключен: {reason}.")
        if kind == "poc_ready":
            video_id = data.get("video_id", "?")
            text = (f"🧪 Прототип готов: {data.get('headline') or ''}\n"
                    f"cd {data.get('path', '')} && python3 server.py")
            return self._once(f"poc:{video_id}", text)
        return False


    def latest_quota(self, now: datetime | None = None) -> list[str]:
        """Check the newest quota snapshot (written by every ``claude -p`` call)."""
        with self.sessions() as session:
            snap = session.scalars(
                select(QuotaSnapshot).order_by(QuotaSnapshot.ts.desc()).limit(1)
            ).first()
        return self.quota(snap, now=now) if snap is not None else []

    def handle(self, kind: str, **data: Any) -> None:
        """The pipeline's ``on_event``: log, notify, and re-check the quota after work."""
        log.info("event %s %s", kind, {k: v for k, v in data.items() if k != "now"})
        if self.send is None:
            return
        if kind in ("item_processed", "system_error"):
            self.latest_quota()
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
