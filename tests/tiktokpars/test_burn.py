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
from tiktokpars.distill import burn, feed, pipeline, queue
from tiktokpars.distill import settings as cfg

NOW = datetime.now(UTC)


def _quota(store, five, resets_in=timedelta(hours=3), week=0.3, resets_at=None):
    with store.sessions() as session:
        session.add(QuotaSnapshot(ts=datetime.now(UTC), five_hour=five, seven_day=week,
                                  five_hour_resets_at=resets_at or NOW + resets_in))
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
    cfg.set_value(env.store.sessions, "auto_burn", 0)  # no night auto start in this test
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
    _add_video(store, "trashed")
    _card(store, "trashed", 9)
    feed.apply_feedback(store.sessions, "trashed", "trash")
    burn.start(store.sessions, now=NOW)
    burn.tick(store, lambda *a, **k: None)
    items = _items(store)
    queued = {v for (v, st), i in items.items() if st == "dig" and i.status == "queued"}
    # «lo» (3) is under burn_dig_min_score (4); dismissed cards are never dug.
    assert queued == {"hi", "mid"}
    assert all(items[(v, "dig")].bypass_limit for v in queued)
    cfg.set_value(store.sessions, "burn_dig_min_score", 0)
    burn.queue_undug_cards(store.sessions)
    assert _items(store)[("lo", "dig")].status == "queued"
    assert ("trashed", "dig") not in _items(store)


def test_plan_counts_what_a_burn_would_do(env):  # noqa: F811
    store = env.store
    _quota(store, 0.48, resets_in=timedelta(minutes=90))
    for vid, score in (("a", 8), ("b", 4), ("c", 2)):
        _add_video(store, vid, username="research")
        _card(store, vid, score)
    _watch(store, "mine", added_at=NOW, last_discover_at=NOW)
    for i in range(3):
        _add_video(store, f"m{i}", username="mine", posted_at=NOW - timedelta(days=40 + i))
    queue.enqueue(store.sessions, "m0", "transcribe")
    plan = burn.plan(store.sessions, now=NOW)
    assert plan["undug"] == 2 and plan["dig_min_score"] == 4.0
    assert plan["unprocessed"] == 2 and plan["channels"] == 1
    assert plan["deep_listing"] == burn.DEEP_LISTING
    assert plan["five_hour"] == 0.48 and 89 <= plan["minutes_left"] <= 91
    # An old snapshot whose reset has passed: no reset time to show.
    assert burn.plan(store.sessions, now=NOW + timedelta(hours=3))["minutes_left"] is None


def test_status_progress_since_start(env):  # noqa: F811
    store = env.store
    for vid in ("before", "x1", "x2"):
        _add_video(store, vid)
    queue.enqueue(store.sessions, "before", "distill")
    queue.finish(store.sessions, queue.claim(store.sessions, "distill").id)
    assert burn.status(store.sessions)["progress"]["distilled"] == 0  # not burning
    state = burn.start(store.sessions)
    assert state["started_at"] and state["progress"]["distilled"] == 0
    for vid in ("x1", "x2"):
        queue.enqueue(store.sessions, vid, "distill")
        queue.finish(store.sessions, queue.claim(store.sessions, "distill").id)
    queue.enqueue(store.sessions, "x1", "dig")
    queue.finish(store.sessions, queue.claim(store.sessions, "dig").id)
    queue.enqueue(store.sessions, "x2", "transcribe")
    progress = burn.status(store.sessions)["progress"]
    assert (progress["distilled"], progress["dug"], progress["waiting"]) == (2, 1, 1)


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


def test_burn_never_queues_poc_by_itself(env):  # noqa: F811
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
    assert items[("worth", "dig")].status == "done"
    assert ("worth", "poc") not in items and ("plain", "poc") not in items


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


