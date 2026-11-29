from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.tiktokpars.test_pipeline import _add_video, _watch, env  # noqa: F401 - env is a fixture
from tiktokpars import service
from tiktokpars.db.models import Analysis, LLMCall, PipelineItem, ScoutCandidate, Video
from tiktokpars.distill import scout
from tiktokpars.web.app import create_app

NOW = datetime.now(UTC)


def _cand(store, username, status="queued", **values):
    with store.sessions() as session:
        row = ScoutCandidate(platform="tiktok", username=username, status=status, **values)
        session.add(row)
        session.commit()
        return row.id


def _listing_collect(monkeypatch, env, videos):  # noqa: F811
    """collect_channel that stores the given videos for the channel, like yt-dlp would."""
    def collect(store_, channel, *, limit, **kwargs):
        with store_.sessions() as session:
            for i, (vid, age_days, views, likes) in enumerate(videos):
                session.merge(Video(
                    video_id=vid, platform=channel.platform, username=channel.handle,
                    url=f"https://www.tiktok.com/@{channel.handle}/video/{vid}",
                    posted_at=NOW - timedelta(days=age_days), channel_index=i,
                    views=views, likes=likes, comments=0, shares=0))
            session.commit()
        return [service.CollectResult(channel, "ytdlp")]
    monkeypatch.setattr(service, "collect_channel", collect)


@pytest.mark.parametrize(("handle", "url", "expected"), [
    ("NewOne", None, "newone"),
    ("@some.dev", None, "some.dev"),
    ("", "https://www.tiktok.com/@Second.Ch/video/2", "second.ch"),
    ("bad handle!!", "", None),
    (None, "https://www.tiktok.com/tag/claude", None),
])
def test_normalize_handle(handle, url, expected):
    assert scout.normalize_handle(handle, url) == expected


def test_find_queues_new_handles_only(env):  # noqa: F811
    _watch(env.store, "mine")
    result = scout.find(env.store, topics=["claude code"], limit=10)

    assert result["added"] == ["newone", "second.ch"]  # known, broken and repeated skipped
    with env.store.sessions() as session:
        rows = {r.username: r for r in session.scalars(select(ScoutCandidate))}
        calls = list(session.scalars(select(LLMCall)))
    assert rows["newone"].status == "queued" and rows["newone"].why == "новые инструменты (ru)"
    assert rows["newone"].query == "claude code tiktok"
    # Russian-speaking first; 2 of 10 is under half, so one more search for the rest
    assert [c.stage for c in calls] == ["scout", "scout"]
    first, second = (json.loads(p.read_text()) for p in sorted(env.dump.glob("call-*.json"))[:2])
    assert "ТОЛЬКО русскоязычные" in " ".join(first["argv"])
    assert "англоязычные и другие" in " ".join(second["argv"])
    assert "WebSearch" in " ".join(first["argv"]) and "@mine" in first["stdin"]
    # A second search never suggests the same channels again.
    assert scout.find(env.store, topics=["x"])["added"] == []


def test_evaluate_scores_three_fresh_videos(env, monkeypatch):  # noqa: F811
    _listing_collect(monkeypatch, env, [
        ("v1", 1, 1000, 100), ("v2", 2, 3000, 30), ("v3", 3, 2000, 40),
        ("v4", 40, 500, 5), ("v5", 50, 100, 1)])
    env.texts.update({"v1": "[[score:8]] [[headline:Новый агент]]", "v2": "",
                      "v3": "[[score:4]]", "v4": "[[score:6]]", "v5": "[[score:9]]"})
    cid = _cand(env.store, "cand")

    out = scout.evaluate(env.store, cid)

    assert out["cards"] == 3 and out["avg_score"] == 6.0
    with env.store.sessions() as session:
        row = session.get(ScoutCandidate, cid)
        kinds = [a.kind for a in session.scalars(select(Analysis))]
        items = list(session.scalars(select(PipelineItem)))
        stages = [c.stage for c in session.scalars(select(LLMCall))]
    assert row.status == "done" and row.sample_n == 3 and row.good_n == 1
    assert row.best_video_id == "v1" and row.avg_score == 6.0
    assert row.listed == 5 and row.posts_30d == 3 and row.median_views == 1000
    assert kinds == ["scout"] * 3  # never a feed card
    assert items == [] and stages == ["scout_card"] * 3  # no pipeline, no dig
    with env.store.sessions() as session:
        data = scout.candidate_json(session, session.get(ScoutCandidate, cid))
    assert [s["video_id"] for s in data["samples"]] == ["v1", "v4", "v3"]
    assert data["samples"][0]["headline"] == "Новый агент"


