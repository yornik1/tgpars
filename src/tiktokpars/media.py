"""Download a video and turn its speech into text (TikTok and YouTube).

Transcript order of preference:
  1. real subtitles in the video's own language or TT_SUBTITLE_LANGS;
  2. YouTube's automatic captions in the original language;
  3. any other real subtitles;
  4. local speech-to-text with whisper.sh / whisper.cpp (TikTok almost always
     lands here). It reuses the one ggml model already on disk.

Machine-translated captions are deliberately skipped: the original-language
text is more faithful, and translating is a separate step.

Results are cached under data/tiktok/transcripts/<platform>/<video_id>.*:
``.txt`` (paragraphs with [mm:ss] marks), ``.srt`` and ``.json`` (metadata).
"""

from __future__ import annotations

import fcntl
import json
import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .backends.ytdlp_backend import DOWNLOAD_FORMAT, downloaded_path, media_template, ydl_options
from .config import Settings
from .targets import parse_video, platform_of

log = logging.getLogger("tiktokpars.media")

# whisper.cpp on a 1-hour video takes a few minutes on Apple Silicon.
WHISPER_TIMEOUT_S = 3 * 3600
# Phrases Whisper is known to invent over silence/music (subtitle credits of
# its training data). whisper.sh's VAD removes most silence; a segment that
# still matches one of these is dropped.
HALLUCINATIONS = re.compile(
    r"teksting av|subtitles by|subtitled by|transcribed by|amara\.org|"
    r"thanks? (you )?for watching|субтитры (сделал|создавал|подготовил)|"
    r"редактор субтитров|продолжение следует|untertitel (von|im auftrag)|"
    r"sous-titr",
    re.IGNORECASE,
)
# Paragraph breaks: a pause this long, or a paragraph this long at a sentence end.
PARAGRAPH_GAP_S = 2.0
PARAGRAPH_MAX_CHARS = 600


class TooLongForWhisper(RuntimeError):
    """No subtitles, and the video is too long to transcribe within the caller's budget."""


@dataclass
class Cue:
    start: float
    end: float
    text: str


@dataclass
class Transcript:
    platform: str
    video_id: str
    url: str
    title: str | None
    language: str | None
    source: str  # subtitles:<lang> | auto:<lang> | whisper:<model> | none
    text: str  # paragraphs with [mm:ss] marks; empty when no speech was found
    txt_path: str
    srt_path: str | None
    video_path: str | None = None
    duration: int | None = None
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --- yt-dlp helpers ---------------------------------------------------------


def video_info(settings: Settings, url: str) -> dict[str, Any]:
    import yt_dlp

    with yt_dlp.YoutubeDL(ydl_options(settings, skip_download=True)) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError(f"yt-dlp could not read {url}")
    if info.get("_type") == "playlist":
        raise ValueError(f"{url} is a channel/playlist, not a single video")
    return info


def _platform(info: dict[str, Any], url: str) -> str:
    key = (info.get("extractor_key") or "").lower()
    return "youtube" if "youtube" in key else platform_of(url) or "tiktok"


def existing_media(settings: Settings, video_id: str) -> str | None:
    for path in Path(settings.media_dir).glob(f"*/{video_id}.*"):
        if path.suffix in (".mp4", ".webm", ".mkv", ".mov") and path.stat().st_size:
            return str(path)
    return None


def download_video(settings: Settings, url: str) -> str:
    """Download the video as mp4 (≤1080p) into data/tiktok/media; return its path."""
    import yt_dlp

    ref = parse_video(url)
    if ref and (path := existing_media(settings, ref.video_id)):
        return path
    opts = ydl_options(settings, outtmpl=media_template(settings), **DOWNLOAD_FORMAT)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = downloaded_path(ydl, info) if info else None
    if not path:
        raise RuntimeError(f"download failed for {url}")
    return path


