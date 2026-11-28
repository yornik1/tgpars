"""Is it safe? Two quick checks shown next to every prototype and every repo link.

``scan_code(folder)`` reads a prototype's own files for things a small local tool has no
business doing (wiping files, reading keys, piping downloads into a shell, sending data out).
``check_repo(url)`` looks at a GitHub repository from a video without cloning it: its age and
stars, install hooks in package.json / setup.py, and «curl … | sh» style install lines in
the README. Neither is an audit: both say plainly what they looked at.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import time
import tokenize
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VERDICTS = ("clean", "warn", "danger", "unknown")

# Rules look at the CODE of a line (strings and comments taken out), so a scanner that lists
# «curl | sh» or «eval(» as patterns to look for is not taken for doing it. Rules that need a
# path or a URL also look at the whole line, but only when its code really opens or runs it.
_I = re.IGNORECASE
# (level, code-pattern, whole-line pattern or None, what it means in plain words)
_CODE_RULES: list[tuple[str, re.Pattern[str], re.Pattern[str] | None, str]] = [
    ("danger", re.compile(r"\brmtree\s*\(|\bsubprocess\b|\bos\.system\b"),
     re.compile(r"rm\s+-rf\s+[~/$]|rmtree\(\s*(Path\.home|os\.path\.expanduser|['\"]/['\"]|['\"]~)"),
     "удаляет папки вне своей"),
    ("danger", re.compile(r"\b(subprocess|os\.system|os\.popen|Popen|check_output|run)\b"),
     re.compile(r"(curl|wget)[^\n|]*\|\s*(sudo\s+)?(ba|z)?sh\b|iwr[^\n|]*\|\s*iex", _I),
     "скачивает и сразу запускает чужой скрипт"),
    ("danger", re.compile(r"(?<![\w.$])(exec|eval)\s*\(\s*(\w+\.)*(b64decode|decompress|loads|urlopen|get)\b"),
     None, "запускает скрытый или скачанный код"),
    ("danger", re.compile(r"\b(open|read_text|read_bytes|copy|copyfile|connect|subprocess|run|Popen|glob)\b"),
     re.compile(r"Login Data|Cookies\.binarycookies|wallet\.dat|/Keychains/|"
                r"security\s+find-(generic|internet)-password", _I),
     "лезет в пароли, куки браузера или кошельки"),
    ("warn", re.compile(r"\b(open|read_text|read_bytes|expanduser|glob|Path)\b"),
     re.compile(r"\.ssh/|id_rsa|id_ed25519|\.aws/credentials|\.netrc|\.zshrc|\.bashrc|\.env['\"]", _I),
     "читает файлы, где обычно лежат ключи (чтобы проверить их — смотри, куда он их потом отправляет)"),
    ("warn", re.compile(r"\bos\.system\b|\bshell\s*=\s*True"), re.compile(r"pip\s+install|npm\s+install|brew\s+install|.*"),
     "запускает команды оболочки"),
    ("warn", re.compile(r"(?<![\w.$])(eval|exec)\s*\("), None, "выполняет код из строки (например, код, написанный моделью)"),
]
_POST_RE = re.compile(r"method\s*=\s*['\"](POST|PUT)['\"]|requests\.(post|put)\(", _I)
_URL_RE = re.compile(r"https?://([a-z0-9.-]+)", _I)
_LOCAL = ("127.0.0.1", "localhost", "0.0.0.0")
# Known model and code services: talking to them is what these prototypes are for.
_KNOWN_HOSTS = ("api.anthropic.com", "api.openai.com", "openrouter.ai", "api.groq.com", "api.mistral.ai",
                "generativelanguage.googleapis.com", "api.deepseek.com", "huggingface.co", "api.github.com",
                "github.com", "raw.githubusercontent.com", "api.together.xyz", "api.fireworks.ai",
                "hn.algolia.com", "hacker-news.firebaseio.com", "www.reddit.com", "pypi.org")
_NOT_HOSTS = ("www.w3.org", "w3.org", "schema.org", "example.com", "example.org")
_CODE_EXT = {".py", ".js", ".mjs", ".ts", ".sh", ".html", ".htm"}
_JS_STR = re.compile(r"(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)")


def _code_lines(path: Path, text: str) -> list[str]:
    """Each line with its strings and comments blanked out (Python by its tokenizer)."""
    lines = text.splitlines()
    if path.suffix == ".py":
        out = [list(x) for x in lines]
        blank = {tokenize.STRING, tokenize.COMMENT}
        for name in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END"):
            if hasattr(tokenize, name):
                blank.add(getattr(tokenize, name))
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type not in blank:
                    continue
                (r0, c0), (r1, c1) = tok.start, tok.end
                for row in range(r0, r1 + 1):
                    if not 0 < row <= len(out):
                        continue
                    line = out[row - 1]
                    lo = c0 if row == r0 else 0
                    hi = c1 if row == r1 else len(line)
                    line[lo:hi] = " " * max(0, min(hi, len(line)) - lo)
            return ["".join(x) for x in out]
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
    if path.suffix == ".sh":
        return [re.sub(r"(^|\s)#.*$", "", x) for x in lines]
    return [re.sub(r"//.*$", "", _JS_STR.sub('""', x)) for x in lines]


def scan_code(folder: Path) -> dict[str, Any]:
    """A prototype's own files against the rules above. Findings name the file and line."""
    folder = Path(folder)
    findings: list[dict[str, Any]] = []
    files = [p for p in sorted(folder.rglob("*")) if p.is_file() and p.suffix.lower() in _CODE_EXT
             and "__pycache__" not in p.parts and "node_modules" not in p.parts]
    hosts: set[str] = set()
    for path in files[:200]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:400_000]
        except OSError:
            continue
        rel = str(path.relative_to(folder))
        code = _code_lines(path, text)
        for n, line in enumerate(text.splitlines(), 1):
            part = code[n - 1] if n - 1 < len(code) else ""
            for level, code_rule, line_rule, what in _CODE_RULES:
                if code_rule.search(part) and (line_rule is None or line_rule.search(line)):
                    findings.append({"level": level, "what": what, "file": rel, "line": n,
                                     "code": line.strip()[:160]})
                    break
        if path.suffix == ".py" and _POST_RE.search(text):
            hosts |= {h.lower() for h in _URL_RE.findall(text)
                      if h.lower() not in _LOCAL + _KNOWN_HOSTS + _NOT_HOSTS
                      and not h.lower().endswith((".invalid", ".example", ".test"))}
    if hosts:
        findings.append({"level": "warn", "what": "отправляет данные в интернет: " + ", ".join(sorted(hosts)[:5]),
                         "file": "", "line": 0, "code": ""})
    # one line per kind of problem is enough to read; keep the first place it happens
    seen, short = set(), []
    for f in sorted(findings, key=lambda f: f["level"] != "danger"):
        if f["what"] not in seen:
            seen.add(f["what"])
            short.append(f)
    verdict = ("danger" if any(f["level"] == "danger" for f in short)
               else "warn" if short else "clean")
    return {"verdict": verdict, "files": len(files), "findings": short[:8]}


