"""«Разведка»: find channels that are not in the feed yet and give each a cheap trial score.

Why: the feed's channels decide what the feed can ever show, and most of them turn
out weak (few cards reach 7/10). Scouting looks for better sources and measures them
the same way the feed measures cards, before a channel costs anything in the feed.

Two steps, both started by the person (web tab «Разведка» or ``tiktokpars-scout``):

``find``      one Sonnet call with WebSearch limited to tiktok.com: topics from the
              profile and the best cards' hashtags -> candidate handles (stored as
              ``scout_candidates``, status ``queued``). TikTok has no keyless search
              (see ``search.py``), the web search is the way around it.
``evaluate``  per candidate: list its latest videos (yt-dlp, no login), channel
              numbers (posts in 30 days, median views, engagement), then the text of
              up to ``SAMPLES`` fresh videos -> a card with the feed's own distill
              prompt (stage ``scout_card``) -> average score and how many reach 7.

Trial cards are ``Analysis`` rows of kind ``scout``: the feed, the dig stage and the
daily limits never see them. No Opus, no prototypes, nothing goes to Telegram.
"""

from __future__ import annotations

import json
import logging
import re
import statistics
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import service
from ..db.models import (
    Account,
    Analysis,
    ScoutCandidate,
    Video,
    WatchedChannel,
    as_utc,
    iso_utc,
    open_video,
)
from ..media import TooLongForWhisper
from ..targets import Channel, parse_channel
from .llm import run_claude_pressed
from .pipeline import closed_video_reason, mark_closed
from .profile import compact_profile
from .prompts import (
    CATEGORIES,
    DISTILL_SYSTEM,
    SCOUT_LANG_ANY,
    SCOUT_LANG_RU,
    SCOUT_SYSTEM,
    distill_message,
    scout_message,
)

log = logging.getLogger("tiktokpars.distill.scout")

SAMPLES = 3  # trial cards per candidate
MAX_TRIES = 6  # videos tried to get those cards (no speech / too long are skipped)
LIST_LIMIT = 15  # videos listed per candidate
MAX_WHISPER_SECONDS = 1200
GOOD_SCORE = 7.0
FIND_LIMIT = 12
DEFAULT_TOPICS = (
    "AI-инструменты для разработчиков: Claude Code, Codex, агенты, MCP, новые релизы",
    "локальные LLM и open-source модели на практике",
    "заработок в вебе: микро-SaaS, автоматизации, фриланс — с цифрами",
    "удалёнка и собеседования в IT, навыки из вакансий",
)
_HANDLE = re.compile(r"tiktok\.com/@([A-Za-z0-9_.]{2,24})")
def display(platform: str, handle: str) -> str:
    """How a channel is shown: ``@name`` on TikTok, ``yt:@name`` on YouTube."""
    return f"@{handle}" if platform == "tiktok" else f"yt:@{handle}"


_PLAIN = re.compile(r"^@?([A-Za-z0-9_.]{2,24})$")

Progress = Callable[[str], None]


def _now() -> datetime:
    return datetime.now(UTC)


def normalize_handle(handle: str | None, url: str | None = None) -> str | None:
    """TikTok handle (lower case, no @) from a handle or a tiktok.com/@… link."""
    for value in (url or "", handle or ""):
        m = _HANDLE.search(value)
        if m:
            return m.group(1).lower().rstrip(".")
    m = _PLAIN.match((handle or "").strip())
    return m.group(1).lower().rstrip(".") if m else None


def known_handles(session: Session, platform: str = "tiktok") -> set[str]:
    """Handles never to suggest: the feed's channels and every candidate so far."""
    watched = session.scalars(select(WatchedChannel.username)
                              .where(WatchedChannel.platform == platform))
    seen = session.scalars(select(ScoutCandidate.username)
                           .where(ScoutCandidate.platform == platform))
    return {h.lower() for h in [*watched, *seen]}


# --- find --------------------------------------------------------------------------


def _best_cards(session: Session, n: int = 12) -> list[Analysis]:
    return list(session.scalars(
        select(Analysis).where(Analysis.kind == "distill", Analysis.useful.is_(True),
                               Analysis.score.is_not(None))
        .order_by(Analysis.score.desc(), Analysis.created_at.desc()).limit(n)))


