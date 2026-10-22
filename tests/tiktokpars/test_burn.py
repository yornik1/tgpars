from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from tests.tiktokpars.test_pipeline import (  # noqa: F401 - env is a fixture
    _add_video,
    _items,
    _watch,
    env,
)
from tiktokpars import service
from tiktokpars.db.models import Analysis, LLMCall, QuotaSnapshot
from tiktokpars.distill import burn, pipeline, queue
from tiktokpars.distill import settings as cfg

NOW = datetime.now(UTC)


def _quota(store, five, resets_in=timedelta(hours=3)):
    with store.sessions() as session:
        session.add(QuotaSnapshot(ts=datetime.now(UTC), five_hour=five, seven_day=0.3,
                                  five_hour_resets_at=NOW + resets_in))
        session.commit()


def _card(store, vid, score=6.0, useful=True, worth=False):
    with store.sessions() as session:
        session.add(Analysis(video_id=vid, kind="distill", json=json.dumps(
            {"headline": f"h{vid}" + (" [[poc]]" if worth else "")}),
            useful=useful, score=score, headline=f"h{vid}", category="ai_tools"))
        session.commit()


def test_start_runs_until_window_reset(env):  # noqa: F811
    s = env.store.sessions
    _quota(env.store, 0.4, resets_in=timedelta(hours=2))
    state = burn.start(s, now=NOW)
    assert state["active"] and state["cap"] == 1.0
    assert abs(datetime.fromisoformat(state["until"]) - (NOW + timedelta(hours=2))) < timedelta(seconds=1)
    burn.stop(s)
    assert not burn.is_active(s)


def test_start_without_quota_uses_five_hours(env):  # noqa: F811
    state = burn.start(env.store.sessions, now=NOW)
    assert datetime.fromisoformat(state["until"]) - NOW == timedelta(hours=5)


def test_tick_off_does_nothing(env):  # noqa: F811
    _add_video(env.store, "a")
    _card(env.store, "a")
    assert burn.tick(env.store, lambda *a, **k: None) == "off"
    assert _items(env.store) == {}


def test_tick_stops_at_cap(env):  # noqa: F811
    events = []
    burn.start(env.store.sessions, now=NOW)
    cfg.set_value(env.store.sessions, "burn_cap", 0.9)
    _quota(env.store, 0.92)
    assert burn.tick(env.store, lambda k, **d: events.append((k, d))) == "done:cap"
    assert not burn.is_active(env.store.sessions)
    assert events[0][0] == "burn_done" and events[0][1]["reason"] == "cap"


def test_tick_digs_undug_cards_best_first(env):  # noqa: F811
    store = env.store
    for vid, score in (("lo", 3), ("hi", 8), ("mid", 5)):
        _add_video(store, vid)
        _card(store, vid, score)
    _add_video(store, "bad")
    _card(store, "bad", 9, useful=False)
    _add_video(store, "dug")
    _card(store, "dug", 9)
    queue.enqueue(store.sessions, "dug", "dig")
    queue.finish(store.sessions, queue.claim(store.sessions, "dig").id)
    burn.start(store.sessions, now=NOW)
    burn.tick(store, lambda *a, **k: None)
    items = _items(store)
    queued = {v for (v, st), i in items.items() if st == "dig" and i.status == "queued"}
    assert queued == {"hi", "mid", "lo"}
    assert all(items[(v, "dig")].bypass_limit for v in queued)


def test_tick_takes_older_videos_of_watched_channels_then_lists_deeper(env, monkeypatch):  # noqa: F811
    store = env.store
    _watch(store, "mine", added_at=NOW, last_discover_at=NOW)
    _add_video(store, "old1", username="mine", posted_at=NOW - timedelta(days=90),
               first_seen_at=NOW - timedelta(days=90))
    _add_video(store, "other", username="research", posted_at=NOW - timedelta(days=1))
    burn.start(store.sessions, now=NOW)
    burn.tick(store, lambda *a, **k: None)
    items = _items(store)
    assert items[("old1", "transcribe")].status == "queued"
    assert ("other", "transcribe") not in items
    # Nothing old left: one deeper listing per burn, not every minute.
    queue.finish(store.sessions, queue.claim(store.sessions, "transcribe").id)
    calls = []
    monkeypatch.setattr(service, "collect_channel",
                        lambda st, ch, *, limit, **kw: calls.append((ch.handle, limit)) or [])
    burn.tick(store, lambda *a, **k: None)
    burn.tick(store, lambda *a, **k: None)
    assert calls == [("mine", burn.DEEP_LISTING)]


def test_daily_limit_ignored_while_burning(env):  # noqa: F811
    store = env.store
    cfg.set_value(store.sessions, "limit_dig", 1)
    with store.sessions() as session:
        session.add(LLMCall(stage="dig", model="opus", ok=True))
        session.commit()
    _add_video(store, "a")
    _card(store, "a")
    queue.enqueue(store.sessions, "a", "dig")
    item = queue.claim(store.sessions, "dig")
    pipe = pipeline.Pipeline(store)
    assert pipe.over_daily_limit(item, "dig") is True  # deferred to midnight without burn
    burn.start(store.sessions, now=NOW)
    item2 = queue.claim(store.sessions, "dig", now=NOW + timedelta(days=2))
    assert item2 is not None and pipe.over_daily_limit(item2, "dig") is False


def test_dig_queues_poc_by_itself_only_while_burning(env):  # noqa: F811
    store = env.store
    for vid in ("worth", "plain"):
        _add_video(store, vid)
    _card(store, "worth", worth=True)
    _card(store, "plain")
    burn.start(store.sessions, now=NOW)
    for vid in ("worth", "plain"):
        queue.enqueue(store.sessions, vid, "dig")
    pipeline.run_once(store, stages=("dig",))
    items = _items(store)
    assert items[("worth", "poc")].status == "queued"
    assert ("plain", "poc") not in items


def test_rate_limit_refusal_ends_burn(env, monkeypatch):  # noqa: F811
    store = env.store
    _add_video(store, "a")
    _card(store, "a")
    queue.enqueue(store.sessions, "a", "dig")
    burn.start(store.sessions, now=NOW)
    events = []

    def refuse(*a, **k):
        raise pipeline.SystemFailure("API Error: 429 rate_limit — usage limit reached")

    pipe = pipeline.Pipeline(store, on_event=lambda k, **d: events.append((k, d)))
    pipe.handlers["dig"] = refuse
    pipe.process(queue.claim(store.sessions, "dig"))
    assert not burn.is_active(store.sessions)
    assert ("burn_done", {"reason": "limit"}) in events


def test_expire_once(env):  # noqa: F811
    s = env.store.sessions
    events = []
    cfg.set_time(s, burn.UNTIL, NOW - timedelta(minutes=1))
    assert burn.expire(s, lambda k, **d: events.append(d["reason"]))
    assert not burn.expire(s, lambda k, **d: events.append(d["reason"]))
    assert events == ["window"]