# --- a repository from the video -----------------------------------------------------

_GH_RE = re.compile(r"^https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", re.IGNORECASE)
_INSTALL_PIPE = re.compile(r"(curl|wget)[^\n|`]*\|\s*(sudo\s+)?(ba|z)?sh\b|iwr[^\n|`]*\|\s*iex", re.IGNORECASE)
_SCARY_README = re.compile(r"disable (your )?(antivirus|defender|gatekeeper)|отключи\w* антивирус|"
                           r"password[- ]protected (zip|archive)|архив с паролем", re.IGNORECASE)
_HOOKS = ("preinstall", "install", "postinstall", "prepare")


def _gh_api(url: str, timeout: float = 20) -> bytes | None:
    """api.github.com through the logged-in ``gh`` CLI: 5000 requests an hour instead of 60."""
    gh = shutil.which("gh") or next((p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh")
                                     if Path(p).exists()), None)
    if not gh:
        return None
    try:
        proc = subprocess.run([gh, "api", url.removeprefix("https://api.github.com/")],
                              capture_output=True, timeout=timeout, check=False)
    except (subprocess.SubprocessError, OSError):
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout else None


def _get(url: str, timeout: float = 10) -> bytes | None:
    if url.startswith("https://api.github.com/"):
        via_gh = _gh_api(url)
        if via_gh is not None:
            return via_gh
    req = urllib.request.Request(url, headers={"User-Agent": "tiktokpars-repo-check",
                                               "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(600_000)
    except Exception:  # noqa: BLE001 - offline, 404, rate limit: just «not checked»
        return None


def check_repo(url: str, get: Callable[[str], bytes | None] = _get) -> dict[str, Any] | None:
    """A quick look at a GitHub repo; None for links that are not GitHub repositories."""
    m = _GH_RE.match(url or "")
    if not m:
        return None
    owner, name = m.group(1), re.sub(r"\.git$", "", m.group(2))
    now = datetime.now(UTC)
    out: dict[str, Any] = {"url": f"https://github.com/{owner}/{name}", "at": now.isoformat(timespec="seconds")}
    raw = get(f"https://api.github.com/repos/{owner}/{name}")
    meta = json.loads(raw) if raw else None
    if not isinstance(meta, dict) or "full_name" not in meta:
        return {**out, "verdict": "unknown", "why": ["GitHub не ответил — не проверено"]}
    branch = meta.get("default_branch") or "main"
    stars = int(meta.get("stargazers_count") or 0)
    try:
        age_days = (now - datetime.fromisoformat(meta["created_at"])).days
    except (KeyError, ValueError):
        age_days = 0
    why: list[str] = []
    level = "clean"

    def raise_to(new: str) -> None:
        nonlocal level
        order = {"clean": 0, "warn": 1, "danger": 2}
        level = new if order[new] > order[level] else level

    stars_txt = f"{stars // 1000} тыс. звёзд" if stars >= 1000 else f"{stars} звёзд"
    why.append(f"{stars_txt}, создан {age_days} дн. назад" + (", архив" if meta.get("archived") else ""))
    if age_days < 30 and stars < 50:
        raise_to("warn")
        why.append("совсем новый и почти без звёзд — так часто выглядят подделки")
    if meta.get("fork"):
        why.append("это форк чужого репозитория — сверь с оригиналом")
        raise_to("warn")
    base = f"https://raw.githubusercontent.com/{owner}/{name}/{branch}/"
    pkg = get(base + "package.json")
    if pkg:
        try:
            scripts = (json.loads(pkg).get("scripts") or {})
        except ValueError:
            scripts = {}
        hooks = {k: v for k, v in scripts.items() if k in _HOOKS}
        if hooks:
            raise_to("warn")
            why.append("при установке сам запускает команды: "
                       + "; ".join(f"{k}: {str(v)[:80]}" for k, v in hooks.items()))
    setup = get(base + "setup.py")
    if setup and re.search(rb"urllib|requests\.|subprocess|os\.system|exec\(", setup):
        raise_to("warn")
        why.append("setup.py ходит в сеть или запускает команды при установке")
    readme = None
    for nm in ("README.md", "readme.md", "README.MD", "README"):
        readme = get(base + nm)
        if readme:
            break
    text = (readme or b"").decode("utf-8", errors="replace")
    if _INSTALL_PIPE.search(text):
        raise_to("warn")
        why.append("установка через «скачать и сразу запустить» (curl | sh) — скрипт стоит прочитать")
    if _SCARY_README.search(text):
        raise_to("danger")
        why.append("просит отключить антивирус или прислать архив с паролем")
    if level == "warn" and stars >= 5000 and age_days >= 180 and not meta.get("fork"):
        # an install script in a big, long-lived project is ordinary practice, not a red flag
        level = "clean"
        why.append("проект большой и давний: такой способ установки у него обычный")
    elif level == "clean":
        why.append("установочных скриптов и опасных инструкций не нашли")
    return {**out, "verdict": level, "why": why, "stars": stars, "age_days": age_days}


def check_links(links: list[dict[str, str]], get: Callable[[str], bytes | None] = _get,
                pause: float = 0.0) -> dict[str, dict[str, Any]]:
    """``check_repo`` for each GitHub link; keyed by the link's url."""
    out = {}
    for r in links:
        res = check_repo(r.get("url", ""), get)
        if res is not None:
            out[r["url"]] = res
            if pause:
                time.sleep(pause)
    return out
