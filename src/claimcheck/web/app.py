"""FastAPI app: pages are server-rendered Jinja fragments, htmx swaps them in place.

Live updates: every swappable fragment carries `data-key` and `data-sig`. The browser posts the
signatures it currently shows to /poll (and with every action); the server answers with
out-of-band fragments only for the keys whose signature changed.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from claimcheck.models import DB_PATH, OUTCOMES, Channel, Claim, Video, make_sessions

from . import queries as q

HERE = Path(__file__).parent

LABELS = {
    "unchecked": "Не проверено", "queued": "В очереди", "checking": "Проверяется…",
    "confirmed": "Подтверждается", "refuted": "Не подтверждается",
    "contradiction": "Расходится с прежними словами", "unfalsifiable": "Не проверяемо",
    "pending": "Рано судить", "unverified": "Нет данных",
}
TYPE_LABELS = {"prediction": "прогноз", "fact": "факт", "self_reference": "о себе", "opinion": "мнение"}
KIND_LABELS = {"web": "сайт", "own_archive": "прежние слова автора", "price": "цена"}
MIN_PER_CHECK = 1.5


# ---------------------------------------------------------------- formatting helpers

def h(*parts: object) -> str:
    return hashlib.md5("|".join(map(str, parts)).encode()).hexdigest()[:10]


def dom_id(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", raw)


def timecode(sec: int | None) -> str:
    sec = max(int(sec or 0), 0)
    hh, rest = divmod(sec, 3600)
    mm, ss = divmod(rest, 60)
    return f"{hh}:{mm:02d}:{ss:02d}" if hh else f"{mm}:{ss:02d}"


def duration(sec: int | None) -> str:
    if not sec:
        return ""
    return f"{sec // 3600}:{(sec % 3600) // 60:02d}"


def num(n: int | None) -> str:
    return f"{int(n or 0):,}".replace(",", " ")


def date_ru(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        return date.fromisoformat(raw[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return raw


def times_word(n: int) -> str:
    return "раза" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "раз"


def safe_url(url: str | None) -> str | None:
    """Only absolute http(s) URLs may become links."""
    if not url:
        return None
    p = urlparse(url.strip())
    return url.strip() if p.scheme in ("http", "https") and p.netloc else None


def short(text: str | None, n: int = 140) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def yt_link(video_id: str, sec: int) -> str:
    return f"https://www.youtube.com/watch?v={video_id.removeprefix('yt:')}&t={int(sec)}s"


# ---------------------------------------------------------------- view models

def video_view(v: Video, st) -> dict:
    total = sum(st.values())
    checked = sum(n for k, n in st.items() if k in OUTCOMES)
    inflight = st["queued"] + st["checking"]
    if v.extract_status == "queued":
        kind, text = "queued", "в очереди"
    elif v.extract_status == "running":
        kind = "running"
        text = f"выделяем тейки: {v.chunks_done} из {v.chunks_total}" if v.chunks_total else "выделяем тейки…"
    elif v.extract_status == "failed":
        kind, text = "error", "ошибка: " + short(v.extract_error or "причина не указана", 110)
    elif total:
        kind = "ready"
        text = f"тейков: {total} · проверено {checked}"
        if inflight:
            text += f" · проверяется {inflight}"
    elif v.extract_status == "done":
        kind, text = "empty", "тейков не нашли"
    else:
        kind, text = "none", "без тейков"
    return {
        "id": v.id, "dom": dom_id(v.id), "title": v.title, "dur": duration(v.duration),
        "views": num(v.views) if v.views is not None else "", "kind": kind, "text": text,
        "full_error": v.extract_error if kind == "error" else "",
        "can_extract": kind in ("none", "empty", "error"),
        "retry": kind in ("empty", "error"),
        "statuses": " ".join(sorted(k for k, n in st.items() if n)),
        "sig": h(kind, text, " ".join(f"{k}{n}" for k, n in sorted(st.items()))),
        "url": v.url,
    }


def claim_view(c: Claim, video_id: str, evs, flash: bool = False) -> dict:
    return {
        "id": c.id, "t": c.t_start, "tc": timecode(c.t_start), "link": yt_link(video_id, c.t_start),
        "type": c.type, "type_label": TYPE_LABELS.get(c.type, c.type), "text": c.text,
        "quote": c.quote, "status": c.status, "topic": c.topic, "due": date_ru(c.due),
        "due_raw": c.due, "repeats": c.repeats or 1, "times": times_word(c.repeats or 1),
        "checkable": bool(c.checkable), "tickable": bool(c.checkable) and c.status in q.TICKABLE,
        "how": c.how_to_check, "note": c.verdict_note, "flash": flash,
        "evidence": [{"title": e.title, "url": safe_url(e.url), "raw_url": e.url, "quote": e.quote,
                      "note": e.note, "kind": KIND_LABELS.get(e.kind, e.kind)} for e in evs],
        "sig": f"{c.status}:{h(c.status, c.verdict_note, len(evs), c.checked_at, c.text)}",
    }


# ---------------------------------------------------------------- app

def create_app(db_path: Path | None = None) -> FastAPI:
    sessions = make_sessions(Path(db_path) if db_path else DB_PATH)
    env = Environment(loader=FileSystemLoader(HERE / "templates"),
                      autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
    env.globals.update(LABELS=LABELS, TYPE_LABELS=TYPE_LABELS, MIN_PER_CHECK=MIN_PER_CHECK)
    env.filters.update(num=num, urlq=lambda s: quote(s, safe=""))
    M = env.get_template("parts.html").module

    app = FastAPI(title="claimcheck", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.sessions = sessions
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def db() -> Session:
        return sessions()

    # ---- fragment builders: each returns (sig, html)

    def f_chanbar(chs, sel, jobs, oob=False):
        sig = h(sel.id if sel else "", [(c.id, c.title) for c in chs], [(j.id, j.status, j.error) for j in jobs])
        return sig, M.chanbar(chs, sel.id if sel else "", jobs, sig, oob)

    def f_hdr(sel, totals, oob=False):
        sig = h(sel.title, totals["videos"], totals["claims"], totals["checked"])
        return sig, M.hdr(sel, totals, sig, oob)

    def f_sum(totals, oob=False):
        items = [(k, totals["outcomes"].get(k, 0)) for k in OUTCOMES]
        sig = h(items)
        return sig, M.summary(items, totals["checked"], sig, oob)

    def f_foot(s, oob=False):
        st = q.footer_stats(s)
        sig = h(st["calls"], st["tokens"], st["queued"], st["running"], [(j.id, j.error) for j in st["failed"]])
        return sig, M.foot(st, sig, oob)

    def f_videos(vids: list[Video], stats, oob=False):
        views = [video_view(v, stats.get(v.id, q.Counter())) for v in vids]
        sig = h([v.id for v in vids])
        return sig, M.videos(views, sig, oob)

    def f_more(sel, offset, total, oob=False):
        return M.more(sel.id, offset, max(total - offset, 0), oob)

    def f_vs(vv, oob=False):
        return vv["sig"], M.vstate(vv, oob)

    def f_panel(s, video_id, stats_row, oob=False, video: Video | None = None):
        video = video or s.get(Video, video_id)
        if video is None:
            return None
        vv = video_view(video, stats_row)
        claims = q.video_claims(s, video_id)
        evs = q.evidence_for(s, [c.id for c in claims])
        views = [claim_view(c, video_id, evs.get(c.id, [])) for c in claims]
        sig = h([(c["id"], c["checkable"], c["type"]) for c in views], vv["kind"])
        return sig, M.panel(vv, views, sig, oob)

    def f_take(cv, oob=False):
        return cv["sig"], M.take(cv, oob)

    def area_sig(sel, jobs):
        return sel.id if sel else f"none:{bool(jobs)}"

    def f_area(s, chs, sel, jobs, oob=False):
        if sel is None:
            return area_sig(sel, jobs), M.area_empty(bool(jobs), area_sig(sel, jobs), oob)
        stats = q.claim_stats(s, channel_id=sel.id)
        total = q.video_total(s, sel.id)
        totals = q.channel_totals(stats, total)
        vids = q.videos_page(s, sel.id, 0, q.PAGE)
        return area_sig(sel, jobs), M.area(
            sel, f_hdr(sel, totals)[1], f_sum(totals)[1], f_videos(vids, stats)[1],
            f_more(sel, len(vids), total), area_sig(sel, jobs), oob)

    # ---- diff against what the browser shows

    def diff(s: Session, p: dict[str, str], extra: list[str] | None = None) -> HTMLResponse:
        try:
            known: dict[str, str] = json.loads(p.get("sigs") or "{}")
        except ValueError:
            known = {}
        chs = q.channels(s)
        sel = q.pick_channel(chs, p.get("ch"))
        jobs = q.list_jobs_to_show(s, chs)
        out: list[str] = list(extra or [])

        sig, html = f_chanbar(chs, sel, jobs, oob=True)
        if known.get("chanbar") != sig:
            out.append(html)
        sig, html = f_foot(s, oob=True)
        if known.get("foot") != sig:
            out.append(html)

        if known.get("area") != area_sig(sel, jobs):
            out.append(f_area(s, chs, sel, jobs, oob=True)[1])
        elif sel is not None:
            stats = q.claim_stats(s, channel_id=sel.id)
            total = q.video_total(s, sel.id)
            totals = q.channel_totals(stats, total)
            for key, frag in (("hdr", f_hdr(sel, totals, True)), ("sum", f_sum(totals, True))):
                if known.get(key) != frag[0]:
                    out.append(frag[1])
            nv = int(p.get("nv") or 0)
            vids_changed = False
            if "vids" in known:
                ids = q.video_ids(s, sel.id, 0, nv)
                if known["vids"] != h(ids):
                    vids_changed = True
                    vids = q.videos_page(s, sel.id, 0, max(nv, q.PAGE))
                    out.append(f_videos(vids, stats, True)[1])
                    out.append(f_more(sel, len(vids), total, True))
            if not vids_changed:
                keys = [k[3:] for k in known if k.startswith("vs:")]
                for vid, v in q.videos_by_ids(s, keys).items():
                    sig, html = f_vs(video_view(v, stats.get(vid, q.Counter())), True)
                    if known.get(f"vs:{vid}") != sig:
                        out.append(html)
            full_panels: set[str] = set()
            for key in [k for k in known if k.startswith("vl:")]:
                vid = key[3:]
                res = f_panel(s, vid, stats.get(vid, q.Counter()), True)
                if res and res[0] != known[key]:
                    out.append(res[1])
                    full_panels.add(vid)
            cids = [int(k[2:]) for k in known if k.startswith("c:")]
            claims = q.claims_by_ids(s, cids)
            evs = q.evidence_for(s, list(claims))
            for cid, c in claims.items():
                if c.video_id in full_panels:
                    continue
                old = known.get(f"c:{cid}", "").split(":")[0]
                cv = claim_view(c, c.video_id, evs.get(cid, []),
                                flash=old in ("queued", "checking") and c.status in OUTCOMES)
                if known.get(f"c:{cid}") != cv["sig"]:
                    out.append(f_take(cv, True)[1])
        active = q.is_active(s, sel.id if sel else None)
        if active != (p.get("polling") == "1"):
            out.append(M.poller(active))
        return HTMLResponse("".join(out))

    async def params(request: Request) -> dict[str, str]:
        raw = parse_qs((await request.body()).decode("utf-8", "replace"))
        merged = {k: v[0] for k, v in raw.items()}
        for k, v in request.query_params.items():
            merged.setdefault(k, v)
        return merged

    # ---- routes

    @app.get("/", response_class=HTMLResponse)
    def index(ch: str | None = None) -> str:
        with db() as s:
            chs = q.channels(s)
            sel = q.pick_channel(chs, ch)
            jobs = q.list_jobs_to_show(s, chs)
            return M.page(
                f_chanbar(chs, sel, jobs)[1], f_area(s, chs, sel, jobs)[1], f_foot(s)[1],
                M.poller(q.is_active(s, sel.id if sel else None), False), bool(chs))

    @app.get("/channel", response_class=HTMLResponse)
    def channel(ch: str | None = None) -> str:
        """Switch channel in place: new area plus the switcher with the right tab highlighted."""
        with db() as s:
            chs = q.channels(s)
            sel = q.pick_channel(chs, ch)
            jobs = q.list_jobs_to_show(s, chs)
            return (f_area(s, chs, sel, jobs)[1] + f_chanbar(chs, sel, jobs, True)[1]
                    + M.poller(q.is_active(s, sel.id if sel else None)))

    @app.get("/videos", response_class=HTMLResponse)
    def more_videos(ch: str, offset: int = 0) -> str:
        with db() as s:
            sel = q.pick_channel(q.channels(s), ch)
            if sel is None:
                return ""
            stats = q.claim_stats(s, channel_id=sel.id)
            vids = q.videos_page(s, sel.id, offset, q.PAGE)
            total = q.video_total(s, sel.id)
            views = [video_view(v, stats.get(v.id, q.Counter())) for v in vids]
            return M.videos_more(views) + f_more(sel, offset + len(vids), total)

    @app.get("/video/{video_id}/takes", response_class=HTMLResponse)
    def takes(video_id: str) -> str:
        with db() as s:
            v = s.get(Video, video_id)
            if v is None:
                return M.gone()
            st = q.claim_stats(s, vids=[video_id]).get(video_id, q.Counter())
            return f_panel(s, video_id, st, video=v)[1]

    @app.post("/channels", response_class=HTMLResponse)
    async def add_channel(request: Request) -> HTMLResponse:
        p = await params(request)
        url = q.normalize_channel_url(p.get("url", ""))
        headers: dict[str, str] = {}
        with db() as s:
            if url is None:
                msg = ("err", "Не похоже на ссылку на YouTube-канал. Вставьте адрес вида "
                       + "https://www.youtube.com/@Cryptofriends/streams")
            else:
                same = [c for c in q.channels(s) if _same_channel(c, url)]
                if same:
                    msg = ("err", f"Этот канал уже добавлен: {same[0].title or same[0].id}.")
                elif q.has_open_job(s, "list", url):
                    msg = ("err", "Этот канал уже в очереди, список видео загружается.")
                else:
                    q.enqueue(s, "list", url)
                    s.commit()
                    msg = ("ok", "Добавлено. Читаем список видео, они появятся ниже сами.")
                    headers["HX-Trigger"] = "cc-added"
            resp = diff(s, p, extra=[M.add_msg(*msg)])
        resp.headers.update(headers)
        return resp

    @app.post("/video/{video_id}/extract", response_class=HTMLResponse)
    async def extract(video_id: str, request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            q.request_extract(s, video_id)
            s.commit()
            return diff(s, p)

    @app.post("/check", response_class=HTMLResponse)
    async def check(request: Request) -> HTMLResponse:
        p = await params(request)
        ids = [int(x) for x in (p.get("ids") or "").split(",") if x.strip().isdigit()]
        with db() as s:
            q.request_checks(s, ids)
            s.commit()
            return diff(s, p)

    @app.post("/poll", response_class=HTMLResponse)
    async def poll(request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            return diff(s, p)

    return app


def _same_channel(c: Channel, url: str) -> bool:
    def norm(u: str) -> str:
        return u.strip().lower().rstrip("/")

    if norm(c.url) == norm(url):
        return True
    m = re.search(r"/(@[^/?#]+)", url)
    return bool(m) and c.id.lower() == f"yt:{m.group(1).lower()}"
