"""Раскопка: cheap sources tried before the dig model, cheapest first, stopping at the first find.

The distill card carries a ``dig_plan`` (what to look for, where it probably is).
:func:`gather` turns it into evidence for the dig:

1. ``author_tg`` — always first when the author has an open Telegram channel (found
   from the bio, see ``authors.py``): posts around the video's date, then one Haiku call
   picks the post about this video and its links. Free to read, ~$0.001 to match.
2. ``frames`` — only when the plan says the thing is probably on screen: a frame every
   few seconds (at most ``MAX_FRAMES``, 540 px), read by Haiku. ~$0.01 per short video.
   The mp4 is deleted again when it was downloaded only for this.
3. ``github`` — repository search by the plan's English query (no token; candidates
   only, the dig model confirms them).

A find from 1 or 2 is a confirmed reference: the dig then runs on Sonnet and only checks
it. Nothing found: the dig runs on Opus with web search as before, with what was tried.
Every source failing is a note, never an error of the dig.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import authors, service, tgchannel
from ..db.models import Video, as_utc
from .llm import run_claude
from .prompts import FRAMES_SYSTEM, MATCH_SYSTEM, match_message

log = logging.getLogger("tiktokpars.distill.dig_sources")

MAX_POSTS = 12  # nearest posts shown to the matcher
MAX_FRAMES = 40
FRAME_EVERY = 3  # seconds, for short videos
FRAME_WIDTH = 540
SOURCES = ("author_tg", "frames", "github", "web")


@dataclass
class Evidence:
    refs: list[dict[str, Any]] = field(default_factory=list)  # {title, url, source, where}
    notes: list[str] = field(default_factory=list)
    tried: list[str] = field(default_factory=list)
    telegram: str | None = None

    @property
    def confirmed(self) -> bool:
        return any(r.get("source") in ("tg", "frames") for r in self.refs)

    def add(self, title: str, url: str | None, source: str, where: str | None = None) -> None:
        key = (url or title or "").strip().rstrip("/").lower()
        if not key or any((r.get("url") or r.get("title") or "").strip().rstrip("/").lower() == key
                          for r in self.refs):
            return
        self.refs.append({"title": title, "url": url, "source": source, "where": where})

    def as_text(self) -> str:
        """The «Найдено раскопкой» section of the dig prompt."""
        lines = [f"- [{r['source']}] {r['title']}" + (f" — {r['url']}" if r.get("url") else "")
                 + (f" ({r['where']})" if r.get("where") else "") for r in self.refs]
        if self.notes:
            lines.append("Заметки: " + "; ".join(self.notes))
        return "\n".join(lines)

    def as_json(self) -> dict[str, Any]:
        return {"refs": self.refs, "tried": self.tried, "notes": self.notes, "telegram": self.telegram}


def plan_of(card: dict[str, Any]) -> dict[str, Any]:
    plan = card.get("dig_plan")
    if not isinstance(plan, dict):
        return {}
    sources = plan.get("sources") or []
    plan["sources"] = [s for s in (sources if isinstance(sources, list) else [sources]) if s in SOURCES]
    return plan


# --- 1. the author's Telegram channel ------------------------------------------------


def from_telegram(store: service.Store, video: dict[str, Any], card: dict[str, Any],
                  plan: dict[str, Any], ev: Evidence, *, video_id: str) -> None:
    tg = authors.telegram_for(store.sessions, video["platform"], video["username"])
    ev.telegram = tg
    if not tg:
        ev.notes.append("у автора нет открытого Telegram-канала")
        return
    ev.tried.append("author_tg")
    when = video.get("posted_at") or video.get("first_seen_at") or datetime.now(UTC)
    posts = [p for p in tgchannel.posts_around(store.sessions, tg, when) if p.text][:MAX_POSTS]
    if not posts:
        ev.notes.append(f"в t.me/{tg} нет постов около даты видео")
        return
    shown = [{"id": p.msg_id, "date": p.posted_at.date().isoformat() if p.posted_at else "",
              "text": p.text[:600], "links": p.links[:6]} for p in posts]
    res = run_claude(store, "dig_match", match_message(card, plan.get("look_for") or "", shown),
                     system=MATCH_SYSTEM, video_id=video_id)
    if not res.ok:
        ev.notes.append(f"сопоставление с постами не удалось: {res.error}")
        return
    data = res.data or {}
    post = next((p for p in posts if str(p.msg_id) == str(data.get("post_id"))), None)
    if post is None:
        ev.notes.append(f"в t.me/{tg} поста об этом видео не нашлось")
        return
    refs = [r for r in data.get("refs") or [] if isinstance(r, dict) and r.get("url")]
    for r in refs:
        ev.add(str(r.get("text") or r["url"]), str(r["url"]), "tg", post.url)
    if not refs:  # the post itself is the find (its links, or just its text)
        for url in post.links[:3]:
            ev.add(url, url, "tg", post.url)
        if not post.links:
            ev.add(post.text[:120], post.url, "tg", post.url)


# --- 2. frames read by Haiku ---------------------------------------------------------


def frame_times(duration: float | None) -> float:
    """Seconds between frames: every FRAME_EVERY s, spread wider for long videos."""
    if not duration or duration <= FRAME_EVERY * MAX_FRAMES:
        return float(FRAME_EVERY)
    return duration / MAX_FRAMES


def extract_frames(mp4: str, out_dir: Path, duration: float | None) -> list[tuple[str, float]]:
    every = frame_times(duration)
    cmd = ["ffmpeg", "-loglevel", "error", "-i", mp4, "-vf",
           f"fps=1/{every:.3f},scale={FRAME_WIDTH}:-2", "-frames:v", str(MAX_FRAMES),
           str(out_dir / "f%03d.jpg")]
    subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    files = sorted(p.name for p in out_dir.glob("f*.jpg"))
    return [(name, i * every) for i, name in enumerate(files)]


def _mmss(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def from_frames(store: service.Store, video: dict[str, Any], plan: dict[str, Any], ev: Evidence,
                *, video_id: str) -> None:
    if store.settings.llm_backend == "vibe":
        # Vibe's read_file hands a JPEG to the model as text: one dig's frames cost 910k
        # tokens and 8.5 min (2026-11-28) and saw nothing. Frames only on Claude.
        ev.notes.append("кадры моделью не читались (Vibe не видит картинок); текст с экрана распознан на Mac — ниже")
        return
    if not shutil.which("ffmpeg"):
        ev.notes.append("нет ffmpeg для кадров")
        return
    ev.tried.append("frames")
    with store.sessions() as session:
        row = session.get(Video, video_id)
        had_media = bool(row and row.media_path and Path(row.media_path).exists())
    mp4 = service.download(store, video_id)
    Path(store.settings.llm_cwd).mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="frames-", dir=store.settings.llm_cwd))
    try:
        frames = extract_frames(mp4, tmp, video.get("duration"))
        if not frames:
            ev.notes.append("кадры не извлеклись")
            return
        times = dict(frames)
        prompt = (f"Ищем: {plan.get('look_for') or 'названия, ссылки, репозитории с экрана'}\n"
                  f"Кадры: {', '.join(times)}")
        res = run_claude(store, "dig_frames", prompt, system=FRAMES_SYSTEM, video_id=video_id,
                         cwd=str(tmp))
        if not res.ok:
            ev.notes.append(f"чтение кадров не удалось: {res.error}")
            return
        for r in (res.data or {}).get("refs") or []:
            if not isinstance(r, dict) or not r.get("text"):
                continue
            text = str(r["text"]).strip()
            url = _as_url(text, r.get("kind"))
            where = f"кадр {_mmss(times[r['frame']])}" if r.get("frame") in times else "кадр"
            if url or r.get("kind") in ("repo", "service", "model", "command"):
                ev.add(text, url, "frames", where)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if not had_media:
            Path(mp4).unlink(missing_ok=True)
            with store.sessions() as session:
                row = session.get(Video, video_id)
                if row is not None and row.media_path == mp4:
                    row.media_path = None
                    session.commit()


def _as_url(text: str, kind: Any) -> str | None:
    t = text.strip().strip(".,;")
    if t.startswith(("http://", "https://")):
        return t
    if kind == "url" and "." in t and " " not in t:
        return "https://" + t
    if kind == "repo" and t.count("/") == 1 and " " not in t.replace(" / ", "/"):
        return "https://github.com/" + t.replace(" / ", "/")
    return None


# --- 3. GitHub search ----------------------------------------------------------------


def from_github(plan: dict[str, Any], ev: Evidence, fetch: Callable[[str], str] | None = None) -> None:
    query = (plan.get("query_en") or "").strip()
    if not query:
        return
    ev.tried.append("github")
    url = ("https://api.github.com/search/repositories?per_page=5&sort=stars&q="
           + urllib.parse.quote(query))
    try:
        raw = fetch(url) if fetch else _get(url)
        items = json.loads(raw).get("items") or []
    except Exception as exc:  # noqa: BLE001 - rate limit / network = just no candidates
        ev.notes.append(f"поиск GitHub не удался: {exc}")
        return
    for it in items[:5]:
        desc = (it.get("description") or "")[:100]
        ev.add(f"{it.get('full_name')} ★{it.get('stargazers_count', 0)} {desc}".strip(),
               it.get("html_url"), "github", "кандидат из поиска GitHub")


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "tiktokpars", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode()


# --- the order -----------------------------------------------------------------------


def gather(store: service.Store, video_id: str, card: dict[str, Any]) -> Evidence:
    """Run the cheap sources for a card's dig_plan; empty Evidence when nothing to dig."""
    ev = Evidence()
    plan = plan_of(card)
    if not plan.get("worth"):
        return ev
    with store.sessions() as session:
        row = session.get(Video, video_id)
        if row is None:
            return ev
        video = {"platform": row.platform, "username": row.username, "duration": row.duration,
                 "posted_at": as_utc(row.posted_at), "first_seen_at": as_utc(row.first_seen_at)}
    steps: list[tuple[str, Callable[[], None]]] = [
        ("author_tg", lambda: from_telegram(store, video, card, plan, ev, video_id=video_id)),
    ]
    if "frames" in plan["sources"]:
        steps.append(("frames", lambda: from_frames(store, video, plan, ev, video_id=video_id)))
    if "github" in plan["sources"]:
        steps.append(("github", lambda: from_github(plan, ev)))
    for name, step in steps:
        if ev.confirmed:
            break
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - a broken source never fails the dig
            log.warning("dig source %s for %s failed: %s", name, video_id, exc)
            ev.notes.append(f"{name}: {type(exc).__name__}: {exc}"[:200])
    return ev