def test_only_chosen_steps_run(env, monkeypatch):  # noqa: F811
    store = env.store
    _watch(store, "mine", added_at=NOW, last_discover_at=NOW)
    _add_video(store, "old1", username="mine", posted_at=NOW - timedelta(days=90),
               first_seen_at=NOW - timedelta(days=90))
    _add_video(store, "card1", username="mine")
    _card(store, "card1", score=9)
    listed = []
    monkeypatch.setattr(service, "collect_channel",
                        lambda st, ch, *, limit, **kw: listed.append(ch.handle) or [])

    burn.start(store.sessions, now=NOW, chosen=["dig"])
    assert burn.status(store.sessions)["steps"] == ["dig"]
    burn.tick(store, lambda *a, **k: None)
    items = _items(store)
    assert ("card1", "dig") in items
    assert ("old1", "transcribe") not in items and listed == []


def test_deeper_without_older_takes_only_newly_listed_videos(env, monkeypatch):  # noqa: F811
    store = env.store
    _watch(store, "mine", added_at=NOW, last_discover_at=NOW)
    _add_video(store, "old1", username="mine", posted_at=NOW - timedelta(days=90),
               first_seen_at=NOW - timedelta(days=90))

    def fake_listing(st, ch, *, limit, **kw):
        _add_video(st, "new1", username="mine", posted_at=NOW - timedelta(days=200),
                   first_seen_at=datetime.now(UTC))
        return []

    monkeypatch.setattr(service, "collect_channel", fake_listing)
    burn.start(store.sessions, now=NOW - timedelta(seconds=1), chosen=("deeper",))
    burn.tick(store, lambda *a, **k: None)
    items = _items(store)
    assert ("new1", "transcribe") in items
    assert ("old1", "transcribe") not in items


def test_start_rejects_unknown_step_and_defaults_to_all(env):  # noqa: F811
    store = env.store
    try:
        burn.start(store.sessions, chosen=["bogus"])
    except ValueError:
        pass
    else:
        raise AssertionError("unknown step accepted")
    burn.start(store.sessions, chosen=[])
    assert burn.steps(store.sessions) == burn.ALL_STEPS


# --- night auto-burn ---------------------------------------------------------------

def _local(hour, minute=0, days=0):
    """A UTC moment at the given local hour (tomorrow + ``days``, away from DST edges)."""
    base = (datetime.now().astimezone() + timedelta(days=1 + days)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)
    return base.astimezone(UTC)


def test_auto_start_at_night_without_window_ends_at_night_end(env):  # noqa: F811
    s, events = env.store.sessions, []
    now = _local(2)
    _quota(env.store, 0.9, resets_at=now - timedelta(hours=1))  # last window closed
    assert burn.auto_start(s, lambda k, **d: events.append((k, d)), now=now) == "auto:started"
    assert burn.is_active(s, now)
    assert burn.until(s) == _local(7)  # 5 h from 02:00, inside the night
    assert events[0][0] == "burn_started" and burn.status(s, now)["ends_by"] == "window"


def test_auto_start_caps_at_night_end(env):  # noqa: F811
    s = env.store.sessions
    now = _local(5)
    assert burn.auto_start(s, lambda *a, **k: None, now=now) == "auto:started"
    assert burn.until(s) == _local(8)  # not 10:00


def test_auto_start_not_by_day_or_when_disabled(env):  # noqa: F811
    s = env.store.sessions
    assert burn.auto_start(s, lambda *a, **k: None, now=_local(14)) == "auto:day"
    cfg.set_value(s, "auto_burn", 0)
    assert burn.auto_start(s, lambda *a, **k: None, now=_local(2)) == "auto:disabled"
    assert not burn.is_active(s, _local(2))


def test_auto_start_skips_full_window_and_full_week(env):  # noqa: F811
    s = env.store.sessions
    now = _local(2)
    _quota(env.store, 1.0, resets_at=now + timedelta(hours=1))
    assert burn.auto_start(s, lambda *a, **k: None, now=now) == "auto:full"
    _quota(env.store, 0.1, week=0.85, resets_at=now + timedelta(hours=1))
    assert burn.auto_start(s, lambda *a, **k: None, now=now) == "auto:week"


