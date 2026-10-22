import pytest

from tiktokpars.targets import Channel, parse_channel, parse_video


@pytest.mark.parametrize(
    ("raw", "platform", "expected"),
    [
        ("@KhabY.lame", None, Channel("tiktok", "khaby.lame")),
        ("https://www.tiktok.com/@khaby.lame?lang=en", None, Channel("tiktok", "khaby.lame")),
        ("https://www.youtube.com/@Veritasium/videos", None, Channel("youtube", "veritasium")),
        ("yt:@Veritasium", None, Channel("youtube", "veritasium")),
        ("tt:someone", None, Channel("tiktok", "someone")),
        ("@veritasium", "youtube", Channel("youtube", "veritasium")),
        ("https://www.youtube.com/channel/UCHnyfMqiRRG1u-2MsSQLbXA", None,
         Channel("youtube", "UCHnyfMqiRRG1u-2MsSQLbXA")),
    ],
)
def test_parse_channel(raw, platform, expected):
    assert parse_channel(raw, platform) == expected


def test_channel_urls():
    assert Channel("youtube", "veritasium").videos_url == "https://www.youtube.com/@veritasium/videos"
    assert Channel("youtube", "UCHnyfMqiRRG1u-2MsSQLbXA").url.endswith("/channel/UCHnyfMqiRRG1u-2MsSQLbXA")
    assert Channel("tiktok", "x").videos_url == "https://www.tiktok.com/@x"


@pytest.mark.parametrize("raw", ["https://www.youtube.com/watch?v=ONAuUyml0yI", "", "not a handle!"])
def test_parse_channel_rejects(raw):
    with pytest.raises(ValueError):
        parse_channel(raw)


@pytest.mark.parametrize(
    ("raw", "platform", "video_id"),
    [
        ("https://www.tiktok.com/@khaby.lame/video/7697307919943060767?is_from_webapp=1",
         "tiktok", "7697307919943060767"),
        ("https://www.youtube.com/watch?v=ONAuUyml0yI&t=10s", "youtube", "ONAuUyml0yI"),
        ("https://youtu.be/ONAuUyml0yI", "youtube", "ONAuUyml0yI"),
        ("https://www.youtube.com/shorts/ONAuUyml0yI", "youtube", "ONAuUyml0yI"),
    ],
)
def test_parse_video(raw, platform, video_id):
    ref = parse_video(raw)
    assert (ref.platform, ref.video_id) == (platform, video_id)


def test_parse_video_none_for_channel():
    assert parse_video("https://www.tiktok.com/@khaby.lame") is None
