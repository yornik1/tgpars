"""FastAPI app: pages are server-rendered Jinja fragments, htmx swaps them in place.

Live updates: every swappable fragment carries `data-key` and `data-sig`. The browser posts the
signatures it currently shows to /poll (and with every action); the server answers with
out-of-band fragments only for the keys whose signature changed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from claimcheck.models import DB_PATH, OUTCOMES, Channel, Claim, Job, Video, make_sessions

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
KIND_LABELS_JOB = {"list": "Список роликов", "plan": "Подбор роликов", "extract": "Выделение тейков",
                   "rank": "Оценка важности", "check": "Проверка тейка"}
ROLE_LABELS = {"reader": "чтение", "planner": "подбор", "checker": "проверка", "judge": "проверка",
               "writer": "текст"}
STATE_LABELS = {"running": "идёт", "queued": "в очереди", "canceling": "отменяется", "done": "готово",
                "failed": "ошибка", "canceled": "отменено"}
PAGE_CAP = 30  # takes shown before «показать ещё»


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
    hours, minutes = sec // 3600, (sec % 3600) // 60
    return f"{hours} ч {minutes:02d} мин" if hours else f"{minutes} мин"


MONTHS = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


def day(value) -> str:
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}" if value else ""


def thumb(video_id: str) -> str:
    """YouTube's own preview image; empty for other platforms."""
    platform, _, raw = video_id.partition(":")
    ok = platform == "yt" and raw and all(ch.isalnum() or ch in "-_" for ch in raw)
    return f"https://i.ytimg.com/vi/{raw}/mqdefault.jpg" if ok else ""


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


def tok(n: int | None) -> str:
    n = int(n or 0)
    if n < 1000:
        return str(n)
    if n < 10_000:
        return f"{n / 1000:.1f}".replace(".", ",").removesuffix(",0") + " тыс."
    if n < 1_000_000:
        return f"{round(n / 1000)} тыс."
    return f"{n / 1_000_000:.1f}".replace(".", ",").removesuffix(",0") + " млн"


def usd(c: float | None) -> str:
    c = float(c or 0)
    if c <= 0:
        return ""
    return "< 0,01 $" if c < 0.005 else f"{c:.2f}".replace(".", ",") + " $"


def est_text(sec: float | None) -> str:
    """'≈ 9 мин', '≈ 40 с', '≈ 1 ч 05 мин'. Empty when unknown."""
    if not sec or sec <= 0:
        return ""
    sec = int(sec)
    if sec < 60:
        return f"≈ {sec} с"
    m = max(round(sec / 60), 1)
    return f"≈ {m} мин" if m < 60 else f"≈ {m // 60} ч {m % 60:02d} мин"


def clock(sec: int) -> str:
    sec = max(int(sec), 0)
    hh, rest = divmod(sec, 3600)
    mm, ss = divmod(rest, 60)
    return f"{hh}:{mm:02d}:{ss:02d}" if hh else f"{mm}:{ss:02d}"


def as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def level(x: float | None) -> int:
    """0..1 -> 0 (unknown) / 1 / 2 / 3 pips."""
    if x is None:
        return 0
    return 3 if x >= 0.67 else 2 if x >= 0.34 else 1


LEVEL_WORDS = {0: "", 1: "низкая", 2: "средняя", 3: "высокая"}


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
    keyn = getattr(st, "key", 0)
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
        text = f"тейков: {total}"
        if keyn:
            text += f" · главных {keyn}"
        elif v.rank_status in ("queued", "running"):
            text += " · оцениваем важность…"
        text += f" · проверено {checked}"
        if inflight:
            text += f" · проверяется {inflight}"
    elif v.extract_status == "done":
        kind, text = "empty", "тейков не нашли"
    else:
        kind, text = "none", "без тейков"
    est = est_text(q.est_extract_seconds(v.duration))
    return {
        "id": v.id, "dom": dom_id(v.id), "title": v.title, "dur": duration(v.duration), "est": est,
        "rec": v.plan_rank is not None, "plan_reason": v.plan_reason or "",
        "views": num(v.views) if v.views is not None else "", "kind": kind, "text": text,
        "full_error": v.extract_error if kind == "error" else "",
        "can_extract": kind in ("none", "empty", "error"),
        "retry": kind in ("empty", "error"),
        "statuses": " ".join(sorted(k for k, n in st.items() if n)),
        "sig": h(kind, text, v.plan_rank, v.rank_status, " ".join(f"{k}{n}" for k, n in sorted(st.items()))),
        "url": safe_url(v.url), "date": day(v.published_at), "thumb": thumb(v.id),
    }


