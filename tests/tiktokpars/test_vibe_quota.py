from datetime import UTC, datetime, timedelta

import pytest

from tiktokpars import service
from tiktokpars.config import Settings
from tiktokpars.db.models import LLMCall
from tiktokpars.distill import settings as cfg
from tiktokpars.distill import vibe_quota
from tiktokpars.distill.notify import error_kind

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)  # November: 30 days


@pytest.fixture
def store(tmp_path):
    return service.Store(Settings(TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}",
                                  TT_DATA_DIR=str(tmp_path)))


def _call(store, model, tokens, ago):
    with store.sessions() as s:
        s.add(LLMCall(stage="distill", model=model, input_tokens=tokens, output_tokens=0,
                      cache_read=999_999, ok=True, ts=NOW - ago))
        s.commit()


def test_counts_only_vibe_rows_and_this_month(store):
    cfg.set_value(store.sessions, "vibe_tokens_month", 10_000_000)
    _call(store, "vibe:m", 1_000_000, timedelta(days=3))
    _call(store, "vibe:m", 50_000, timedelta(hours=1))
    _call(store, "sonnet", 9_000_000, timedelta(hours=1))  # Claude: not in the Vibe budget
    _call(store, "vibe:m", 7_000_000, timedelta(days=30))  # October
    q = vibe_quota.snapshot(store.sessions, NOW)
    assert q["month_used"] == 1_050_000 and q["seven_day"] == pytest.approx(0.105)
    # 5 h of a 30-day month × burst 3 = 10M × 5/720 × 3
    assert q["window_budget"] == 208_333 and q["window_used"] == 50_000
    assert q["five_hour"] == pytest.approx(50_000 / (10_000_000 * 5 / 720 * 3))
    assert q["five_hour_resets_at"] == NOW - timedelta(hours=1) + timedelta(hours=5)
    assert q["seven_day_resets_at"] == datetime(2026, 12, 1, tzinfo=UTC)
    assert vibe_quota.refusal(store.sessions, NOW) is None


def test_refuses_on_full_window_then_full_month(store):
    cfg.set_value(store.sessions, "vibe_tokens_month", 10_000_000)
    _call(store, "vibe:m", 210_000, timedelta(hours=2))
    why = vibe_quota.refusal(store.sessions, NOW)
    assert "5-hour token window" in why and error_kind(why) == "rate"
    assert vibe_quota.refusal(store.sessions, NOW + timedelta(hours=4)) is None  # window passed
    cfg.set_value(store.sessions, "vibe_tokens_month", 200_000)
    assert "monthly token budget" in vibe_quota.refusal(store.sessions, NOW + timedelta(hours=4))


def test_full_window_resets_when_it_falls_under_budget(store):
    cfg.set_value(store.sessions, "vibe_tokens_month", 10_000_000)
    _call(store, "vibe:m", 50_000, timedelta(hours=4))  # leaves in 1 h: still 260k left
    _call(store, "vibe:m", 200_000, timedelta(hours=3))  # leaves in 2 h: under budget then
    _call(store, "vibe:m", 60_000, timedelta(hours=1))
    q = vibe_quota.snapshot(store.sessions, NOW)
    assert q["five_hour"] > 1
    assert q["five_hour_resets_at"] == NOW + timedelta(hours=2)
    assert vibe_quota.refusal(store.sessions, NOW + timedelta(hours=1, minutes=30))
    assert vibe_quota.refusal(store.sessions, NOW + timedelta(hours=2, minutes=1)) is None


def test_zero_budget_means_no_limit(store):
    assert cfg.get(store.sessions, "vibe_tokens_month") == 0  # the default: no budget
    _call(store, "vibe:m", 10**9, timedelta(hours=1))
    q = vibe_quota.snapshot(store.sessions, NOW)
    assert q["five_hour"] is None and q["seven_day"] is None
    assert vibe_quota.refusal(store.sessions, NOW) is None


def test_record_writes_a_snapshot_burn_reads(store):
    from tiktokpars.distill import burn
    cfg.set_value(store.sessions, "vibe_tokens_month", 10_000_000)
    _call(store, "vibe:m", 104_166, timedelta(hours=1))
    vibe_quota.record(store.sessions, NOW)
    snap = burn.latest_quota(store.sessions)
    assert snap.five_hour == pytest.approx(0.5, abs=0.01)


def test_burst_must_be_at_least_one(store):
    with pytest.raises(ValueError):
        cfg.set_value(store.sessions, "vibe_burst", 0.5)