def default_topics(session: Session) -> list[str]:
    """The fixed topics plus the most frequent hashtags of the best cards' videos."""
    ids = [a.video_id for a in _best_cards(session, 30)]
    tags: Counter[str] = Counter()
    for raw in session.scalars(select(Video.hashtags).where(Video.video_id.in_(ids))):
        for tag in (raw or "").split(","):
            tag = tag.strip().lower()
            if tag and tag not in {"fyp", "foryou", "рекомендации", "viral", "rec"}:
                tags[tag] += 1
    top = [f"#{t}" for t, _ in tags.most_common(8)]
    topics = list(DEFAULT_TOPICS)
    if top:
        topics.append("хэштеги его лучших находок: " + " ".join(top))
    return topics


def find(store: service.Store, *, topics: list[str] | None = None,
         limit: int = FIND_LIMIT) -> dict[str, Any]:
    """Russian-speaking channels first: one search for them only, then — only when they
    filled less than half of ``limit`` — one more for the rest. Returns a summary."""
    ru = _find(store, topics=topics, limit=limit, lang="ru")
    if len(ru["added"]) * 2 >= limit:
        return ru
    rest = _find(store, topics=topics, limit=limit - len(ru["added"]), lang="any")
    return {"added": ru["added"] + rest["added"], "queries": ru["queries"] + rest["queries"],
            "topics": ru["topics"], "ru": len(ru["added"])}


def _find(store: service.Store, *, topics: list[str] | None, limit: int,
          lang: str) -> dict[str, Any]:
    """One web-search call -> new candidates (status ``queued``)."""
    sessions = store.sessions
    with sessions() as session:
        profile = compact_profile(store.settings.data_dir, session)
        topics = [t for t in (topics or []) if t.strip()] or default_topics(session)
        examples = [a.headline for a in _best_cards(session) if a.headline][:10]
        exclude = sorted(known_handles(session))
    res = run_claude_pressed(
        store, "scout", scout_message(profile, topics, examples, exclude, limit),
        system=SCOUT_SYSTEM.replace("{limit}", str(limit))
        .replace("{lang_rule}", SCOUT_LANG_RU if lang == "ru" else SCOUT_LANG_ANY),
    )
    if not res.ok:
        raise RuntimeError(f"поиск не удался: {res.error}")
    data = res.data or {}
    query = "; ".join(str(q) for q in data.get("queries") or [])[:2000] or "; ".join(topics)
    added: list[str] = []
    with sessions() as session:
        skip = known_handles(session)
        for raw in data.get("candidates") or []:
            if not isinstance(raw, dict):
                continue
            handle = normalize_handle(raw.get("handle"), raw.get("video_url"))
            if not handle or handle in skip:
                continue
            skip.add(handle)
            why = str(raw.get("why") or "").strip()
            said = str(raw.get("lang") or "").strip()
            if lang == "ru" and said and said != "ru":
                continue  # the Russian pass keeps Russian-speaking authors only
            session.add(ScoutCandidate(
                platform="tiktok", username=handle, source="search", query=query,
                why=f"{why} ({said or lang})" if why else None, status="queued"))
            added.append(handle)
            if len(added) >= limit:
                break
        session.commit()
    log.info("scout find: %d new candidates %s", len(added), added)
    return {"added": added, "queries": data.get("queries") or [], "topics": topics}


def add(store: service.Store, values: list[str]) -> dict[str, Any]:
    """Candidates by hand (@name, tiktok/youtube channel link, yt:@name), queued."""
    added: list[str] = []
    bad: list[str] = []
    already: list[str] = []
    with store.sessions() as session:
        for value in values:
            value = value.strip().strip(",")
            if not value:
                continue
            try:
                channel = parse_channel(value)
            except ValueError:
                bad.append(value)
                continue
            handle = channel.handle.lower() if channel.platform == "tiktok" else channel.handle
            row = session.scalar(select(ScoutCandidate).where(
                ScoutCandidate.platform == channel.platform, ScoutCandidate.username == handle))
            watched = session.scalar(select(WatchedChannel.id).where(
                WatchedChannel.platform == channel.platform,
                func.lower(WatchedChannel.username) == handle.lower()))
            if watched is not None:
                already.append(display(channel.platform, handle))
                continue
            if row is None:
                session.add(ScoutCandidate(platform=channel.platform, username=handle,
                                           source="manual", status="queued"))
            elif row.status in ("new", "error", "hidden", "done"):
                row.status, row.error = "queued", None
            added.append(display(channel.platform, handle))
        session.commit()
    return {"added": added, "bad": bad, "already_in_feed": already}


