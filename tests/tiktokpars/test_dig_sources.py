from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from tests.tiktokpars.test_pipeline import (  # noqa: F401 - env is a fixture
    FakeEmbedder,
    _add_video,
    _analysis,
    _items,
    env,
)
from tiktokpars import authors, service, tgchannel
from tiktokpars.db.models import Analysis, AuthorChannel, LLMCall, TgPost, Video
from tiktokpars.distill import dig_sources, pipeline, queue

NOW = datetime(2026, 11, 17, 12, tzinfo=UTC)


def _tg_page(channel, posts):
    """A minimal t.me/s/ page: (msg_id, iso date, html text, [links])."""
    blocks = []
    for mid, when, text, links in posts:
        hrefs = "".join(f' <a href="{u}">{u}</a>' for u in links)
        blocks.append(
            f'<div class="tgme_widget_message_wrap js-widget_message_wrap">'
            f'<div class="tgme_widget_message" data-post="{channel}/{mid}">'
            f'<div class="tgme_widget_message_text js-message_text" dir="auto">{text}{hrefs}</div>'
            f'<span class="tgme_widget_message_views">1.2K</span>'
            f'<a class="tgme_widget_message_date" href="#"><time datetime="{when}" class="time">x</time></a>'
            f'</div></div>')
    return ('<html><meta property="og:title" content="Канал">'
            '<div class="tgme_channel_info_description">описание</div>' + "".join(blocks) + "</html>")


# --- tgchannel -----------------------------------------------------------------------


def test_parse_page_reads_text_links_dates():
    page = _tg_page("chan", [(395, "2026-11-17T10:00:00+00:00", "🔥 103 нейросети<br>каталог &amp; модели",
                              ["https://catalog.example/", "https://t.me/chan/1"])])
    [post] = tgchannel.parse_page(page, "chan")
    assert post.msg_id == 395 and post.posted_at == datetime(2026, 11, 17, 10, tzinfo=UTC)
    assert post.text.startswith("🔥 103 нейросети\nкаталог & модели")
    assert post.links == ["https://catalog.example/"]  # links back to Telegram are dropped
    assert post.url == "https://t.me/chan/395" and post.views == "1.2K"
    assert tgchannel.channel_info(page) == {"title": "Канал", "description": "описание"}


def test_fetch_posts_pages_back_until_since():
    pages = {
        "https://t.me/s/chan": _tg_page("chan", [(9, "2026-11-17T00:00:00+00:00", "a", []),
                                                 (10, "2026-11-18T00:00:00+00:00", "b", [])]),
        "https://t.me/s/chan?before=9": _tg_page("chan", [(7, "2026-11-10T00:00:00+00:00", "c", []),
                                                          (8, "2026-11-12T00:00:00+00:00", "d", [])]),
    }
    asked = []

    def fetch(url):
        asked.append(url)
        return pages.get(url, "<html></html>")

    posts = tgchannel.fetch_posts("chan", since=datetime(2026, 11, 11, tzinfo=UTC), fetch=fetch)
    assert [p.msg_id for p in posts] == [10, 9, 8, 7]
    assert asked == ["https://t.me/s/chan", "https://t.me/s/chan?before=9"]  # stopped past since


def test_posts_around_caches(env):  # noqa: F811
    calls = []

    def fetch(url):
        calls.append(url)
        return _tg_page("chan", [(1, "2026-11-14T00:00:00+00:00", "старый", []),
                                 (2, "2026-11-17T09:00:00+00:00", "тот самый", []),
                                 (3, "2026-11-30T00:00:00+00:00", "поздний", [])])

    got = tgchannel.posts_around(env.store.sessions, "chan", NOW, fetch=fetch)
    assert [p.msg_id for p in got] == [2]  # inside [-2 d, +5 d], nearest first
    again = tgchannel.posts_around(env.store.sessions, "chan", NOW, fetch=fetch)
    assert [p.msg_id for p in again] == [2] and len(calls) == 1  # from the cache
    with env.store.sessions() as session:
        assert len(list(session.scalars(select(TgPost)))) == 3


def test_is_open_channel_rejects_bots_and_empty_pages():
    assert not tgchannel.is_open_channel("magerdev_bot", fetch=lambda u: "")
    assert not tgchannel.is_open_channel("someone", fetch=lambda u: "<html>no posts</html>")
    page = _tg_page("chan", [(1, "2026-11-14T00:00:00+00:00", "x", [])])
    assert tgchannel.is_open_channel("chan", fetch=lambda u: page)


# --- authors -------------------------------------------------------------------------


def test_tg_names_skip_bots_and_invites():
    text = ("t.me/magerdev1 https://t.me/magerdev_bot t.me/+vXhyinMFl t.me/joinchat/abc "
            "https%3A%2F%2Ft.me%2Fencoded_ch telegram.me/s/other_ch")
    assert authors.tg_names(text) == ["magerdev1", "encoded_ch", "other_ch"]


