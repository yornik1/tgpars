from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from tiktokpars.db.models import Analysis, Feedback, PipelineItem, ProfileStat, Video
from tiktokpars.db.session import create_db_engine, init_db, make_session_factory
from tiktokpars.distill import feed, queue

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)


@pytest.fixture
def sessions(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'f.db'}")
    init_db(engine)
    return make_session_factory(engine)


def add_video(s, vid, *, age=timedelta(hours=2), posted=True):
    s.add(Video(
        video_id=vid, platform="tiktok", username="u", url=f"https://x/{vid}",
        posted_at=(NOW - age) if posted else None, first_seen_at=NOW - age,
    ))


def add_card(s, vid, score, *, cluster=None, useful=True, category="ai_tools", kind="distill"):
    s.add(Analysis(
        video_id=vid, kind=kind, json=json.dumps({"headline": f"h{vid}", "theses": ["t"]}),
        useful=useful, category=category, score=score, headline=f"h{vid}", cluster_id=cluster,
    ))


def stage_status(sessions, vid, stage):
    with sessions() as s:
        return s.scalar(select(PipelineItem.status).where(
            PipelineItem.video_id == vid, PipelineItem.stage == stage))


def test_today_limit_order_window_and_clusters(sessions):
    with sessions() as s:
        for i in range(14):
            add_video(s, f"v{i}")
            add_card(s, f"v{i}", score=i % 10, cluster=100 + i)
        # Two near-duplicates in one cluster: the higher score represents it.
        add_video(s, "d1")
        add_card(s, "d1", 9.5, cluster=7)
        add_video(s, "d2")
        add_card(s, "d2", 6, cluster=7)
        # Old video (backlog) and a useless card never reach "Сегодня".
        add_video(s, "old", age=timedelta(days=5))
        add_card(s, "old", 10, cluster=1)
        add_video(s, "bad")
        add_card(s, "bad", 10, useful=False, cluster=2)
        s.commit()
        cards = feed.today(s, limit=10, now=NOW)
    assert len(cards) == 10
    assert cards[0]["video_id"] == "d1" and cards[0]["similar"] == 1
    ids = {c["video_id"] for c in cards}
    assert "d2" not in ids and "old" not in ids and "bad" not in ids
    scores = [c["score"] for c in cards]
    assert scores == sorted(scores, reverse=True)


def test_today_uses_first_seen_when_no_post_date(sessions):
    with sessions() as s:
        add_video(s, "yt", posted=False)
        add_card(s, "yt", 5)
        add_video(s, "yt_old", posted=False, age=timedelta(days=3))
        add_card(s, "yt_old", 9)
        s.commit()
        assert [c["video_id"] for c in feed.today(s, now=NOW)] == ["yt"]


def test_down_and_trash_hide_from_today(sessions):
    with sessions() as s:
        for vid in ("a", "b", "c"):
            add_video(s, vid)
            add_card(s, vid, 8)
        s.commit()
    feed.apply_feedback(sessions, "a", "down")
    feed.apply_feedback(sessions, "b", "trash")
    with sessions() as s:
        assert [c["video_id"] for c in feed.today(s, now=NOW)] == ["c"]


def test_up_on_rejected_queues_distill(sessions):
    with sessions() as s:
        add_video(s, "r")
        add_card(s, "r", None, useful=False, kind="triage", category="learning")
        s.commit()
    out = feed.apply_feedback(sessions, "r", "up")
    assert out["enqueued"] == ["distill"]
    assert stage_status(sessions, "r", "distill") == "queued"
    with sessions() as s:
        assert s.get(ProfileStat, "learning").likes == 1
        item = s.scalar(select(PipelineItem).where(PipelineItem.video_id == "r"))
        assert item.bypass_limit


def test_up_on_card_changes_profile_only(sessions):
    with sessions() as s:
        add_video(s, "a")
        add_card(s, "a", 8)
        s.commit()
    assert feed.apply_feedback(sessions, "a", "up")["enqueued"] == []
    feed.apply_feedback(sessions, "a", "down")  # latest opinion wins
    with sessions() as s:
        stat = s.get(ProfileStat, "ai_tools")
        assert (stat.likes, stat.dislikes) == (0, 1)
        kinds = s.scalars(select(Feedback.kind).where(Feedback.video_id == "a")).all()
        assert kinds == ["down"]


