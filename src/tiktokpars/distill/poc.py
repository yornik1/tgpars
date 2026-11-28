"""PoC stage: a small local prototype built by Opus, only after the 🧪 button.

Prototypes live in the burn skill's factory (``prototypes/NNN-slug/`` plus the
``prototypes/factory.db`` registry, driven by ``factory_db.py``), so the burn
factory and this pipeline never build into the same folder. The model gets
Read/Write/Edit inside that folder only (``--restricted``) and no Bash: the
person starts the prototype themselves.

Idempotent: the registry genre is ``tt-<video_id>``, so a second 🧪 or a restart
after a successful claim reuses the same folder instead of failing.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings

MAX_SLUG_TRIES = 9


@dataclass
class Claim:
    id: int
    slug: str
    folder: Path


class FactoryError(RuntimeError):
    pass


REPO_HOSTS = ("github.com", "gitlab.com", "huggingface.co", "codeberg.org", "bitbucket.org",
              "pypi.org", "npmjs.com", "www.npmjs.com", "gitee.com", "sourceforge.net")


_GH_PAGES = re.compile(r"https?://(www\.)?github\.com/(topics|orgs|sponsors|marketplace|features|collections|"
                       r"search|settings|apps|trending|explore|about|pricing)(/|$)", re.IGNORECASE)


WEB_SAFETY = {"чисто": "clean", "осторожно": "warn", "опасно": "danger", "кода нет": "clean"}


def _host(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1).lower() if m else ""


def video_links(dig: dict | None, report: dict | None = None, limit: int = 4) -> list[dict[str, str]]:
    """The repos and tools the video is about, for every place that shows the video: the
    hand-set link (report.source_url) and the dig's «main» first, then repo links it found."""
    dig, report = dig or {}, report or {}
    found: list[dict[str, str]] = []
    if report.get("source_url"):
        found.append({"title": report.get("source_title") or "", "url": report["source_url"]})
    main = dig.get("main") if isinstance(dig.get("main"), dict) else {}
    if main.get("url") and not report.get("source_url"):
        verified = (dig.get("main_check") or {}).get("verified")
        found.append({"title": main.get("title") or "", "url": main["url"],
                      "unverified": verified is False})
    if not report.get("source_url"):  # a hand-set link means the dig picked the wrong repo
        for r in list(dig.get("refs") or []) + list(dig.get("links") or []):
            r = {"url": r, "title": ""} if isinstance(r, str) else (r if isinstance(r, dict) else {})
            if _host(r.get("url", "")) in REPO_HOSTS and not _GH_PAGES.match(r.get("url", "")):
                found.append({"title": r.get("title") or "", "url": r["url"]})
    out, seen = [], set()
    for r in found:
        url = str(r["url"]).strip()
        key = url.rstrip("/").lower()
        gh = re.match(r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", url, re.IGNORECASE)
        if gh:  # an issue or a file of a repo is that repo: one entry per repo
            key = f"github.com/{gh.group(1)}/{gh.group(2)}".lower()
        if not url.startswith(("http://", "https://")) or key in seen:
            continue
        seen.add(key)
        short = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
        if _host(url) == "github.com":
            short = "/".join(short.split("/")[1:3]) or short  # owner/repo
        item = {"url": url, "title": str(r.get("title") or "")[:120], "short": short[:60]}
        if r.get("unverified"):
            item["unverified"] = True  # the page says «не сверено с видео»
        checks = dig.get("repo_check") or {}
        check = checks.get(url) or checks.get(url.rstrip("/"))
        if check:
            item["check"] = {"verdict": check.get("verdict"), "why": check.get("why") or []}
        out.append(item)
    word = dig.get("safety") if isinstance(dig.get("safety"), dict) else {}
    if out and word.get("verdict"):
        out[0]["web_safety"] = {"verdict": WEB_SAFETY.get(str(word["verdict"]).lower(), "unknown"),
                                "word": str(word["verdict"]), "why": str(word.get("why") or "")[:600]}
    return out[:limit]


def slugify(headline: str | None, video_id: str) -> str:
    """Latin words of the headline (tool names usually are) + the video id tail."""
    words = re.findall(r"[a-z0-9]+", (headline or "").lower())
    base = "-".join(words)[:28].strip("-") or "idea"
    return f"{base}-{video_id[-6:]}"


class Factory:
    """Thin wrapper over the burn skill's ``factory_db.py`` CLI."""

    def __init__(self, settings: Settings) -> None:
        self.script = settings.factory_script
        self.root = Path(settings.prototypes_dir)
        self.db = self.root / "factory.db"

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        if not Path(self.script).exists():
            raise FactoryError(f"нет factory_db.py: {self.script}")
        self.root.mkdir(parents=True, exist_ok=True)
        return subprocess.run(
            [sys.executable, self.script, "--db", str(self.db), *args],
            capture_output=True, text=True, timeout=60, check=False,
        )

    def _folder(self, pid: int, slug: str) -> Path:
        return self.root / f"{pid:03d}-{slug}"

    def find(self, genre: str) -> Claim | None:
        res = self._run("list")
        if res.returncode != 0:
            raise FactoryError(res.stderr.strip() or "factory list failed")
        for row in json.loads(res.stdout or "[]"):
            if row.get("genre") == genre:
                return Claim(row["id"], row["slug"], self._folder(row["id"], row["slug"]))
        return None

    def claim(self, video_id: str, headline: str | None, pitch: str = "") -> Claim:
        """Existing claim for this video, or a new one (slug suffix on a collision)."""
        init = self._run("init")
        if init.returncode != 0:
            raise FactoryError(init.stderr.strip() or "factory init failed")
        genre = f"tt-{video_id}"
        found = self.find(genre)
        if found is not None:
            return found
        base = slugify(headline, video_id)
        for n in range(1, MAX_SLUG_TRIES + 1):
            slug = base if n == 1 else f"{base}-{n}"
            res = self._run("claim", "--slug", slug, "--genre", genre, "--lane", "tiktokpars",
                            "--window", "tiktokpars", "--pitch", pitch[:200])
            if res.returncode == 0:
                m = re.search(r"CLAIMED (\d+)-", res.stdout)
                if not m:
                    raise FactoryError(f"unexpected claim output: {res.stdout!r}")
                return Claim(int(m.group(1)), slug, self._folder(int(m.group(1)), slug))
            if "REJECT: genre" in res.stderr:
                # Someone (a parallel run) claimed this video meanwhile: reuse it.
                found = self.find(genre)
                if found is not None:
                    return found
            if "REJECT: slug" not in res.stderr:
                raise FactoryError(res.stderr.strip() or f"claim failed ({res.returncode})")
        raise FactoryError(f"no free slug for {base}")

    def mark(self, slug: str, status: str) -> None:
        self._run("mark", "--slug", slug, "--status", status)


def _first_paragraph(text: str) -> str:
    """The first plain paragraph after the title (skipping headings and lists)."""
    para: list[str] = []
    for line in text.splitlines()[1:]:
        s = line.strip()
        if not s:
            if para:
                break
            continue
        if s.startswith(("#", "-", "*", "|", "```", ">")):
            if para:
                break
            continue
        para.append(s)
    out = re.sub(r"\*\*|`", "", " ".join(para))
    cut = re.search(r"(.{40,}?[.!?])(\s|$)", out)
    return (cut.group(1) if cut else out)[:300]


def readme_bits(folder: Path) -> tuple[str, str, str]:
    """(title, one-line «what it does», the whole README) of a prototype."""
    try:
        text = (folder / "README.md").read_text(encoding="utf-8")
    except OSError:
        return "", "", ""
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    title = first.lstrip("#").strip() if first.lstrip().startswith("#") else ""
    return title, _first_paragraph(text), text