def claim_view(c: Claim, video_id: str, evs, flash: bool = False) -> dict:
    return {
        "id": c.id, "t": c.t_start, "tc": timecode(c.t_start), "link": yt_link(video_id, c.t_start),
        "type": c.type, "type_label": TYPE_LABELS.get(c.type, c.type), "text": c.text,
        "quote": c.quote, "status": c.status, "topic": c.topic, "due": date_ru(c.due),
        "due_raw": c.due, "repeats": c.repeats or 1, "times": times_word(c.repeats or 1),
        "checkable": bool(c.checkable), "tickable": bool(c.checkable) and c.status in q.TICKABLE,
        "how": c.how_to_check, "note": c.verdict_note, "flash": flash,
        "news_context": c.news_context, "key": bool(c.key_take),
        "w": level(c.weight), "s": level(c.suspicion), "w_word": LEVEL_WORDS[level(c.weight)],
        "s_word": LEVEL_WORDS[level(c.suspicion)], "reason": c.rank_reason,
        "ranked": c.priority is not None or c.weight is not None or c.suspicion is not None,
        "evidence": [{"title": e.title, "url": safe_url(e.url), "raw_url": e.url, "quote": e.quote,
                      "note": e.note, "kind": KIND_LABELS.get(e.kind, e.kind)} for e in evs],
        "sig": f"{c.status}:{h(c.status, c.verdict_note, len(evs), c.checked_at, c.text, c.news_context, c.key_take, c.priority, c.weight, c.suspicion, c.rank_reason)}",
    }


def job_view(j: Job, label: dict, now: datetime) -> dict:
    state = j.status
    if j.status in ("queued", "running") and j.cancel_requested:
        state = "canceling"
    started = as_utc(j.started_at) if j.status == "running" else None
    est = j.est_seconds
    if not est:
        if j.kind == "extract":
            est = q.est_extract_seconds(label.get("duration"))
        elif j.kind == "check":
            est = q.SEC_PER_CHECK
    est_tokens = j.est_tokens
    elapsed = None
    if started:
        elapsed = max(int((now - started).total_seconds()), 0)
    tokens = (j.tokens_in or 0) + (j.tokens_out or 0)
    quoted = j.kind in ("extract", "rank", "check")
    target = f"«{short(label['label'], 120)}»" if quoted else short(label["label"], 120)
    fin = as_utc(j.finished_at or j.updated_at)
    return {
        "id": j.id, "kind": j.kind, "kind_label": KIND_LABELS_JOB.get(j.kind, j.kind), "target": target,
        "full": f"{KIND_LABELS_JOB.get(j.kind, j.kind)} · {' '.join((label['label'] or '').split())}",
        "state": state, "state_text": STATE_LABELS.get(state, state), "progress": j.progress or "",
        "since": started.timestamp() if started else None,
        "elapsed": clock(elapsed) if elapsed is not None else "",
        "est": est_text(est), "est_tokens": f"≈ {tok(est_tokens)} токенов" if est_tokens else "",
        "tokens": f"{tok(tokens)} токенов" if tokens else "", "cost": usd(j.cost_usd),
        "error": j.error or "" if j.status == "failed" else "",
        "can_cancel": j.status in q.OPEN_JOB and not j.cancel_requested,
        "can_retry": j.status in ("failed", "canceled"),
        "finished": fin.astimezone().strftime("%H:%M") if fin and j.status in q.FINAL_JOB else "",
        "remaining": (max((est or 0) - (elapsed or 0), 0) if j.status == "running" else (est or 0)),
        "sig": h(j.id, state, j.progress, tokens, j.cost_usd, j.error, j.est_seconds, j.est_tokens),
    }


