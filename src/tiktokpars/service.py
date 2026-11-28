"""High-level operations shared by the CLIs, the web UI and the global skill.

Each function opens its own DB session, so callers (including web worker
threads) never share one.
"""

from __future__ import annotations

import logging
import mimetypes
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from .backends import fetch
from .backends.ytdlp_backend import ListingError
from .config import Settings
from .db.models import Analysis, Feedback, PipelineItem, Video, WatchedChannel, open_video
from .db.session import create_db_engine, init_db, make_session_factory
from .media import Transcript, download_video, get_transcript, video_info
from .records import AccountRecord, channel_of_ytdlp_video, video_from_ytdlp
from .storage import get_account, upsert_account, upsert_video
from .targets import Channel, parse_video

log = logging.getLogger("tiktokpars.service")

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "image/webp,image/jpeg,image/png,*/*;q=0.5",
    "Referer": "https://www.tiktok.com/",
}


class Store:
    """Engine + session factory for one database URL (created once per process)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine: Engine = create_db_engine(settings.database_url)
        init_db(self.engine)
        self.sessions: sessionmaker[Session] = make_session_factory(self.engine)


@dataclass
class CollectResult:
    channel: Channel
    backend: str
    videos: int = 0
    new: int = 0
    followers: int | None = None
    error: str | None = None
    video_ids: list[str] = field(default_factory=list)


def cache_thumbnail(settings: Settings, platform: str, video_id: str, url: str) -> str | None:
    """Save a cover image locally; TikTok's signed cover URLs die within hours."""
    import httpx

    folder = Path(settings.thumbs_dir) / platform
    for existing in folder.glob(f"{video_id}.*"):
        return str(existing)
    try:
        resp = httpx.get(url, headers=_BROWSER_HEADERS, timeout=15, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.debug("thumbnail %s failed: %s", video_id, exc)
        return None
    content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0]
    ext = mimetypes.guess_extension(content_type) or ".jpg"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{video_id}{ext}"
    path.write_bytes(resp.content)
    return str(path)


def collect_channel(
    store: Store,
    channel: Channel,
    *,
    limit: int,
    backends: list[str] | None = None,
    download: bool = False,
    thumbnails: bool = True,
    keep_raw: bool = True,
) -> list[CollectResult]:
    settings = store.settings
    if channel.platform != "tiktok":
        backends = ["ytdlp"]  # TikTok-Api is TikTok-only
    with store.sessions() as session:
        known = get_account(session, channel.platform, channel.handle)
        sec_uid = known.sec_uid if known else None
    results = []
    for backend in backends or settings.backends:
        result = CollectResult(channel, backend)
        try:
            account, videos = fetch(
                backend, settings, channel, limit=limit, download=download, sec_uid=sec_uid
            )
        except Exception as exc:  # noqa: BLE001 - one blocked backend must not stop the rest
            readable = isinstance(exc, ListingError)
            result.error = str(exc) if readable else f"{type(exc).__name__}: {exc}"
            log.error("%s %s failed: %s", backend, channel.label, exc)
            results.append(result)
            continue

        if thumbnails:
            with ThreadPoolExecutor(max_workers=8) as pool:
                paths = pool.map(
                    lambda v: v.thumbnail_url
                    and cache_thumbnail(settings, v.platform, v.video_id, v.thumbnail_url),
                    videos,
                )
                thumbs = dict(zip((v.video_id for v in videos), paths, strict=True))
        else:
            thumbs = {}

        with store.sessions() as session:
            upsert_account(session, account, keep_raw=keep_raw)
            for index, rec in enumerate(videos):
                video, is_new = upsert_video(session, rec, keep_raw=keep_raw)
                video.channel_index = index
                if thumbs.get(rec.video_id):
                    video.thumb_path = thumbs[rec.video_id]
                result.new += is_new
            session.commit()
        result.videos = len(videos)
        result.followers = account.followers
        result.video_ids = [v.video_id for v in videos]
        results.append(result)
        log.info("%s %s: %d videos (%d new)", backend, channel.label, result.videos, result.new)
    return results


def _store_single_video(store: Store, info: dict[str, Any]) -> Video | None:
    """Make sure a video fetched by URL is in the DB (with full metadata)."""
    channel = channel_of_ytdlp_video(info)
    if channel is None:
        return None
    from .backends.ytdlp_backend import slim

    rec = video_from_ytdlp(info, channel)
    rec.raw = slim(info)
    account = AccountRecord(
        username=channel.handle,
        source="ytdlp",
        platform=channel.platform,
        nickname=info.get("channel") or info.get("uploader"),
        followers=info.get("channel_follower_count"),
    )
    with store.sessions() as session:
        upsert_account(session, account, keep_raw=False)
        video, _ = upsert_video(session, rec)
        if rec.thumbnail_url and not video.thumb_path:
            video.thumb_path = cache_thumbnail(
                store.settings, rec.platform, rec.video_id, rec.thumbnail_url
            )
        session.commit()
        return video


