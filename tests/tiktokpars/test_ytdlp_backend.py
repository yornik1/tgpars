from typing import ClassVar

import pytest
import yt_dlp

from tiktokpars.backends import ytdlp_backend
from tiktokpars.config import Settings
from tiktokpars.targets import Channel

BOT_CHECK = ("ERROR: [tiktok:user] somecreator: Unable to extract secondary user ID. If you are able "
             "to get the channel_id from a video posted by this user, try …")


class FakeYDL:
    """Stands in for yt_dlp.YoutubeDL: plays back a script of listing results."""

    script: ClassVar[list] = []
    calls = 0

    def __init__(self, opts):
        self.logger = opts["logger"]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    urls: ClassVar[list] = []

    def extract_info(self, url, download=False):
        FakeYDL.calls += 1
        FakeYDL.urls.append(url)
        result = FakeYDL.script.pop(0)
        if result is None:
            self.logger.error(BOT_CHECK)
        return result


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(ytdlp_backend, "RETRY_DELAY_S", 0)
    FakeYDL.calls = 0
    FakeYDL.urls = []
    return FakeYDL


def test_retries_tiktok_bot_check_then_succeeds(fake, tmp_path):
    fake.script = [None, {"id": "x", "entries": [{"id": "1", "uploader": "somecreator"}]}]
    _, videos = ytdlp_backend.fetch_account(
        Settings(TT_DATA_DIR=str(tmp_path)), Channel("tiktok", "somecreator"), limit=3)
    assert fake.calls == 2 and [v.video_id for v in videos] == ["1"]


def test_gives_readable_reason_after_all_attempts(fake, tmp_path):
    fake.script = [None] * ytdlp_backend.LISTING_ATTEMPTS
    with pytest.raises(ytdlp_backend.ListingError) as err:
        ytdlp_backend.fetch_account(
            Settings(TT_DATA_DIR=str(tmp_path)), Channel("tiktok", "somecreator"), limit=3)
    msg = str(err.value)
    assert fake.calls == ytdlp_backend.LISTING_ATTEMPTS
    assert msg.startswith("tiktok:@somecreator: TikTok answered with its bot-check page")
    assert "secondary user ID" in msg and "RuntimeError" not in msg


def test_known_sec_uid_is_tried_first_then_profile_page(fake, tmp_path):
    n = ytdlp_backend.LISTING_ATTEMPTS
    fake.script = [None] * n + [{"id": "x", "entries": [{"id": "1", "uploader": "somecreator"}]}]
    _, videos = ytdlp_backend.fetch_account(
        Settings(TT_DATA_DIR=str(tmp_path)), Channel("tiktok", "somecreator"), limit=3,
        sec_uid="MS4wSEC")
    assert fake.urls[0] == "tiktokuser:MS4wSEC"
    assert fake.urls[n] == "https://www.tiktok.com/@somecreator"
    assert [v.video_id for v in videos] == ["1"]