def _download_audio(settings: Settings, url: str, workdir: Path) -> str:
    import yt_dlp

    opts = ydl_options(
        settings, format="bestaudio/best", outtmpl=str(workdir / "%(id)s.%(ext)s")
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = downloaded_path(ydl, info) if info else None
    if not path:
        raise RuntimeError(f"audio download failed for {url}")
    return path


# --- choosing and reading subtitles -----------------------------------------


def _lang_matches(key: str, wanted: str) -> bool:
    """'ru' matches 'ru', 'ru-RU', 'rus-RU'; 'en-orig' matches 'en'."""
    key, wanted = key.lower(), wanted.lower()
    return key == wanted or key.startswith(wanted)


def choose_subtitle(info: dict[str, Any], langs: list[str]) -> tuple[str, str] | None:
    """Return ("subtitles"|"auto", track key) or None when Whisper is needed."""
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat" and v}
    auto = {k: v for k, v in (info.get("automatic_captions") or {}).items() if v}
    original = info.get("language")
    wanted = [original, *langs] if original else list(langs)

    for lang in wanted:
        for key in manual:
            if _lang_matches(key, lang):
                return "subtitles", key
    # YouTube marks the untranslated auto track "<lang>-orig", keyed by the base
    # language: a video in "en-US" has "en-orig", not "en-US-orig".
    if original:
        base = original.split("-")[0]
        for key in (f"{original}-orig", f"{base}-orig", original, base):
            if key in auto:
                return "auto", key
    else:
        orig_tracks = [k for k in auto if k.endswith("-orig")]
        if len(orig_tracks) == 1:  # language unknown, but only one original track
            return "auto", orig_tracks[0]
    if manual:
        return "subtitles", next(iter(manual))
    return None


def fetch_subtitle(settings: Settings, url: str, kind: str, key: str, workdir: Path) -> Path:
    import yt_dlp

    opts = ydl_options(
        settings,
        skip_download=True,
        writesubtitles=kind == "subtitles",
        writeautomaticsub=kind == "auto",
        subtitleslangs=[key],
        subtitlesformat="vtt/srt/best",
        outtmpl=str(workdir / "sub"),
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    files = sorted(workdir.glob("sub.*"))
    if not files:
        raise RuntimeError(f"subtitle track {key} could not be downloaded")
    return files[0]


_TIME = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})")
_TAG = re.compile(r"<[^>]+>")


def _seconds(match: re.Match[str]) -> float:
    h, m, s, ms = match.groups()
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def parse_subtitles(content: str) -> list[Cue]:
    """Read WebVTT or SRT into cues, collapsing YouTube's rolling captions.

    YouTube auto captions repeat the previous line at the top of every cue, so a
    line is kept only if it differs from the last kept line.
    """
    cues: list[Cue] = []
    last_line = ""
    for block in re.split(r"\n\s*\n", content.replace("\r\n", "\n")):
        lines = [ln.strip() for ln in block.strip().split("\n") if ln.strip()]
        timing = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if timing is None:
            continue  # header, NOTE or STYLE block
        times = list(_TIME.finditer(lines[timing]))
        if len(times) < 2:
            continue
        kept = []
        for raw in lines[timing + 1 :]:
            line = re.sub(r"\s+", " ", _TAG.sub("", raw)).replace("&nbsp;", " ").strip()
            line = line.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            if line and line != last_line:
                kept.append(line)
                last_line = line
        if kept:
            cues.append(Cue(_seconds(times[0]), _seconds(times[1]), " ".join(kept)))
    return cues


# --- Whisper (via the local whisper.sh / whisper.cpp wrapper) ---------------


@contextmanager
def whisper_lock(settings: Settings) -> Iterator[None]:
    """One speech-to-text at a time across processes (web, pipeline daemon, CLIs):
    two whisper.cpp runs side by side are only slower."""
    path = Path(settings.data_dir) / "whisper.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)



