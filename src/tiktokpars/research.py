"""Research dossiers: a channel, or a topic across TikTok / YouTube.

Collects the videos, computes the numbers that matter (posting rhythm, typical
views, engagement rate, what outperforms, hashtags) and attaches transcripts of
the top videos. The output is a markdown dossier meant to be read and
synthesised by an assistant (the ``video-research`` skill), not a final report.
"""

from __future__ import annotations

import logging
import statistics
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .config import Settings
from .media import get_transcript
from .records import VideoRecord
from .search import enrich_urls, search_tiktok, search_youtube, since_days
from .service import Store, collect_channel, list_videos, transcribe
from .targets import Channel

log = logging.getLogger("tiktokpars.research")

# Research transcribes several videos per dossier; a long talk without
# subtitles would take minutes of whisper each, so those are skipped.
MAX_WHISPER_SECONDS = 20 * 60


@dataclass
class Dossier:
    title: str
    videos: list[VideoRecord]
    transcripts: dict[str, str] = field(default_factory=dict)  # video_id -> text
    notes: list[str] = field(default_factory=list)
    followers: int | None = None


def engagement_rate(v: VideoRecord) -> float | None:
    """(likes + comments + shares) / views — the usual short-video quality metric."""
    if not v.views or v.likes is None:
        return None
    return ((v.likes or 0) + (v.comments or 0) + (v.shares or 0)) / v.views


def _fmt(n: float | None) -> str:
    if n is None:
        return "–"
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e4:
        return f"{n / 1e3:.0f}K"
    return f"{n:,.0f}".replace(",", " ")


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{x * 100:.1f}%"


def _caption(v: VideoRecord, width: int = 90) -> str:
    text = (v.title or v.description or "").replace("\n", " ").replace("|", "/").strip()
    return text[:width] + ("…" if len(text) > width else "")


def stats_section(videos: list[VideoRecord], followers: int | None) -> list[str]:
    out = ["## Numbers", ""]
    views = [v.views for v in videos if v.views is not None]
    rates = [r for v in videos if (r := engagement_rate(v)) is not None]
    dated = sorted((v.posted_at for v in videos if v.posted_at), reverse=True)
    out.append(f"- Videos analysed: {len(videos)}")
    if followers:
        out.append(f"- Followers: {_fmt(followers)}")
    if views:
        out.append(f"- Views: median {_fmt(statistics.median(views))}, mean {_fmt(statistics.mean(views))}, "
                   f"max {_fmt(max(views))}, min {_fmt(min(views))}")
        if followers:
            out.append(f"- Median views / followers: {_pct(statistics.median(views) / followers)}")
    if rates:
        out.append(f"- Engagement rate (likes+comments+shares / views): median {_pct(statistics.median(rates))}")
    if len(dated) >= 2:
        span_days = max((dated[0] - dated[-1]).days, 1)
        out.append(f"- Period: {dated[-1].date()} … {dated[0].date()} "
                   f"({len(dated)} dated videos, ≈{len(dated) / span_days * 7:.1f} per week)")
        weekdays = Counter(d.strftime("%a") for d in dated)
        hours = Counter(d.hour for d in dated)
        out.append(f"- Most common posting weekdays: {', '.join(f'{d} {n}' for d, n in weekdays.most_common(3))}; "
                   f"hours (UTC): {', '.join(f'{h}:00 ({n})' for h, n in hours.most_common(3))}")
    durations = [v.duration for v in videos if v.duration]
    if durations:
        out.append(f"- Duration: median {statistics.median(durations):.0f}s")
    tags = Counter(t for v in videos for t in v.hashtags)
    if tags:
        out.append("- Top hashtags: " + ", ".join(f"#{t} ({n})" for t, n in tags.most_common(12)))
    if views and len(views) >= 4:
        median = statistics.median(views)
        hits = [v for v in videos if v.views and v.views >= 3 * median]
        out.append(f"- Outliers (≥3× median views): {len(hits)}")
    return out + [""]


def table(videos: list[VideoRecord], heading: str) -> list[str]:
    out = [f"## {heading}", "", "| # | date | views | likes | comm | ER | len | author | caption |",
           "|---|---|---|---|---|---|---|---|---|"]
    for i, v in enumerate(videos, 1):
        date = v.posted_at.date().isoformat() if v.posted_at else "–"
        out.append(
            f"| {i} | {date} | {_fmt(v.views)} | {_fmt(v.likes)} | {_fmt(v.comments)} | "
            f"{_pct(engagement_rate(v))} | {v.duration or '–'}s | @{v.username} | "
            f"[{_caption(v)}]({v.url}) |"
        )
    return out + [""]


