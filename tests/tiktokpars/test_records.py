from datetime import UTC, datetime

import pytest

from tiktokpars.config import parse_backends
from tiktokpars.records import (
    account_from_tiktokapi,
    account_from_ytdlp,
    hashtags_from_text,
    normalize_username,
    video_from_tiktokapi,
    video_from_ytdlp,
)
from tiktokpars.targets import Channel

YTDLP_ENTRY = {
    "id": "7698770783367171359",
    "uploader": "TikTok",
    "uploader_id": "107955",
    "channel": "TikTok",
    "channel_id": "MS4wLjABAAAAv7iS",
    "webpage_url": "https://www.tiktok.com/@tiktok/video/7698770783367171359",
    "description": "Nostalgia took over #FYP #Music #fyp",
    "timestamp": 1792509783,
    "duration": 105,
    "view_count": 138100,
    "like_count": 2450,
    "comment_count": 750,
    "repost_count": 169,
    "save_count": 183,
    "track": "original sound",
}

TIKTOKAPI_VIDEO = {
    "id": "7698770783367171359",
    "desc": "Nostalgia took over #fyp",
    "createTime": 1792509783,
    "author": {"uniqueId": "tiktok"},
    "stats": {"playCount": 138000, "diggCount": 2400, "commentCount": 750, "shareCount": 169,
              "collectCount": 183},
    "statsV2": {"playCount": "138100", "diggCount": "2450"},
    "video": {"duration": 105},
    "music": {"title": "original sound"},
    "textExtra": [{"hashtagName": "FYP"}, {"hashtagName": ""}],
    "challenges": [{"title": "fyp"}, {"title": "nostalgia"}],
}

TIKTOKAPI_USER = {
    "userInfo": {
        "user": {"id": "107955", "uniqueId": "tiktok", "secUid": "MS4w", "nickname": "TikTok",
                 "signature": "bio", "verified": True},
        "stats": {"followerCount": 90000000, "followingCount": 1, "heartCount": 400,
                  "videoCount": 1300},
    }
}


@pytest.mark.parametrize(
    "raw",
    ["@TikTok", "tiktok", "https://www.tiktok.com/@tiktok", "https://www.tiktok.com/@tiktok/video/1"],
)
def test_normalize_username(raw):
    assert normalize_username(raw) == "tiktok"


def test_hashtags_deduped_lowercased():
    assert hashtags_from_text("a #FYP b #Music #fyp") == ["fyp", "music"]


TT = Channel("tiktok", "tiktok")


def test_video_from_ytdlp():
    v = video_from_ytdlp(YTDLP_ENTRY, TT)
    assert v.username == "tiktok"
    assert v.views == 138100 and v.saves == 183 and v.shares == 169
    assert v.posted_at == datetime.fromtimestamp(1792509783, tz=UTC)
    assert v.hashtags == ["fyp", "music"]


def test_video_from_ytdlp_missing_counters_stay_none():
    v = video_from_ytdlp({"id": "1"}, Channel("tiktok", "someone"))
    assert v.views is None and v.likes is None
    assert v.url == "https://www.tiktok.com/@someone/video/1"


def test_video_from_tiktokapi_prefers_stats_v2_strings():
    v = video_from_tiktokapi(TIKTOKAPI_VIDEO, "fallback")
    assert v.views == 138100 and v.likes == 2450  # statsV2 wins over stats
    assert v.comments == 750 and v.saves == 183
    assert v.hashtags == ["fyp", "nostalgia"]
    assert v.duration == 105


def test_both_backends_agree_on_identity():
    a = video_from_ytdlp(YTDLP_ENTRY, TT)
    b = video_from_tiktokapi(TIKTOKAPI_VIDEO, "x")
    assert (a.video_id, a.username, a.posted_at) == (b.video_id, b.username, b.posted_at)


def test_account_from_tiktokapi():
    acc = account_from_tiktokapi("tiktok", TIKTOKAPI_USER)
    assert acc.followers == 90000000 and acc.total_likes == 400 and acc.video_count == 1300
    assert acc.verified is True and acc.sec_uid == "MS4w"


def test_account_from_ytdlp_has_no_totals():
    acc = account_from_ytdlp(TT, {"id": "MS4w", "entries": []}, YTDLP_ENTRY)
    assert acc.user_id == "107955" and acc.followers is None
    assert "entries" not in acc.raw


def test_parse_backends():
    assert parse_backends("") == ["ytdlp"]
    assert parse_backends("both") == ["ytdlp", "tiktokapi"]
    assert parse_backends("tiktokapi") == ["tiktokapi"]
    with pytest.raises(ValueError):
        parse_backends("instagram")


YT_FLAT = {
    "id": "NiCgcUTL9_Q", "title": "The Insane Engineering of Fiber Optics",
    "view_count": 11000000, "duration": 2072, "url": "https://www.youtube.com/watch?v=NiCgcUTL9_Q",
}


def test_youtube_flat_entry():
    v = video_from_ytdlp(YT_FLAT, Channel("youtube", "veritasium"))
    assert v.platform == "youtube" and v.title.startswith("The Insane")
    assert v.description is None and v.posted_at is None and v.likes is None
    assert v.url == "https://www.youtube.com/watch?v=NiCgcUTL9_Q"
    assert v.thumbnail_url == "https://i.ytimg.com/vi/NiCgcUTL9_Q/hqdefault.jpg"


def test_tiktok_title_becomes_description():
    v = video_from_ytdlp({"id": "1", "title": "caption #tag"}, TT)
    assert v.title is None and v.description == "caption #tag" and v.hashtags == ["tag"]


def test_youtube_account_from_channel_page():
    acc = account_from_ytdlp(
        Channel("youtube", "veritasium"),
        {"channel": "Veritasium", "channel_id": "UCHnyfMqiRRG1u-2MsSQLbXA",
         "channel_follower_count": 21400000, "entries": []},
        None,
    )
    assert acc.platform == "youtube" and acc.followers == 21400000 and acc.nickname == "Veritasium"
