"""Takes extraction: transcript -> ~10 minute chunks -> reader model -> validated claims."""

from __future__ import annotations

import bisect
import difflib
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from tiktokpars.media import Cue

from . import llm
from .models import TYPES, Claim, Evidence, Video
from .sources import ensure_transcript

log = logging.getLogger("claimcheck.extract")

LINE_SECONDS = 30
CHUNK_SECONDS = 600
MIN_QUOTE_WORDS = 6
MAX_QUOTE_WORDS = 60
DEDUP_RATIO = 0.85

SYSTEM_PROMPT = """\
Ты выделяешь «тейки» (утверждения) автора из куска расшифровки видео. Расшифровка получена \
автоматически из субтитров, в ней бывают ошибки распознавания и нет разметки по говорящим. \
Видео на русском языке.

Выдели только то, что говорящий утверждает САМ от своего лица. НЕ выделяй: пересказ того, что \
думают или говорят другие («все считают», «аналитики говорят», «в чате пишут»), вопросы, шутки, \
чтение сообщений из чата, рекламу и приветствия.

Для каждого утверждения верни объект:
- "t": таймкод строки, в которой утверждение начинается, в формате из расшифровки (например "1:19:49" или "12:05").
- "quote": дословная цитата из расшифровки, скопированная посимвольно (слово в слово, без \
правок и без таймкодов), 8–40 слов, один непрерывный фрагмент.
- "text": утверждение, переписанное одним самостоятельным предложением, понятным без видео. \
Раскрой местоимения и отсылки («он», «это», «там», «тогда»): назови, о ком и о чём речь.
- "type": один из
  - "prediction": утверждение о будущем. Если говорящий назвал конкретный срок, поставь его в "due" \
в формате YYYY-MM-DD; если срока он не называл, "due" = null (сам срок не выдумывай).
  - "fact": утверждение о мире, которое можно найти и проверить по источникам (цифры, события, \
действия компаний и людей, прошлые и текущие цены).
  - "self_reference": утверждение о том, что сам говорящий говорил или предсказывал раньше \
(«я говорил», «мы предупреждали», «я называл эту цену»).
  - "opinion": оценка, совет, расплывчатый прогноз без условия или срока.
- "topic": тема в 1–3 слова ("биткоин", "Binance", "нефть").
- "entity": главный объект утверждения (монета, компания, человек) или null.
- "due": см. выше, иначе null.
- "checkable": true, если утверждение можно проверить по источникам или дождаться срока; false \
для мнений и для расплывчатых утверждений.
- "how_to_check": одна короткая фраза: что именно искать для проверки (для opinion можно "").

Правила: не больше 12 утверждений на кусок; предпочитай конкретные и значимые (цифры, имена, \
сроки, события) общим рассуждениям; пустой список — допустимый ответ.

Ответ: ТОЛЬКО JSON-объект без пояснений:
{"claims":[{"t":"1:19:49","quote":"...","text":"...","type":"prediction","topic":"...","entity":"...","due":null,"checkable":true,"how_to_check":"..."}]}
"""


class RawClaims(BaseModel):
    claims: list[dict[str, Any]] = []


# --- time and text helpers -----------------------------------------------------------


