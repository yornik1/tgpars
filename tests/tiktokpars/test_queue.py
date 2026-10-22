import threading
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tiktokpars import service
from tiktokpars.config import Settings
from tiktokpars.db.models import Analysis, Feedback, PipelineItem, Video, WatchedChannel
from tiktokpars.distill import queue


@pytest.fixture
def store(tmp_path):
    # A real file (not :memory:) so WAL and several connections behave like prod.
    settings = Settings(
        TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}", TT_DATA_DIR=str(tmp_path))
    return service.Store(settings)


def _get(store, item_id) -> PipelineItem:
    with store.sessions() as session:
        return session.get(PipelineItem, item_id)


def _claim_all_in_threads(store, n_threads):
    """Every thread claims until the queue is empty; returns all claimed ids."""
    barrier = threading.Barrier(n_threads)
    got: list[int] = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def worker():
        try:
            barrier.wait()
            while (item := queue.claim(store.sessions, "distill")) is not None:
                with lock:
                    got.append(item.id)
        except BaseException as exc:  # noqa: BLE001 - surface thread errors in the test
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    return got


def test_db_runs_in_wal(store):
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"


def test_two_threads_one_item_exactly_one_claims(store):
    for round_ in range(5):
        queue.enqueue(store.sessions, f"v{round_}", "distill")
        got = _claim_all_in_threads(store, 2)
        assert len(got) == 1
        item = _get(store, got[0])
        assert item.status == "running" and item.attempts == 1


def test_many_items_many_threads_no_duplicates(store):
    for i in range(20):
        queue.enqueue(store.sessions, f"v{i}", "distill")
    got = _claim_all_in_threads(store, 4)
    assert len(got) == 20 and len(set(got)) == 20
    assert queue.counts(store.sessions)["distill"] == {"running": 20}


def test_claim_order_and_stage(store):
    queue.enqueue(store.sessions, "low", "distill", priority=-1)
    queue.enqueue(store.sessions, "first", "distill")
    queue.enqueue(store.sessions, "second", "distill")
    queue.enqueue(store.sessions, "other", "dig")
    claimed = [queue.claim(store.sessions, "distill").video_id for _ in range(3)]
    assert claimed == ["first", "second", "low"]
    assert queue.claim(store.sessions, "distill") is None
    assert queue.claim(store.engine, "dig").video_id == "other"  # engine works too
    with pytest.raises(ValueError):
        queue.claim(store.sessions, "nope")


def test_recover_running(store):
    queue.enqueue(store.sessions, "a", "transcribe")
    queue.enqueue(store.sessions, "b", "transcribe")
    queue.enqueue(store.sessions, "c", "transcribe")
    queue.claim(store.sessions, "transcribe")
    queue.claim(store.sessions, "transcribe")
    assert queue.recover_running(store.sessions) == 2
    assert queue.counts(store.sessions)["transcribe"] == {"queued": 3}
    assert queue.recover_running(store.sessions) == 0


def test_remove_while_running_result_not_written(store):
    queue.enqueue(store.sessions, "v", "distill")
    queue.enqueue(store.sessions, "v", "dig")
    item = queue.claim(store.sessions, "distill")
    assert queue.remove_video(store.sessions, "v") == 2
    assert queue.finish(store.sessions, item.id) is False
    assert queue.fail(store.sessions, item.id, "boom") is False
    assert _get(store, item.id).status == "removed"
    assert queue.claim(store.sessions, "dig") is None  # removed is never claimed


def test_finish_done(store):
    queue.enqueue(store.sessions, "v", "triage")
    item = queue.claim(store.sessions, "triage")
    assert queue.finish(store.sessions, item.id, "skipped", "короткий текст") is True
    row = _get(store, item.id)
    assert row.status == "skipped" and row.error == "короткий текст"
    assert queue.finish(store.sessions, item.id) is False  # only from running


def _video(store, video_id):
    with store.sessions() as session:
        session.add(Video(video_id=video_id, platform="tiktok", username="u",
                          url=f"https://x/{video_id}"))
        session.commit()


def test_enqueue_never_resurrects_removed(store):
    _video(store, "v")
    assert queue.enqueue(store.sessions, "v", "distill") is True
    assert queue.enqueue(store.sessions, "v", "distill") is False  # already queued
    queue.remove_video(store.sessions, "v")
    assert queue.enqueue(store.sessions, "v", "distill") is False
    assert queue.enqueue(store.sessions, "v", "distill", reset=True, bypass_limit=True) is False
    [item] = queue.list_items(store.sessions, stage="distill")
    assert item.status == "removed"

    assert queue.restore(store.sessions, item.id) is True
    assert _get(store, item.id).status == "queued"
    assert queue.restore(store.sessions, item.id) is False