def _tiktok_profile(bio, link):
    return ('<script>{"user":{"signature":' + json.dumps(bio) + ',"bioLink":{"link":'
            + json.dumps(link) + ',"risk":3}}}</script>')


def test_telegram_from_bio_link_directly(env):  # noqa: F811
    pages = {"https://www.tiktok.com/@itmaxxer": _tiktok_profile("про ии", "https://t.me/itmaxxer")}
    tg = authors.telegram_for(env.store.sessions, "tiktok", "itmaxxer", fetch=pages.get,
                              check=lambda name, fetch: name == "itmaxxer")
    assert tg == "itmaxxer"
    with env.store.sessions() as session:
        row = session.scalar(select(AuthorChannel).where(AuthorChannel.platform == "telegram"))
    assert (row.username, row.source) == ("itmaxxer", "bio")


def test_telegram_one_hop_into_link_hub_and_cached_none(env):  # noqa: F811
    pages = {
        "https://www.tiktok.com/@magerdev1": _tiktok_profile("мой телеграм по ссылке", "https://hub.example/"),
        "https://hub.example/": '<a href="https://t.me/magerdev_bot">бот</a><a href="https://t.me/magerdev1">канал</a>',
        "https://www.tiktok.com/@nobody": _tiktok_profile("no links", "https://site.example/"),
        "https://site.example/": "<html>nothing</html>",
    }
    asked = []

    def fetch(url):
        asked.append(url)
        return pages[url]

    check = lambda name, fetch: name == "magerdev1"
    assert authors.telegram_for(env.store.sessions, "tiktok", "magerdev1", fetch=fetch, check=check) == "magerdev1"
    assert authors.telegram_for(env.store.sessions, "tiktok", "nobody", fetch=fetch, check=check) is None
    n = len(asked)
    assert authors.telegram_for(env.store.sessions, "tiktok", "nobody", fetch=fetch, check=check) is None
    assert len(asked) == n  # «no channel» is remembered, not fetched again
    authors.link(env.store.sessions, "tiktok", "nobody", "hand_set")  # set by hand wins
    assert authors.telegram_for(env.store.sessions, "tiktok", "nobody", fetch=fetch, check=check) == "hand_set"


# --- dig sources ---------------------------------------------------------------------


def _patch_tg(monkeypatch, tg="chan", posts=None):
    monkeypatch.setattr(authors, "telegram_for", lambda sessions, platform, username, **kw: tg)
    monkeypatch.setattr(tgchannel, "posts_around", lambda sessions, name, when, **kw: posts or [])


def _post(mid, text, links=()):
    return tgchannel.Post("chan", mid, NOW, text, list(links))


PLAN = {"worth": True, "look_for": "каталог", "query_en": "model catalog", "sources": ["author_tg", "frames"]}


def test_gather_nothing_without_plan(env):  # noqa: F811
    _add_video(env.store, "v1")
    ev = dig_sources.gather(env.store, "v1", {"headline": "h", "dig_plan": {"worth": False}})
    assert ev.refs == [] and ev.tried == []


def test_gather_finds_post_in_authors_telegram_and_stops(env, monkeypatch):  # noqa: F811
    _add_video(env.store, "v1", posted_at=NOW)
    _patch_tg(monkeypatch, posts=[_post(394, "другое"), _post(395, "103 нейросети [[post:395]]",
                                                              ["https://catalog.example/"])])
    monkeypatch.setattr(dig_sources, "from_frames", lambda *a, **k: pytest.fail("frames after a find"))
    ev = dig_sources.gather(env.store, "v1", {"headline": "каталог", "dig_plan": dict(PLAN)})
    assert ev.confirmed and ev.tried == ["author_tg"] and ev.telegram == "chan"
    assert ev.refs == [{"title": "каталог", "url": "https://catalog.example/", "source": "tg",
                        "where": "https://t.me/chan/395"}]
    with env.store.sessions() as session:
        assert [c.stage for c in session.scalars(select(LLMCall))] == ["dig_match"]


