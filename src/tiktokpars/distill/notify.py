"""Telegram messages from the pipeline: only results worth reading.

Sent: a finished dig of a fresh video (headline, a short verdict, the link), a
finished prototype, a dig or prototype the person pressed a button for (any video
age; also when it finally fails), and one message a day if the login breaks or the
subscription stops working (unpaid, expired) -- then nothing works until the
person acts.

Not sent: lane pauses, daily limits, burn start/stop, quota levels. Their owners
keep that state (pipeline, queue, burn) and the web page shows it live.

Every message has an anti-spam key stored in ``notify_log`` (primary key), so the
same message is sent at most once even if two processes see it at the same time.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, insert, select
from sqlalchemy.exc import IntegrityError

from ..db.models import Feedback, NotifyLog, as_utc
from . import settings as cfg

log = logging.getLogger("tiktokpars.notify")

Send = Callable[[str], bool]

# The start of vibe_quota.refusal()'s message when the month is used up.
VIBE_MONTH_SPENT = "vibe monthly token budget used"

DIG_TEXT_MAX = 280  # characters of the dig verdict in a Telegram message
# Links in messages go to the site (the Mac's own web UI), never a shell command.
SITE_URL = "http://127.0.0.1:8765"

_ERROR_KINDS = (
    ("auth", re.compile(r"log ?in|/login|401|auth", re.IGNORECASE)),
    ("flag", re.compile(r"unknown option|error: option|unknown flag|not found: claude|no such file", re.IGNORECASE)),
    ("billing", re.compile(
        r"\b402\b|payment required|billing|insufficient (credit|fund|balance|quota)|credit balance"
        r"|subscription (has )?(expired|ended|is (not active|inactive|cancel+ed))"
        r"|no active (subscription|plan)|plan (has )?expired|unpaid", re.IGNORECASE)),
    ("rate", re.compile(r"429|rate.?limit|usage limit|hit your limit|session limit|rejected|overloaded", re.IGNORECASE)),
    ("network", re.compile(r"ENOTFOUND|ECONN|ETIMEDOUT|EAI_AGAIN|network", re.IGNORECASE)),
)


# Kinds that stop a lane until the person acts (no retry fixes them).
STOP_KINDS = ("auth", "billing")
# Waits between tries of one Telegram message (Telegram timeouts happen).
SEND_WAITS = (2.0, 5.0)


def error_kind(error: str) -> str:
    """Stable category of a system error (the raw text may carry ids and times)."""
    for kind, pattern in _ERROR_KINDS:
        if pattern.search(error or ""):
            return kind
    return "other"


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


SAFETY_LABEL = {"clean": "🛡 чисто", "warn": "⚠️ осторожно", "danger": "⛔ опасно", "unknown": "❔ не проверено"}


def link_text(r: dict[str, Any]) -> str:
    """A link from the video with its safety verdict next to it."""
    check = r.get("check") or {}
    label = SAFETY_LABEL.get(check.get("verdict") or "")
    return f"{r['url']} — {label}" if label else r["url"]


def code_text(check: dict[str, Any] | None) -> str:
    if not check:
        return ""
    if check.get("verdict") == "clean":
        return f"🛡 Код прототипа: опасного не нашли ({check.get('files', 0)} файлов)"
    what = "; ".join(f["what"] for f in check.get("findings") or [])
    return f"{'⛔' if check.get('verdict') == 'danger' else '⚠️'} Код прототипа: {what}"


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
        """Send ``text`` unless ``key`` was already sent, trying again on a failed send.
        Returns True if sent now; an undelivered message is unmarked, so the next
        event with the same key sends it again."""
        if self.send is None or not self._mark(key):
            return False
        ok = self.send(text)
        for wait in SEND_WAITS:
            if ok:
                break
            time.sleep(wait)
            ok = self.send(text)
        if not ok:
            log.warning("notification %s was not delivered", key)
            with self.sessions() as session:
                session.execute(delete(NotifyLog).where(NotifyLog.key == key[:128]))
                session.commit()
        return ok

    def _pressed(self, video_id: str | None) -> bool:
        """The person asked for this video's dig/prototype (⭐ or 🧪)."""
        if not video_id:
            return False
        with self.sessions() as session:
            return session.scalar(select(Feedback.id).where(
                Feedback.video_id == video_id, Feedback.kind.in_(("star", "poc"))).limit(1)) is not None

    def on_event(self, kind: str, **data: Any) -> bool:
        """Send the Telegram message for ``kind`` if it has one; True if sent now."""
        now = data.get("now") or datetime.now(UTC)
        error = str(data.get("error"))
        if kind == "system_error" and error_kind(error) == "auth":
            day = now.astimezone().strftime("%Y%m%d")
            if data.get("backend") == "vibe":
                text = "🛑 Конвейер видео стоит: vibe не залогинен. Запусти `vibe` и войди в аккаунт."
            else:
                text = "🛑 Конвейер видео стоит: claude не залогинен. Запусти `claude` и сделай /login."
            return self._once(f"sys:auth:{day}", text)
        if kind == "system_error" and error_kind(error) == "billing":
            day = now.astimezone().strftime("%Y%m%d")
            who = "Mistral Vibe" if data.get("backend") == "vibe" else "Claude"
            return self._once(f"sys:billing:{day}", (
                f"🛑 Конвейер видео стоит: подписка {who} не работает (не оплачена или "
                f"закончилась). Нажатое подождёт и доделается само, когда подписка "
                f"заработает.\n\n{error[:300]}"))
        if kind == "system_error" and VIBE_MONTH_SPENT in error:
            # The 5-hour window clears by itself; a spent month stops the feed for days.
            month = now.astimezone(UTC).strftime("%Y%m")
            return self._once(
                f"sys:vibe_month:{month}",
                "⏸ Месячный бюджет токенов Vibe исчерпан, конвейер видео ждёт следующего месяца. "
                f"Поднять: {SITE_URL}/#settings → «Mistral Vibe».")
        if kind == "dig_ready":
            posted = as_utc(data.get("posted_at"))
            max_days = cfg.get(self.sessions, "notify_max_age_days")
            if (posted is not None and max_days and now - posted > timedelta(days=max_days)
                    and not self._pressed(data.get("video_id"))):
                return False  # an old video nobody asked about: its dig stays on the site only
            # The result first (the verdict), then what it was about, then the video.
            verdict = short_text(data.get("verdict") or "")
            headline = data.get("headline") or ""
            links = " · ".join(link_text(r) for r in data.get("links") or [])
            parts = (f"🔎 {verdict or headline}",
                     f"🔗 Из видео: {links}" if links else "",
                     f"по видео: «{headline}»" if verdict and headline else "",
                     data.get("url") or "")
            return self._once(f"dig:{data.get('video_id', '?')}", "\n\n".join(p for p in parts if p))
        if kind == "poc_ready":
            # What it does first, then one link that opens it on the site, then the video.
            title = data.get("title") or data.get("headline") or "прототип"
            report = data.get("report") or {}
            label = {"real": "✅ работает на настоящих данных", "partial": "◐ частично настоящее",
                     "demo": "⚠️ демо: данные выдуманы"}.get(report.get("status"), "")
            parts = (f"🧪 Прототип: {title}" + (f" — {label}" if label else ""),
                     f"Вопрос: {report['question']}" if report.get("question") else "",
                     f"Ответ: {report['answer']}" if report.get("answer") else data.get("result") or "",
                     f"Открыть: {SITE_URL}/#protos/{data.get('slug', '')}",
                     ("🔗 Из видео: " + " · ".join(link_text(r) for r in data["links"])) if data.get("links") else "",
                     code_text(data.get("code_check")),
                     f"по видео: «{data['headline']}»" if data.get("headline") else "")
            return self._once(f"poc:{data.get('video_id', '?')}", "\n\n".join(p for p in parts if p))
        if kind == "item_error" and data.get("stage") in ("dig", "poc") \
                and self._pressed(data.get("video_id")):
            what = "Проверка в вебе" if data["stage"] == "dig" else "Прототип"
            return self._once(f"fail:{data['stage']}:{data.get('video_id', '?')}:{now:%Y%m%d%H}", (
                f"⚠️ {what} не получился после всех повторов: {str(data.get('error'))[:300]}\n"
                f"Повторить: «Очереди» → «Ошибки» → ↻."))
        return False

    def handle(self, kind: str, **data: Any) -> None:
        """The pipeline's ``on_event``: log every event, send the few that matter."""
        log.info("event %s %s", kind, {k: v for k, v in data.items() if k != "now"})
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