def video_page_url(store: Store, video_id_or_url: str) -> str:
    """Accept a video URL or an id already in the DB."""
    if parse_video(video_id_or_url) or "://" in video_id_or_url:
        return video_id_or_url
    with store.sessions() as session:
        video = session.get(Video, video_id_or_url)
        if video is None:
            raise LookupError(f"video {video_id_or_url} is not in the database")
        return video.url


def transcribe(
    store: Store,
    video_id_or_url: str,
    *,
    langs: list[str] | None = None,
    force_whisper: bool = False,
    refresh: bool = False,
    keep_video: bool = False,
    max_whisper_seconds: int | None = None,
) -> Transcript:
    url = video_page_url(store, video_id_or_url)
    info = None
    ref = parse_video(url)
    with store.sessions() as session:
        known = ref is not None and session.get(Video, ref.video_id) is not None
    if not known:
        info = video_info(store.settings, url)
        _store_single_video(store, info)

    transcript = get_transcript(
        store.settings, url, langs=langs, force_whisper=force_whisper,
        refresh=refresh, keep_video=keep_video, info=info,
        max_whisper_seconds=max_whisper_seconds,
    )
    with store.sessions() as session:
        video = session.get(Video, transcript.video_id)
        if video is not None:
            video.transcript_path = transcript.txt_path
            video.transcript_source = transcript.source
            if transcript.video_path:
                video.media_path = transcript.video_path
            session.commit()
    return transcript


def download(store: Store, video_id_or_url: str) -> str:
    url = video_page_url(store, video_id_or_url)
    path = download_video(store.settings, url)
    ref = parse_video(url)
    with store.sessions() as session:
        video = session.get(Video, ref.video_id) if ref else None
        if video is None:
            stem = Path(path).stem
            video = session.get(Video, stem)
        if video is not None:
            video.media_path = path
            session.commit()
    return path


def list_videos(store: Store, platform: str | None = None, username: str | None = None):
    query = select(Video).where(open_video())
    if platform:
        query = query.where(Video.platform == platform)
    if username:
        query = query.where(Video.username == username)
    with store.sessions() as session:
        # Newest first. YouTube's fast listing has no dates, so its channel
        # order is the reliable one; TikTok lists pinned videos first, so its
        # dates are.
        if platform == "youtube":
            order = (Video.channel_index.asc().nulls_last(), Video.posted_at.desc())
        else:
            order = (Video.posted_at.desc().nulls_last(), Video.channel_index.asc())
        return list(session.scalars(query.order_by(*order)))


def _video_files(video: Video) -> list[Path]:
    files = [Path(p) for p in (video.media_path, video.thumb_path) if p]
    if video.transcript_path:
        base = Path(video.transcript_path)
        files += [base.with_suffix(ext) for ext in (".txt", ".srt", ".json")]
    return files


def _forget(store: Store, session: Session, video: Video) -> int:
    """Delete a video's rows and its local files (only inside the data dir).

    Its cards and feedback go too, but its queue rows stay as ``removed``:
    otherwise the next discover would see the video again and re-queue it.
    """
    root = Path(store.settings.data_dir).resolve()
    freed = 0
    for path in _video_files(video):
        try:
            if path.exists() and path.resolve().is_relative_to(root):
                freed += path.stat().st_size
                path.unlink()
        except OSError as exc:
            log.warning("could not delete %s: %s", path, exc)
    session.execute(delete(Analysis).where(Analysis.video_id == video.video_id))
    session.execute(delete(Feedback).where(Feedback.video_id == video.video_id))
    session.execute(
        update(PipelineItem)
        .where(PipelineItem.video_id == video.video_id)
        .values(status="removed", updated_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    session.delete(video)
    return freed


def delete_videos(store: Store, video_ids: list[str]) -> dict[str, int]:
    """Forget videos: DB rows, stats history, mp4, cover and transcript files."""
    deleted = freed = 0
    with store.sessions() as session:
        for video_id in video_ids:
            video = session.get(Video, video_id)
            if video is not None:
                freed += _forget(store, session, video)
                deleted += 1
        session.commit()
    return {"deleted": deleted, "freed_bytes": freed}


def delete_channel(store: Store, platform: str, username: str) -> dict[str, int]:
    """Forget a channel with all its videos and files (and take it out of the feed)."""
    freed = 0
    with store.sessions() as session:
        videos = session.scalars(
            select(Video).where(Video.platform == platform, Video.username == username)
        ).all()
        for video in videos:
            freed += _forget(store, session, video)
        account = get_account(session, platform, username)
        if account is not None:
            session.delete(account)
        session.execute(delete(WatchedChannel).where(
            WatchedChannel.platform == platform, WatchedChannel.username == username
        ))
        session.commit()
    return {"deleted": len(videos), "freed_bytes": freed, "channel": int(account is not None)}
