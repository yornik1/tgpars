"""Channel listing (yt-dlp) and transcripts (tiktokpars)."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tiktokpars.config import load_settings
from tiktokpars.media import Cue, get_transcript, parse_subtitles

from .models import Channel, Video

_HANDLE_RE = re.compile(r"youtube\.com/(@[^/?#]+)")
_CHANNEL_ID_RE = re.compile(r"youtube\.com/channel/([^/?#]+)")


def _ytdlp_bin() -> str:
    local = Path(__file__).resolve().parents[2] / ".venv" / "bin" / "yt-dlp"
    return str(local) if local.exists() else "yt-dlp"


def channel_id_from_url(url: str, fallback: str | None = None) -> str:
    if m := _HANDLE_RE.search(url):
        return f"yt:{m.group(1)}"
    if m := _CHANNEL_ID_RE.search(url):
        return f"yt:{m.group(1)}"
    if fallback:
        return f"yt:{fallback}"
    raise ValueError(f"cannot tell the channel from {url!r}")


def list_channel(
    sessions: sessionmaker, url: str, limit: int = 15,
    progress: Callable[[str], None] | None = None,
) -> Channel:
    """List the newest ``limit`` videos of a channel tab (/videos, /streams, ...) and upsert them.

    The flat listing has no upload dates: they are fetched one video at a time afterwards
    (a failure for one video only leaves its date empty). ``progress`` gets "dates 4/10".
    """
    proc = subprocess.run(
        [_ytdlp_bin(), "--flat-playlist", "-J", "--playlist-end", str(limit), url],
        capture_output=True, text=True, timeout=180, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"yt-dlp failed for {url}: {proc.stderr.strip()[-400:]}")
    listing = json.loads(proc.stdout)
    channel_id = channel_id_from_url(url, listing.get("uploader_id") or listing.get("channel_id"))
    title = listing.get("uploader") or listing.get("channel") or listing.get("title")
    with sessions() as session:
        channel = session.get(Channel, channel_id)
        if channel is None:
            channel = Channel(id=channel_id, url=url, title=title)
            session.add(channel)
        else:
            channel.title = title or channel.title
        for position, entry in enumerate((listing.get("entries") or [])[:limit]):
            vid = entry.get("id")
            if not vid:
                continue
            video = session.get(Video, f"yt:{vid}")
            if video is None:
                video = Video(id=f"yt:{vid}", channel_id=channel_id, url="", title="")
                session.add(video)
            video.channel_id = channel_id
            video.url = entry.get("url") or f"https://www.youtube.com/watch?v={vid}"
            video.title = entry.get("title") or video.title
            video.duration = int(entry["duration"]) if entry.get("duration") else video.duration
            video.views = int(entry["view_count"]) if entry.get("view_count") else video.views
            video.position = position
            if entry.get("timestamp") and video.published_at is None:
                video.published_at = datetime.fromtimestamp(entry["timestamp"], tz=UTC)
        session.commit()
        session.refresh(channel)
        channel_snapshot = channel
    with sessions() as session:
        missing = list(session.execute(
            select(Video.id, Video.url).where(
                Video.channel_id == channel_id, Video.position < limit,
                Video.published_at.is_(None)).order_by(Video.position)))
    for done, (video_id, video_url) in enumerate(missing, 1):
        published = _upload_date(video_url)
        if published is not None:
            with sessions() as session:
                session.get(Video, video_id).published_at = published
                session.commit()
        if progress:
            progress(f"dates {done}/{len(missing)}")
    return channel_snapshot


def _upload_date(url: str) -> datetime | None:
    """Best effort: the flat listing carries no date, ask yt-dlp for this one video."""
    try:
        proc = subprocess.run(
            [_ytdlp_bin(), "--skip-download", "--print", "%(upload_date)s", url],
            capture_output=True, text=True, timeout=60, check=False,
        )
        last = (proc.stdout.strip().splitlines() or ["NA"])[-1].strip()
        return datetime.strptime(last, "%Y%m%d").replace(tzinfo=UTC)
    except (subprocess.SubprocessError, ValueError):
        return None


def ensure_transcript(sessions: sessionmaker, video: Video) -> list[Cue]:
    """Subtitles for the video (tiktokpars cache first), parsed into cues.

    Whisper is never used here: a video without subtitles raises.
    """
    settings = load_settings()
    transcript = get_transcript(settings, video.url, max_whisper_seconds=1)
    if not transcript.srt_path or not Path(transcript.srt_path).exists():
        raise RuntimeError(f"{video.id}: no subtitles")
    cues = parse_subtitles(Path(transcript.srt_path).read_text(encoding="utf-8"))
    if not cues:
        raise RuntimeError(f"{video.id}: transcript is empty")
    with sessions() as session:
        row = session.get(Video, video.id)
        if row is not None:
            row.transcript_path = transcript.srt_path
            if row.published_at is None:
                row.published_at = _upload_date(video.url)
            session.commit()
            video.published_at = row.published_at
    video.transcript_path = transcript.srt_path
    return cues