def test_gather_falls_back_to_frames_and_deletes_the_mp4(env, monkeypatch, tmp_path):  # noqa: F811
    _add_video(env.store, "v1", posted_at=NOW)
    _patch_tg(monkeypatch, tg=None)
    mp4 = tmp_path / "v1.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=320x240:d=7",
                    "-pix_fmt", "yuv420p", str(mp4)], check=True)

    def download(store_, vid):
        with store_.sessions() as session:
            session.get(Video, vid).media_path = str(mp4)
            session.commit()
        return str(mp4)

    monkeypatch.setattr(service, "download", download)
    ev = dig_sources.gather(env.store, "v1", {"headline": "h", "dig_plan": dict(PLAN)})
    assert ev.tried == ["frames"] and ev.confirmed
    assert [(r["title"], r["url"], r["where"]) for r in ev.refs] == [
        ("catalog-site.dev", "https://catalog-site.dev", "кадр 0:03"),
        ("owner/repo", "https://github.com/owner/repo", "кадр 0:00")]
    assert "нет открытого Telegram" in ev.notes[0]
    assert not mp4.exists()  # downloaded only for the frames
    with env.store.sessions() as session:
        assert session.get(Video, "v1").media_path is None
        call = [c.stage for c in session.scalars(select(LLMCall))]
    assert call == ["dig_frames"]
    argv = json.loads(max(env.dump.glob("call-*.json")).read_text())["argv"]
    assert argv[argv.index("--model") + 1] == "haiku" and "--restricted" in argv


def test_github_candidates_do_not_count_as_found(env):  # noqa: F811
    ev = dig_sources.Evidence()
    raw = json.dumps({"items": [{"full_name": "a/b", "stargazers_count": 5, "description": "d",
                                 "html_url": "https://github.com/a/b"}]})
    dig_sources.from_github({"query_en": "x y"}, ev, fetch=lambda url: raw)
    assert ev.refs[0]["source"] == "github" and not ev.confirmed


def test_frame_spacing_for_long_videos():
    assert dig_sources.frame_times(70) == 3.0
    assert dig_sources.frame_times(600) == pytest.approx(15.0)


# --- pipeline ------------------------------------------------------------------------


def test_interesting_topic_with_hidden_link_is_dug_despite_low_score(env):  # noqa: F811
    store = env.store
    _add_video(store, "hid", transcript="каталог в тг [[score:4]] [[interest:8]] [[dig:author_tg]]")
    _add_video(store, "dull", transcript="банально [[score:4]] [[interest:8]]")
    _add_video(store, "offtopic", transcript="не про него [[score:4]] [[interest:3]] [[dig:author_tg]]")
    for vid in ("hid", "dull", "offtopic"):
        queue.enqueue(store.sessions, vid, "distill")
    pipe = pipeline.Pipeline(store, embedder=FakeEmbedder())
    pipe.handlers = {k: v for k, v in pipe.handlers.items() if k != "dig"}
    for _ in range(3):
        pipe.run_pass()
    items = _items(store)
    assert ("hid", "dig") in items
    assert ("dull", "dig") not in items and ("offtopic", "dig") not in items


def test_dig_with_confirmed_find_runs_on_sonnet_and_keeps_refs(env, monkeypatch):  # noqa: F811
    store = env.store
    _add_video(store, "v1", posted_at=NOW)
    with store.sessions() as session:
        session.add(Analysis(video_id="v1", kind="distill", model="sonnet", useful=True, score=4,
                             headline="каталог", category="ai_tools",
                             json=json.dumps({"headline": "каталог", "dig_plan": dict(PLAN)})))
        session.commit()
    _patch_tg(monkeypatch, posts=[_post(395, "каталог [[post:395]]", ["https://catalog.example/"])])
    queue.enqueue(store.sessions, "v1", "dig")
    pipeline.run_once(store, stages=("dig",))

    report = _analysis(store, "v1", "dig")
    data = json.loads(report.json)
    assert [r["source"] for r in data["refs"]] == ["tg", "web"]
    assert data["dig_sources"]["telegram"] == "chan"
    with store.sessions() as session:
        calls = [(c.stage, c.model) for c in session.scalars(select(LLMCall))]
    assert calls == [("dig_match", "haiku"), ("dig", "sonnet")]
    assert report.model == "sonnet"
    prompt = json.loads(max(env.dump.glob("call-*.json")).read_text())["stdin"]
    assert "## Найдено раскопкой" in prompt and "https://catalog.example/" in prompt


def test_dig_without_find_stays_on_opus(env, monkeypatch):  # noqa: F811
    store = env.store
    _add_video(store, "v2", posted_at=NOW)
    with store.sessions() as session:
        session.add(Analysis(video_id="v2", kind="distill", model="sonnet", useful=True, score=8,
                             headline="h", category="ai_tools", json=json.dumps({"headline": "h"})))
        session.commit()
    queue.enqueue(store.sessions, "v2", "dig")
    pipeline.run_once(store, stages=("dig",))
    with store.sessions() as session:
        assert [(c.stage, c.model) for c in session.scalars(select(LLMCall))] == [("dig", "opus")]


def test_frames_are_skipped_on_vibe(env, monkeypatch):  # noqa: F811
    env.store.settings.llm_backend = "vibe"
    monkeypatch.setattr(service, "download", lambda *a, **k: pytest.fail("no download on Vibe"))
    ev = dig_sources.Evidence()
    dig_sources.from_frames(env.store, {"duration": 60}, {}, ev, video_id="v")
    assert ev.tried == [] and "Vibe" in ev.notes[0]