def test_star_queues_dig_or_distill_and_never_redoes(sessions):
    with sessions() as s:
        add_video(s, "card")
        add_card(s, "card", 5)
        add_video(s, "nocard")
        s.commit()
    assert feed.apply_feedback(sessions, "card", "star")["enqueued"] == ["dig"]
    assert feed.apply_feedback(sessions, "nocard", "star")["enqueued"] == ["distill"]
    # Dig finished -> another ⭐ does not pay for a second dig.
    item = queue.claim(sessions, "dig")
    queue.finish(sessions, item.id)
    with sessions() as s:
        add_card(s, "card", None, kind="dig")
        s.commit()
    assert feed.apply_feedback(sessions, "card", "star")["enqueued"] == []
    assert stage_status(sessions, "card", "dig") == "done"


def test_poc_goes_through_missing_stages(sessions):
    with sessions() as s:
        add_video(s, "a")
        add_card(s, "a", 8)
        add_card(s, "a", None, kind="dig")
        add_video(s, "b")
        add_card(s, "b", 8)
        add_video(s, "c")
        s.commit()
    assert feed.apply_feedback(sessions, "a", "poc")["enqueued"] == ["poc"]
    assert feed.apply_feedback(sessions, "b", "poc")["enqueued"] == ["dig"]
    assert feed.apply_feedback(sessions, "c", "poc")["enqueued"] == ["distill"]


def test_trash_removes_all_stages(sessions):
    with sessions() as s:
        add_video(s, "a")
        s.commit()
    queue.enqueue(sessions, "a", "transcribe")
    queue.enqueue(sessions, "a", "distill")
    feed.apply_feedback(sessions, "a", "trash")
    assert stage_status(sessions, "a", "transcribe") == "removed"
    assert stage_status(sessions, "a", "distill") == "removed"


def test_retry_failed_stage_on_star(sessions):
    with sessions() as s:
        add_video(s, "a")
        add_card(s, "a", 8)
        s.commit()
    queue.enqueue(sessions, "a", "dig")
    item = queue.claim(sessions, "dig")
    queue.finish(sessions, item.id, status="error", error="x")
    assert feed.apply_feedback(sessions, "a", "star")["enqueued"] == ["dig"]
    assert stage_status(sessions, "a", "dig") == "queued"


def test_archive_filters_and_rejected(sessions):
    with sessions() as s:
        add_video(s, "a")
        add_card(s, "a", 8, category="money")
        add_video(s, "b", age=timedelta(days=10))
        add_card(s, "b", 4, category="job")
        add_video(s, "r")
        add_card(s, "r", None, useful=False, kind="triage")
        add_video(s, "saved")
        add_card(s, "saved", None, useful=False, kind="triage")
        add_card(s, "saved", 7)
        s.commit()
        assert [c["video_id"] for c in feed.archive(s)] == ["a", "saved", "b"]
        assert [c["video_id"] for c in feed.archive(s, category="job")] == ["b"]
        assert [c["video_id"] for c in feed.archive(s, q="hsav")] == ["saved"]
        assert [c["video_id"] for c in feed.archive(s, rejected=True)] == ["r"]


def test_unknown_inputs(sessions):
    with pytest.raises(ValueError):
        feed.apply_feedback(sessions, "x", "love")
    with pytest.raises(LookupError):
        feed.apply_feedback(sessions, "missing", "up")


def test_undo(sessions):
    with sessions() as s:
        add_video(s, "a")
        add_card(s, "a", 8)
        s.commit()
    feed.apply_feedback(sessions, "a", "up")
    assert feed.undo_feedback(sessions, "a", "up")
    assert not feed.undo_feedback(sessions, "a", "up")
    with sessions() as s:
        assert s.get(ProfileStat, "ai_tools").likes == 0


def test_star_on_rejected_card_queues_dig(sessions):
    with sessions() as s:
        add_video(s, "rej")
        add_card(s, "rej", 2, useful=False)
        s.commit()
    queue.enqueue(sessions, "rej", "distill")
    queue.finish(sessions, queue.claim(sessions, "distill").id)
    assert feed.apply_feedback(sessions, "rej", "star")["enqueued"] == ["dig"]
    with sessions() as s:
        add_card(s, "rej", None, kind="dig")
        s.commit()
    assert feed.apply_feedback(sessions, "rej", "poc")["enqueued"] == ["poc"]


def test_today_min_score_keeps_weak_cards_in_archive(sessions):
    with sessions() as s:
        add_video(s, "weak")
        add_card(s, "weak", 2)
        add_video(s, "good")
        add_card(s, "good", 6)
        s.commit()
        assert [c["video_id"] for c in feed.today(s, min_score=5, now=NOW)] == ["good"]
        assert {c["video_id"] for c in feed.archive(s)} == {"weak", "good"}
