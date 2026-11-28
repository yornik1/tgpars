"""The video's main link (the repo or tool it is about), checked against the video itself.

A dig model once took «ClawGod» for the «G0DM0D3» shown on screen: the speech said
«cloud god mode», the model searched for that, and nothing compared its pick with what the
video shows. So, without any model:

1. :func:`screen_text` reads the text on the thumbnail and on frames of the video with
   the Mac's own text recognition (Vision, through a tiny Swift helper compiled once).
2. :func:`settle` compares the dig's ``main`` link with the screen text, the title, the
   description and the speech, letter by letter after undoing look-alike digits
   (G0DM0D3 → godmode). No match: it searches GitHub for the names seen on screen and
   takes a repository whose name is exactly one of them. Still nothing: the link stays,
   marked «not checked against the video», and the page says so.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import tempfile
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .safety import _get

log = logging.getLogger("tiktokpars.distill.main_link")

SWIFT_SRC = Path(__file__).with_name("assets") / "ocr.swift"
MAX_FRAMES = 16
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_GH_RE = re.compile(r"^https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", re.IGNORECASE)
# Words seen on screen that are never a product name.
_STOP = {
    "the", "and", "for", "with", "that", "this", "your", "from", "just", "what", "have", "will",
    "are", "you", "its", "into", "about", "only", "then", "than", "when", "they", "them",
    "more", "most", "very", "best", "free", "open", "source", "fully", "multi", "model", "chat",
    "interface", "built", "hackers", "system", "post", "training", "layer", "research",
    "cognition", "control", "liberated", "guys", "fact", "hype", "dropped", "claude", "gemini",
    "openai", "chatgpt", "google", "github", "repo", "code", "video", "tiktok", "follow",
    "like", "comment", "share", "subscribe", "link", "bio", "here", "now", "new", "how", "why",
    "who", "all", "can", "not", "but", "out", "get", "got", "use", "using",
}


def norm(text: str) -> str:
    """Lower case, look-alike digits undone, only letters and digits left."""
    return re.sub(r"[^a-zа-я0-9]", "", str(text or "").lower().translate(_LEET))


# --- 1. text on screen -----------------------------------------------------------------


def ocr_binary(cache_dir: Path) -> Path | None:
    """The compiled OCR helper; built on first use (swiftc ships with the Mac's tools)."""
    if not SWIFT_SRC.exists() or not shutil.which("swiftc"):
        return None
    digest = hashlib.sha1(SWIFT_SRC.read_bytes()).hexdigest()[:10]
    out = Path(cache_dir) / f"ocr-{digest}"
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["swiftc", "-O", str(SWIFT_SRC), "-o", str(out)], check=True,
                       capture_output=True, timeout=300)
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("OCR helper did not build: %s", exc)
        return None
    return out


def ocr_images(binary: Path, images: list[Path]) -> str:
    """Text lines macOS recognises in the images, duplicates dropped, in order."""
    if not images:
        return ""
    try:
        proc = subprocess.run([str(binary), *map(str, images)], capture_output=True, text=True,
                              timeout=180, check=False)
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("OCR failed: %s", exc)
        return ""
    seen, lines = set(), []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("== ") or norm(line) in seen:
            continue
        seen.add(norm(line))
        lines.append(line)
    return "\n".join(lines)


def screen_text(thumb: str | None, media: str | None, cache_dir: Path,
                duration: float | None = None) -> str:
    """Text on the thumbnail and, when the video file is here, on up to 16 frames."""
    binary = ocr_binary(cache_dir)
    if binary is None:
        return ""
    images = [Path(thumb)] if thumb and Path(thumb).exists() else []
    tmp = None
    if media and Path(media).exists() and shutil.which("ffmpeg"):
        tmp = Path(tempfile.mkdtemp(prefix="screen-", dir=cache_dir))
        every = max(2.0, (duration or 60) / MAX_FRAMES)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-i", media, "-vf", f"fps=1/{every:.2f}",
                        "-frames:v", str(MAX_FRAMES), str(tmp / "f%03d.jpg")],
                       capture_output=True, timeout=180, check=False)
        images += sorted(tmp.glob("f*.jpg"))
    try:
        return ocr_images(binary, images)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


# --- 2. does the main link match the video? ----------------------------------------------