def whisper_cues(settings: Settings, media_path: str, workdir: Path) -> tuple[list[Cue], str | None]:
    """Run whisper.sh on a media file; return its cleaned segments and language.

    whisper.sh converts to 16 kHz WAV, runs whisper-cli (VAD when available)
    and writes ``<stem>.raw.json`` (segments with offsets) plus
    ``<stem>.sanitize.json`` (segments it dropped as repeat loops). The cues
    are the raw segments minus the dropped ones, so timestamps survive.
    """
    script = Path(settings.whisper_script)
    if not script.exists():
        raise FileNotFoundError(f"whisper script not found: {script} (set TT_WHISPER_SCRIPT)")
    # whisper.sh writes next to its input, so work on a copy inside workdir.
    source = Path(media_path)
    audio = workdir / f"audio{source.suffix}"
    if source.resolve() != audio.resolve():
        shutil.copyfile(source, audio)

    log.info("whisper.sh: transcribing %s", source.name)
    proc = subprocess.run(
        ["bash", str(script), str(audio), "-l", "auto"],
        check=False, capture_output=True, text=True, timeout=WHISPER_TIMEOUT_S,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise RuntimeError("whisper.sh failed: " + " | ".join(tail))

    raw = json.loads((workdir / "audio.raw.json").read_text(encoding="utf-8", errors="replace"))
    audit_path = workdir / "audio.sanitize.json"
    audit = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path.exists() else {}
    dropped = {(r.get("start"), r.get("end")) for r in audit.get("removed", [])}

    cues = []
    for seg in raw.get("transcription") or []:
        off = seg.get("offsets") or {}
        text = (seg.get("text") or "").strip()
        if not text or (off.get("from"), off.get("to")) in dropped or HALLUCINATIONS.search(text):
            continue
        cues.append(Cue(off.get("from", 0) / 1000, off.get("to", 0) / 1000, text))
    language = (raw.get("result") or {}).get("language")
    return cues, language


# --- output ------------------------------------------------------------------


def _mmss(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def paragraphs(cues: list[Cue]) -> str:
    out: list[str] = []
    current: list[str] = []
    start = 0.0
    prev_end = None
    for cue in cues:
        gap = prev_end is not None and cue.start - prev_end > PARAGRAPH_GAP_S
        long = current and sum(map(len, current)) > PARAGRAPH_MAX_CHARS and current[-1][-1:] in ".!?…"
        if current and (gap or long):
            out.append(f"[{_mmss(start)}] " + " ".join(current))
            current = []
        if not current:
            start = cue.start
        current.append(cue.text)
        prev_end = cue.end
    if current:
        out.append(f"[{_mmss(start)}] " + " ".join(current))
    return "\n\n".join(out)


def to_srt(cues: list[Cue]) -> str:
    def stamp(t: float) -> str:
        ms = round(t * 1000)
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    return "\n".join(
        f"{i}\n{stamp(c.start)} --> {stamp(c.end)}\n{c.text}\n" for i, c in enumerate(cues, 1)
    )


def _paths(settings: Settings, platform: str, video_id: str) -> tuple[Path, Path, Path]:
    base = Path(settings.transcripts_dir) / platform / video_id
    return base.with_suffix(".txt"), base.with_suffix(".srt"), base.with_suffix(".json")


def cached_transcript(settings: Settings, url: str) -> Transcript | None:
    ref = parse_video(url)
    if not ref:
        return None
    txt, _srt, meta = _paths(settings, ref.platform, ref.video_id)
    if not (txt.exists() and meta.exists()):
        return None
    data = json.loads(meta.read_text(encoding="utf-8"))
    data.update(text=txt.read_text(encoding="utf-8"), cached=True)
    return Transcript(**data)


def get_transcript(
    settings: Settings,
    url: str,
    *,
    langs: list[str] | None = None,
    force_whisper: bool = False,
    refresh: bool = False,
    keep_video: bool = False,
    info: dict[str, Any] | None = None,
    max_whisper_seconds: int | None = None,
) -> Transcript:
    """Transcript of one video (cached). ``keep_video`` also saves the mp4.

    ``max_whisper_seconds``: when a video has no subtitles and is longer than
    this, raise instead of spending minutes on speech recognition.
    """
    if not refresh and not force_whisper and (hit := cached_transcript(settings, url)):
        if keep_video and not hit.video_path:
            hit.video_path = download_video(settings, hit.url)
        return hit

    info = info or video_info(settings, url)
    platform = _platform(info, url)
    video_id = str(info["id"])
    page_url = info.get("webpage_url") or url
    langs = langs or settings.subtitle_langs
    video_path = download_video(settings, page_url) if keep_video else existing_media(settings, video_id)

    choice = None if force_whisper else choose_subtitle(info, langs)
    language = info.get("language")
    with tempfile.TemporaryDirectory(prefix="tiktokpars-") as tmp:
        workdir = Path(tmp)
        if choice:
            kind, key = choice
            sub = fetch_subtitle(settings, page_url, kind, key, workdir)
            cues = parse_subtitles(sub.read_text(encoding="utf-8", errors="replace"))
            source, language = f"{kind}:{key}", key.split("-")[0]
        else:
            duration = info.get("duration") or 0
            if max_whisper_seconds and duration > max_whisper_seconds:
                raise TooLongForWhisper(
                    f"{page_url}: no subtitles and {duration // 60} min long "
                    f"(limit {max_whisper_seconds // 60} min for speech recognition)"
                )
            audio = video_path or _download_audio(settings, page_url, workdir)
            with whisper_lock(settings):
                cues, language = whisper_cues(settings, audio, workdir)
            source = "whisper"

    txt, srt, meta = _paths(settings, platform, video_id)
    txt.parent.mkdir(parents=True, exist_ok=True)
    text = paragraphs(cues)
    txt.write_text(text, encoding="utf-8")
    srt.write_text(to_srt(cues), encoding="utf-8")
    result = Transcript(
        platform=platform,
        video_id=video_id,
        url=page_url,
        title=info.get("title") if platform == "youtube" else (info.get("description") or "")[:120] or None,
        language=language,
        source=source if cues else f"{source} (no speech)",
        text=text,
        txt_path=str(txt),
        srt_path=str(srt),
        video_path=video_path,
        duration=info.get("duration"),
    )
    meta_data = {k: v for k, v in result.to_dict().items() if k not in ("text", "cached")}
    meta.write_text(json.dumps(meta_data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("transcript %s:%s via %s, %d chars", platform, video_id, result.source, len(text))
    return result
