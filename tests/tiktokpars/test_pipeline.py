import json
import plistlib
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from tiktokpars import service
from tiktokpars.config import Settings
from tiktokpars.db.models import (
    Account,
    Analysis,
    Feedback,
    LLMCall,
    PipelineItem,
    PipelineSetting,
    Video,
    WatchedChannel,
)
from tiktokpars.distill import dedup, pipeline, queue
from tiktokpars.distill import settings as cfg
from tiktokpars.media import Transcript
from tiktokpars.scripts import pipeline as cli

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime.now(UTC)


class FakeEmbedder:
    """Vectors by keyword: cards about the same keyword are (almost) parallel."""

    AXES = ("cursor", "trading", "freelance")

    def __init__(self, available=True):
        self.available = available
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        if not self.available:
            return None
        out = []
        for text in texts:
            low = text.lower()
            vec = [1.0 if axis in low else 0.0 for axis in self.AXES] + [0.05]
            out.append(vec)
        return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Store on a temp SQLite file, fake claude in pipeline mode, fake transcribe/collect."""
    dump = tmp_path / "calls"
    dump.mkdir()
    wrapper = tmp_path / "claude"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FIXTURES / "fake_claude.py"}" "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(dump))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pipeline")
    settings = Settings(
        TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}", TT_DATA_DIR=str(tmp_path / "data"),
        TT_CLAUDE_BIN=str(wrapper), TT_LLM_CWD=str(tmp_path / "llm-cwd"))
    store = service.Store(settings)

    texts: dict[str, str] = {}
    collected: list[str] = []

    def fake_transcribe(store_, video_id, **kwargs):
        assert kwargs.get("max_whisper_seconds") == 1200
        text = texts[video_id]
        path = Path(store_.settings.data_dir) / "transcripts" / f"{video_id}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        with store_.sessions() as session:
            session.get(Video, video_id).transcript_path = str(path)
            session.commit()
        source = "whisper" if text else "whisper (no speech)"
        return Transcript("tiktok", video_id, "u", None, "ru", source, text, str(path), None)

    def fake_collect(store_, channel, *, limit, **kwargs):
        collected.append(f"{channel.platform}:{channel.handle}")
        return [service.CollectResult(channel, "ytdlp")]

    monkeypatch.setattr(service, "transcribe", fake_transcribe)
    monkeypatch.setattr(service, "collect_channel", fake_collect)

    class Env:
        pass

    e = Env()
    e.store, e.dump, e.texts, e.collected = store, dump, texts, collected
    return e


def _add_video(store, video_id, username="mine", platform="tiktok", *, posted_at=None,
               first_seen_at=None, channel_index=None, transcript=None):
    with store.sessions() as session:
        session.add(Video(
            video_id=video_id, platform=platform, username=username,
            url=f"https://www.tiktok.com/@{username}/video/{video_id}",
            posted_at=posted_at, channel_index=channel_index,
            first_seen_at=first_seen_at or datetime.now(UTC),
        ))
        session.commit()
    if transcript is not None:
        path = Path(store.settings.data_dir) / "transcripts" / f"{video_id}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(transcript, encoding="utf-8")
        with store.sessions() as session:
            session.get(Video, video_id).transcript_path = str(path)
            session.commit()


def _watch(store, username="mine", platform="tiktok", *, added_at=None, last_discover_at=None,
           backlog_n=5):
    with store.sessions() as session:
        wc = WatchedChannel(platform=platform, username=username, backlog_n=backlog_n,
                            added_at=added_at or datetime.now(UTC),
                            last_discover_at=last_discover_at)
        session.add(wc)
        session.commit()
        return wc.id


def _items(store, video_id=None):
    with store.sessions() as session:
        query = select(PipelineItem).order_by(PipelineItem.id)
        if video_id:
            query = query.where(PipelineItem.video_id == video_id)
        return {(i.video_id, i.stage): i for i in session.scalars(query)}


def _analysis(store, video_id, kind):
    with store.sessions() as session:
        return session.scalar(select(Analysis).where(
            Analysis.video_id == video_id, Analysis.kind == kind))


def _n_calls(dump):
    return len(list(dump.glob("call-*.json")))


# --- discover ---------------------------------------------------------------------


def test_discover_only_touches_watched_channels(env):
    store = env.store
    # A research / «Текст по ссылке» channel: account + fresh videos, but not in the feed.
    with store.sessions() as session:
        session.add(Account(platform="tiktok", username="other"))
        session.commit()
    _add_video(store, "o1", "other", posted_at=NOW)
    _watch(store, "mine", added_at=NOW - timedelta(minutes=5))
    _add_video(store, "m1", "mine", posted_at=NOW)

    summary = pipeline.discover(store)
    assert env.collected == ["tiktok:mine"]
    assert summary["channels"] == 1
    items = _items(store)
    assert ("m1", "transcribe") in items
    assert not any(vid == "o1" for vid, _ in items)


def test_video_collected_by_web_before_daemon_is_queued(env):
    store = env.store
    added = NOW - timedelta(days=1)
    # Channel discovered long ago (no backlog step now), then the web button
    # collected a fresh video: it has no pipeline row and is not `is_new` any more.
    _watch(store, added_at=added, last_discover_at=NOW - timedelta(hours=3))
    _add_video(store, "web1", posted_at=NOW - timedelta(hours=1),
               first_seen_at=NOW - timedelta(minutes=30))
    # An old video seen before the channel was added stays out.
    _add_video(store, "old", posted_at=NOW - timedelta(days=40),
               first_seen_at=added - timedelta(days=1))

    pipeline.discover(store)
    items = _items(store)
    assert items[("web1", "transcribe")].status == "queued"
    assert items[("web1", "transcribe")].priority == 0
    assert ("old", "transcribe") not in items


def test_first_collect_of_30_old_videos_queues_only_backlog(env):
    store = env.store
    _watch(store, added_at=NOW - timedelta(minutes=10))
    for i in range(30):  # web collect right after watching: all first seen after added_at
        _add_video(store, f"t{i:02d}", posted_at=NOW - timedelta(days=30 + i), channel_index=i)

    pipeline.discover(store)
    items = _items(store)
    assert sorted(vid for vid, _ in items) == [f"t{i:02d}" for i in range(5)]
    assert {i.priority for i in items.values()} == {pipeline.BACKLOG_PRIORITY}

    pipeline.discover(store, force=True)  # backlog is one-time
    assert len(_items(store)) == 5


def test_youtube_without_dates_uses_channel_index(env):
    store = env.store
    _watch(store, "yt", "youtube", added_at=NOW - timedelta(minutes=10))
    for i in range(30):
        _add_video(store, f"y{i:02d}", "yt", "youtube", channel_index=29 - i)  # no dates

    pipeline.discover(store)
    with store.sessions() as session:
        index = {v.video_id: v.channel_index for v in session.scalars(select(Video))}
    queued = sorted(index[vid] for vid, _ in _items(store))
    assert queued == [0, 1, 2, 3, 4]

    # A later listing: a new video at the top (index 0) with no date is new.
    with store.sessions() as session:
        session.execute(update(Video).values(channel_index=Video.channel_index + 1))
        session.commit()
    _add_video(store, "ynew", "yt", "youtube", channel_index=0)
    pipeline.discover(store, force=True)
    assert ("ynew", "transcribe") in _items(store)


def test_forgotten_video_is_not_requeued(env):
    store = env.store
    _watch(store, added_at=NOW - timedelta(hours=1), last_discover_at=NOW - timedelta(hours=3))
    _add_video(store, "f1", posted_at=NOW)
    pipeline.discover(store)
    assert _items(store)[("f1", "transcribe")].status == "queued"

    service.delete_videos(store, ["f1"])
    _add_video(store, "f1", posted_at=NOW)  # the next listing brings it back
    pipeline.discover(store, force=True)
    items = _items(store)
    assert len(items) == 1 and items[("f1", "transcribe")].status == "removed"


def test_failed_first_listing_keeps_backlog_for_later(env, monkeypatch):
    store = env.store
    wc_id = _watch(store, added_at=NOW - timedelta(minutes=10))

    def broken(store_, channel, **kwargs):
        return [service.CollectResult(channel, "ytdlp", error="blocked")]

    monkeypatch.setattr(service, "collect_channel", broken)
    retry: dict[int, datetime] = {}
    pipeline.discover(store, retry_after=retry)
    with store.sessions() as session:
        assert session.get(WatchedChannel, wc_id).last_discover_at is None
    assert wc_id in retry


def test_relisting_takes_only_the_newest_videos(env, monkeypatch):
    store = env.store
    _watch(store, added_at=NOW - timedelta(minutes=10), backlog_n=100)
    limits = []
    monkeypatch.setattr(service, "collect_channel",
                        lambda st, ch, *, limit, **kw: limits.append(limit) or [])
    pipeline.discover(store, now=NOW)  # first listing: the whole backlog
    pipeline.discover(store, now=NOW, force=True)  # later: only the newest
    assert limits == [103, pipeline.RELIST_MAX + 3]


def test_queue_more_takes_next_unprocessed_newest_first(env):
    store = env.store
    wc_id = _watch(store, added_at=NOW - timedelta(minutes=10), last_discover_at=NOW)
    for i in range(6):
        _add_video(store, f"q{i}", posted_at=NOW - timedelta(days=30 + i), channel_index=i)
    queue.enqueue(store.sessions, "q0", "transcribe")
    assert pipeline.queue_more(store, wc_id, 3) == 3
    items = _items(store)
    assert sorted(vid for vid, _ in items) == ["q0", "q1", "q2", "q3"]
    assert items[("q1", "transcribe")].priority == pipeline.BACKLOG_PRIORITY
    assert pipeline.queue_more(store, wc_id, 10) == 2
    assert pipeline.queue_more(store, 999, 3) == 0


# --- stages on the fake Claude ------------------------------------------------------


def test_run_once_short_text_skips_triage_and_queues_dig(env):
    store = env.store
    _add_video(store, "s1")
    _add_video(store, "s2")
    env.texts["s1"] = "Короткий текст про Cursor. [[score:8]] [[headline:Cursor за вечер]]"
    env.texts["s2"] = "Ещё короткий текст. [[score:3]]"
    queue.enqueue(store.sessions, "s1", "transcribe")
    queue.enqueue(store.sessions, "s2", "transcribe")
    events = []

    done = pipeline.run_once(store, stages=("transcribe", "triage", "distill"),
                             on_event=lambda kind, **d: events.append((kind, d)),
                             embedder=FakeEmbedder())
    assert done["transcribe"] == 2 and done["distill"] == 2

    items = _items(store)
    assert items[("s1", "transcribe")].status == "done"
    assert items[("s1", "triage")].status == "skipped"
    assert items[("s1", "triage")].error == "короткий текст"
    assert items[("s1", "distill")].status == "done"
    assert items[("s1", "dig")].status == "queued"
    assert ("s2", "dig") not in items

    card = _analysis(store, "s1", "distill")
    assert card.headline == "Cursor за вечер" and card.score == 8 and card.useful
    assert card.model == "sonnet" and card.category == "ai_tools"
    assert json.loads(card.json)["theses"] == ["тезис 1", "тезис 2", "тезис 3"]
    assert card.cluster_id is not None and card.embedding
    assert [k for k, _ in events].count("card_ready") == 2
    # Only sonnet was called: two distills, no triage.
    with store.sessions() as session:
        stages = [c.stage for c in session.scalars(select(LLMCall))]
    assert stages == ["distill", "distill"]


def test_star_before_card_digs_regardless_of_score(env):
    store = env.store
    _add_video(store, "st")
    env.texts["st"] = "Короткий текст. [[score:2]]"
    with store.sessions() as session:
        session.add(Feedback(video_id="st", kind="star"))
        session.commit()
    queue.enqueue(store.sessions, "st", "transcribe")
    pipeline.run_once(store, stages=("transcribe", "triage", "distill"), embedder=FakeEmbedder())
    dig = _items(store)[("st", "dig")]
    assert dig.status == "queued" and dig.bypass_limit


def _distill_card(store, video_id, headline="Cursor за вечер", score=8.0):
    with store.sessions() as session:
        session.add(Analysis(video_id=video_id, kind="distill", model="sonnet", useful=True,
                             json=json.dumps({"headline": headline, "theses": ["т"]}),
                             category="ai_tools", score=score, headline=headline))
        session.commit()


def test_dig_stores_report_and_emits_ready(env):
    store = env.store
    _add_video(store, "dg")
    _distill_card(store, "dg")
    queue.enqueue(store.sessions, "dg", "dig")
    events = []
    done = pipeline.run_once(store, stages=("dig",),
                             on_event=lambda kind, **d: events.append((kind, d)))
    assert done["dig"] == 1
    assert _items(store)[("dg", "dig")].status == "done"
    report = _analysis(store, "dg", "dig")
    assert report.model == "opus" and json.loads(report.json)["scam_risk"] == "low"
    ready = [d for k, d in events if k == "dig_ready"]
    assert ready and ready[0]["headline"] == "Cursor за вечер" and ready[0]["verdict"]
    # The call went with web tools and no Bash.
    argv = json.loads(max(env.dump.glob("call-*.json")).read_text())["argv"]
    assert "WebSearch,WebFetch" in argv and not any("Bash" in a for a in argv)
    with store.sessions() as session:
        assert [c.stage for c in session.scalars(select(LLMCall))] == ["dig"]


def test_dig_queues_poc_only_when_button_pressed(env):
    store = env.store
    for vid in ("p1", "p2"):
        _add_video(store, vid)
        _distill_card(store, vid)
        queue.enqueue(store.sessions, vid, "dig")
    with store.sessions() as session:
        session.add(Feedback(video_id="p1", kind="poc"))
        session.commit()
    pipeline.run_once(store, stages=("dig",))
    items = _items(store)
    assert items[("p1", "poc")].status == "queued" and items[("p1", "poc")].bypass_limit
    assert ("p2", "poc") not in items


def test_dig_daily_limit_and_star_bypass(env):
    store = env.store
    cfg.set_value(store.sessions, "limit_dig", 1)
    for vid in ("a", "b", "c"):
        _add_video(store, vid)
        _distill_card(store, vid)
    queue.enqueue(store.sessions, "a", "dig")
    queue.enqueue(store.sessions, "b", "dig")
    queue.enqueue(store.sessions, "c", "dig", bypass_limit=True)
    events = []
    pipeline.run_once(store, stages=("dig",), on_event=lambda kind, **d: events.append(kind))
    items = _items(store)
    # The starred dig goes first and ignores the limit, but still counts as a call
    # of the day: with limit 1 the ordinary digs wait for midnight.
    assert items[("c", "dig")].status == "done"
    for vid in ("a", "b"):
        assert items[(vid, "dig")].status == "queued"
        assert items[(vid, "dig")].error == pipeline.DAILY_LIMIT_REASON
        assert items[(vid, "dig")].next_attempt_at is not None
    assert events.count("daily_limit") == 1


def test_dig_without_card_is_an_item_error(env):
    store = env.store
    _add_video(store, "nc")
    queue.enqueue(store.sessions, "nc", "dig")
    pipeline.run_once(store, stages=("dig",))
    item = _items(store)[("nc", "dig")]
    assert item.status == "queued" and "distill card" in (item.error or "")
    assert _n_calls(env.dump) == 0


def test_no_speech_is_skipped(env):
    store = env.store
    _add_video(store, "mute")
    env.texts["mute"] = ""
    queue.enqueue(store.sessions, "mute", "transcribe")
    pipeline.run_once(store, embedder=FakeEmbedder())
    items = _items(store)
    assert items[("mute", "transcribe")].status == "skipped"
    assert items[("mute", "transcribe")].error == "нет речи"
    assert len(items) == 1


def test_members_only_video_is_skipped_not_an_error(env, monkeypatch):
    store = env.store
    _add_video(store, "club")
    _add_video(store, "flaky")

    def closed(store_, video_id, **kwargs):
        if video_id == "club":
            raise RuntimeError("ERROR: [youtube] club: Join this channel to get access to "
                               "members-only content like this video")
        raise RuntimeError("Unable to download webpage: timed out")

    monkeypatch.setattr(service, "transcribe", closed)
    queue.enqueue(store.sessions, "club", "transcribe")
    queue.enqueue(store.sessions, "flaky", "transcribe")
    pipeline.run_once(store, embedder=FakeEmbedder())
    items = _items(store)
    assert items[("club", "transcribe")].status == "skipped"
    assert items[("club", "transcribe")].error == "только для спонсоров канала"
    assert items[("flaky", "transcribe")].status != "skipped"  # a network error is retried


def test_long_text_goes_to_triage_and_useless_stops(env):
    store = env.store
    _add_video(store, "long")
    _add_video(store, "long2")
    env.texts["long"] = "[[useless]] " + "бла " * 1000
    env.texts["long2"] = "[[score:5]] " + "дело " * 1000
    for vid in ("long", "long2"):
        queue.enqueue(store.sessions, vid, "transcribe")

    pipeline.run_once(store, embedder=FakeEmbedder())
    items = _items(store)
    assert items[("long", "triage")].status == "done"
    assert ("long", "distill") not in items
    triage = _analysis(store, "long", "triage")
    assert triage.useful is False and triage.model == "haiku"
    assert items[("long2", "triage")].status == "done"
    assert items[("long2", "distill")].status == "done"
    assert ("long2", "dig") not in items  # score 5 < 7


def test_distill_daily_limit_defers_to_local_midnight(env):
    store = env.store
    cfg.set_value(store.sessions, "limit_distill", 1)
    with store.sessions() as session:
        session.add(LLMCall(stage="distill", model="sonnet"))
        session.commit()
    _add_video(store, "d1", transcript="текст [[score:9]]")
    _add_video(store, "d2", transcript="текст [[score:9]]")
    queue.enqueue(store.sessions, "d1", "distill")
    queue.enqueue(store.sessions, "d2", "distill", bypass_limit=True)
    events = []
    pipe = pipeline.Pipeline(store, on_event=lambda kind, **d: events.append(kind),
                             embedder=FakeEmbedder())
    pipe.run_pass()

    items = _items(store)
    d1 = items[("d1", "distill")]
    assert d1.status == "queued" and d1.error == "дневной лимит" and d1.attempts == 0
    expected = pipeline.next_local_midnight()
    assert d1.next_attempt_at.replace(tzinfo=UTC) == expected
    assert items[("d2", "distill")].status == "done"  # ⭐ bypasses the limit
    assert events.count("daily_limit") == 1


def test_system_error_pauses_lane_without_burning_attempts(env, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "nologin")
    store = env.store
    for vid in ("e1", "e2"):
        _add_video(store, vid, transcript="текст")
        queue.enqueue(store.sessions, vid, "distill")
    events = []
    pipe = pipeline.Pipeline(store, on_event=lambda kind, **d: events.append((kind, d)),
                             embedder=FakeEmbedder())
    pipe.run_pass()

    items = _items(store)
    for vid in ("e1", "e2"):
        assert items[(vid, "distill")].status == "queued"
        assert items[(vid, "distill")].attempts == 0
    assert _n_calls(env.dump) == 1  # the lane paused after the first failure
    assert pipe.lane_paused("fast") > 0
    assert pipe.lane_paused("whisper") == 0
    assert [k for k, _ in events] == ["system_error"]
    assert events[0][1]["lane"] == "fast"
    paused = pipeline.lane_pauses(store.sessions)  # stored for the web page
    assert [p["lane"] for p in paused] == ["fast"] and "login" in paused[0]["error"].lower()


def test_item_error_is_retried_then_errors(env, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad")
    store = env.store
    _add_video(store, "b1", transcript="текст")
    queue.enqueue(store.sessions, "b1", "distill")
    pipeline.Pipeline(store, embedder=FakeEmbedder()).run_pass()
    item = _items(store)[("b1", "distill")]
    assert item.status == "queued" and item.attempts == 1 and item.next_attempt_at is not None
    assert "invalid json" in item.error


def test_distill_answer_without_headline_is_retried_not_stored(env, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "pipeline")
    store = env.store
    _add_video(store, "nh", transcript="текст [[noheadline]]")
    queue.enqueue(store.sessions, "nh", "distill")
    pipeline.Pipeline(store, embedder=FakeEmbedder()).run_pass()
    item = _items(store)[("nh", "distill")]
    assert item.status == "queued" and item.attempts == 1 and "not a card" in item.error
    with store.sessions() as session:
        assert session.scalar(select(Analysis).where(Analysis.video_id == "nh")) is None


def test_crash_loop_item_goes_to_error(env):
    store = env.store
    _add_video(store, "c1", transcript="текст")
    queue.enqueue(store.sessions, "c1", "distill")
    with store.sessions() as session:
        session.execute(update(PipelineItem).values(attempts=3))
        session.commit()
    events = []
    pipeline.Pipeline(store, on_event=lambda kind, **d: events.append(kind),
                      embedder=FakeEmbedder()).run_pass()
    item = _items(store)[("c1", "distill")]
    assert item.status == "error" and item.error == "воркер падал на этом видео"
    assert _n_calls(env.dump) == 0
    assert events == ["item_error"]


def test_removed_while_running_drops_result(env, monkeypatch):
    store = env.store
    _add_video(store, "r1", transcript="текст [[score:9]]")
    queue.enqueue(store.sessions, "r1", "distill")
    real = pipeline.run_claude

    def run_and_remove(*args, **kwargs):
        res = real(*args, **kwargs)
        queue.remove_video(store.sessions, "r1")  # 🗑 while Claude was thinking
        return res

    monkeypatch.setattr(pipeline, "run_claude", run_and_remove)
    pipeline.Pipeline(store, embedder=FakeEmbedder()).run_pass()
    assert _analysis(store, "r1", "distill") is None
    assert set(_items(store)) == {("r1", "distill")}


def test_fast_lane_runs_while_opus_lane_is_busy(env):
    store = env.store
    release = threading.Event()
    started = threading.Event()

    def slow_dig(pipe, item):
        started.set()
        release.wait(20)
        pipeline._complete(pipe.store.sessions, item)

    _add_video(store, "dig1", transcript="текст")
    _add_video(store, "fast1", transcript="текст [[score:2]]")
    queue.enqueue(store.sessions, "dig1", "dig")
    pipe = pipeline.Pipeline(store, embedder=FakeEmbedder(), idle_sleep=0.05,
                             heartbeat_every=0.05)
    pipe.handlers["dig"] = slow_dig
    threads = pipe.start_threads()
    try:
        assert started.wait(10)
        queue.enqueue(store.sessions, "fast1", "distill")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if _items(store)[("fast1", "distill")].status == "done":
                break
            time.sleep(0.05)
        items = _items(store)
        assert items[("fast1", "distill")].status == "done"
        assert items[("dig1", "dig")].status == "running"
        assert cfg.get_time(store.sessions, cfg.HEARTBEAT) is not None
    finally:
        release.set()
        pipe.stop.set()
        for t in threads:
            t.join(timeout=10)
    assert _items(store)[("dig1", "dig")].status == "done"


def test_opus_lane_idles_without_handlers(env):
    pipe = pipeline.Pipeline(env.store, idle_sleep=0.01)
    pipe.handlers.pop("dig", None)
    pipe.handlers.pop("poc", None)
    queue.enqueue(env.store.sessions, "x", "dig")
    thread = threading.Thread(target=pipe.lane_loop, args=("opus",))
    thread.start()
    time.sleep(0.1)
    pipe.stop.set()
    thread.join(5)
    assert _items(env.store)[("x", "dig")].status == "queued"


def test_run_once_exits_when_daemon_lock_held(env, capsys):
    store = env.store
    _add_video(store, "l1")
    env.texts["l1"] = "текст"
    queue.enqueue(store.sessions, "l1", "transcribe")
    held = pipeline.try_lock(pipeline.lock_path(store))
    assert held is not None
    try:
        assert pipeline.run_once(store) is None
        assert "демон работает" in capsys.readouterr().out
        assert _items(store)[("l1", "transcribe")].status == "queued"
    finally:
        held.close()
    assert pipeline.run_once(store, embedder=FakeEmbedder())["transcribe"] == 1


def test_run_once_recovers_items_left_running(env):
    store = env.store
    _add_video(store, "k1", transcript="текст [[score:1]]")
    queue.enqueue(store.sessions, "k1", "distill")
    assert queue.claim(store.sessions, "distill") is not None  # a run killed mid-stage
    pipeline.run_once(store, stages=["distill"], embedder=FakeEmbedder())
    assert _items(store)[("k1", "distill")].status == "done"


# --- dedup --------------------------------------------------------------------------


def _card(store, video_id, headline, theses, category="ai_tools"):
    with store.sessions() as session:
        row = Analysis(video_id=video_id, kind="distill", category=category, headline=headline,
                       json=json.dumps({"headline": headline, "theses": theses}))
        session.add(row)
        session.commit()
        return row.id


def test_dedup_similar_cards_share_cluster(env):
    store = env.store
    emb = FakeEmbedder()
    a = _card(store, "a", "Cursor пишет код", ["cursor агент"])
    b = _card(store, "b", "Агент в Cursor", ["cursor за вечер"])
    c = _card(store, "c", "Трейдинг по уровням", ["trading"])
    ca = dedup.assign_cluster(store.sessions, a, emb, 0.85)
    cb = dedup.assign_cluster(store.sessions, b, emb, 0.85)
    cc = dedup.assign_cluster(store.sessions, c, emb, 0.85)
    assert ca == a and cb == ca and cc == c
    with store.sessions() as session:
        vec = dedup.from_bytes(session.get(Analysis, b).embedding)
    assert vec.dtype.name == "float32" and len(vec) == 4


def test_dedup_fallback_by_category_and_headline(env):
    store = env.store
    emb = FakeEmbedder(available=False)
    a = _card(store, "a", "Как найти работу!", ["x"])
    b = _card(store, "b", "как найти   работу", ["y"])
    c = _card(store, "c", "как найти работу", ["z"], category="money")
    assert dedup.assign_cluster(store.sessions, a, emb, 0.85) == a
    assert dedup.assign_cluster(store.sessions, b, emb, 0.85) == a
    assert dedup.assign_cluster(store.sessions, c, emb, 0.85) == c


def test_dedup_ignores_cards_older_than_window(env):
    store = env.store
    emb = FakeEmbedder()
    old = _card(store, "old", "Cursor", ["cursor"])
    dedup.assign_cluster(store.sessions, old, emb, 0.85)
    with store.sessions() as session:
        session.get(Analysis, old).created_at = NOW - timedelta(days=20)
        session.commit()
    new = _card(store, "new", "Cursor", ["cursor"])
    assert dedup.assign_cluster(store.sessions, new, emb, 0.85) == new


# --- settings / CLI -----------------------------------------------------------------


def test_settings_typed_defaults_and_set(env):
    sessions = env.store.sessions
    assert cfg.get(sessions, "dig_threshold") == 7.0
    assert cfg.get(sessions, "limit_distill") == 150
    assert cfg.set_value(sessions, "today_limit", "12") == 12
    assert cfg.get_all(sessions)["today_limit"] == 12
    with pytest.raises(ValueError):
        cfg.set_value(sessions, "today_limit", "много")
    with pytest.raises(KeyError):
        cfg.get(sessions, "nope")
    with sessions() as session:  # a broken stored value falls back to the default
        session.add(PipelineSetting(key="limit_dig", value="x"))
        session.commit()
    assert cfg.get(sessions, "limit_dig") == 10


def test_cli_watch_status_unwatch(env, monkeypatch, capsys):
    s = env.store.settings
    monkeypatch.setenv("TT_DATABASE_URL", s.database_url)
    monkeypatch.setenv("TT_DATA_DIR", s.data_dir)
    assert cli.main(["watch", "yt:@Veritasium", "--backlog", "3"]) == 0
    with env.store.sessions() as session:
        wc = session.scalar(select(WatchedChannel))
    assert (wc.platform, wc.username, wc.backlog_n) == ("youtube", "veritasium", 3)
    capsys.readouterr()

    cfg.set_time(env.store.sessions, cfg.HEARTBEAT)
    assert cli.main(["status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["watched"] == ["youtube:@veritasium"]
    assert data["heartbeat_age_s"] < 60
    assert "distill" in data["counts"] and "today" in data

    assert cli.main(["unwatch", "yt:@veritasium"]) == 0
    with env.store.sessions() as session:
        assert session.scalar(select(WatchedChannel)) is None


def test_install_agent_renders_plist_and_bootstraps(tmp_path):
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text("#!/bin/sh\n")
    claude.chmod(0o755)
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)

    target = tmp_path / "LaunchAgents"
    plist_path = cli.install_agent(str(claude), target_dir=target, runner=runner, uid=501,
                                   repo=tmp_path / "repo")
    assert plist_path == target / "com.tiktokpars.pipeline.plist"
    data = plistlib.loads(plist_path.read_bytes())
    assert data["Label"] == "com.tiktokpars.pipeline"
    assert data["ProgramArguments"] == [
        str(tmp_path / "repo" / ".venv" / "bin" / "tiktokpars-pipeline"), "daemon"]
    assert all(Path(p).is_absolute() for p in (data["ProgramArguments"][0],
                                                data["WorkingDirectory"],
                                                data["StandardOutPath"]))
    assert data["KeepAlive"] is True and data["RunAtLoad"] is True
    assert data["ProcessType"] == "Adaptive"
    env_vars = data["EnvironmentVariables"]
    assert "/opt/homebrew/bin" in env_vars["PATH"].split(":")
    assert env_vars["TT_CLAUDE_BIN"] == str(claude)
    assert data["StandardOutPath"].endswith("data/logs/pipeline.log")
    assert ["launchctl", "bootstrap", "gui/501", str(plist_path)] in calls

    cli.uninstall_agent(target_dir=target, runner=runner, uid=501)
    assert ["launchctl", "bootout", "gui/501/com.tiktokpars.pipeline"] in calls
    assert not plist_path.exists()


def test_daily_limit_ignores_failed_calls(env):
    store = env.store
    with store.sessions() as session:
        for _ in range(5):
            session.add(LLMCall(stage="dig", model="opus", ok=False, error="rate limit"))
        session.add(LLMCall(stage="dig", model="opus", ok=True))
        session.commit()
    assert pipeline.calls_today(store.sessions, "dig") == 1


def test_youtube_order_puts_stale_indexes_after_the_latest_listing(env):
    store = env.store
    wc_id = _watch(store, "yt", "youtube", added_at=NOW - timedelta(days=30), last_discover_at=NOW)
    old = NOW - timedelta(days=10)
    # A deep listing 10 days ago: o0..o5 at indexes 0..5.
    for i in range(6):
        _add_video(store, f"o{i}", "yt", "youtube", channel_index=i, first_seen_at=old)
    # Today's short relisting: three new videos at indexes 0..2 (o-indexes are now stale).
    for i in range(3):
        _add_video(store, f"n{i}", "yt", "youtube", channel_index=i, first_seen_at=NOW)
    with store.sessions() as session:
        for v in session.scalars(select(Video)):
            v.last_seen_at = NOW if v.video_id.startswith("n") else old
        session.commit()
    assert pipeline.queue_more(store, wc_id, 3) == 3
    assert sorted(vid for vid, _ in _items(store)) == ["n0", "n1", "n2"]


def test_closed_video_is_hidden_from_lists_and_backlog(env):
    store = env.store
    _add_video(store, "pub")
    _add_video(store, "club")
    with store.sessions() as session:
        session.get(Video, "club").availability = "subscriber_only"
        session.commit()
    assert [v.video_id for v in service.list_videos(store)] == ["pub"]
    wc_id = _watch(store, backlog_n=5)
    pipeline.queue_new_videos(store, wc_id, backlog=True)
    assert ("club", "transcribe") not in _items(store)


def test_prototypes_have_their_own_parallel_lane():
    assert pipeline.STAGE_LANE["poc"] == "poc" and pipeline.STAGE_LANE["dig"] == "opus"
    assert pipeline.LANE_WORKERS["poc"] >= 2