def candidate_names(screen: str, title: str = "", description: str = "") -> list[str]:
    """Words from the screen and the title that look like a product name: letters mixed
    with digits (G0DM0D3), CamelCase (OmniRoute), or an owner/repo pair."""
    out: list[str] = []
    text = f"{screen}\n{title}\n{description}"
    for m in re.finditer(r"\b([\w.-]+/[\w.-]+)\b", text):
        if "/" in m.group(1) and not m.group(1).startswith(("http", "www")) and len(m.group(1)) > 4:
            out.append(m.group(1))
    for word in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{3,}|[0-9][A-Za-z0-9]{3,}", text):
        w = word.strip(".-_")
        mixed = bool(re.search(r"[A-Za-z]", w) and re.search(r"[0-9]", w))
        camel = bool(re.search(r"[a-z][A-Z]", w))
        caps = w.isupper() and len(w) >= 5
        if (mixed or camel or caps) and norm(w) not in _STOP and len(norm(w)) >= 4:
            out.append(w)
    seen, uniq = set(), []
    for w in out:
        if norm(w) not in seen:
            seen.add(norm(w))
            uniq.append(w)
    # owner/repo first, then names mixing letters and digits (G0DM0D3), then the rest
    rank = lambda w: 0 if "/" in w else 1 if re.search(r"\d", w) and re.search(r"[A-Za-z]", w) else 2
    return sorted(uniq, key=rank)[:6]


def matches_video(url: str, *texts: str) -> bool:
    """The repo's name (or owner/repo) is written in the video: on screen, title, speech."""
    m = _GH_RE.match(url or "")
    if not m:
        host = re.sub(r"^https?://(www\.)?", "", url or "").split("/")[0]
        name = host.rsplit(".", 2)[-2] if host.count(".") >= 1 else host
        names = [name]
    else:
        names = [m.group(2).removesuffix(".git"), f"{m.group(1)}{m.group(2)}"]
    blob = norm(" ".join(texts))
    return any(len(norm(n)) >= 4 and norm(n) in blob for n in names)


def spellings(name: str) -> list[str]:
    """The name as seen, with look-alike digits for letters, and with letters for digits."""
    to_digits = name.translate(str.maketrans({"o": "0", "O": "0", "e": "3", "E": "3", "i": "1", "I": "1"}))
    to_letters = name.translate(str.maketrans({"0": "O", "3": "E", "1": "I", "4": "A", "5": "S"}))
    out = []
    for v in (name, to_digits, to_letters):
        if v not in out:
            out.append(v)
    return out


def find_on_github(names: list[str], get: Callable[[str], bytes | None] = _get) -> dict[str, str] | None:
    """A repository whose name is exactly one of the names seen in the video (most stars)."""
    for name in names:
        if "/" in name:
            raw = get(f"https://api.github.com/repos/{name}")
            meta = json.loads(raw) if raw else None
            if isinstance(meta, dict) and meta.get("html_url"):
                return {"url": meta["html_url"], "title": meta.get("full_name") or name, "name": name}
            continue
        # GitHub search does not treat G0DM0D3 and GODMOD3 as one word: ask for both spellings
        items: list[dict[str, Any]] = []
        for variant in spellings(name):
            q = urllib.parse.quote(f"{variant} in:name")
            raw = get(f"https://api.github.com/search/repositories?per_page=10&sort=stars&q={q}")
            try:
                items += (json.loads(raw) if raw else {}).get("items") or []
            except ValueError:
                pass
        exact = [it for it in items if norm(it.get("name")) == norm(name)]
        if exact:
            best = max(exact, key=lambda it: it.get("stargazers_count") or 0)
            return {"url": best["html_url"], "title": best.get("full_name") or name, "name": name}
    return None


def settle(data: dict[str, Any], screen: str, title: str = "", description: str = "",
           transcript: str = "", get: Callable[[str], bytes | None] = _get) -> dict[str, Any]:
    """Check ``data['main']`` against the video and fix it from the screen when it is wrong.
    Writes ``data['main_check'] = {verified, how}`` and returns ``data``."""
    main = data.get("main") if isinstance(data.get("main"), dict) else {}
    url = str(main.get("url") or "")
    texts = (screen, title, description, transcript)
    if url and matches_video(url, *texts):
        data["main_check"] = {"verified": True, "how": "название совпадает с тем, что в видео"}
        return data
    names = candidate_names(screen, title, description)
    found = find_on_github(names, get) if names else None
    if found:
        before = url
        data["main"] = {"title": found["title"], "url": found["url"]}
        data["main_check"] = {"verified": True,
                              "how": f"найдено на GitHub по названию с экрана «{found['name']}»"
                              + (f"; модель предлагала {before} — не совпало с видео" if before else "")}
        return data
    data["main_check"] = {"verified": False,
                          "how": "не сверено: такого названия нет ни на экране, ни в заголовке, ни в речи"
                          if url else "главная ссылка не найдена"}
    return data