def test_auto_start_burns_open_window_left_over(env):  # noqa: F811
    s = env.store.sessions
    now = _local(1)
    _quota(env.store, 0.3, resets_at=now + timedelta(hours=2))
    assert burn.auto_start(s, lambda *a, **k: None, now=now) == "auto:started"
    assert burn.until(s) == now + timedelta(hours=2)


def test_manual_stop_at_night_keeps_auto_off_until_morning(env):  # noqa: F811
    s = env.store.sessions
    now = _local(3)
    burn.auto_start(s, lambda *a, **k: None, now=now)
    burn.stop(s, now=now)
    assert burn.auto_start(s, lambda *a, **k: None, now=now + timedelta(minutes=5)) == "auto:stopped"
    assert burn.auto_start(s, lambda *a, **k: None, now=_local(0, days=1)) == "auto:started"


def test_night_crossing_midnight_and_late_start(env):  # noqa: F811
    s = env.store.sessions
    cfg.set_value(s, "auto_burn_from_hour", 23)
    cfg.set_value(s, "auto_burn_to_hour", 7)
    assert burn.night_end(s, _local(23, 30)) == _local(7, days=1)
    assert burn.night_end(s, _local(3)) == _local(7)
    assert burn.night_end(s, _local(12)) is None
    assert burn.auto_start(s, lambda *a, **k: None, now=_local(6, 45)) == "auto:late"


def test_tick_starts_by_itself_at_night(env):  # noqa: F811
    events = []
    assert burn.tick(env.store, lambda k, **d: events.append(k), now=_local(2)) != "off"
    assert events == ["burn_started"]
    assert burn.tick(env.store, lambda *a, **k: None, now=_local(14)) == "off"  # day: no new start


def test_stop_reason_is_kept_and_night_end_is_reported(env):  # noqa: F811
    s, reasons = env.store.sessions, []
    burn.auto_start(s, lambda *a, **k: None, now=_local(5))  # capped at 08:00 -> ends by night
    assert burn.status(s, _local(5))["ends_by"] == "night"
    assert burn.expire(s, lambda k, **d: reasons.append(d["reason"]), now=_local(8, 1))
    assert reasons == ["night"]
    last = burn.status(s, _local(8, 1))["last_stop"]
    assert last["reason"] == "night" and datetime.fromisoformat(last["at"]) == _local(8, 1)


def test_dry_burn_lists_deeper_then_looks_for_new_channels_once(env, monkeypatch):  # noqa: F811
    from tiktokpars.distill import scout
    s = env.store.sessions
    listed, found = [], []
    monkeypatch.setattr(service, "collect_channel", lambda store, ch, limit=0: listed.append(limit) or [])
    monkeypatch.setattr(scout, "find", lambda store: found.append("find"))
    monkeypatch.setattr(scout, "run_queue", lambda store: found.append("eval"))
    monkeypatch.setattr(scout, "next_queued", lambda store: None)

    class Now:  # run the background search right here
        def __init__(self, target, **_kw):
            self.target = target

        def start(self):
            self.target()
    monkeypatch.setattr(burn, "_thread", Now)
    from tiktokpars.db.models import WatchedChannel
    with s() as session:
        session.add(WatchedChannel(platform="tiktok", username="chan"))
        session.commit()
    burn.start(s, chosen=("dig", "older", "deeper"))
    assert burn.tick(env.store, lambda *a, **k: None) == "dry:scout"
    assert listed == [60] and found == ["find", "eval"]
    assert "новые каналы" in burn.status(s)["doing"]
    assert burn.tick(env.store, lambda *a, **k: None) == "refill:0"  # once per burn
    assert burn.next_depth(s) == 200  # the next dry burn goes deeper
