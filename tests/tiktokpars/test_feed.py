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


def add_card(s, vid, score, *, cluster=None, useful=True, category="ai_tools", kind="distill",
             made=timedelta(hours=1)):
    s.add(Analysis(
        video_id=vid, kind=kind, json=json.dumps({"headline": f"h{vid}", "theses": ["t"]}),
        useful=useful, category=category, score=score, headline=f"h{vid}", cluster_id=cluster,
        created_at=NOW - made,
    ))


def stage_status(sessions, vid, stage):
    with sessions() as s:
        return s.scalar(select(PipelineItem.status).where(
            PipelineItem.video_id == vid, PipelineItem.stage == stage))


def test_new_findings_limit_order_window_and_clusters(sessions):
    with sessions() as s:
        for i in range(14):
            add_video(s, f"v{i}")
            add_card(s, f"v{i}", score=i % 10, cluster=100 + i)
        # Two near-duplicates in one cluster: the higher score represents it.
        add_video(s, "d1")
        add_card(s, "d1", 9.5, cluster=7)
        add_video(s, "d2")
        add_card(s, "d2", 6, cluster=7)
        # A card made 3 days ago and a useless card are not new findings.
        add_video(s, "stale")
        add_card(s, "stale", 10, cluster=1, made=timedelta(days=3))
        add_video(s, "bad")
        add_card(s, "bad", 10, useful=False, cluster=2)
        s.commit()
        cards = feed.new_findings(s, limit=10, now=NOW)
    assert len(cards) == 10
    assert cards[0]["video_id"] == "d1" and cards[0]["similar"] == 1
    ids = {c["video_id"] for c in cards}
    assert "d2" not in ids and "stale" not in ids and "bad" not in ids
    scores = [c["score"] for c in cards]
    assert scores == sorted(scores, reverse=True)


def test_new_findings_go_by_card_date_not_video_date(sessions):
    """«🔥» digs up a year-old video: its fresh card is news."""
    with sessions() as s:
        add_video(s, "old_video", age=timedelta(days=365))
        add_card(s, "old_video", 7, made=timedelta(minutes=10))
        add_video(s, "fresh_video_old_card")
        add_card(s, "fresh_video_old_card", 9, made=timedelta(days=5))
        add_video(s, "yt", posted=False, age=timedelta(days=30))
        add_card(s, "yt", 6)
        s.commit()
        ids = [c["video_id"] for c in feed.new_findings(s, now=NOW)]
        assert ids == ["old_video", "yt"]
        since = [c["video_id"] for c in feed.new_findings(s, since=NOW - timedelta(days=6))]
        assert since == ["fresh_video_old_card", "old_video", "yt"]


def test_best_existing_fills_the_screen(sessions):
    with sessions() as s:
        add_video(s, "new1")
        add_card(s, "new1", 6, cluster=1)
        # Old cards: the best one of each cluster, no score floor, new ones excluded.
        for vid, score, cluster in (("o1", 8, 2), ("o2", 9, 2), ("o3", 3, 3), ("o4", 5, 1)):
            add_video(s, vid, age=timedelta(days=20))
            add_card(s, vid, score, cluster=cluster, made=timedelta(days=20))
        s.commit()
        new = feed.new_findings(s, now=NOW)
        assert [c["video_id"] for c in new] == ["new1"]
        best = feed.best_existing(s, exclude=new)
        assert [c["video_id"] for c in best] == ["o2", "o3"]  # o4 shares new1's cluster
        assert best[0]["similar"] == 1
        main = feed.main_feed(s, now=NOW)
        assert [c["video_id"] for c in main["new"]] == ["new1"]
        assert [c["video_id"] for c in main["best"]] == ["o2", "o3"] and main["weak"] is False


def test_main_feed_without_best_when_enough_new_and_weak_flag(sessions):
    with sessions() as s:
        for i in range(3):
            add_video(s, f"n{i}")
            add_card(s, f"n{i}", 6, cluster=10 + i)
        add_video(s, "old")
        add_card(s, "old", 9, cluster=99, made=timedelta(days=9))
        s.commit()
        main = feed.main_feed(s, now=NOW)
        assert len(main["new"]) == 3 and main["best"] == []
    with sessions() as s:
        for vid in ("n0", "n1", "n2", "old"):
            s.query(Analysis).filter_by(video_id=vid).update({"score": 3, "created_at": NOW - timedelta(days=9)})
        s.commit()
        main = feed.main_feed(s, now=NOW)
        assert main["new"] == [] and len(main["best"]) == 4 and main["weak"] is True
        assert feed.main_feed(s, category="money", now=NOW) == {
            "ready": [], "new": [], "best": [], "weak": False, "counts": {"todo": 0, "done": 0}}