def jobs_model(s: Session) -> dict:
    ov = q.jobs_overview(s)
    jobs = ov["running"] + ov["queued"] + ov["recent"]
    labels = q.job_labels(s, jobs)
    now = datetime.now(UTC)
    rows = {k: [job_view(j, labels[j.id], now) for j in v] for k, v in ov.items()}
    by_role = [{"role": ROLE_LABELS.get(r, r), "calls": n, "tokens": tok(t), "cost": usd(c), "t": t, "c": c}
               for r, n, t, c in q.today_by_role(s)]
    tokens_today = sum(r["t"] for r in by_role)
    cost_today = sum(r["c"] for r in by_role)
    remaining = sum(v["remaining"] for v in rows["running"] + rows["queued"])
    minutes = round(remaining / 60) if remaining else 0
    cancelable = sum(1 for v in rows["queued"] if v["can_cancel"])
    paused = q.is_paused(s)
    m = {"running": rows["running"], "queued": rows["queued"], "recent": rows["recent"],
         "paused": paused, "by_role": by_role, "cancelable": cancelable,
         "remaining": est_text(max(remaining, 60 if remaining else 0)) if remaining else "",
         "tokens_today": tok(tokens_today), "cost_today": usd(cost_today) or "0 $",
         "calls_today": sum(r["calls"] for r in by_role)}
    m["sig"] = h(paused, minutes, tokens_today, cost_today, cancelable,
                 [v["sig"] for v in rows["running"] + rows["queued"] + rows["recent"]],
                 [(r["role"], r["calls"]) for r in by_role])
    return m


# ---------------------------------------------------------------- app

