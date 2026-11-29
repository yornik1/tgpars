"""«Прототипы»: the prototypes the pipeline built, listed and opened on the site itself.

Each prototype is a folder ``prototypes/NNN-slug/`` with a stdlib ``server.py`` whose
``BaseHTTPRequestHandler`` subclass serves its one screen and its ``/api/...``. No
server is started for it: ``/p/<slug>/...`` on the site's own port runs that handler
class in this process on an in-memory socket (the module is imported on the
first visit and again whenever its server.py changes). The prototype's pages use absolute paths (``fetch("/api/run")``), so its
HTML gets a small script that puts ``/p/<slug>`` in front of them.
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import re
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Analysis, Video, iso_utc
from ..distill.poc import readme_bits, video_links
from ..distill.safety import scan_code

log = logging.getLogger("tiktokpars.web.protos")

_FOLDER_RE = re.compile(r"^(\d{3})-([a-z0-9-]+)$")
HANDLER_TIMEOUT_S = 120.0
SITE_PORT = 8765  # the site's fixed port (AGENTS.md); prototypes answer on it
_DROP_HEADERS = {"content-length", "connection", "server", "date", "transfer-encoding",
                 "keep-alive"}


class ProtoError(RuntimeError):
    pass


# --- serving a prototype's handler in-process -----------------------------------------


class _Socket:
    """Enough of a socket for StreamRequestHandler: one request in, the reply collected."""

    def __init__(self, request: bytes) -> None:
        self._in = io.BytesIO(request)
        self.out = io.BytesIO()

    def makefile(self, mode: str, *args: Any, **kwargs: Any) -> io.BytesIO:
        return self._in if "r" in mode else self.out

    def sendall(self, data: bytes) -> None:
        self.out.write(data)

    def settimeout(self, *_: Any) -> None:
        pass

    def setsockopt(self, *_: Any) -> None:
        pass

    def getsockname(self) -> tuple[str, int]:
        return ("127.0.0.1", 0)

    def close(self) -> None:
        pass

    def shutdown(self, *_: Any) -> None:
        pass


def path_script(prefix: str) -> str:
    """Put ``prefix`` in front of the page's absolute same-site paths at run time.
    Anything inside ``[data-site]`` (our bar on top) links to the site itself and is left alone."""
    p = json.dumps(prefix)
    return ("<script>(()=>{const P=" + p + ";const fix=(u)=>typeof u==='string'&&u.startsWith('/')"
            "&&!u.startsWith('//')&&!u.startsWith(P+'/')&&u!==P?P+u:u;"
            "const f=window.fetch;window.fetch=(u,o)=>f(u instanceof Request?u:fix(u),o);"
            "const xo=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u,...r)"
            "{return xo.call(this,m,fix(u),...r)};"
            "if(window.EventSource){const E=window.EventSource;window.EventSource=function(u,o)"
            "{return new E(fix(u),o)};}"
            "const wo=window.open;window.open=(u,...r)=>wo.call(window,fix(u),...r);"
            "const fixEl=(el)=>{if(el.closest&&el.closest('[data-site]'))return;"
            "for(const a of ['href','src','action']){const v=el.getAttribute&&"
            "el.getAttribute(a);if(v&&fix(v)!==v)el.setAttribute(a,fix(v));}};"
            "new MutationObserver((ms)=>ms.forEach((m)=>m.addedNodes.forEach((n)=>{if(n.nodeType===1)"
            "{fixEl(n);n.querySelectorAll&&n.querySelectorAll('[href],[src],[action]').forEach(fixEl);}"
            "}))).observe(document.documentElement,{childList:true,subtree:true});"
            "document.addEventListener('DOMContentLoaded',()=>document.querySelectorAll("
            "'[href],[src],[action]').forEach(fixEl));})();</script>")


_ATTR_RE = re.compile(r"""(\s(?:href|src|action)=["'])/(?!/)""")


def rewrite_html(html: str, prefix: str) -> str:
    html = _ATTR_RE.sub(lambda m: m.group(1) + prefix + "/", html)
    script = path_script(prefix)
    m = re.search(r"<head[^>]*>", html, re.IGNORECASE)
    return html[:m.end()] + script + html[m.end():] if m else script + html


def parse_reply(raw: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        return 502, [("content-type", "text/plain; charset=utf-8")], b"bad reply from prototype"
    headers = []
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers.append((name.strip(), value.strip()))
    return status, headers, body


STATUS_LABEL = {"real": ("✅", "Работает на настоящих данных"),
                "partial": ("◐", "Частично настоящее"),
                "demo": ("⚠️", "Демо: данные выдуманы, ответа на вопрос нет")}


def _esc(text: Any) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


_RUN_HINT = re.compile(
    r"server\.py|\.py\b|\.sh\b|127\.0\.0\.1|localhost|порт|python3?\b|\bnpx\b|\bexport\b|\bchmod\b"
    r"|\bcd\s|\bpip\b|терминал|командн|запуст\w*\s+(сервер|скрипт)", re.IGNORECASE)


def without_commands(text: str) -> str:
    """Drop the sentences that tell the person to run something: the page is already open."""
    parts = re.split(r"(?<=[.;!?])\s+", str(text or "").strip())
    return " ".join(x for x in parts if x and not _RUN_HINT.search(x)).strip()


def _when(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso).astimezone()
    except (TypeError, ValueError):
        return ""
    months = ("янв.", "февр.", "марта", "апр.", "мая", "июня", "июля", "авг.", "сент.", "окт.", "нояб.", "дек.")
    return f"{dt.day} {months[dt.month - 1]}, {dt:%H:%M}"


_CHIP = {"clean": ("#3ecf8e", "🛡 вредоносного не найдено"), "warn": ("#e0b341", "⚠️ осторожно"),
         "danger": ("#ff6b5b", "⛔ опасно"), "unknown": ("#8d9097", "❔ не проверено")}


def safety_chip(check: dict[str, Any] | None) -> str:
    color, text = _CHIP.get((check or {}).get("verdict") or "unknown", _CHIP["unknown"])
    title = _esc("; ".join((check or {}).get("why") or []) or "репозиторий ещё не проверяли")
    return (f'<b title="{title}" style="color:{color};border:1px solid {color};border-radius:6px;'
            f'padding:1px 7px;font-size:13px;white-space:nowrap">{text}</b>')


def code_line(check: dict[str, Any] | None) -> str:
    """«Is the prototype's own code safe?» — one bold coloured line, seen at once."""
    if not check:
        return ""
    verdict = check.get("verdict")
    if verdict == "clean":
        color, text = "#3ecf8e", f"🛡 Код прототипа проверен: вредоносного не найдено ({check.get('files', 0)} файлов)"
    else:
        color = "#ff6b5b" if verdict == "danger" else "#e0b341"
        what = "; ".join(f'{f["what"]}' + (f' ({f["file"]}:{f["line"]})' if f.get("file") else "")
                         for f in check.get("findings") or [])
        text = f"{'⛔' if verdict == 'danger' else '⚠️'} Код прототипа: {what}"
    return f'<div style="margin-top:8px;font-size:15px;font-weight:700;color:{color}">{_esc(text)}</div>'


def report_html(slug: str, report: dict[str, Any] | None) -> str:
    """The bar on top of a prototype's own page: the way back and the video it came from,
    then real or demo, the question and the answer."""
    report = report or {}
    link = "color:#8ab4ff;text-decoration:none"
    url = str(report.get("video_url") or "")
    if url.startswith(("http://", "https://")):
        video = (f'по видео: <a href="{_esc(url)}" target="_blank" rel="noopener" style="{link}">'
                 f'{_esc(report.get("headline") or "открыть видео")} ↗</a>')
    else:
        video = f'по видео: {_esc(report["headline"])}' if report.get("headline") else ""
    links = report.get("links") or video_links(None, report)
    repos = " · ".join(f'<a href="{_esc(r["url"])}" target="_blank" rel="noopener" style="{link}">'
                       f'{_esc(r["short"])} ↗</a> ' + ('<b style="color:#e0b341">⚠ не сверено с видео</b> ' if r.get("unverified") else "")
                       + safety_chip(r.get("check")) for r in links)
    first_why = next(("; ".join(r["check"]["why"]) for r in links if (r.get("check") or {}).get("why")), "")
    repo_line = (f'<div style="margin-top:8px;font-size:16px">🔗 Из видео: {repos}</div>'
                 + (f'<div style="color:#aab;font-size:13px;margin-top:2px">{_esc(first_why)}</div>' if first_why else "")
                 ) if repos else ""
    ws = (links[0].get("web_safety") if links else None) or {}
    if ws:
        color = _CHIP.get(ws.get("verdict"), _CHIP["unknown"])[0]
        repo_line += (f'<div style="font-size:13px;color:#aab;margin-top:4px"><b style="color:{color}">'
                      f'🔎 проверка в вебе: {_esc(ws.get("word"))}</b> {_esc(ws.get("why"))}</div>')
    repo_line = code_line(report.get("code_check")) + repo_line
    # location.origin + /api/...: an absolute URL, so the page's path fixer leaves it alone.
    def reveal(where: str, text: str) -> str:
        js = (f"fetch(location.origin+'/api/protos/{_esc(slug)}/reveal',{{method:'POST',"
              f"headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{where:'{where}'}})}})"
              f".then(r=>r.ok||r.text().then(t=>alert(t)));return false")
        return f'<a href="#" onclick="{js}" style="{link}">{text}</a>'
    nav = (f'<div style="display:flex;gap:16px;justify-content:space-between;flex-wrap:wrap;color:#aab">'
           f'<span><a href="/#protos/{_esc(slug)}" style="{link}">← к прототипам</a> · '
           f'<a href="/#feed" style="{link}">лента</a> · '
           + (f'<a href="{_esc(report["card_url"])}" style="{link}">📄 карточка видео</a> · '
              if report.get("card_url") else "")
           + f'{reveal("folder", "📂 папка")} · '
           f'{reveal("terminal", "⌨️ терминал")}</span><span>{video}</span></div>')
    style = ("font:15px/1.45 -apple-system,system-ui,sans-serif;background:#16181c;color:#e8e8ea;"
             "border-bottom:1px solid #2c2e33;padding:12px 18px;position:relative;z-index:99999")
    if not report.get("answer"):
        return f'<div data-site style="{style}">{nav}{repo_line}</div>'
    icon, label = STATUS_LABEL.get(report.get("status"), STATUS_LABEL["demo"])
    if report.get("status") == "partial" and re.match(r"Ответа (пока )?нет", str(report.get("answer"))):
        icon, label = "▶", "Работает, ответа пока нет: нажмите кнопку ниже"
    color = {"real": "#3ecf8e", "partial": "#e0b341"}.get(report.get("status"), "#ff8a65")
    fake_text, use_text = without_commands(report.get("fake")), without_commands(report.get("use"))
    fake = (f'<div style="margin-top:6px;color:#aab">Что выдумано и как сделать настоящим: '
            f'{_esc(fake_text)}</div>') if fake_text else ""
    use = f'<div style="margin-top:6px;color:#aab">Как пользоваться: {_esc(use_text)}</div>' if use_text else ""
    when = _when(report.get("at") or "")
    stamp = (f'<span style="color:#778;font-weight:400;font-size:13px"> · отчёт от {when}; '
             f'если запускали на странице ещё раз, свежие числа ниже на самой странице</span>') if when else ""
    return (f'<div data-site style="{style}">{nav}'
            f'<div style="margin-top:8px"><b style="color:{color}">{icon} {_esc(label)}</b>{stamp}</div>'
            f'<div style="margin-top:4px;color:#aab">Вопрос: {_esc(report.get("question"))}</div>'
            f'<div style="margin-top:2px;font-size:17px"><b>{_esc(report.get("answer"))}</b></div>{repo_line}'
            f'{fake}{use}</div>')


def with_report(html: str, slug: str, report: dict[str, Any] | None) -> str:
    bar = report_html(slug, report)
    m = re.search(r"<body[^>]*>", html, re.IGNORECASE)
    return html[:m.end()] + bar + html[m.end():] if m else bar + html


class ProtoServer:
    """Lists prototypes and answers ``/p/<slug>/...`` with their own handler classes."""

    def __init__(self, root: Path, sessions: Any = None) -> None:
        self.root = root
        self.sessions = sessions  # for the report shown on top of a prototype's page
        self._handlers: dict[str, tuple[int, type[BaseHTTPRequestHandler]]] = {}  # slug → (mtime, class)
        self._scans: dict[str, tuple[int, dict[str, Any]]] = {}  # slug → (newest mtime, scan)
        self._lock = threading.Lock()

    def folders(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        if not self.root.is_dir():
            return out
        for p in sorted(self.root.iterdir()):
            m = _FOLDER_RE.match(p.name)
            if m and p.is_dir() and (p / "server.py").is_file():
                out[m.group(2)] = p
        return out

    def listing(self, session: Session) -> list[dict[str, Any]]:
        cards: dict[str, tuple[Analysis, dict[str, Any]]] = {}
        for a in session.scalars(select(Analysis).where(Analysis.kind == "poc")):
            data = json.loads(a.json or "{}")
            if data.get("slug"):
                cards[data["slug"]] = (a, data)
        ids = [a.video_id for a, _ in cards.values()]
        videos = {v.video_id: v for v in session.scalars(select(Video).where(Video.video_id.in_(ids)))}
        digs = {d.video_id: json.loads(d.json or "{}") for d in session.scalars(
            select(Analysis).where(Analysis.kind == "dig", Analysis.video_id.in_(ids)))}
        out = []
        for slug, folder in self.folders().items():
            a, data = cards.get(slug, (None, {}))
            video = videos.get(a.video_id) if a else None
            title, what, readme = readme_bits(folder)
            out.append({
                "slug": slug, "n": int(folder.name[:3]),
                "title": data.get("title") or title or (a.headline if a else slug),
                "result": data.get("result") or what or data.get("summary") or "",
                "try": data.get("try") or "",
                "report": data.get("report") or None,
                "hidden": bool(data.get("hidden")),
                "check": {k: (data.get("check") or {}).get(k) for k in ("ok", "seconds")}
                if data.get("check") else None,
                "summary": data.get("summary") or "", "next": data.get("next") or "",
                "readme": readme[:6000],
                "video_id": a.video_id if a else None,
                "headline": a.headline if a else None,
                "video_url": video.url if video else None,
                "card_url": f"/#card/{a.video_id}" if a else None,
                "links": video_links(digs.get(a.video_id) if a else None, data.get("report")),
                "code_check": self.code_check(slug, folder),
                "username": video.username if video else None,
                "created_at": iso_utc(a.created_at) if a else None,
                "folder": str(folder), "url": f"/p/{slug}/",
            })
        return sorted(out, key=lambda r: r["n"], reverse=True)

    def code_check(self, slug: str, folder: Path) -> dict[str, Any]:
        """``safety.scan_code`` of the prototype's files, redone only when a file changes."""
        stamp = max((p.stat().st_mtime_ns for p in folder.rglob("*") if p.is_file()), default=0)
        cached = self._scans.get(slug)
        if cached and cached[0] == stamp:
            return cached[1]
        result = scan_code(folder)
        self._scans[slug] = (stamp, result)
        return result

    def _row(self, session: Session, slug: str) -> Analysis | None:
        for a in session.scalars(select(Analysis).where(Analysis.kind == "poc",
                                                        Analysis.json.like(f'%"slug": "{slug}"%'))):
            if json.loads(a.json or "{}").get("slug") == slug:
                return a
        return None

    def report(self, slug: str) -> dict[str, Any] | None:
        """The report plus the video it came from (for the bar on top of the page)."""
        if self.sessions is None:
            return None
        with self.sessions() as session:
            a = self._row(session, slug)
            if a is None:
                return None
            video = session.get(Video, a.video_id)
            out = dict(json.loads(a.json or "{}").get("report") or {})
            out["headline"] = a.headline
            out["video_url"] = video.url if video else None
            out["card_url"] = f"/#card/{a.video_id}"
            dig = session.scalar(select(Analysis).where(Analysis.video_id == a.video_id,
                                                        Analysis.kind == "dig"))
            out["links"] = video_links(json.loads(dig.json or "{}") if dig else None, out)
            folder = self.folders().get(slug)
            if folder is not None:
                out["code_check"] = self.code_check(slug, folder)
            return out

    def set_hidden(self, slugs: list[str], hidden: bool) -> int:
        """«Скрыть» / «Вернуть»: a flag in the prototype's analysis; its folder stays."""
        n = 0
        with self.sessions() as session:
            for slug in slugs:
                a = self._row(session, slug)
                if a is None:
                    continue
                data = json.loads(a.json or "{}")
                data["hidden"] = hidden
                a.json = json.dumps(data, ensure_ascii=False)
                n += 1
            session.commit()
        return n

    def handler(self, slug: str) -> type[BaseHTTPRequestHandler]:
        """The prototype's handler class. Its server.py is imported once and again only
        after the file changes (a rebuild or a hand edit), so the page never runs stale code."""
        with self._lock:
            folder = self.folders().get(slug)
            if folder is None:
                raise LookupError(f"прототипа {slug} нет")
            stamp = (folder / "server.py").stat().st_mtime_ns if (folder / "server.py").exists() else 0
            cached = self._handlers.get(slug)
            if cached and cached[0] == stamp:
                return cached[1]
            module = self._import(slug, folder)
            classes = [v for v in vars(module).values() if isinstance(v, type)
                       and issubclass(v, BaseHTTPRequestHandler) and v.__module__ == module.__name__]
            if not classes:
                raise ProtoError("в server.py нет обработчика запросов")
            self._handlers[slug] = (stamp, classes[0])
            return classes[0]

    def _import(self, slug: str, folder: Path) -> ModuleType:
        # Its own helper modules (``import agent``) load from its folder; plain names are
        # taken out of sys.modules afterwards so the next prototype's ``agent`` is its own.
        folder = folder.resolve()
        before = set(sys.modules)
        sys.path.insert(0, str(folder))
        old_port = os.environ.get("PORT")
        os.environ["PORT"] = str(SITE_PORT)  # no port scan at import; Host checks see ours
        try:
            spec = importlib.util.spec_from_file_location(f"proto_{slug.replace('-', '_')}",
                                                          folder / "server.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            raise ProtoError(f"server.py не загрузился: {type(exc).__name__}: {exc}") from exc
        finally:
            if old_port is None:
                os.environ.pop("PORT", None)
            else:
                os.environ["PORT"] = old_port
            sys.path.remove(str(folder))
            for name in set(sys.modules) - before:
                path = getattr(sys.modules[name], "__file__", None)
                if path and Path(path).resolve().is_relative_to(folder):
                    sys.modules.pop(name, None)
        if hasattr(module, "PORT"):
            module.PORT = SITE_PORT  # «Host: 127.0.0.1:<PORT>» checks (DNS-rebinding guards)
        return module

    def serve(self, slug: str, method: str, path: str, headers: dict[str, str],
              body: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
        """One HTTP request to the prototype; ``path`` is without the /p/<slug> prefix."""
        handler = self.handler(slug)
        keep = {k: v for k, v in headers.items() if k.lower() not in ("connection", "content-length",
                                                                       "accept-encoding", "host")}
        keep["Host"] = f"127.0.0.1:{SITE_PORT}"  # what its DNS-rebinding guard expects
        lines = [f"{method} {path or '/'} HTTP/1.1", *(f"{k}: {v}" for k, v in keep.items()),
                 f"Content-Length: {len(body)}", "Connection: close", "", ""]
        sock = _Socket("\r\n".join(lines).encode("latin-1") + body)
        server = SimpleNamespace(server_address=("127.0.0.1", SITE_PORT), server_name="127.0.0.1",
                                 server_port=SITE_PORT)
        error: list[BaseException] = []

        def run() -> None:
            try:
                handler(sock, ("127.0.0.1", 0), server)
            except Exception as exc:  # noqa: BLE001 - shown on the page, not a crash
                error.append(exc)

        worker = threading.Thread(target=run, name=f"proto-{slug}", daemon=True)
        worker.start()
        worker.join(HANDLER_TIMEOUT_S)
        if worker.is_alive():
            return 504, [("content-type", "text/plain; charset=utf-8")], \
                "прототип не ответил за 2 минуты".encode()
        raw = sock.out.getvalue()
        if not raw:
            msg = f"прототип упал: {error[0]}" if error else "прототип ничего не ответил"
            return 500, [("content-type", "text/plain; charset=utf-8")], msg.encode()
        status, out_headers, out_body = parse_reply(raw)
        out_headers = [(k, v) for k, v in out_headers if k.lower() not in _DROP_HEADERS]
        ctype = next((v for k, v in out_headers if k.lower() == "content-type"), "")
        if "text/html" in ctype:
            charset = re.search(r"charset=([\w-]+)", ctype)
            text = out_body.decode(charset.group(1) if charset else "utf-8", errors="replace")
            text = rewrite_html(text, f"/p/{slug}")
            if path in ("", "/") or path.startswith("/?"):
                text = with_report(text, slug, self.report(slug))
            out_body = text.encode("utf-8")
            out_headers = [(k, v) for k, v in out_headers if k.lower() != "content-type"]
            out_headers.append(("content-type", "text/html; charset=utf-8"))
        for i, (k, v) in enumerate(out_headers):  # a redirect inside the prototype stays inside
            if k.lower() == "location" and v.startswith("/") and not v.startswith("//"):
                out_headers[i] = (k, f"/p/{slug}{v}")
        return status, out_headers, out_body