def test_restore_refuses_forgotten_video(store):
    queue.enqueue(store.sessions, "gone", "transcribe")
    queue.remove_video(store.sessions, "gone")
    [item] = queue.list_items(store.sessions)
    assert queue.restore(store.sessions, item.id) is False


def test_enqueue_reset(store):
    queue.enqueue(store.sessions, "v", "distill")
    item = queue.claim(store.sessions, "distill")
    queue.finish(store.sessions, item.id)
    assert queue.enqueue(store.sessions, "v", "distill") is False
    assert _get(store, item.id).status == "done"
    assert queue.enqueue(store.sessions, "v", "distill", reset=True) is True
    row = _get(store, item.id)
    assert (row.status, row.attempts, row.next_attempt_at, row.error) == ("queued", 0, None, None)
    assert row.id == item.id  # upsert, not a second row


def test_bypass_limit_clears_wait_and_raises_priority(store):
    queue.enqueue(store.sessions, "fresh", "dig")
    queue.enqueue(store.sessions, "v", "dig")
    item = queue.claim(store.sessions, "dig")  # "fresh"
    assert item.video_id == "fresh"
    item = queue.claim(store.sessions, "dig")
    midnight = datetime.now(UTC) + timedelta(hours=5)
    assert queue.defer(store.sessions, item.id, midnight, "дневной лимит") is True
    queue.enqueue(store.sessions, "later", "dig")

    assert queue.enqueue(store.sessions, "v", "dig", bypass_limit=True) is True
    row = _get(store, item.id)
    assert row.next_attempt_at is None and row.bypass_limit is True
    assert row.priority == queue.BYPASS_PRIORITY and row.error is None
    assert queue.claim(store.sessions, "dig").video_id == "v"  # ahead of "later"


def test_backoff_then_error(store):
    queue.enqueue(store.sessions, "v", "distill")
    now = datetime.now(UTC)
    item = queue.claim(store.sessions, "distill", now=now)
    assert queue.fail(store.sessions, item.id, "bad json") is True
    row = _get(store, item.id)
    assert row.status == "queued" and row.error == "bad json"
    wait_until = row.next_attempt_at.replace(tzinfo=UTC)
    assert timedelta(minutes=9) < wait_until - now <= timedelta(minutes=10, seconds=5)

    # SQLite compares the stored text: due neither now nor a second before the deadline.
    assert queue.claim(store.sessions, "distill", now=now) is None
    assert queue.claim(store.sessions, "distill", now=wait_until - timedelta(seconds=1)) is None
    # The same instant given in another timezone is still compared as UTC.
    msk = timezone(timedelta(hours=3))
    assert queue.claim(store.sessions, "distill",
                       now=(wait_until - timedelta(microseconds=1)).astimezone(msk)) is None
    item = queue.claim(store.sessions, "distill", now=wait_until.astimezone(msk))
    assert item is not None and item.attempts == 2

    queue.fail(store.sessions, item.id, "bad json")
    row = _get(store, item.id)
    assert row.next_attempt_at.replace(tzinfo=UTC) - datetime.now(UTC) > timedelta(minutes=19)
    item = queue.claim(store.sessions, "distill", now=datetime.now(UTC) + timedelta(minutes=21))
    assert item.attempts == 3
    queue.fail(store.sessions, item.id, "bad json")
    row = _get(store, item.id)
    assert row.status == "error"

    assert queue.retry(store.sessions, item.id) is True
    row = _get(store, item.id)
    assert (row.status, row.attempts, row.next_attempt_at, row.error) == ("queued", 0, None, None)
    assert queue.retry(store.sessions, item.id) is False


def test_past_next_attempt_is_claimable(store):
    queue.enqueue(store.sessions, "v", "poc")
    item = queue.claim(store.sessions, "poc")
    queue.defer(store.sessions, item.id, datetime.now(UTC) - timedelta(minutes=1), "дневной лимит")
    assert queue.claim(store.sessions, "poc").id == item.id


def test_system_fail_does_not_burn_attempt(store):
    queue.enqueue(store.sessions, "v", "distill")
    for _ in range(5):  # more than max_attempts system failures in a row
        item = queue.claim(store.sessions, "distill")
        assert item.attempts == 1
        assert queue.fail(store.sessions, item.id, "not logged in", system=True) is True
        row = _get(store, item.id)
        assert (row.status, row.attempts, row.next_attempt_at) == ("queued", 0, None)