def create_app(db_path: Path | None = None) -> FastAPI:
    sessions = make_sessions(Path(db_path) if db_path else DB_PATH)
    env = Environment(loader=FileSystemLoader(HERE / "templates"),
                      autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
    env.globals.update(LABELS=LABELS, TYPE_LABELS=TYPE_LABELS, PAGE_CAP=PAGE_CAP)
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
        views = [video_view(v, stats.get(v.id, q.VStat())) for v in vids]
        sig = h([v.id for v in vids])
        return sig, M.videos(views, sig, oob)

    def f_more(sel, offset, total, oob=False):
        return M.more(sel.id, offset, max(total - offset, 0), oob)

    def f_vs(vv, oob=False):
        return vv["sig"], M.vstate(vv, oob)

    def f_panel(s, video_id, stats_row, oob=False, video: Video | None = None, view: str | None = None):
        video = video or s.get(Video, video_id)
        if video is None:
            return None
        vv = video_view(video, stats_row)
        claims = q.video_claims(s, video_id)
        total = len(claims)
        key_n = sum(1 for c in claims if c.key_take)
        explicit = view == "all" or (view == "main" and key_n > 0)
        view = view if explicit else ("main" if key_n else "all")
        if view == "main":
            claims = sorted((c for c in claims if c.key_take),
                            key=lambda c: (c.priority is None, -(c.priority or 0), c.t_start, c.id))
        evs = q.evidence_for(s, [c.id for c in claims])
        views = [claim_view(c, video_id, evs.get(c.id, [])) for c in claims]
        sig = h([(c["id"], c["checkable"], c["type"], c["key"], c["ranked"]) for c in views], total, key_n,
                vv["kind"], video.rank_status, view, explicit)
        return sig, M.panel(vv, views, total, key_n, view, explicit, video.rank_status, sig, oob)

    def f_take(cv, oob=False):
        return cv["sig"], M.take(cv, oob)

    def f_jobs(s, oob=False):
        m = jobs_model(s)
        return m["sig"], M.jobs(m, m["sig"], oob)

    def f_rec(s, sel, stats, n_videos, oob=False):
        vids = q.rec_videos(s, sel.id)
        planning = q.has_open_job(s, "plan", sel.id)
        views = [video_view(v, stats.get(v.id, q.VStat())) for v in vids]
        can_plan = not vids and not planning and n_videos > 1
        sig = h(planning, can_plan, [(v["id"], v["sig"], v["plan_reason"]) for v in views])
        return sig, M.rec(views, planning, can_plan, sig, oob)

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
            sel, f_hdr(sel, totals)[1], f_sum(totals)[1], f_rec(s, sel, stats, total)[1],
            f_videos(vids, stats)[1], f_more(sel, len(vids), total), area_sig(sel, jobs), oob)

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
        sig, html = f_jobs(s, oob=True)
        if known.get("jobs") != sig:
            out.append(html)

        if known.get("area") != area_sig(sel, jobs):
            out.append(f_area(s, chs, sel, jobs, oob=True)[1])
        elif sel is not None:
            stats = q.claim_stats(s, channel_id=sel.id)
            total = q.video_total(s, sel.id)
            totals = q.channel_totals(stats, total)
            for key, frag in (("hdr", f_hdr(sel, totals, True)), ("sum", f_sum(totals, True)),
                              ("rec", f_rec(s, sel, stats, total, True))):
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
                    sig, html = f_vs(video_view(v, stats.get(vid, q.VStat())), True)
                    if known.get(f"vs:{vid}") != sig:
                        out.append(html)
            full_panels: set[str] = set()
            for key in [k for k in known if k.startswith("vl:")]:
                vid = key[3:]
                res = f_panel(s, vid, stats.get(vid, q.VStat()), True,
                              view=p.get("view") if p.get("uv") == "1" else None)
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
                f_jobs(s)[1], f_chanbar(chs, sel, jobs)[1], f_area(s, chs, sel, jobs)[1], f_foot(s)[1],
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
            views = [video_view(v, stats.get(v.id, q.VStat())) for v in vids]
            return M.videos_more(views) + f_more(sel, offset + len(vids), total)

    @app.get("/video/{video_id}/takes", response_class=HTMLResponse)
    def takes(video_id: str, view: str | None = None) -> str:
        with db() as s:
            v = s.get(Video, video_id)
            if v is None:
                return M.gone()
            st = q.claim_stats(s, vids=[video_id]).get(video_id, q.VStat())
            return f_panel(s, video_id, st, video=v, view=view)[1]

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
    async def check(request: Request):
        """Errors answer with a non-2xx status and a plain Russian sentence; the page keeps the ticks
        and shows that sentence inside the sticky bar."""
        p = await params(request)
        ids = [int(x) for x in (p.get("ids") or "").split(",") if x.strip().isdigit()]
        if not ids:
            return PlainTextResponse("Не выбрано ни одного тейка.", status_code=400)
        try:
            with db() as s:
                q.request_checks(s, ids)
                s.commit()
                return diff(s, p)
        except Exception:
            logging.getLogger("claimcheck.web").exception("check request failed")
            return PlainTextResponse("Не удалось поставить проверки в очередь: база данных не ответила. "
                                     "Отметки сохранены, попробуйте ещё раз.", status_code=500)

    @app.post("/video/{video_id}/rank", response_class=HTMLResponse)
    async def rank(video_id: str, request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            q.request_rank(s, video_id)
            s.commit()
            return diff(s, p)

    @app.post("/plan", response_class=HTMLResponse)
    async def plan(request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            sel = q.pick_channel(q.channels(s), p.get("ch"))
            if sel is not None:
                q.request_plan(s, sel.id)
                s.commit()
            return diff(s, p)

    # ---- background jobs: the web only writes cancel_requested, fresh Job rows and the pause flag

    @app.post("/jobs/cancel-queued", response_class=HTMLResponse)
    async def jobs_cancel_queued(request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            q.cancel_queued(s)
            s.commit()
            return diff(s, p)

    @app.post("/jobs/pause", response_class=HTMLResponse)
    async def jobs_pause(request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            q.set_paused(s, True)
            s.commit()
            return diff(s, p)

    @app.post("/jobs/resume", response_class=HTMLResponse)
    async def jobs_resume(request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            q.set_paused(s, False)
            s.commit()
            return diff(s, p)

    @app.post("/jobs/{job_id}/cancel", response_class=HTMLResponse)
    async def job_cancel(job_id: int, request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            q.cancel_job(s, job_id)
            s.commit()
            return diff(s, p)

    @app.post("/jobs/{job_id}/retry", response_class=HTMLResponse)
    async def job_retry(job_id: int, request: Request) -> HTMLResponse:
        p = await params(request)
        with db() as s:
            q.retry_job(s, job_id)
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
