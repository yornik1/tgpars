from sqlalchemy import func, select

from tiktokpars.backends.tiktokapi_backend import load_tiktok_cookies, playwright_proxy
from tiktokpars.db.models import AccountSnapshot, Video, VideoSnapshot
from tiktokpars.db.session import create_db_engine, init_db, make_session_factory
from tiktokpars.records import AccountRecord, VideoRecord
from tiktokpars.storage import get_account, upsert_account, upsert_video


def _session():
    engine = create_db_engine("sqlite://")
    init_db(engine)
    return make_session_factory(engine)()


def _video(source, **kw):
    base = {"video_id": "1", "username": "u", "source": source, "url": "https://x/1",
                "description": "first caption"}
    return VideoRecord(**{**base, **kw})


def test_upsert_video_keeps_original_and_appends_snapshots():
    s = _session()
    _, new = upsert_video(s, _video("ytdlp", views=10, likes=1))
    assert new
    _, new = upsert_video(s, _video("tiktokapi", views=12, description="edited caption"))
    assert not new
    s.commit()

    video = s.get(Video, "1")
    assert video.original_description == "first caption"
    assert video.description == "edited caption"
    assert video.views == 12
    assert video.likes == 1  # tiktokapi sent no likes: not blanked out
    sources = s.scalars(select(VideoSnapshot.source).order_by(VideoSnapshot.id)).all()
    assert sources == ["ytdlp", "tiktokapi"]


def test_ytdlp_account_does_not_blank_tiktokapi_stats():
    s = _session()
    upsert_account(s, AccountRecord(username="u", source="tiktokapi", followers=100))
    upsert_account(s, AccountRecord(username="u", source="ytdlp", nickname="U"))
    s.commit()
    acc = get_account(s, "tiktok", "u")
    assert acc.followers == 100 and acc.nickname == "U"
    # yt-dlp carried no stats, so it adds no stats snapshot.
    assert s.scalar(select(func.count()).select_from(AccountSnapshot)) == 1


def test_playwright_proxy():
    assert playwright_proxy("http://a:b@h:8080") == {
        "server": "http://h:8080", "username": "a", "password": "b"}
    assert playwright_proxy("socks5://h:1080") == {"server": "socks5://h:1080"}


def test_load_tiktok_cookies(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".tiktok.com\tTRUE\t/\tTRUE\t2000000000\tmsToken\tabc\n"
        ".example.com\tTRUE\t/\tTRUE\t2000000000\tother\tzzz\n"
    )
    assert load_tiktok_cookies(str(path)) == {"msToken": "abc"}


def test_same_handle_on_two_platforms_is_two_accounts():
    s = _session()
    upsert_account(s, AccountRecord(username="u", source="ytdlp", platform="tiktok", followers=1))
    upsert_account(s, AccountRecord(username="u", source="ytdlp", platform="youtube", followers=2))
    s.commit()
    assert get_account(s, "tiktok", "u").followers == 1
    assert get_account(s, "youtube", "u").followers == 2
