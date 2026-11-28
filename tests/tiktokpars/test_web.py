import time

from fastapi.testclient import TestClient

from tiktokpars import service
from tiktokpars.config import Settings
from tiktokpars.records import AccountRecord, VideoRecord
from tiktokpars.web.app import create_app


def _fake_fetch(name, settings, channel, *, limit, download=False, sec_uid=None):
    account = AccountRecord(username=channel.handle, source=name, platform=channel.platform,
                            nickname="Demo", followers=1234)
    videos = [
        VideoRecord(video_id=f"{channel.handle}-{i}", username=channel.handle, source=name,
                    platform=channel.platform, url=f"https://example/{i}", description=f"clip {i}",
                    views=100 * i)
        for i in range(3)
    ]
    return account, videos


def _wait(client, job_id):
    for _ in range(100):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "fetch", _fake_fetch)
    settings = Settings(
        TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}", TT_DATA_DIR=str(tmp_path))
    return TestClient(create_app(settings))


def test_collect_then_list(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert "Лента полезного" in client.get("/").text

    job = client.post("/api/collect", json={"channel": "yt:@demo", "limit": 3}).json()
    assert job["platform"] == "youtube" and job["username"] == "demo"
    done = _wait(client, job["id"])
    assert done["status"] == "done", done
    assert done["result"]["videos"] == 3

    channels = client.get("/api/channels").json()
    assert channels == [channels[0]] and channels[0]["videos"] == 3
    assert channels[0]["followers"] == 1234

    videos = client.get("/api/videos", params={"platform": "youtube", "username": "demo"}).json()
    assert [v["video_id"] for v in videos] == ["demo-0", "demo-1", "demo-2"]  # channel order
    assert videos[0]["has_media"] is False and videos[0]["has_transcript"] is False


def test_bad_channel_is_400(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.post("/api/collect", json={"channel": "not a handle!"}).status_code == 400
    assert client.post("/api/transcript-url", json={"url": "https://x.com/a"}).status_code == 400


def test_files_refuse_unknown_and_outside_paths(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.get("/files/video/nope").status_code == 404
    job = client.post("/api/collect", json={"channel": "@demo"}).json()
    _wait(client, job["id"])
    with client.app.state.store.sessions() as s:
        from tiktokpars.db.models import Video

        s.get(Video, "demo-0").media_path = "/etc/hosts"  # outside the data dir
        s.commit()
    assert client.get("/files/video/demo-0").status_code == 404


def test_delete_selected_videos_and_channel_with_files(tmp_path, monkeypatch):
    from tiktokpars.db.models import Account, Video, VideoSnapshot

    client = _client(tmp_path, monkeypatch)
    _wait(client, client.post("/api/collect", json={"channel": "@demo"}).json()["id"])
    _wait(client, client.post("/api/collect", json={"channel": "@other"}).json()["id"])

    media = tmp_path / "media" / "TikTok" / "demo-0.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x" * 2048)
    outside = tmp_path.parent / "keep-me.mp4"
    outside.write_bytes(b"keep")
    with client.app.state.store.sessions() as s:
        s.get(Video, "demo-0").media_path = str(media)
        s.get(Video, "demo-1").media_path = str(outside)  # must never be deleted
        s.commit()

    res = client.post("/api/videos/delete", json={"ids": ["demo-0", "demo-1", "nope"]}).json()
    assert res == {"deleted": 2, "freed_bytes": 2048}
    assert not media.exists() and outside.exists()
    ids = [v["video_id"] for v in client.get("/api/videos", params={"username": "demo"}).json()]
    assert ids == ["demo-2"]

    res = client.delete("/api/channels/tiktok/demo").json()
    assert res["deleted"] == 1 and res["channel"] == 1
    assert [c["username"] for c in client.get("/api/channels").json()] == ["other"]
    with client.app.state.store.sessions() as s:
        assert s.query(Video).filter_by(username="demo").count() == 0
        assert s.query(VideoSnapshot).filter(VideoSnapshot.video_id.like("demo-%")).count() == 0
        assert s.query(Account).filter_by(username="demo").count() == 0


def test_failed_collect_job_ends_with_readable_error(tmp_path, monkeypatch):
    from tiktokpars.backends.ytdlp_backend import ListingError

    def broken(*a, **k):
        raise ListingError("tiktok:@demo: TikTok answered with its bot-check page")

    client = _client(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "fetch", broken)
    job = _wait(client, client.post("/api/collect", json={"channel": "@demo"}).json()["id"])
    assert job["status"] == "error"
    assert job["error"] == "tiktok:@demo: TikTok answered with its bot-check page"


def test_batch_transcribe_runs_all_and_reports_failures(tmp_path, monkeypatch):
    seen = []

    def fake_transcribe(store, video_id, **kw):
        seen.append(video_id)
        if video_id == "demo-1":
            raise RuntimeError("whisper.sh failed")

    monkeypatch.setattr("tiktokpars.web.app.transcribe", fake_transcribe)
    client = _client(tmp_path, monkeypatch)
    _wait(client, client.post("/api/collect", json={"channel": "@demo"}).json()["id"])

    job = client.post("/api/videos/batch", json={
        "ids": ["demo-2", "demo-1", "demo-0", "demo-2"], "action": "transcript"}).json()
    assert job["ids"] == ["demo-2", "demo-1", "demo-0"]  # deduped, order kept
    job = _wait(client, job["id"])

    assert job["status"] == "done" and job["result"] == {"total": 3, "failed": 1}
    assert seen == ["demo-2", "demo-1", "demo-0"] and job["done_ids"] == seen
    assert list(job["failed"]) == ["demo-1"]
    assert client.post("/api/videos/batch", json={"ids": [], "action": "download"}).status_code == 400
    assert client.post("/api/videos/batch", json={"ids": ["x"], "action": "rm"}).status_code == 422


# --- the «useful video» feed API ----------------------------------------------------

def _seed_video(s, vid, *, hours=2, username="demo", platform="tiktok"):
    from datetime import UTC, datetime, timedelta

    from tiktokpars.db.models import Video

    when = datetime.now(UTC) - timedelta(hours=hours)
    s.add(Video(video_id=vid, platform=platform, username=username, url=f"https://example.com/{vid}",
                title=f"title {vid}", posted_at=when, first_seen_at=when))


def _seed_card(s, vid, score, *, useful=True, category="ai_tools", kind="distill", headline=None,
               cluster=None, extra=None):
    import json

    from tiktokpars.db.models import Analysis

    headline = headline or f"h {vid}"
    data = {"headline": headline, "theses": ["t1", "t2"], "actions": ["a1"], **(extra or {})}
    s.add(Analysis(video_id=vid, kind=kind, json=json.dumps(data, ensure_ascii=False), useful=useful,
                   category=category, score=score, headline=headline, cluster_id=cluster))


def _feed_client(tmp_path, monkeypatch, n=3):
    client = _client(tmp_path, monkeypatch)
    with client.app.state.store.sessions() as s:
        for i in range(n):
            _seed_video(s, f"v{i}")
            _seed_card(s, f"v{i}", score=i + 5, cluster=100 + i)
        s.commit()
    return client


def _stage(client, vid, stage):
    from sqlalchemy import select

    from tiktokpars.db.models import PipelineItem

    with client.app.state.store.sessions() as s:
        return s.scalar(select(PipelineItem.status).where(
            PipelineItem.video_id == vid, PipelineItem.stage == stage))


def _ids(cards):
    return [c["video_id"] for c in cards]


def _shown(client):
    data = client.get("/api/feed").json()
    return _ids(data["new"]) + _ids(data["best"])


def test_feed_new_respects_limit_setting(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch, n=12)
    data = client.get("/api/feed").json()
    assert data["view"] == "feed" and len(data["new"]) == 10  # default today_limit
    assert data["best"] == [] and data["weak"] is False
    assert data["categories"]["ai_tools"] == "AI-инструменты"
    assert client.put("/api/pipeline/settings", json={"today_limit": 3}).status_code == 200
    data = client.get("/api/feed", params={"view": "today"}).json()  # old name still works
    cards = data["new"]
    assert _ids(cards) == ["v11", "v10", "v9"]  # best score first
    card = cards[0]
    assert card["headline"] == "h v11" and card["card"]["theses"] == ["t1", "t2"]
    assert card["feedback"] == [] and card["stages"] == {}


def test_feed_archive_filters(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch)
    with client.app.state.store.sessions() as s:
        _seed_video(s, "old", hours=24 * 30)
        _seed_card(s, "old", 9, category="money", headline="Старая схема заработка")
        _seed_video(s, "rej")
        _seed_card(s, "rej", 1, useful=False, kind="triage", category="entertainment")
        s.commit()
    # The card about a month-old video was made just now: it is a new finding.
    assert "old" in _ids(client.get("/api/feed").json()["new"])
    archive = client.get("/api/feed", params={"view": "archive"}).json()["cards"]
    assert {c["video_id"] for c in archive} == {"v0", "v1", "v2", "old"}
    money = client.get("/api/feed", params={"view": "archive", "category": "money"}).json()["cards"]
    assert [c["video_id"] for c in money] == ["old"]
    found = client.get("/api/feed", params={"view": "archive", "q": "схема"}).json()["cards"]
    assert [c["video_id"] for c in found] == ["old"]
    rejected = client.get("/api/feed", params={"view": "archive", "rejected": 1}).json()["cards"]
    assert [c["video_id"] for c in rejected] == ["rej"] and rejected[0]["useful"] is False
    page = client.get("/api/feed", params={"view": "archive", "limit": 2, "offset": 2}).json()["cards"]
    assert len(page) == 2
    assert client.get("/api/feed", params={"view": "nope"}).status_code == 422


def test_feed_done_and_todo_tabs(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch)
    fb = "/api/cards/{}/feedback"
    assert client.post(fb.format("v0"), json={"kind": "done"}).status_code == 200
    assert client.post(fb.format("v1"), json={"kind": "todo"}).status_code == 200
    main = client.get("/api/feed").json()
    inbox = _ids(main["ready"]) + _ids(main["new"]) + _ids(main["best"])
    assert "v0" not in inbox and "v1" not in inbox and "v2" in inbox
    assert main["counts"] == {"todo": 1, "done": 1}
    assert _ids(client.get("/api/feed", params={"view": "todo"}).json()["cards"]) == ["v1"]
    assert _ids(client.get("/api/feed", params={"view": "done"}).json()["cards"]) == ["v0"]
    # ✓ can be taken back: the card returns to the inbox.
    assert client.delete(fb.format("v0") + "/done").json()["undone"] is True
    main = client.get("/api/feed").json()
    assert "v0" in _ids(main["new"]) + _ids(main["best"])


def test_card_get(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch)
    assert client.get("/api/cards/v1").json()["headline"] == "h v1"
    assert client.get("/api/cards/missing").status_code == 404


def test_feedback_buttons_through_api(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch)
    with client.app.state.store.sessions() as s:
        _seed_video(s, "rej")
        _seed_card(s, "rej", 2, useful=False, kind="triage")
        _seed_video(s, "dug")
        _seed_card(s, "dug", 8, cluster=900)
        _seed_card(s, "dug", None, kind="dig", extra={"verdict": "ok", "poc_worth": True})
        s.commit()
    post = lambda vid, kind: client.post(f"/api/cards/{vid}/feedback", json={"kind": kind})

    # 👍 on a card: profile signal only; pressed state comes back on the card.
    res = post("v0", "up").json()
    assert res["enqueued"] == [] and res["card"]["feedback"] == ["up"]
    # 👍 on a filtered-out video: distill queued.
    assert post("rej", "up").json()["enqueued"] == ["distill"]
    assert _stage(client, "rej", "distill") == "queued"
    # 👎 replaces 👍 and takes the card out of the feed; undo brings it back.
    assert post("v0", "down").json()["card"]["feedback"] == ["down"]
    assert "v0" not in _shown(client)
    undo = client.delete("/api/cards/v0/feedback/down").json()
    assert undo["undone"] is True and undo["card"]["feedback"] == []
    assert "v0" in _shown(client)
    # ⭐: dig queued past the daily limit; the card shows the stage badge data.
    res = post("v1", "star").json()
    assert res["enqueued"] == ["dig"] and res["card"]["stages"]["dig"]["status"] == "queued"
    # 🧪 without a dig -> dig first; with a dig -> poc.
    assert post("v2", "poc").json()["enqueued"] == ["dig"]
    res = post("dug", "poc").json()
    assert res["enqueued"] == ["poc"] and res["card"]["dig"]["poc_worth"] is True
    # 🗑: every stage of the video removed, gone from the feed.
    res = post("v1", "trash").json()
    assert res["removed"] >= 1 and _stage(client, "v1", "dig") == "removed"
    assert "v1" not in _shown(client)
    # Errors.
    assert post("v0", "love").status_code == 400
    assert post("missing", "up").status_code == 404
    assert client.delete("/api/cards/v0/feedback/trash").status_code == 400
    assert client.delete("/api/cards/missing/feedback/up").status_code == 404


def test_queues_list_remove_restore_retry(tmp_path, monkeypatch):
    from tiktokpars.db.models import PipelineItem
    from tiktokpars.distill import queue

    client = _feed_client(tmp_path, monkeypatch)
    sessions = client.app.state.store.sessions
    queue.enqueue(sessions, "v0", "transcribe")
    queue.enqueue(sessions, "v0", "distill")
    queue.enqueue(sessions, "v1", "dig")
    with sessions() as s:
        bad = s.query(PipelineItem).filter_by(video_id="v1").one()
        bad.status, bad.error = "error", "timeout"
        s.commit()
        bad_id = bad.id
        first_id = s.query(PipelineItem).filter_by(video_id="v0", stage="transcribe").one().id

    from tiktokpars.db.models import Analysis
    with sessions() as s:  # a built prototype: its row links to /p/<slug>/
        s.add(Analysis(video_id="v1", kind="poc", json='{"slug": "proto-v1"}'))
        s.commit()
    data = client.get("/api/queues").json()
    assert {i["video_id"]: i["poc_slug"] for i in data["items"]}["v1"] == "proto-v1"
    assert data["counts"]["transcribe"] == {"queued": 1} and data["counts"]["dig"] == {"error": 1}
    assert data["worker_alive"] is False and data["heartbeat_age_s"] is None
    item = next(i for i in data["items"] if i["id"] == bad_id)
    assert item["error"] == "timeout" and item["username"] == "demo" and item["title"] == "title v1"
    assert item["headline"] == "h v1" and item["platform"] == "tiktok"
    errors = client.get("/api/queues", params={"status": "error"}).json()["items"]
    assert [i["id"] for i in errors] == [bad_id]
    assert client.get("/api/queues", params={"stage": "nope"}).status_code == 400

    # remove = the whole video leaves every stage
    assert client.post(f"/api/queues/{first_id}/remove").json()["removed"] == 2
    assert _stage(client, "v0", "distill") == "removed"
    assert client.post(f"/api/queues/{first_id}/restore").json() == {"ok": True}
    assert _stage(client, "v0", "transcribe") == "queued"
    assert client.post(f"/api/queues/{first_id}/restore").status_code == 409
    assert client.post(f"/api/queues/{bad_id}/retry").json() == {"ok": True}
    assert _stage(client, "v1", "dig") == "queued"
    assert client.post(f"/api/queues/{bad_id}/retry").status_code == 409
    for act in ("remove", "restore", "retry"):
        assert client.post(f"/api/queues/99999/{act}").status_code == 404


def test_watched_add_list_remove(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch)
    res = client.post("/api/watched", json={"channel": "@Demo"}).json()
    assert {k: res[k] for k in ("platform", "username", "label", "added")} == {
        "platform": "tiktok", "username": "demo", "label": "tiktok:@demo", "added": True}
    _wait(client, res["job"]["id"])
    again = client.post("/api/watched", json={"channel": "demo"}).json()
    assert again["added"] is False and "job" not in again
    _wait(client, client.post("/api/watched", json={
        "channel": "veritasium", "platform": "youtube", "backlog_n": 2}).json()["job"]["id"])
    rows = client.get("/api/watched").json()
    assert [r["label"] for r in rows] == ["tiktok:@demo", "youtube:@veritasium"]
    assert rows[0]["cards"] == 3 and rows[0]["backlog_n"] == 5 and rows[1]["backlog_n"] == 2
    gone = client.request("DELETE", "/api/watched", json={"channel": "yt:@veritasium"}).json()
    assert gone["removed"] is True
    assert client.request("DELETE", "/api/watched", json={"channel": "yt:@veritasium"}).json()["removed"] is False
    assert [r["label"] for r in client.get("/api/watched").json()] == ["tiktok:@demo"]
    assert client.post("/api/watched", json={"channel": "not a handle!"}).status_code == 400


def _fake_channel(monkeypatch, total, calls):
    """collect_channel stand-in: a channel of ``total`` videos, listed up to ``limit``."""
    from datetime import UTC, datetime, timedelta

    from tiktokpars.db.models import Video

    def collect(store, channel, *, limit, **kwargs):
        calls.append(limit)
        now = datetime.now(UTC)
        with store.sessions() as s:
            for i in range(min(limit or total, total)):
                vid = f"{channel.handle}-{i:03d}"
                if s.get(Video, vid) is None:
                    s.add(Video(video_id=vid, platform=channel.platform, username=channel.handle,
                                url=f"https://example.com/{vid}", posted_at=now - timedelta(days=i + 10),
                                first_seen_at=now, channel_index=i))
            s.commit()
        return [service.CollectResult(channel, "fake", videos=min(limit or total, total))]

    monkeypatch.setattr(service, "collect_channel", collect)


def _queued(client, username):
    from sqlalchemy import select

    from tiktokpars.db.models import PipelineItem, Video

    with client.app.state.store.sessions() as s:
        return sorted(s.scalars(select(PipelineItem.video_id).join(
            Video, Video.video_id == PipelineItem.video_id).where(Video.username == username)))


def test_watched_backlog_lists_and_queues_in_background(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    calls = []
    _fake_channel(monkeypatch, 50, calls)
    res = client.post("/api/watched", json={"channel": "@chan", "backlog_n": 30}).json()
    job = _wait(client, res["job"]["id"])
    assert job["status"] == "done" and job["result"]["queued"] == 30 and calls == [30]
    assert _queued(client, "chan") == [f"chan-{i:03d}" for i in range(30)]
    row = client.get("/api/watched").json()[0]
    assert (row["listed"], row["processed"], row["waiting"], row["backlog_n"]) == (30, 0, 30, 30)
    assert row["last_discover_at"]  # the daemon does not redo the first listing

    # «Разобрать ещё 30»: list deeper (30 listed + 30), queue the next 20 that exist.
    more = client.post(f"/api/watched/{row['id']}/more", json={"n": 30}).json()
    assert more["limit"] == 60
    job = _wait(client, more["job"]["id"])
    assert job["result"]["queued"] == 20 and calls == [30, 60]
    assert len(_queued(client, "chan")) == 50
    assert client.post("/api/watched/999/more", json={"n": 30}).status_code == 404

    # The whole channel: limit 0 = no limit.
    res = client.post("/api/watched", json={"channel": "@all", "backlog_n": 0}).json()
    job = _wait(client, res["job"]["id"])
    assert calls[-1] == 0 and job["result"]["queued"] == 50
    assert client.get("/api/watched").json()[1]["backlog_n"] == 2000


def test_watched_failed_first_listing_leaves_backlog_to_the_daemon(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    def broken(store, channel, *, limit, **kwargs):
        r = service.CollectResult(channel, "fake")
        r.error = "blocked"
        return [r]

    monkeypatch.setattr(service, "collect_channel", broken)
    job = _wait(client, client.post("/api/watched", json={"channel": "@x", "backlog_n": 5}).json()["job"]["id"])
    assert job["status"] == "error" and "blocked" in job["error"]
    assert client.get("/api/watched").json()[0]["last_discover_at"] is None


def test_queue_all_takes_every_listed_video(tmp_path, monkeypatch):
    from tiktokpars.targets import Channel

    client = _client(tmp_path, monkeypatch)
    _fake_channel(monkeypatch, 12, [])
    _wait(client, client.post("/api/watched", json={"channel": "@c", "backlog_n": 5}).json()["job"]["id"])
    assert client.get("/api/overview").json()["unprocessed"] == 0  # 5 listed, 5 queued
    service.collect_channel(client.app.state.store, Channel("tiktok", "c"), limit=12)
    assert client.get("/api/overview").json()["unprocessed"] == 7
    assert client.post("/api/watched/queue-all").json()["queued"] == 7
    assert client.post("/api/watched/queue-all").json()["queued"] == 0
    assert len(_queued(client, "c")) == 12


def test_estimate_defaults_and_history(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from tiktokpars.db.models import LLMCall, PipelineItem
    from tiktokpars.web.app import DEFAULT_SECONDS_PER_VIDEO, DEFAULT_TOKENS_PER_VIDEO

    client = _feed_client(tmp_path, monkeypatch)
    est = client.get("/api/watched/estimate", params={"n": 30}).json()
    assert est["from_history"] is False and est["n"] == 30
    assert est["tokens_per_video"] == DEFAULT_TOKENS_PER_VIDEO
    assert est["tokens"] == 30 * DEFAULT_TOKENS_PER_VIDEO
    assert est["minutes"] == round(30 * DEFAULT_SECONDS_PER_VIDEO / 60)
    now = datetime.now(UTC)
    with client.app.state.store.sessions() as s:
        s.add(LLMCall(video_id="v0", stage="distill", model="sonnet", input_tokens=8000,
                      output_tokens=2000, duration_ms=20_000))
        s.add(LLMCall(video_id="v1", stage="triage", model="haiku", input_tokens=3000,
                      duration_ms=4_000))
        s.add(LLMCall(video_id="v1", stage="distill", model="sonnet", input_tokens=7000,
                      duration_ms=16_000))
        s.add(LLMCall(video_id="v1", stage="dig", model="opus", input_tokens=99_000))  # not per video
        for i, gap in enumerate((0, 90, 180, 270)):
            s.add(PipelineItem(video_id=f"t{i}", stage="transcribe", status="done",
                               updated_at=now - timedelta(seconds=gap)))
        s.commit()
    est = client.get("/api/watched/estimate", params={"n": 10}).json()
    assert est["from_history"] is True and est["tokens_per_video"] == 10_000
    assert est["seconds_per_video"] == 90  # whisper lane (90 s) is slower than the model (20 s)
    assert est["tokens"] == 100_000 and est["minutes"] == 15
    assert client.get("/api/watched/estimate", params={"n": 0}).json()["minutes"] is None


def test_overview_progress_numbers(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from tiktokpars.db.models import PipelineItem, QuotaSnapshot, WatchedChannel
    from tiktokpars.distill import queue

    client = _feed_client(tmp_path, monkeypatch, n=4)  # demo: v0..v3, cards scored 5..8
    sessions = client.app.state.store.sessions
    with sessions() as s:
        s.add(WatchedChannel(platform="tiktok", username="demo"))
        s.add(PipelineItem(video_id="v0", stage="transcribe", status="done"))
        s.add(PipelineItem(video_id="v1", stage="transcribe", status="skipped", error="нет речи"))
        s.add(PipelineItem(video_id="v2", stage="transcribe", status="done"))
        s.add(PipelineItem(video_id="v2", stage="distill", status="running"))
        s.add(QuotaSnapshot(five_hour=0.52, seven_day=0.62,
                            five_hour_resets_at=datetime.now(UTC) + timedelta(hours=2)))
        s.commit()
    queue.enqueue(sessions, "v3", "transcribe")
    ov = client.get("/api/overview").json()
    ch = ov["channels"][0]
    assert (ch["listed"], ch["processed"], ch["cards"], ch["best_score"], ch["waiting"]) == (4, 3, 4, 8.0, 2)
    assert ov["running"] == [{"stage": "distill", "video_id": "v2", "headline": "h v2",
                              "title": "title v2", "platform": "tiktok", "username": "demo"}]
    assert ov["waiting"] == 1 and ov["errors"] == 0 and ov["worker_alive"] is False
    assert ov["quota"]["five_hour"] == 0.52 and ov["quota"]["five_hour_resets_at"]
    assert ov["burn"]["active"] is False and "progress" in ov["burn"]


def test_burn_plan_endpoint(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch)  # cards scored 5, 6, 7
    assert client.put("/api/pipeline/settings", json={"burn_dig_min_score": 6}).status_code == 200
    plan = client.get("/api/burn/plan").json()
    assert plan["undug"] == 2 and plan["dig_min_score"] == 6 and plan["minutes_left"] is None
    assert client.put("/api/pipeline/settings", json={"burn_dig_min_score": 11}).status_code == 400


def test_settings_validation(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    data = client.get("/api/pipeline/settings").json()
    assert data["settings"]["today_limit"] == 10 and "dedup_threshold" in data["defaults"]
    res = client.put("/api/pipeline/settings", json={"today_limit": 5, "dig_threshold": 6.5})
    assert res.status_code == 200 and res.json()["settings"]["dig_threshold"] == 6.5
    for bad in ({"nope": 1}, {"today_limit": "abc"}, {"today_limit": 2.5}, {"today_limit": -1},
                {"dedup_threshold": 1.5}, {"today_limit": True}, {"today_limit": [1]}):
        assert client.put("/api/pipeline/settings", json=bad).status_code == 400, bad
    # One bad value: nothing of the form is saved.
    assert client.put("/api/pipeline/settings",
                      json={"today_limit": 7, "dig_threshold": "x"}).status_code == 400
    assert client.get("/api/pipeline/settings").json()["settings"]["today_limit"] == 5


def test_profile_roundtrip(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert "Мой профиль" in client.get("/api/profile").json()["text"]  # template on first read
    assert client.put("/api/profile", json={"text": "# я\nтолько AI"}).json()["text"] == "# я\nтолько AI"
    assert (tmp_path / "profile.md").read_text(encoding="utf-8") == "# я\nтолько AI"
    assert client.put("/api/profile", json={"text": "x" * 20_001}).status_code == 400


def test_usage_shape(tmp_path, monkeypatch):
    from tiktokpars.db.models import LLMCall, QuotaSnapshot

    client = _feed_client(tmp_path, monkeypatch)
    with client.app.state.store.sessions() as s:
        s.add(LLMCall(video_id="v0", stage="distill", model="sonnet", input_tokens=1000,
                      output_tokens=200, cost_usd=0.01))
        s.add(LLMCall(video_id="v1", stage="dig", model="opus", input_tokens=5000, ok=False,
                      error="timeout", cost_usd=0.2))
        s.add(QuotaSnapshot(five_hour=0.12, seven_day=0.4))
        s.commit()
    u = client.get("/api/usage", params={"days": 7}).json()
    assert u["days"] == 7 and u["total"]["tokens"] == 6200 and u["total"]["errors"] == 1
    assert {r["stage"] for r in u["by_stage"]} == {"distill", "dig"}
    assert {r["model"] for r in u["by_model"]} == {"sonnet", "opus"}
    assert u["by_channel"][0]["channel"] == "tiktok:@demo" and "cards_per_100k" in u["by_channel"][0]
    assert len(u["by_day"]) == 1 and u["quota"]["five_hour"] == 0.12
    assert {"wasted", "wasted_share"} <= set(u)


def test_pipeline_status_heartbeat(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from tiktokpars.db.models import QuotaSnapshot
    from tiktokpars.distill import settings as cfg

    client = _client(tmp_path, monkeypatch)
    st = client.get("/api/pipeline/status").json()
    assert st["worker_alive"] is False and st["heartbeat"] is None and st["quota"] is None
    assert set(st["counts"]) >= {"transcribe", "distill", "dig", "poc"}
    sessions = client.app.state.store.sessions
    cfg.set_time(sessions, cfg.HEARTBEAT, datetime.now(UTC) - timedelta(seconds=12))
    with sessions() as s:
        s.add(QuotaSnapshot(five_hour=0.3, seven_day=0.55))
        s.commit()
    st = client.get("/api/pipeline/status").json()
    assert st["worker_alive"] is True and 10 <= st["heartbeat_age_s"] < 60
    assert st["quota"]["seven_day"] == 0.55
    cfg.set_time(sessions, cfg.HEARTBEAT, datetime.now(UTC) - timedelta(minutes=5))
    assert client.get("/api/pipeline/status").json()["worker_alive"] is False


def test_card_text_is_data_and_page_escapes_it(tmp_path, monkeypatch):
    import re

    from tiktokpars.web.app import INDEX_HTML

    client = _client(tmp_path, monkeypatch)
    evil = '<script>alert("x")</script>'
    with client.app.state.store.sessions() as s:
        _seed_video(s, "x")
        _seed_card(s, "x", 9, headline=evil, extra={"tools": [{"name": evil, "url": "javascript:alert(1)"}]})
        s.commit()
    card = client.get("/api/feed").json()["new"][0]
    assert card["headline"] == evil and card["card"]["tools"][0]["url"] == "javascript:alert(1)"

    html = INDEX_HTML.read_text(encoding="utf-8")
    for used in ("esc(headline)", "esc(t)", "linkify(dig.verdict)", "esc(c.username)", "esc(i.error)",
                 "esc(d.novelty)", "esc(r.username)"):
        assert used in html, used
    assert "const linkify = (t) => esc(t).replace(" in html  # escapes first, then adds links
    assert "safeUrl" in html and "/^https?:" in html  # links only http(s)
    # The feed / queues / usage renderers never interpolate a model or user field raw.
    feed_js = html[html.index("// --- feed pipeline"):html.index("// --- start")]
    raw = re.findall(r"\$\{(?:c|d|dig|poc|i|w|t|l|u|q)\.[A-Za-z_]+\}", feed_js)
    assert raw == [], raw


def test_cross_site_writes_are_refused(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    url = "/api/pipeline/settings"
    body = {"today_limit": 5}
    assert client.put(url, json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.put(url, json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/api/queues/1/retry",
                       headers={"Origin": "https://evil.example"}).status_code == 403
    ok = client.put(url, json=body, headers={"Origin": "http://127.0.0.1:8765",
                                             "Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 200
    assert client.get(url, headers={"Origin": "https://evil.example"}).status_code == 200  # reads


def test_settings_reject_nan_and_too_frequent_discover(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    for bad in ({"dig_threshold": "nan"}, {"dig_threshold": "inf"}, {"dig_threshold": 11},
                {"discover_every_min": 5}):
        assert client.put("/api/pipeline/settings", json=bad).status_code == 400, bad
    assert client.put("/api/pipeline/settings", json={"discover_every_min": 10}).status_code == 200


def test_burn_start_stop_and_status(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.get("/api/pipeline/status").json()["burn"]["active"] is False
    on = client.post("/api/burn/start").json()
    assert on["active"] and on["until"]
    assert client.get("/api/pipeline/status").json()["burn"]["active"] is True
    assert client.post("/api/burn/start", headers={"Origin": "https://evil.example"}).status_code == 403
    picked = client.post("/api/burn/start", json={"steps": ["older"]}).json()
    assert picked["steps"] == ["older"]
    assert client.post("/api/burn/start", json={"steps": ["bogus"]}).status_code == 400
    assert on["started_at"] and on["progress"]["distilled"] == 0
    off = client.post("/api/burn/stop").json()
    assert off["active"] is False
    assert 'id="burn-go"' in client.get("/").text


def test_index_structure(tmp_path, monkeypatch):
    import re

    html = _client(tmp_path, monkeypatch).get("/").text
    nav = html[html.index('<nav class="tabs" id="tabs">'):html.index("</nav>")]
    assert re.findall(r'data-tab="(\w+)"', nav) == ["feed", "channels", "protos", "scout", "queues", "stats",
                                                    "settings"]
    for label in (">Лента<", ">Каналы<", ">Разведка<", ">Очереди<", ">Статистика<", "⚙ Настройки<"):
        assert label in nav, label
    for tab in ("feed", "channels", "scout", "queues", "stats", "settings"):
        assert f'id="tab-{tab}"' in html, tab
    for part in ("Новые находки", "Лучшее из того, что есть", "Что мне интересно", "Добавить канал",
                 "Разобрать ещё 30", "Потратить остаток", "Текст по ссылке", "/api/queues/remove-videos",
                 "/api/queues/enqueue", "Не в ленте"):
        assert part in html, part
    assert "alert(" not in html and "confirm(" not in html  # in-page dialogs only


# --- review fixes -------------------------------------------------------------------


def test_more_does_not_relist_when_enough_unprocessed_or_at_ceiling(tmp_path, monkeypatch):
    from tiktokpars.db.models import Video, WatchedChannel
    from tiktokpars.distill import queue
    from tiktokpars.targets import Channel
    from tiktokpars.web.app import MAX_BACKLOG

    client = _client(tmp_path, monkeypatch)
    calls = []
    _fake_channel(monkeypatch, 50, calls)
    _wait(client, client.post("/api/watched", json={"channel": "@c", "backlog_n": 5}).json()["job"]["id"])
    service.collect_channel(client.app.state.store, Channel("tiktok", "c"), limit=40)
    calls.clear()
    # 35 listed-but-unprocessed videos cover «ещё 30»: no listing at all.
    more = client.post("/api/watched/1/more", json={"n": 30}).json()
    assert more["limit"] is None
    job = _wait(client, more["job"]["id"])
    assert job["status"] == "done" and job["result"]["queued"] == 30 and calls == []
    # A channel already listed to the ceiling is never relisted either.
    with client.app.state.store.sessions() as s:
        s.add(WatchedChannel(platform="tiktok", username="big", last_discover_at=datetime_now()))
        for i in range(MAX_BACKLOG):
            s.add(Video(video_id=f"big-{i}", platform="tiktok", username="big", url="https://e/x"))
        s.commit()
        big_id = s.query(WatchedChannel).filter_by(username="big").one().id
    with client.app.state.store.sessions() as s:
        ids = [v.video_id for v in s.query(Video).filter_by(username="big")]
    for vid in ids:
        queue.enqueue(client.app.state.store.sessions, vid, "transcribe")
    more = client.post(f"/api/watched/{big_id}/more", json={"n": 30}).json()
    assert more["limit"] is None
    _wait(client, more["job"]["id"])
    assert calls == []


def datetime_now():
    from datetime import UTC, datetime

    return datetime.now(UTC)


def test_unprocessed_means_never_in_the_pipeline(tmp_path, monkeypatch):
    from tiktokpars.db.models import PipelineItem, WatchedChannel

    client = _feed_client(tmp_path, monkeypatch, n=4)  # demo: v0..v3
    sessions = client.app.state.store.sessions
    with sessions() as s:
        s.add(WatchedChannel(platform="tiktok", username="demo", last_discover_at=datetime_now()))
        s.add(PipelineItem(video_id="v0", stage="transcribe", status="error", error="x"))
        s.add(PipelineItem(video_id="v1", stage="transcribe", status="removed"))
        s.add(PipelineItem(video_id="v2", stage="transcribe", status="done"))
        s.add(PipelineItem(video_id="v2", stage="distill", status="queued"))
        s.commit()
    ov = client.get("/api/overview").json()
    assert ov["unprocessed"] == 1 and ov["channels"][0]["unprocessed"] == 1  # only v3
    assert client.post("/api/watched/queue-all").json()["queued"] == 1
    assert client.get("/api/overview").json()["unprocessed"] == 0


def test_first_listing_marks_channel_discovered_only_after_queueing(tmp_path, monkeypatch):
    import threading
    from datetime import timedelta

    from tiktokpars.db.models import WatchedChannel
    from tiktokpars.distill import pipeline
    from tiktokpars.distill import settings as cfg

    client = _client(tmp_path, monkeypatch)
    store = client.app.state.store
    gate, inside, seen = threading.Event(), threading.Event(), {}

    def slow(store_, channel, *, limit, **kwargs):
        if channel.handle == "slow":
            inside.set()
            gate.wait(5)
        return [service.CollectResult(channel, "fake", videos=0)]

    monkeypatch.setattr(service, "collect_channel", slow)
    job = client.post("/api/watched", json={"channel": "@slow", "backlog_n": 5}).json()["job"]
    assert inside.wait(5)
    with store.sessions() as s:
        seen["last"] = s.query(WatchedChannel).one().last_discover_at
    # While the web job lists, the daemon skips the channel (no parallel first listing).
    calls = []
    monkeypatch.setattr(service, "collect_channel",
                        lambda st, ch, *, limit, **kw: calls.append(ch.handle) or [])
    pipeline.discover(store)
    assert calls == [] and seen["last"] is None
    monkeypatch.setattr(service, "collect_channel", slow)
    gate.set()
    assert _wait(client, job["id"])["status"] == "done"
    with store.sessions() as s:
        assert s.query(WatchedChannel).one().last_discover_at is not None
    assert cfg.get_time(store.sessions, pipeline.FIRST_LISTING_MARK.format(1)).year == 1970

    # Any exception in the job: the channel stays undiscovered for the daemon.
    def boom(store_, channel, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(service, "collect_channel", boom)
    job = _wait(client, client.post("/api/watched", json={"channel": "@boom"}).json()["job"]["id"])
    assert job["status"] == "error"
    with store.sessions() as s:
        assert s.query(WatchedChannel).filter_by(username="boom").one().last_discover_at is None
    # A marker left by a killed job is ignored after FIRST_LISTING_TTL.
    cfg.set_time(store.sessions, pipeline.FIRST_LISTING_MARK.format(2),
                 datetime_now() - pipeline.FIRST_LISTING_TTL - timedelta(minutes=1))
    calls.clear()
    monkeypatch.setattr(service, "collect_channel",
                        lambda st, ch, *, limit, **kw: calls.append(ch.handle) or [])
    pipeline.discover(store)
    assert calls == ["boom"]


def test_more_is_not_swallowed_by_a_running_first_listing(tmp_path, monkeypatch):
    import threading

    client = _client(tmp_path, monkeypatch)
    gate = threading.Event()

    def slow(store_, channel, *, limit, **kwargs):
        gate.wait(5)
        return [service.CollectResult(channel, "fake", videos=0)]

    monkeypatch.setattr(service, "collect_channel", slow)
    first = client.post("/api/watched", json={"channel": "@c"}).json()["job"]
    more = client.post("/api/watched/1/more", json={"n": 30}).json()["job"]
    assert more["id"] != first["id"] and "ещё 30" in more["label"]
    gate.set()
    assert _wait(client, more["id"])["status"] in ("done", "error")
    assert _wait(client, first["id"])["status"] == "done"


def test_page_asks_before_queue_all_and_burn_progress_has_no_shrinking_total(tmp_path, monkeypatch):
    html = _client(tmp_path, monkeypatch).get("/").text
    handler = html[html.index('closest("#queue-all")'):html.index("function renderOnboard")]
    assert "ask(" in handler and "/api/watched/estimate" in handler
    assert handler.index("ask(") < handler.index("/api/watched/queue-all")
    burn_line = html[html.index("if (b.active) {"):html.index("} else {", html.index("if (b.active) {"))]
    assert "в очереди" in burn_line and "total" not in burn_line


# --- UI v3: 5 tabs ------------------------------------------------------------------


def test_videos_carry_pipeline_stages_and_card(tmp_path, monkeypatch):
    from tiktokpars.distill import queue

    client = _feed_client(tmp_path, monkeypatch, n=1)
    store = client.app.state.store
    with store.sessions() as s:
        _seed_video(s, "w")
        _seed_card(s, "w", 2, useful=False, kind="triage")
        _seed_video(s, "plain")
        s.commit()
    queue.enqueue(store.sessions, "w", "transcribe")
    rows = {r["video_id"]: r for r in client.get("/api/videos?platform=tiktok&username=demo").json()}
    assert rows["v0"]["card"]["kind"] == "distill" and rows["v0"]["card"]["score"] == 5
    assert rows["w"]["card"] == {"kind": "triage", "useful": False, "score": 2, "headline": "h w"}
    assert rows["w"]["pipeline"]["transcribe"]["status"] == "queued"
    assert rows["plain"]["pipeline"] == {} and rows["plain"]["card"] is None


def test_queue_remove_videos_in_one_request(tmp_path, monkeypatch):
    from tiktokpars.distill import queue

    client = _feed_client(tmp_path, monkeypatch, n=3)
    sessions = client.app.state.store.sessions
    for vid in ("v0", "v1"):
        queue.enqueue(sessions, vid, "transcribe")
        queue.enqueue(sessions, vid, "dig")
    res = client.post("/api/queues/remove-videos", json={"ids": ["v0", "v1", "v0", "v2"]}).json()
    assert res == {"videos": 2, "removed": 4}
    assert _stage(client, "v0", "dig") == "removed" and _stage(client, "v1", "transcribe") == "removed"


def test_watched_add_of_an_already_listed_channel_does_not_list_again(tmp_path, monkeypatch):
    calls = []
    client = _client(tmp_path, monkeypatch)
    _fake_channel(monkeypatch, 40, calls)
    from tiktokpars import service as svc
    from tiktokpars.targets import Channel

    svc.collect_channel(client.app.state.store, Channel("tiktok", "old"), limit=35)  # parser listing
    calls.clear()
    res = client.post("/api/watched", json={"channel": "@old", "backlog_n": 30}).json()
    assert res["added"] and "job" not in res and res["queued"] == 30 and res["listed"] == 35
    assert calls == []  # no TikTok listing
    row = client.get("/api/watched").json()[0]
    assert row["last_discover_at"] and row["waiting"] == 30
    # Not enough listed: the usual background listing.
    res = client.post("/api/watched", json={"channel": "@new", "backlog_n": 5}).json()
    assert _wait(client, res["job"]["id"])["status"] == "done" and calls == [5]


def test_enqueue_chosen_videos(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch, n=2)
    assert client.post("/api/queues/enqueue", json={"ids": ["v0", "v1", "v0"]}).json() == {"queued": 2}
    assert _stage(client, "v0", "transcribe") == "queued"
    assert client.post("/api/queues/enqueue", json={"ids": ["v0"]}).json() == {"queued": 0}
    assert client.post("/api/queues/enqueue", json={"ids": ["nope"]}).status_code == 404


def test_overview_notices_come_from_their_owners(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from tiktokpars.distill import burn, pipeline, queue
    from tiktokpars.distill import settings as cfg

    client = _feed_client(tmp_path, monkeypatch)
    sessions = client.app.state.store.sessions
    assert client.get("/api/overview").json()["notices"] == []
    now = datetime.now(UTC)
    cfg.set_time(sessions, pipeline.LANE_PAUSED_UNTIL + "opus", now + timedelta(minutes=10))
    cfg.put_raw(sessions, pipeline.LANE_PAUSE_ERROR + "opus", "You've hit your session limit (429)")
    item = queue.enqueue(sessions, "v1", "dig")
    queue.claim(sessions, "dig")
    queue.defer(sessions, item, now + timedelta(hours=3), pipeline.DAILY_LIMIT_REASON)
    burn.start(sessions)
    burn.stop(sessions, "limit")
    texts = [n["text"] for n in client.get("/api/overview").json()["notices"]]
    assert any("«opus»" in x and "лимит подписки" in x for x in texts)
    assert any("Дневной лимит «dig»" in x and "1 ждут" in x for x in texts)
    assert any("модель упёрлась в лимит" in x for x in texts)



def test_lane_pause_names_the_backend_that_refused():
    from tiktokpars.web.app import _lane_why
    assert _lane_why("vibe 5-hour token window used: 251,890 of 208,333 (rate limit)") \
        == "свой бюджет токенов Vibe (настройка vibe_tokens_month)"
    assert _lane_why("vibe API error: 429 rate limit") == "лимит Mistral Vibe"
    assert _lane_why("You've hit your session limit (429)") == "лимит подписки Claude"


def test_overview_shows_vibe_tokens_without_a_budget(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch)
    client.app.state.store.settings.llm_backend = "vibe"
    vb = client.get("/api/overview").json()["vibe_budget"]
    assert vb == {"month_used": 0, "month_budget": 0, "window_used": 0, "window_budget": 0}