def queue(store: service.Store, cand_id: int) -> bool:
    with store.sessions() as session:
        row = session.get(ScoutCandidate, cand_id)
        if row is None or row.status in ("running", "watched"):
            return False
        row.status, row.error = "queued", None
        session.commit()
    return True


def set_status(store: service.Store, cand_id: int, status: str) -> ScoutCandidate | None:
    with store.sessions() as session:
        row = session.get(ScoutCandidate, cand_id)
        if row is not None:
            row.status = status
            session.commit()
        return row


def recover_running(store: service.Store) -> int:
    """After a restart: candidates left ``running`` go back to the queue."""
    with store.sessions() as session:
        rows = list(session.scalars(select(ScoutCandidate)
                                    .where(ScoutCandidate.status == "running")))
        for row in rows:
            row.status = "queued"
        session.commit()
    return len(rows)


def next_queued(store: service.Store) -> int | None:
    with store.sessions() as session:
        # Russian-speaking channels are evaluated first
        not_ru = func.coalesce(ScoutCandidate.why, "").not_like("%(ru)")
        return session.scalar(select(ScoutCandidate.id).where(ScoutCandidate.status == "queued")
                              .order_by(not_ru, ScoutCandidate.found_at, ScoutCandidate.id).limit(1))


# --- evaluate ----------------------------------------------------------------------


def _channel_videos(session: Session, platform: str, username: str) -> list[Video]:
    videos = list(session.scalars(select(Video).where(
        Video.platform == platform, func.lower(Video.username) == username.lower(), open_video())))
    far = datetime.min.replace(tzinfo=UTC)
    # Newest first: by date where known, else by position in the latest listing.
    return sorted(videos, key=lambda v: (as_utc(v.posted_at) or far,
                                         -(v.channel_index if v.channel_index is not None else 10**6)),
                  reverse=True)