def format_ts(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_ts(value: str) -> int | None:
    parts = value.strip().strip("[]").split(":")
    if not 2 <= len(parts) <= 3 or not all(p.strip().isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    if len(nums) == 2:
        nums = [0, *nums]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


_NOT_WORD = re.compile(r"[^\w\s]|_")


def normalize(text: str) -> str:
    text = text.lower().replace("ё", "е")
    return " ".join(_NOT_WORD.sub(" ", text).split())


@dataclass
class Line:
    start: int
    text: str


@dataclass
class Chunk:
    lines: list[Line]

    @property
    def start(self) -> int:
        return self.lines[0].start

    def render(self) -> str:
        return "\n".join(f"[{format_ts(ln.start)}] {ln.text}" for ln in self.lines)


def make_lines(cues: list[Cue], line_seconds: int = LINE_SECONDS) -> list[Line]:
    """Group cues into lines of about ``line_seconds`` so the model can cite a timestamp."""
    lines: list[Line] = []
    texts: list[str] = []
    start = 0
    for cue in cues:
        if texts and cue.start - start >= line_seconds:
            lines.append(Line(start, " ".join(texts)))
            texts = []
        if not texts:
            start = int(cue.start)
        texts.append(cue.text)
    if texts:
        lines.append(Line(start, " ".join(texts)))
    return lines


def make_chunks(cues: list[Cue], chunk_seconds: int = CHUNK_SECONDS) -> list[Chunk]:
    chunks: list[Chunk] = []
    current: list[Line] = []
    for line in make_lines(cues):
        if current and line.start - current[0].start >= chunk_seconds:
            chunks.append(Chunk(current))
            current = []
        current.append(line)
    if current:
        chunks.append(Chunk(current))
    return chunks


# --- validation ------------------------------------------------------------------------


@dataclass
class Candidate:
    t_start: int
    quote: str
    text: str
    type: str
    topic: str | None
    entity: str | None
    due: str | None
    checkable: bool
    how_to_check: str | None
    repeats: int = 1
    row_id: int | None = field(default=None, repr=False)


def _opt(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text and text.lower() not in ("null", "none") else None


def _valid_date(value: Any) -> str | None:
    text = _opt(value, 32)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def validate_claim(raw: dict[str, Any], chunk: Chunk) -> Candidate | None:
    """A claim that passes: its quote is a verbatim fragment of the chunk. Else None."""
    quote = str(raw.get("quote") or "").strip()
    text = str(raw.get("text") or "").strip()
    kind = str(raw.get("type") or "").strip()
    if kind not in TYPES or not text:
        return None
    quote_norm = normalize(quote)
    if not MIN_QUOTE_WORDS <= len(quote_norm.split()) <= MAX_QUOTE_WORDS:
        return None
    norms = [normalize(ln.text) for ln in chunk.lines]
    offsets: list[int] = []
    pos = 0
    for n in norms:
        offsets.append(pos)
        pos += len(n) + 1
    haystack = " ".join(norms)
    hint = parse_ts(str(raw.get("t") or ""))
    hits: list[int] = []
    idx = haystack.find(quote_norm)
    while idx != -1:
        hits.append(idx)
        idx = haystack.find(quote_norm, idx + 1)
    if not hits:
        return None

    def line_of(index: int) -> Line:
        return chunk.lines[bisect.bisect_right(offsets, index) - 1]

    best = min(hits, key=lambda i: abs(line_of(i).start - hint) if hint is not None else i)
    due = _valid_date(raw.get("due")) if kind == "prediction" else None
    return Candidate(
        t_start=line_of(best).start, quote=quote, text=text, type=kind,
        topic=_opt(raw.get("topic"), 64), entity=_opt(raw.get("entity"), 128), due=due,
        checkable=bool(raw.get("checkable")) and kind != "opinion",
        how_to_check=_opt(raw.get("how_to_check"), 1000),
    )


def dedup(candidates: list[Candidate], kept: list[Candidate] | None = None) -> list[Candidate]:
    """Merge near-identical claims (same type) into the earliest; returns the new survivors.

    ``kept`` are earlier survivors (earlier chunks): a duplicate of one of them bumps its
    ``repeats`` and is not returned.
    """
    pool = list(kept or [])
    fresh: list[Candidate] = []
    for cand in sorted(candidates, key=lambda c: c.t_start):
        target = next(
            (k for k in pool if k.type == cand.type and difflib.SequenceMatcher(
                None, normalize(k.text), normalize(cand.text)).ratio() >= DEDUP_RATIO),
            None,
        )
        if target is not None:
            target.repeats += 1
            continue
        pool.append(cand)
        fresh.append(cand)
    return fresh


# --- the run ---------------------------------------------------------------------------


def chunk_prompt(video: Video, chunk: Chunk) -> str:
    end = chunk.lines[-1].start + LINE_SECONDS
    return (
        f"Видео: {video.title}\nКусок расшифровки: {format_ts(chunk.start)}–{format_ts(end)}\n\n"
        f"{chunk.render()}"
    )


@dataclass
class ExtractStats:
    chunks: int = 0
    chunks_failed: int = 0
    claims_raw: int = 0
    dropped: int = 0
    merged: int = 0
    kept: int = 0
    by_type: dict[str, int] = field(default_factory=dict)
    tokens_in: int = 0
    tokens_out: int = 0
    error: str | None = None
    system_error: bool = False


def _set_video(sessions: sessionmaker, video_id: str, **fields: Any) -> None:
    with sessions() as session:
        video = session.get(Video, video_id)
        for key, value in fields.items():
            setattr(video, key, value)
        session.commit()


def extract_video(
    sessions: sessionmaker,
    video_id: str,
    *,
    max_chunks: int | None = None,
    job_id: int | None = None,
    adapters: dict[str, llm.Adapter] | None = None,
    config: dict[str, Any] | None = None,
) -> ExtractStats:
    with sessions() as session:
        video = session.get(Video, video_id)
        if video is None:
            raise ValueError(f"unknown video {video_id}")
        session.expunge(video)
    stats = ExtractStats()
    _set_video(sessions, video_id, extract_status="running", extract_error=None,
               chunks_total=0, chunks_done=0)
    try:
        cues = ensure_transcript(sessions, video)
    except Exception as exc:  # noqa: BLE001 - any failure is recorded on the video
        _set_video(sessions, video_id, extract_status="failed", extract_error=str(exc)[:500])
        stats.error = str(exc)
        return stats
    chunks = make_chunks(cues)
    if max_chunks is not None:
        chunks = chunks[:max_chunks]
    stats.chunks = len(chunks)
    with sessions() as session:  # re-run: drop what was never checked, keep the verdicts
        old = list(session.scalars(select(Claim.id).where(
            Claim.video_id == video_id, Claim.status == "unchecked")))
        if old:
            session.execute(delete(Evidence).where(Evidence.claim_id.in_(old)))
            session.execute(delete(Claim).where(Claim.id.in_(old)))
        session.commit()
    _set_video(sessions, video_id, chunks_total=len(chunks))

    kept: list[Candidate] = []
    for done, chunk in enumerate(chunks, 1):
        result = llm.run(
            sessions, "reader", SYSTEM_PROMPT, chunk_prompt(video, chunk), RawClaims,
            job_id=job_id, timeout=300, adapters=adapters, config=config,
        )
        stats.tokens_in += result.tokens_in
        stats.tokens_out += result.tokens_out
        if result.system_error:
            stats.error = result.error
            stats.system_error = True
            _set_video(sessions, video_id, extract_status="failed",
                       extract_error=(result.error or "system error")[:500], chunks_done=done - 1)
            return stats
        if not result.ok or not isinstance(result.data, RawClaims):
            log.warning("%s chunk %d failed: %s", video_id, done, result.error)
            stats.chunks_failed += 1
            _set_video(sessions, video_id, chunks_done=done)
            continue
        valid = []
        for raw in result.data.claims:
            stats.claims_raw += 1
            cand = validate_claim(raw, chunk)
            if cand is None:
                stats.dropped += 1
            else:
                valid.append(cand)
        fresh = dedup(valid, kept)
        stats.merged += len(valid) - len(fresh)
        kept.extend(fresh)
        with sessions() as session:
            for cand in fresh:
                row = Claim(
                    video_id=video_id, t_start=cand.t_start, quote=cand.quote, text=cand.text,
                    type=cand.type, topic=cand.topic, entity=cand.entity, due=cand.due,
                    checkable=cand.checkable, how_to_check=cand.how_to_check,
                )
                session.add(row)
                session.flush()
                cand.row_id = row.id
            for cand in kept:  # repeats of earlier survivors may have grown
                if cand.row_id is not None and cand.repeats > 1:
                    session.get(Claim, cand.row_id).repeats = cand.repeats
            session.commit()
        _set_video(sessions, video_id, chunks_done=done)

    stats.kept = len(kept)
    for cand in kept:
        stats.by_type[cand.type] = stats.by_type.get(cand.type, 0) + 1
    if stats.chunks and stats.chunks_failed == stats.chunks:
        _set_video(sessions, video_id, extract_status="failed",
                   extract_error="every chunk failed")
        stats.error = "every chunk failed"
    else:
        note = f"{stats.chunks_failed} chunk(s) skipped" if stats.chunks_failed else None
        _set_video(sessions, video_id, extract_status="done", extract_error=note)
    return stats
