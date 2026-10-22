from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tiktokpars.db.models import Analysis, Feedback, LLMCall, PipelineItem, QuotaSnapshot, Video
from tiktokpars.db.session import create_db_engine, init_db, make_session_factory
from tiktokpars.distill.usage import usage_report, wasted_video_ids

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)


@pytest.fixture
def session(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'u.db'}")
    init_db(engine)
    with make_session_factory(engine)() as s:
        yield s


def call(vid, stage, model, tokens, cost=0.01, ok=True, ts=NOW - timedelta(hours=1)):
    return LLMCall(
        ts=ts, video_id=vid, stage=stage, model=model, input_tokens=tokens, output_tokens=0,
        cache_create=0, cache_read=0, cost_usd=cost, duration_ms=10, ok=ok,
    )


def video(vid, user):
    return Video(video_id=vid, platform="tiktok", username=user, url=f"https://x/{vid}")


def test_report_totals_wasted_and_channels(session):
    session.add_all([
        video("a", "good"), video("b", "good"), video("c", "meh"), video("d", "meh"),
        Analysis(video_id="a", kind="distill", json="{}", useful=True, score=8),
        Analysis(video_id="b", kind="distill", json="{}", useful=True, score=7),
        Analysis(video_id="c", kind="distill", json="{}", useful=False, score=2),
        PipelineItem(video_id="d", stage="distill", status="removed"),
        call("a", "distill", "sonnet", 1000),
        call("b", "distill", "sonnet", 1000),
        call("c", "distill", "sonnet", 3000),
        call("d", "triage", "haiku", 500, ok=False),
        call(None, "dig", "opus", 100),
        call("a", "distill", "sonnet", 99_999, ts=NOW - timedelta(days=30)),  # outside window
        QuotaSnapshot(ts=NOW, five_hour=0.4, seven_day=0.2),
    ])
    session.commit()

    r = usage_report(session, days=7, now=NOW)
    assert r["total"]["calls"] == 5
    assert r["total"]["tokens"] == 5600
    assert r["total"]["errors"] == 1
    assert r["wasted"]["tokens"] == 3500  # c (useless) + d (removed)
    assert r["wasted_share"] == round(3500 / 5600, 3)
    assert {s["stage"]: s["tokens"] for s in r["by_stage"]} == {"distill": 5000, "triage": 500, "dig": 100}
    assert r["by_model"][0]["model"] == "sonnet"
    chans = {c["channel"]: c for c in r["by_channel"]}
    assert chans["tiktok:@good"]["useful_cards"] == 2
    assert chans["tiktok:@meh"]["useful_cards"] == 0
    assert r["by_channel"][0]["channel"] == "tiktok:@meh"  # worst efficiency first
    assert r["quota"]["five_hour"] == 0.4


def test_triage_reject_rescued_by_like_is_not_wasted(session):
    session.add_all([
        Analysis(video_id="x", kind="triage", json="{}", useful=False),
        Analysis(video_id="x", kind="distill", json="{}", useful=True),
        Feedback(video_id="y", kind="down"),
    ])
    session.commit()
    assert wasted_video_ids(session) == {"y"}


def test_empty_db(session):
    r = usage_report(session, now=NOW)
    assert r["total"]["calls"] == 0 and r["wasted_share"] == 0.0 and r["quota"] is None