def channel_numbers(videos: list[Video], now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    dated = [as_utc(v.posted_at) for v in videos if v.posted_at]
    views = [v.views for v in videos if v.views]
    ers = [((v.likes or 0) + (v.comments or 0) + (v.shares or 0)) / v.views
           for v in videos if v.views and v.likes is not None]
    return {
        "listed": len(videos),
        "posts_30d": sum(1 for d in dated if d >= now - timedelta(days=30)) if dated else None,
        "median_views": int(statistics.median(views)) if views else None,
        "er": round(statistics.median(ers), 4) if ers else None,
        "last_post_at": max(dated) if dated else None,
    }


def _score(value: Any) -> float | None:
    try:
        return max(0.0, min(10.0, float(value)))
    except (TypeError, ValueError):
        return None


def _card(store: service.Store, video_id: str) -> Analysis | None:
    """The trial card of one video: an existing feed or scout card, else a new one."""
    sessions = store.sessions
    with sessions() as session:
        for kind in ("distill", "scout"):
            row = session.scalar(select(Analysis).where(
                Analysis.video_id == video_id, Analysis.kind == kind))
            if row is not None and row.score is not None:
                return row
    try:
        transcript = service.transcribe(store, video_id, max_whisper_seconds=MAX_WHISPER_SECONDS)
    except TooLongForWhisper:
        return None
    except Exception as exc:
        if closed_video_reason(str(exc)) is None:
            raise
        mark_closed(sessions, video_id)  # members-only etc.: try the channel's next video
        return None
    text = (transcript.text or "").strip()
    if not text or transcript.source.endswith("(no speech)"):
        return None
    with sessions() as session:
        video = session.get(Video, video_id)
        info = {"platform": video.platform, "username": video.username, "title": video.title,
                "description": video.description, "duration": video.duration, "url": video.url}
        profile = compact_profile(store.settings.data_dir, session)
    res = run_claude_pressed(store, "scout_card", distill_message(info, text, profile),
                     system=DISTILL_SYSTEM, video_id=video_id)
    if not res.ok:
        raise RuntimeError(f"карточка {video_id}: {res.error}")
    data = res.data or {}
    with sessions() as session:
        row = session.scalar(select(Analysis).where(
            Analysis.video_id == video_id, Analysis.kind == "scout"))
        if row is None:
            row = Analysis(video_id=video_id, kind="scout")
            session.add(row)
        category = data.get("category")
        row.model = "sonnet"
        row.json = json.dumps(data, ensure_ascii=False)
        row.useful = bool(data.get("useful"))
        row.category = category if category in CATEGORIES else "other"
        row.score = _score(data.get("score"))
        row.headline = data.get("headline")
        row.created_at = _now()
        session.commit()
        return row


def evaluate(store: service.Store, cand_id: int, *, samples: int = SAMPLES,
             progress: Progress | None = None) -> dict[str, Any]:
    """List the candidate's channel, measure it, make up to ``samples`` trial cards."""
    sessions = store.sessions
    say = progress or (lambda _msg: None)
    with sessions() as session:
        row = session.get(ScoutCandidate, cand_id)
        if row is None:
            raise LookupError(f"candidate {cand_id} not found")
        row.status, row.error = "running", None
        session.commit()
        channel = Channel(row.platform, row.username)
    try:
        name = display(channel.platform, channel.handle)
        say(f"{name}: список видео")
        results = service.collect_channel(store, channel, limit=LIST_LIMIT)
        if not results or all(r.error for r in results):
            raise RuntimeError("; ".join(r.error or "" for r in results) or "канал не открылся")
        with sessions() as session:
            videos = _channel_videos(session, channel.platform, channel.handle)
            numbers = channel_numbers(videos)
            ids = [v.video_id for v in videos]
        cards: list[Analysis] = []
        for vid in ids[:MAX_TRIES]:
            if len(cards) >= samples:
                break
            say(f"{name}: карточка {len(cards) + 1} из {samples}")
            card = _card(store, vid)
            if card is not None:
                cards.append(card)
        scores = [c.score or 0.0 for c in cards]
        best = max(cards, key=lambda c: c.score or 0.0) if cards else None
        with sessions() as session:
            row = session.get(ScoutCandidate, cand_id)
            for key, value in numbers.items():
                setattr(row, key, value)
            row.sample_n = len(cards)
            row.avg_score = round(sum(scores) / len(scores), 1) if scores else None
            row.good_n = sum(1 for s in scores if s >= GOOD_SCORE)
            row.best_video_id = best.video_id if best else None
            row.evaluated_at = _now()
            # No speech in the last videos is a finding about the channel, not a failure.
            row.status = "done"
            row.error = None if cards else "среди последних роликов нет ни одного с речью — оценивать нечего"
            session.commit()
        return {"id": cand_id, "label": name, "cards": len(cards),
                "avg_score": round(sum(scores) / len(scores), 1) if scores else None}
    except Exception as exc:
        with sessions() as session:
            row = session.get(ScoutCandidate, cand_id)
            if row is not None:
                row.status, row.error = "error", str(exc)[:500]
                session.commit()
        raise


def run_queue(store: service.Store, *, progress: Progress | None = None,
              max_items: int | None = None) -> dict[str, int]:
    """Evaluate queued candidates one by one until none is left."""
    done = failed = 0
    while max_items is None or done + failed < max_items:
        cand_id = next_queued(store)
        if cand_id is None:
            break
        try:
            evaluate(store, cand_id, progress=progress)
            done += 1
        except Exception as exc:  # noqa: BLE001 - one bad channel must not stop the rest
            log.warning("scout evaluate %s failed: %s", cand_id, exc)
            failed += 1
    return {"done": done, "failed": failed}


# --- read --------------------------------------------------------------------------


def baseline(session: Session) -> list[dict[str, Any]]:
    """The feed's channels measured the same way: average card score, cards >= 7."""
    out = []
    for wc in session.scalars(select(WatchedChannel)):
        scores = [s or 0.0 for s in session.scalars(
            select(Analysis.score).join(Video, Video.video_id == Analysis.video_id)
            .where(Analysis.kind == "distill", Video.platform == wc.platform,
                   func.lower(Video.username) == wc.username.lower()))]
        out.append({
            "platform": wc.platform, "username": wc.username, "cards": len(scores),
            "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
            "good_n": sum(1 for s in scores if s >= GOOD_SCORE),
        })
    return sorted(out, key=lambda r: (r["good_n"], r["avg_score"] or 0), reverse=True)


def _sample_json(video: Video, card: Analysis) -> dict[str, Any]:
    data = json.loads(card.json or "{}")
    return {
        "video_id": video.video_id, "url": video.url, "kind": card.kind,
        "score": card.score, "headline": card.headline,
        "why_score": data.get("why_score"), "novelty": data.get("novelty"),
        "points": data.get("points") or data.get("theses") or [],
        "posted_at": iso_utc(video.posted_at), "views": video.views,
        "duration": video.duration, "has_thumb": bool(video.thumb_path and Path(video.thumb_path).exists()),
    }


MIN_FOLLOWERS = 5000  # below this a channel goes to the bottom of the list as «мало подписчиков»
_CYR = re.compile(r"[а-яёА-ЯЁ]")
_LAT = re.compile(r"[a-zA-Z]")


def channel_lang(videos: list[Video], why: str | None = None) -> str:
    """«ru» when the channel's own titles and descriptions are mostly in Cyrillic."""
    text = " ".join(f"{v.title or ''} {v.description or ''}" for v in videos[:15])
    cyr, lat = len(_CYR.findall(text)), len(_LAT.findall(text))
    if cyr + lat < 40:  # too little text: trust what the search said
        return "ru" if why and "(ru)" in why else "?"
    return "ru" if cyr >= 0.4 * (cyr + lat) else "en"


def candidate_json(session: Session, row: ScoutCandidate) -> dict[str, Any]:
    account = session.scalar(select(Account).where(
        Account.platform == row.platform, func.lower(Account.username) == row.username.lower()))
    videos = _channel_videos(session, row.platform, row.username)
    ids = [v.video_id for v in videos]
    cards: dict[str, Analysis] = {}
    if ids:
        for card in session.scalars(select(Analysis).where(
                Analysis.video_id.in_(ids), Analysis.kind.in_(("scout", "distill")))):
            if card.score is not None and (card.video_id not in cards or card.kind == "distill"):
                cards[card.video_id] = card
    by_id = {v.video_id: v for v in videos}
    samples = sorted((_sample_json(by_id[vid], c) for vid, c in cards.items()),
                     key=lambda s: s["score"] or 0, reverse=True)
    channel = Channel(row.platform, row.username)
    return {
        "id": row.id, "platform": row.platform, "username": row.username,
        "label": display(row.platform, row.username), "key": f"{row.platform}:{row.username}",
        "url": channel.url, "source": row.source, "why": row.why,
        "status": row.status, "error": row.error,
        "nickname": account.nickname if account else None,
        "bio": account.bio if account else None,
        "followers": account.followers if account else None,
        "lang": channel_lang(videos, row.why),
        "small": bool(account and account.followers is not None and account.followers < MIN_FOLLOWERS),
        "listed": row.listed, "posts_30d": row.posts_30d, "median_views": row.median_views,
        "er": row.er, "last_post_at": iso_utc(row.last_post_at),
        "sample_n": row.sample_n, "avg_score": row.avg_score, "good_n": row.good_n,
        "best_video_id": row.best_video_id, "samples": samples,
        "thumbs": [v.video_id for v in videos[:4] if v.thumb_path and Path(v.thumb_path).exists()],
        "found_at": iso_utc(row.found_at), "evaluated_at": iso_utc(row.evaluated_at),
    }


ORDER = {"running": 0, "queued": 1, "done": 2, "new": 3, "error": 4, "watched": 5, "hidden": 6}


def listing(session: Session, *, include_hidden: bool = False) -> list[dict[str, Any]]:
    rows = list(session.scalars(select(ScoutCandidate)))
    if not include_hidden:
        rows = [r for r in rows if r.status != "hidden"]
    rows.sort(key=lambda r: (ORDER.get(r.status, 9), -(r.good_n or 0), -(r.avg_score or -1),
                             -(r.id or 0)))
    out = [candidate_json(session, r) for r in rows]
    # Russian-speaking channels first, tiny ones last, the rest keeps the order above
    return sorted(out, key=lambda c: (ORDER.get(c["status"], 9) >= 5, c["small"], c["lang"] != "ru"))