def test_defer_keeps_attempts_and_waits(store):
    queue.enqueue(store.sessions, "v", "dig")
    item = queue.claim(store.sessions, "dig")
    until = datetime.now(UTC) + timedelta(hours=3)
    assert queue.defer(store.sessions, item.id, until, "дневной лимит") is True
    row = _get(store, item.id)
    assert (row.status, row.attempts, row.error) == ("queued", 0, "дневной лимит")
    assert row.next_attempt_at.replace(tzinfo=UTC) == until
    assert queue.claim(store.sessions, "dig") is None
    assert queue.claim(store.sessions, "dig", now=until).id == item.id
    assert queue.defer(store.sessions, 999, until, "x") is False


def test_counts_and_list_items(store):
    for vid in ("a", "b", "c"):
        queue.enqueue(store.sessions, vid, "transcribe")
    queue.enqueue(store.sessions, "a", "distill")
    queue.claim(store.sessions, "transcribe")
    queue.remove_video(store.sessions, "c")
    c = queue.counts(store.sessions)
    assert c["transcribe"] == {"running": 1, "queued": 1, "removed": 1}
    assert c["distill"] == {"queued": 1} and c["poc"] == {}
    assert len(queue.list_items(store.sessions)) == 4
    assert [i.video_id for i in queue.list_items(store.sessions, status="removed")] == ["c"]
    assert len(queue.list_items(store.sessions, limit=2)) == 2


def _add_video(store, video_id, username="demo", platform="tiktok"):
    with store.sessions() as session:
        session.add(Video(video_id=video_id, platform=platform, username=username,
                          url=f"https://example/{video_id}"))
        session.add(Analysis(video_id=video_id, kind="distill", json="{}"))
        session.add(Feedback(video_id=video_id, kind="up"))
        session.commit()
    queue.enqueue(store.sessions, video_id, "transcribe")
    queue.enqueue(store.sessions, video_id, "distill")


def test_delete_videos_keeps_queue_rows_removed(store):
    _add_video(store, "v1")
    _add_video(store, "v2")
    queue.claim(store.sessions, "transcribe")  # one of them is mid-stage
    assert service.delete_videos(store, ["v1"])["deleted"] == 1

    with store.sessions() as session:
        assert session.scalars(select(Analysis.video_id)).all() == ["v2"]
        assert session.scalars(select(Feedback.video_id)).all() == ["v2"]
        rows = session.scalars(select(PipelineItem).where(PipelineItem.video_id == "v1")).all()
    assert {r.status for r in rows} == {"removed"} and len(rows) == 2
    # A later discover / enqueue must not bring it back.
    assert queue.enqueue(store.sessions, "v1", "transcribe") is False
    assert queue.enqueue(store.sessions, "v1", "dig") is True  # a stage it never had is new


def test_delete_channel_drops_watched_row(store):
    _add_video(store, "v1")
    _add_video(store, "y1", platform="youtube")
    with store.sessions() as session:
        session.add(WatchedChannel(platform="tiktok", username="demo"))
        session.add(WatchedChannel(platform="youtube", username="demo"))
        session.commit()

    result = service.delete_channel(store, "tiktok", "demo")
    assert result["deleted"] == 1

    with store.sessions() as session:
        watched = session.execute(select(WatchedChannel.platform, WatchedChannel.username)).all()
        statuses = dict(session.execute(
            select(PipelineItem.video_id, PipelineItem.status)
            .where(PipelineItem.stage == "transcribe")).all())
    assert watched == [("youtube", "demo")]
    assert statuses == {"v1": "removed", "y1": "queued"}


def test_restore_brings_back_whole_video_without_redoing_work(store):
    from tiktokpars.db.models import Feedback

    s = store.sessions
    _video(store, "rv")
    for stage in ("transcribe", "triage", "distill", "dig"):
        queue.enqueue(s, "rv", stage)
    for stage in ("transcribe", "distill"):
        queue.finish(s, queue.claim(s, stage).id, "done")
    queue.finish(s, queue.claim(s, "triage").id, "skipped", "короткий текст")
    with s() as session:
        session.add(Feedback(video_id="rv", kind="trash"))
        session.commit()
    assert queue.remove_video(s, "rv") == 4
    assert queue.remove_video(s, "rv") == 0  # already removed: prev status kept

    dig_id = next(i.id for i in queue.list_items(s) if i.stage == "dig")
    assert queue.restore(s, dig_id)
    status = {i.stage: i.status for i in queue.list_items(s)}
    assert status == {"transcribe": "done", "triage": "skipped", "distill": "done", "dig": "queued"}
    with s() as session:
        assert session.query(Feedback).filter_by(video_id="rv").count() == 0
    assert not queue.restore(s, dig_id)
