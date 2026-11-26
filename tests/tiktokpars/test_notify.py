from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tiktokpars.db.session import create_db_engine, init_db, make_session_factory
from tiktokpars.distill import settings as cfg
from tiktokpars.distill.notify import Notifications, error_kind, short_text, telegram_send

NOW = datetime.now(UTC)
RATE = "You've hit your session limit · resets 8:30pm (Europe/Kiev) (exit 1) api_error_status=429"


@pytest.fixture
def sent(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 't.db'}")
    init_db(engine)
    box: list[str] = []

    def send(text: str) -> bool:
        box.append(text)
        return True

    return Notifications(make_session_factory(engine), send), box


def test_service_events_never_reach_telegram(sent):
    n, box = sent
    n.handle("system_error", lane="opus", error=RATE, now=NOW)
    n.handle("daily_limit", stage="dig", limit=10, now=NOW)
    n.handle("burn_started", until=(NOW + timedelta(hours=2)).isoformat(), cap=1.0, now=NOW)
    n.handle("burn_done", reason="limit", now=NOW)
    n.handle("item_processed", stage="distill", video_id="v", now=NOW)
    n.handle("card_ready", video_id="v", now=NOW)
    assert box == []


def test_auth_error_goes_to_telegram_once_a_day(sent):
    n, box = sent
    n.handle("system_error", lane="fast", error="Not logged in · Please run /login", now=NOW)
    n.handle("system_error", lane="opus", error="Not logged in · Please run /login", now=NOW)
    assert len(box) == 1 and "/login" in box[0]


def test_vibe_auth_error_names_vibe(sent):
    n, box = sent
    n.handle("system_error", lane="fast", error="401 Unauthorized", backend="vibe", now=NOW)
    assert len(box) == 1 and "vibe не залогинен" in box[0] and "claude" not in box[0]


def test_spent_vibe_month_goes_to_telegram_once_a_month(sent):
    from tiktokpars.db.models import LLMCall
    from tiktokpars.distill import vibe_quota
    n, box = sent
    window = "vibe 5-hour token window used: 300,000 of 208,333 (rate limit)"
    n.handle("system_error", lane="opus", error=window, backend="vibe", now=NOW)
    assert box == []  # the 5-hour window clears by itself
    with n.sessions() as session:  # the real refusal text, not a copy of it
        session.add(LLMCall(stage="dig", model="vibe:m", input_tokens=900, output_tokens=200,
                            cache_create=0, cache_read=0, cost_usd=0, duration_ms=1, ok=True))
        session.commit()
    cfg.set_value(n.sessions, "vibe_tokens_month", 1000)
    month = vibe_quota.refusal(n.sessions)
    assert month and "monthly" in month
    n.handle("system_error", lane="opus", error=month, backend="vibe", now=NOW)
    n.handle("system_error", lane="fast", error=month, backend="vibe", now=NOW)
    assert len(box) == 1 and "vibe_tokens_month" in box[0]


def test_dig_of_fresh_video_is_short(sent):
    n, box = sent
    verdict = "Стоит посмотреть. " + "Очень длинное объяснение " * 40
    assert n.on_event("dig_ready", video_id="v1", headline="H", verdict=verdict, url="https://t/v1",
                      posted_at=NOW - timedelta(days=1), now=NOW)
    assert not n.on_event("dig_ready", video_id="v1", headline="H", verdict="x", url="u", now=NOW)
    assert box[0].startswith("🔎 H") and box[0].endswith("https://t/v1")
    assert len(box[0]) < 400


def test_dig_of_old_video_stays_on_site(sent):
    n, box = sent
    assert not n.on_event("dig_ready", video_id="old", headline="H", verdict="v", url="u",
                          posted_at=NOW - timedelta(days=19), now=NOW)
    cfg.set_value(n.sessions, "notify_max_age_days", 0)
    assert n.on_event("dig_ready", video_id="old", headline="H", verdict="v", url="u",
                      posted_at=NOW - timedelta(days=19), now=NOW)
    assert len(box) == 1


def test_short_text_cuts_at_sentence():
    text = "Первая фраза. " + "слово " * 100
    assert short_text(text, 30) == "Первая фраза."
    assert short_text("короткий текст") == "короткий текст"
    assert short_text("а" * 10 + " " + "б" * 100, 50).endswith("…")


def test_error_kind():
    assert error_kind(RATE) == "rate"
    assert error_kind("Not logged in · Please run /login") == "auth"
    assert error_kind("something odd") == "other"


def test_silent_without_token(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 't.db'}")
    init_db(engine)
    assert telegram_send("", "") is None
    n = Notifications(make_session_factory(engine), None)
    assert not n.enabled
    assert not n.on_event("dig_ready", video_id="v1", now=NOW)


def test_make_event_handler_is_silent_without_token(tmp_path):
    from tiktokpars.config import Settings
    from tiktokpars.distill.notify import make_event_handler
    from tiktokpars.service import Store

    store = Store(Settings(TT_DATABASE_URL=f"sqlite:///{tmp_path / 's.db'}",
                           TT_DATA_DIR=str(tmp_path), TG_BOT_TOKEN="", TG_ALERT_CHAT_ID=""))
    make_event_handler(store)("dig_ready", video_id="v")  # no exception, nothing sent
