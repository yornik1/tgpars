from datetime import UTC, datetime, timedelta

import pytest

from tiktokpars import search
from tiktokpars.config import Settings
from tiktokpars.records import VideoRecord
from tiktokpars.research import Dossier, engagement_rate, render, research_topic


def _v(i, views, likes=None, days_ago=1, tags=(), duration=30):
    return VideoRecord(
        video_id=str(i), username="u", source="t", url=f"https://www.tiktok.com/@u/video/{i}",
        description=f"clip {i} | with pipe", views=views, likes=likes, comments=0, shares=0,
        posted_at=datetime.now(UTC) - timedelta(days=days_ago), hashtags=list(tags),
        duration=duration,
    )


def test_engagement_rate_needs_views_and_likes():
    assert engagement_rate(_v(1, 1000, likes=50)) == 0.05
    assert engagement_rate(_v(1, 0, likes=5)) is None
    assert engagement_rate(_v(1, 100)) is None


def test_render_dossier_sections():
    videos = [_v(i, views=1000 * (i + 1), likes=10 * (i + 1), days_ago=i, tags=["fyp"]) for i in range(5)]
    videos.append(_v(99, views=50_000, likes=5_000, days_ago=2))  # outlier
    d = Dossier(title="T", videos=videos, transcripts={"99": "[00:00] hook line"}, followers=10_000)
    md = render(d)
    assert md.startswith("# T")
    assert "Outliers (≥3× median views): 1" in md
    assert "#fyp (5)" in md
    assert "### [clip 99 / with pipe]" in md and "hook line" in md  # pipes escaped in tables
    assert md.index("## Top by views") < md.index("## Transcripts of top videos")
    top_row = md.split("## Top by views")[1].splitlines()[4]
    assert "50K" in top_row


def test_recent_keeps_undated():
    old, new = _v(1, 10, days_ago=60), _v(2, 10, days_ago=1)
    undated = _v(3, 10)
    undated.posted_at = None
    assert search._recent([old, new, undated], search.since_days(30)) == [new, undated]


def test_tiktok_search_without_session_explains(tmp_path):
    settings = Settings(TT_DATA_DIR=str(tmp_path), TT_MS_TOKEN="", TT_COOKIES_FILE="")
    with pytest.raises(RuntimeError, match="TT_MS_TOKEN"):
        search.search_tiktok(settings, "x")


def test_research_topic_merges_urls_and_filters_old(tmp_path, monkeypatch):
    settings = Settings(TT_DATA_DIR=str(tmp_path), TT_MS_TOKEN="", TT_COOKIES_FILE="")
    monkeypatch.setattr("tiktokpars.research.search_youtube", lambda *a, **k: [_v(1, 500)])
    monkeypatch.setattr(
        "tiktokpars.research.enrich_urls", lambda s, urls: [_v(2, 900), _v(3, 100, days_ago=90)])

    d = research_topic(settings, "q", platforms=["youtube", "tiktok"], urls=["a", "b"],
                       days=30, transcribe_top=0)

    assert sorted(v.video_id for v in d.videos) == ["1", "2"]
    assert any("TikTok native search unavailable" in n for n in d.notes)
    assert any("older than 30 days" in n for n in d.notes)