def test_down_and_trash_hide_from_the_feed(sessions):
    with sessions() as s:
        for vid in ("a", "b", "c"):
            add_video(s, vid)
            add_card(s, vid, 8)
        s.commit()
    feed.apply_feedback(sessions, "a", "down")
    feed.apply_feedback(sessions, "b", "trash")
    with sessions() as s:
        assert [c["video_id"] for c in feed.new_findings(s, now=NOW)] == ["c"]
        assert feed.best_existing(s) == [c for c in feed.best_existing(s) if c["video_id"] == "c"]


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


def test_min_score_keeps_weak_new_cards_in_archive(sessions):
    with sessions() as s:
        add_video(s, "weak")
        add_card(s, "weak", 2)
        add_video(s, "good")
        add_card(s, "good", 6)
        s.commit()
        assert [c["video_id"] for c in feed.new_findings(s, min_score=5, now=NOW)] == ["good"]
        assert {c["video_id"] for c in feed.archive(s)} == {"weak", "good"}


def test_dismissing_a_card_hides_its_whole_cluster(sessions):
    with sessions() as s:
        for vid, score in (("d1", 9), ("d2", 7)):
            add_video(s, vid)
            add_card(s, vid, score, cluster=5)
        add_video(s, "old")
        add_card(s, "old", 6, cluster=5, made=timedelta(days=9))
        add_video(s, "other")
        add_card(s, "other", 3, cluster=6)
        s.commit()
    feed.apply_feedback(sessions, "d1", "down")
    with sessions() as s:
        main = feed.main_feed(s, now=NOW)
        shown = [c["video_id"] for c in main["new"] + main["best"]]
        assert shown == ["other"]  # neither d2 nor the old one replaces the dismissed d1
    feed.undo_feedback(sessions, "d1", "down")
    with sessions() as s:
        assert feed.new_findings(s, now=NOW)[0]["video_id"] == "d1"


def ids(cards):
    return [c["video_id"] for c in cards]


def inbox(sessions):
    with sessions() as s:
        m = feed.main_feed(s, now=NOW)
    return ids(m["ready"]) + ids(m["new"]) + ids(m["best"])


def test_done_and_todo_take_a_card_out_of_the_inbox(sessions):
    with sessions() as s:
        for vid, score in (("a", 8), ("b", 7), ("c", 6), ("d", 5)):
            add_video(s, vid)
            add_card(s, vid, score)
        s.commit()
    feed.apply_feedback(sessions, "a", "done")
    feed.apply_feedback(sessions, "b", "todo")
    feed.apply_feedback(sessions, "c", "up")  # 👍 is taste only: the card stays
    assert inbox(sessions) == ["c", "d"]
    with sessions() as s:
        assert ids(feed.todo_list(s)) == ["b"]
        assert ids(feed.archive(s, done=True)) == ["a"]
        assert feed.counts(s) == {"todo": 1, "done": 1}
    # ✓ on a 📌 card moves it to the archive; undo ✓ brings it back to the inbox.
    feed.apply_feedback(sessions, "b", "done")
    with sessions() as s:
        assert feed.todo_list(s) == [] and ids(feed.archive(s, done=True)) == ["b", "a"]
    assert feed.undo_feedback(sessions, "b", "done")
    assert "b" in inbox(sessions)


def test_done_hides_near_duplicates_too(sessions):
    with sessions() as s:
        add_video(s, "a")
        add_card(s, "a", 8, cluster=1)
        add_video(s, "a2")
        add_card(s, "a2", 6, cluster=1)
        add_video(s, "z")
        add_card(s, "z", 5)
        s.commit()
    feed.apply_feedback(sessions, "a", "done")
    assert inbox(sessions) == ["z"]


def test_finished_check_heads_the_inbox_until_handled(sessions):
    with sessions() as s:
        for vid, score in (("top", 9), ("dug", 5)):
            add_video(s, vid)
            add_card(s, vid, score)
        s.commit()
    feed.apply_feedback(sessions, "dug", "star")
    assert inbox(sessions) == ["top", "dug"]  # the check is not done yet
    with sessions() as s:
        add_card(s, "dug", None, kind="dig")
        s.commit()
        assert ids(feed.main_feed(s, now=NOW)["ready"]) == ["dug"]
    assert inbox(sessions) == ["dug", "top"]
    feed.apply_feedback(sessions, "dug", "todo")
    assert inbox(sessions) == ["top"]


def test_rejected_view_includes_thumbs_down(sessions):
    with sessions() as s:
        add_video(s, "a")
        add_card(s, "a", 8)
        add_video(s, "r")
        add_card(s, "r", None, useful=False, kind="triage")
        s.commit()
    feed.apply_feedback(sessions, "a", "down")
    with sessions() as s:
        assert sorted(ids(feed.archive(s, rejected=True))) == ["a", "r"]
        assert feed.archive(s, done=True) == []