def render(d: Dossier) -> str:
    by_views = sorted(d.videos, key=lambda v: v.views or 0, reverse=True)
    rated = [v for v in d.videos if engagement_rate(v) is not None and (v.views or 0) >= 1000]
    by_er = sorted(rated, key=lambda v: engagement_rate(v) or 0, reverse=True)
    out = [f"# {d.title}", "", f"_Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by tiktokpars._", ""]
    out += [f"> {n}" for n in d.notes] + ([""] if d.notes else [])
    out += stats_section(d.videos, d.followers)
    out += table(by_views[:15], "Top by views")
    if by_er:
        out += table(by_er[:10], "Top by engagement rate (≥1K views)")
    if d.transcripts:
        out += ["## Transcripts of top videos", ""]
        by_id = {v.video_id: v for v in d.videos}
        for vid, text in d.transcripts.items():
            v = by_id.get(vid)
            label = _caption(v, 70) if v else vid
            views = _fmt(v.views) if v else "?"
            out += [f"### [{label}]({v.url if v else ''}) — {views} views", "",
                    text.strip() or "_(no speech: music/visual only)_", ""]
    out += ["## All videos (chronological)", ""]
    for v in sorted(d.videos, key=lambda v: v.posted_at or datetime.min.replace(tzinfo=UTC), reverse=True):
        date = v.posted_at.date().isoformat() if v.posted_at else "????-??-??"
        out.append(f"- {date} · {_fmt(v.views)} views · ER {_pct(engagement_rate(v))} · "
                   f"[{_caption(v, 120)}]({v.url})")
    return "\n".join(out) + "\n"


def _transcribe_top(
    videos: list[VideoRecord], n: int, fn, label: str
) -> dict[str, str]:
    texts: dict[str, str] = {}
    for v in sorted(videos, key=lambda v: v.views or 0, reverse=True)[:n]:
        try:
            texts[v.video_id] = fn(v.url).text
        except Exception as exc:  # noqa: BLE001 - one failed transcript must not sink the dossier
            log.warning("%s: transcript failed for %s: %s", label, v.url, exc)
    return texts


def research_channel(
    store: Store, channel: Channel, *, limit: int = 30, transcribe_top: int = 5,
) -> Dossier:
    """Collect a channel (stored in the DB, visible in the web UI) and build a dossier."""
    results = collect_channel(store, channel, limit=limit, backends=["ytdlp"])
    errors = [r.error for r in results if r.error]
    if errors and not any(r.videos for r in results):
        raise RuntimeError("; ".join(e for e in errors if e))
    rows = list_videos(store, channel.platform, channel.handle)
    ids = set(results[0].video_ids)
    videos = [_row_to_record(v) for v in rows if v.video_id in ids]
    if channel.platform == "youtube":
        # The fast listing has no dates/likes; fill them in for the analysed videos.
        videos = enrich_urls(store.settings, [v.url for v in videos]) or videos
    dossier = Dossier(
        title=f"Channel research: {channel.label}",
        videos=videos,
        followers=results[0].followers,
    )
    dossier.transcripts = _transcribe_top(
        videos, transcribe_top,
        lambda url: transcribe(store, url, max_whisper_seconds=MAX_WHISPER_SECONDS), channel.label
    )
    if channel.platform == "tiktok" and results[0].followers is None:
        dossier.notes.append("Follower count unavailable via yt-dlp for TikTok (needs TT_MS_TOKEN).")
    return dossier


def _row_to_record(v) -> VideoRecord:
    return VideoRecord(
        video_id=v.video_id, username=v.username, source="db", url=v.url, platform=v.platform,
        title=v.title, description=v.description, posted_at=v.posted_at, duration=v.duration,
        views=v.views, likes=v.likes, comments=v.comments, shares=v.shares, saves=v.saves,
        hashtags=[t for t in (v.hashtags or "").split(",") if t],
    )


def research_topic(
    settings: Settings,
    query: str,
    *,
    platforms: Iterable[str] = ("youtube",),
    urls: Iterable[str] = (),
    hashtags: Iterable[str] = (),
    limit: int = 20,
    days: int | None = 30,
    transcribe_top: int = 5,
) -> Dossier:
    """Topic dossier. Nothing is stored in the DB (only transcript/cache files)."""
    videos: dict[str, VideoRecord] = {}
    notes: list[str] = []
    platforms = list(platforms)
    if "youtube" in platforms:
        for v in search_youtube(settings, query, limit=limit, days=days):
            videos.setdefault(v.video_id, v)
    if "tiktok" in platforms:
        try:
            for v in search_tiktok(settings, query, hashtags=hashtags, limit=limit, days=days):
                videos.setdefault(v.video_id, v)
        except Exception as exc:  # noqa: BLE001 - fall back to the supplied URLs
            notes.append(f"TikTok native search unavailable: {exc}")
    url_list = list(urls)
    if url_list:
        since = since_days(days)
        for v in enrich_urls(settings, url_list):
            if since is None or v.posted_at is None or v.posted_at >= since:
                videos.setdefault(v.video_id, v)
            else:
                notes.append(f"Skipped (older than {days} days): {v.url}")

    found = list(videos.values())
    window = f"last {days} days" if days else "any time"
    dossier = Dossier(title=f"Topic research: “{query}” ({', '.join(platforms)}; {window})",
                      videos=found, notes=notes)
    dossier.transcripts = _transcribe_top(
        found, transcribe_top, lambda url: get_transcript(settings, url), query
    )
    return dossier


def save(settings: Settings, dossier: Dossier, slug: str) -> Path:
    path = Path(settings.reports_dir) / f"research-{slug}-{datetime.now(UTC):%Y%m%d-%H%M}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(dossier), encoding="utf-8")
    return path
