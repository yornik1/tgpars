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
    assert "Видео-парсер" in client.get("/").text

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


def test_feed_today_respects_limit_setting(tmp_path, monkeypatch):
    client = _feed_client(tmp_path, monkeypatch, n=12)
    data = client.get("/api/feed").json()
    assert data["view"] == "today" and len(data["cards"]) == 10  # default today_limit
    assert data["categories"]["ai_tools"] == "AI-инструменты"
    assert client.put("/api/pipeline/settings", json={"today_limit": 3}).status_code == 200
    cards = client.get("/api/feed", params={"view": "today"}).json()["cards"]
    assert [c["video_id"] for c in cards] == ["v11", "v10", "v9"]  # best score first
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
    assert "old" not in [c["video_id"] for c in client.get("/api/feed").json()["cards"]]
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
    # 👎 replaces 👍 and takes the card out of «Сегодня»; undo brings it back.
    assert post("v0", "down").json()["card"]["feedback"] == ["down"]
    assert "v0" not in [c["video_id"] for c in client.get("/api/feed").json()["cards"]]
    undo = client.delete("/api/cards/v0/feedback/down").json()
    assert undo["undone"] is True and undo["card"]["feedback"] == []
    assert "v0" in [c["video_id"] for c in client.get("/api/feed").json()["cards"]]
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
    assert "v1" not in [c["video_id"] for c in client.get("/api/feed").json()["cards"]]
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

    data = client.get("/api/queues").json()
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
    assert res == {"platform": "tiktok", "username": "demo", "label": "tiktok:@demo", "added": True}
    assert client.post("/api/watched", json={"channel": "demo"}).json()["added"] is False
    client.post("/api/watched", json={"channel": "veritasium", "platform": "youtube", "backlog_n": 2})
    rows = client.get("/api/watched").json()
    assert [r["label"] for r in rows] == ["tiktok:@demo", "youtube:@veritasium"]
    assert rows[0]["cards"] == 3 and rows[0]["backlog_n"] == 5 and rows[1]["backlog_n"] == 2
    gone = client.request("DELETE", "/api/watched", json={"channel": "yt:@veritasium"}).json()
    assert gone["removed"] is True
    assert client.request("DELETE", "/api/watched", json={"channel": "yt:@veritasium"}).json()["removed"] is False
    assert [r["label"] for r in client.get("/api/watched").json()] == ["tiktok:@demo"]
    assert client.post("/api/watched", json={"channel": "not a handle!"}).status_code == 400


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
    card = client.get("/api/feed").json()["cards"][0]
    assert card["headline"] == evil and card["card"]["tools"][0]["url"] == "javascript:alert(1)"

    html = INDEX_HTML.read_text(encoding="utf-8")
    for used in ("esc(headline)", "esc(t)", "esc(dig.verdict)", "esc(c.username)", "esc(i.error)",
                 "esc(d.novelty)", "esc(w.label)"):
        assert used in html, used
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
    off = client.post("/api/burn/stop").json()
    assert off["active"] is False
    assert 'id="burn"' in client.get("/").text