def test_evaluate_reuses_existing_feed_card(env, monkeypatch):  # noqa: F811
    _listing_collect(monkeypatch, env, [("v1", 1, 10, 1)])
    with env.store.sessions() as session:
        session.add(Analysis(video_id="v1", kind="distill", json="{}", score=9, headline="h"))
        session.commit()
    cid = _cand(env.store, "cand")
    scout.evaluate(env.store, cid)
    with env.store.sessions() as session:
        assert session.get(ScoutCandidate, cid).avg_score == 9
        assert list(session.scalars(select(LLMCall))) == []


def test_evaluate_marks_listing_failure(env, monkeypatch):  # noqa: F811
    def broken(store_, channel, **kwargs):
        r = service.CollectResult(channel, "ytdlp")
        r.error = "аккаунт не найден"
        return [r]
    monkeypatch.setattr(service, "collect_channel", broken)
    cid = _cand(env.store, "gone")
    assert scout.run_queue(env.store) == {"done": 0, "failed": 1}
    with env.store.sessions() as session:
        row = session.get(ScoutCandidate, cid)
    assert row.status == "error" and "не найден" in row.error


def test_add_manual_and_listing(env):  # noqa: F811
    _watch(env.store, "mine")
    out = scout.add(env.store, ["@Fresh.One", "mine", "yt:@veritasium", "not a channel !!"])
    assert out["added"] == ["@fresh.one", "yt:@veritasium"]
    assert out["already_in_feed"] == ["@mine"] and out["bad"] == ["not a channel !!"]
    hidden = _cand(env.store, "gone", status="hidden")
    _cand(env.store, "rated", status="done", avg_score=6.5, good_n=1)
    with env.store.sessions() as session:
        labels = [c["username"] for c in scout.listing(session)]
        assert session.get(ScoutCandidate, hidden).status == "hidden"
    assert "gone" not in labels and labels[-1] == "rated"
    assert scout.next_queued(env.store) is not None


def test_baseline_measures_feed_channels(env):  # noqa: F811
    _watch(env.store, "mine")
    for vid, score in (("a", 8), ("b", 2), ("c", 5)):
        _add_video(env.store, vid, username="mine")
        with env.store.sessions() as session:
            session.add(Analysis(video_id=vid, kind="distill", json="{}", score=score))
            session.commit()
    with env.store.sessions() as session:
        assert scout.baseline(session) == [
            {"platform": "tiktok", "username": "mine", "cards": 3, "avg_score": 5.0, "good_n": 1}]


def test_recover_running(env):  # noqa: F811
    cid = _cand(env.store, "x", status="running")
    assert scout.recover_running(env.store) == 1
    with env.store.sessions() as session:
        assert session.get(ScoutCandidate, cid).status == "queued"


def test_web_api_add_hide_and_watch(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(scout, "run_queue", lambda store, **kw: {"done": 0, "failed": 0})
    client = TestClient(create_app(env.store.settings))
    r = client.post("/api/scout/add", json={"channels": "@one, @two"})
    assert r.status_code == 200 and r.json()["added"] == ["@one", "@two"]
    state = client.get("/api/scout").json()
    ids = {c["username"]: c["id"] for c in state["candidates"]}
    assert set(ids) == {"one", "two"} and state["baseline"] == []
    assert client.post(f"/api/scout/{ids['one']}/hide").json()["status"] == "hidden"
    assert [c["username"] for c in client.get("/api/scout").json()["candidates"]] == ["two"]
    out = client.post(f"/api/scout/{ids['two']}/watch").json()
    assert out["added"] is True and out["username"] == "two"
    assert client.post(f"/api/scout/{ids['two']}/eval").status_code == 409
    assert client.post("/api/scout/add", json={"channels": "  "}).status_code == 400


def test_russian_speaking_candidates_are_evaluated_first(env):  # noqa: F811
    with env.store.sessions() as session:
        session.add(ScoutCandidate(platform="tiktok", username="old_en", why="tools (en)", status="queued"))
        session.add(ScoutCandidate(platform="tiktok", username="new_ru", why="нейросети (ru)", status="queued"))
        session.commit()
    first = scout.next_queued(env.store)
    with env.store.sessions() as session:
        assert session.get(ScoutCandidate, first).username == "new_ru"
