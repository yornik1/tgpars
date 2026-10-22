from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tiktokpars.db.models import QuotaSnapshot
from tiktokpars.db.session import create_db_engine, init_db, make_session_factory
from tiktokpars.distill.notify import Notifications, _hour, telegram_send

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)


@pytest.fixture
def sent(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 't.db'}")
    init_db(engine)
    box: list[str] = []

    def send(text: str) -> bool:
        box.append(text)
        return True

    return Notifications(make_session_factory(engine), send), box


def snap(five=None, week=None, five_reset=NOW + timedelta(hours=3), week_reset=NOW + timedelta(days=4)):
    return QuotaSnapshot(
        ts=NOW, five_hour=five, seven_day=week,
        five_hour_resets_at=five_reset, seven_day_resets_at=week_reset,
    )


def test_below_thresholds_sends_nothing(sent):
    n, box = sent
    assert n.quota(snap(0.5, 0.3), now=NOW) == []
    assert box == []


def test_five_hour_threshold_once_per_window(sent):
    n, box = sent
    assert len(n.quota(snap(0.72, 0.3), now=NOW)) == 1
    assert n.quota(snap(0.75, 0.3), now=NOW) == []  # same window, same threshold
    # The CLI reports the reset time with drifting seconds: still the same window.
    drift = snap(0.76, 0.3, five_reset=NOW + timedelta(hours=3, seconds=17))
    assert n.quota(drift, now=NOW) == []
    assert len(n.quota(snap(0.91, 0.3), now=NOW)) == 1  # next threshold
    assert len(box) == 2
    assert "72%" in box[0] and "91%" in box[1]


def test_jump_over_both_thresholds_sends_one(sent):
    n, box = sent
    assert len(n.quota(snap(0.95, 0.3), now=NOW)) == 1
    assert n.quota(snap(0.96, 0.3), now=NOW) == []
    assert len(box) == 1


def test_new_window_sends_again(sent):
    n, box = sent
    n.quota(snap(0.8, 0.3), now=NOW)
    n.quota(snap(0.8, 0.3, five_reset=NOW + timedelta(hours=8)), now=NOW)
    assert len(box) == 2


def test_weekly_threshold(sent):
    n, box = sent
    assert len(n.quota(snap(0.1, 0.85), now=NOW)) == 1
    assert "недельный" in box[0]


def test_burn_hint_before_weekly_reset(sent):
    n, _box = sent
    soon = snap(0.1, 0.4, week_reset=NOW + timedelta(hours=10))
    keys = n.quota(soon, now=NOW)
    assert keys and keys[0].startswith("quota:burn:")
    assert n.quota(soon, now=NOW) == []
    # Far from the reset, or mostly used: no hint.
    assert n.quota(snap(0.1, 0.4, week_reset=NOW + timedelta(days=3)), now=NOW) == []
    assert n.quota(snap(0.1, 0.75, week_reset=NOW + timedelta(hours=5)), now=NOW) == []


def test_events_are_deduplicated(sent):
    n, box = sent
    assert n.on_event("system_error", lane="fast", error="Not logged in", now=NOW)
    assert not n.on_event("system_error", lane="fast", error="Not logged in", now=NOW)
    assert n.on_event("system_error", lane="fast", error="Not logged in", now=NOW + timedelta(hours=1))
    assert n.on_event("daily_limit", stage="dig", limit=10, now=NOW)
    assert not n.on_event("daily_limit", stage="dig", limit=10, now=NOW + timedelta(minutes=5))
    assert n.on_event("dig_ready", video_id="v1", headline="H", verdict="ok", url="u")
    assert not n.on_event("dig_ready", video_id="v1", headline="H", verdict="ok", url="u")
    assert not n.on_event("card_ready", video_id="v1")
    assert len(box) == 4


def test_silent_without_token(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 't.db'}")
    init_db(engine)
    assert telegram_send("", "") is None
    n = Notifications(make_session_factory(engine), None)
    assert not n.enabled
    assert n.quota(snap(0.99, 0.99), now=NOW) == []
    assert not n.on_event("dig_ready", video_id="v1")


def test_hour_rounding():
    base = datetime(2026, 10, 22, 14, 0, tzinfo=UTC)
    assert _hour(base + timedelta(seconds=40)) == _hour(base - timedelta(seconds=40)) == "20261022T14"


def test_handle_checks_latest_quota_after_work(sent):
    n, box = sent
    with n.sessions() as session:
        session.add(snap(0.93, 0.2, five_reset=datetime.now(UTC) + timedelta(hours=2)))
        session.commit()
    n.handle("item_processed", stage="distill", video_id="v")
    n.handle("item_processed", stage="distill", video_id="v")
    n.handle("card_ready", video_id="v")
    assert len(box) == 1 and "93%" in box[0]


def test_make_event_handler_is_silent_without_token(tmp_path):
    from tiktokpars.config import Settings
    from tiktokpars.distill.notify import make_event_handler
    from tiktokpars.service import Store

    store = Store(Settings(TT_DATABASE_URL=f"sqlite:///{tmp_path / 's.db'}",
                           TT_DATA_DIR=str(tmp_path), TG_BOT_TOKEN="", TG_ALERT_CHAT_ID=""))
    make_event_handler(store)("dig_ready", video_id="v")  # no exception, nothing sent


def test_system_errors_deduplicated_by_kind_not_text(sent):
    n, box = sent
    assert n.on_event("system_error", lane="opus", error="API 429 req_abc rate limit", now=NOW)
    assert not n.on_event("system_error", lane="opus", error="API 429 req_xyz rate limit", now=NOW)
    assert n.on_event("system_error", lane="opus", error="Not logged in · Please run /login", now=NOW)
    assert len(box) == 2


def test_burn_messages(sent):
    n, box = sent
    until = (NOW + timedelta(hours=2)).isoformat()
    assert n.on_event("burn_started", until=until, cap=1.0, now=NOW)
    assert not n.on_event("burn_started", until=until, cap=1.0, now=NOW)
    assert n.on_event("burn_done", reason="cap", now=NOW)
    assert "включён" in box[0] and "100%" in box[0]
    assert "окно заполнено" in box[1]
