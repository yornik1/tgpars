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
