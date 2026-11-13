"""claimcheck web UI: renders states, writes only Job rows and status flags, polls by signature.

Run as a script to fill a throwaway DB for eyeballing:
    .venv/bin/python tests/test_claimcheck_web.py /tmp/claimcheck-demo.db
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from claimcheck.models import (
    Channel,
    Claim,
    Evidence,
    Job,
    LLMCall,
    Setting,
    Video,
    make_sessions,
)
from claimcheck.web import create_app
from claimcheck.web.app import LABELS

CH = "yt:@Cryptofriends"
V_DONE, V_RUNNING, V_NONE, V_FAILED, V_EMPTY = (f"yt:vid{n}" for n in "ABCDE")
XSS = "<script>alert(1)</script> BTC вырастет"


def seed(path: Path) -> None:
    sessions = make_sessions(path)
    with sessions() as s:
        s.add(Channel(id=CH, url="https://www.youtube.com/@Cryptofriends/streams", title="Крипто-друзья"))

        def video(vid, pos, title, **kw):
            s.add(Video(id=vid, channel_id=CH, url=f"https://www.youtube.com/watch?v={vid[3:]}",
                        title=title, duration=7500 - pos * 600, views=12345 * (pos + 1), position=pos, **kw))

        video(V_DONE, 0, "Большой разбор рынка: что будет с биткоином", extract_status="done")
        video(V_RUNNING, 1, "Стрим про альты", extract_status="running", chunks_total=14, chunks_done=6)
        video(V_NONE, 2, "Старый стрим без разбора")
        video(V_FAILED, 3, "Видео с ошибкой", extract_status="failed", extract_error="no subtitles found")
        video(V_EMPTY, 4, "Короткое видео без тейков", extract_status="done")

        def claim(n, status, text, typ="prediction", checkable=True, **kw):
            s.add(Claim(id=n, video_id=V_DONE, t_start=100 + n * 400, quote=f"цитата номер {n}", text=text,
                        type=typ, status=status, checkable=checkable, **kw))

        claim(1, "unchecked", XSS, topic="BTC", due="2027-01-31", how_to_check="Сравнить цену на дату", repeats=3)
        claim(2, "queued", "ETH обгонит BTC по капитализации")
        claim(3, "checking", "Ставка ФРС снизится в марте", typ="fact")
        claim(4, "confirmed", "Биткоин обновил максимум в марте", typ="fact", verdict_note="Максимум подтверждён.")
        claim(5, "refuted", "Я никогда не продавал токен X", typ="self_reference",
              verdict_note="Нашли продажу.")
        claim(6, "contradiction", "Альты умерли", verdict_note="Раньше автор говорил обратное.")
        claim(7, "unfalsifiable", "Рынок всегда прав", typ="opinion", checkable=False)
        claim(8, "pending", "К концу января BTC будет выше 150k", due="2027-01-31")
        claim(9, "unverified", "Один фонд закупил токенов на 40 млн", typ="fact", verdict_note="Не нашли данных.")
        claim(10, "unchecked", "Мне кажется, будет скучно", typ="opinion", checkable=False)
        claim(11, "unchecked", "Я торгую шестой год", typ="self_reference")
        claim(12, "confirmed", "SOL торгуется выше 200", typ="fact", verdict_note="Да.")
        s.flush()
        s.add_all([
            Evidence(claim_id=4, kind="web", url="https://example.com/btc", title="BTC ATH", quote="new high", note="ok"),
            Evidence(claim_id=4, kind="price", url="https://example.org/p", title="Price feed"),
            Evidence(claim_id=5, kind="web", url="javascript:alert(2)", title="Плохая ссылка", note="n"),
            Evidence(claim_id=6, kind="own_archive", url="not a url", title="Эфир от 2025"),
        ])
        s.add(Job(kind="extract", target=V_FAILED, status="failed", error="no subtitles found"))
        s.add(LLMCall(role="reader", provider="x", model="m", tokens_in=1000, tokens_out=234,
                      created_at=datetime.now(UTC)))
        s.commit()


@pytest.fixture()
def env(tmp_path):
    db = tmp_path / "cc.db"
    seed(db)
    app = create_app(db)
    return TestClient(app), app.state.sessions


def sigs_of(html: str) -> dict[str, str]:
    return dict(re.findall(r'data-key="([^"]+)" data-sig="([^"]+)"', html))


def count(sessions, model, *where):
    with sessions() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def test_page_and_every_status_label(env):
    client, _ = env
    page = client.get("/").text
    assert "Крипто-друзья" in page and "видео 5" in page and "тейков 12" in page and "проверено 7" in page
    assert "выделяем тейки: 6 из 14" in page
    assert "без тейков" in page and "тейков: 12 · проверено 7" in page
    assert "ошибка: no subtitles found" in page and "тейков не нашли" in page
    assert 'href="/static/claimcheck.css"' in page and "/static/htmx.min.js" in page
    panel = client.get(f"/video/{V_DONE}/takes").text
    for label in LABELS.values():
        assert label in panel, label
    assert "ещё 2: мнения и общие слова" in panel
    assert "срок: 31.01.2027" in panel and "повторил 3 раза" in panel
    assert "&amp;t=500s" in panel and 'rel="noopener noreferrer"' in panel
    assert "Рано судить" in panel and "вернёмся к этому после срока" in panel.lower()
    assert "Источников не нашли" in panel
    summary = client.get("/").text
    assert 'data-sf="confirmed"' in summary and 'data-sf="unverified"' in summary
    assert 'data-sf="unchecked"' not in summary


def test_empty_database_explains_what_to_paste(tmp_path):
    client = TestClient(create_app(tmp_path / "empty.db"))
    page = client.get("/").text
    assert "Вставьте ссылку на YouTube-канал" in page
    assert "https://www.youtube.com/@Cryptofriends/streams" in page
    assert "hx-trigger" not in page.split('id="poller"')[1].split(">")[0]


def test_add_channel_creates_one_job_and_refuses_duplicate(env):
    client, sessions = env
    url = "https://www.youtube.com/@Another/videos"
    r = client.post("/channels", data={"url": url})
    assert r.status_code == 200 and "Добавлено" in r.text
    assert r.headers["HX-Trigger"] == "cc-added"
    assert count(sessions, Job, Job.kind == "list", Job.target == url) == 1
    r = client.post("/channels", data={"url": url})
    assert "уже в очереди" in r.text
    assert count(sessions, Job, Job.kind == "list") == 1
    r = client.post("/channels", data={"url": "https://www.youtube.com/@Cryptofriends"})
    assert "уже добавлен" in r.text and count(sessions, Job, Job.kind == "list") == 1
    r = client.post("/channels", data={"url": "https://evil.example/x"})
    assert "Не похоже на ссылку" in r.text and count(sessions, Job, Job.kind == "list") == 1
    r = client.post("/channels", data={"url": "@NewHandle"})
    assert count(sessions, Job, Job.target == "https://www.youtube.com/@NewHandle") == 1


def test_extract_sets_flag_and_job_once(env):
    client, sessions = env
    r = client.post(f"/video/{V_NONE}/extract", data={"ch": CH, "sigs": "{}"})
    assert r.status_code == 200
    with sessions() as s:
        assert s.get(Video, V_NONE).extract_status == "queued"
    assert count(sessions, Job, Job.kind == "extract", Job.target == V_NONE) == 1
    client.post(f"/video/{V_NONE}/extract", data={})
    assert count(sessions, Job, Job.kind == "extract", Job.target == V_NONE) == 1
    client.post(f"/video/{V_FAILED}/extract", data={})  # retry after failure
    with sessions() as s:
        assert s.get(Video, V_FAILED).extract_status == "queued"


def test_check_queues_only_eligible_claims(env):
    client, sessions = env
    r = client.post("/check", data={"ids": "1,11,7,10,4,2,999"})
    assert r.status_code == 200
    with sessions() as s:
        st = {c.id: c.status for c in s.scalars(select(Claim))}
    assert st[1] == st[11] == "queued"
    assert st[7] == "unfalsifiable" and st[10] == "unchecked" and st[4] == "confirmed"
    assert count(sessions, Job, Job.kind == "check") == 2  # claim 2 was already queued by the seed, no job
    client.post("/check", data={"ids": "1,11"})
    assert count(sessions, Job, Job.kind == "check") == 2


def test_poll_returns_only_changed_fragments(env):
    client, sessions = env
    page = client.get("/").text
    panel = client.get(f"/video/{V_DONE}/takes").text
    known = {**sigs_of(page), **sigs_of(panel)}
    assert any(k.startswith("c:") for k in known) and "vs:" + V_DONE in known
    import json
    body = {"sigs": json.dumps(known), "ch": CH, "nv": "5", "polling": "1"}
    quiet = client.post("/poll", data=body)
    assert "data-key" not in quiet.text and 'id="c-' not in quiet.text

    with sessions() as s:
        c = s.get(Claim, 3)
        c.status, c.verdict_note = "confirmed", "Снизили."
        s.commit()
    r = client.post("/poll", data=body).text
    assert 'id="c-3"' in r and "flash" in r and "Подтверждается" in r
    assert 'id="c-2"' not in r and 'id="c-1"' not in r and 'id="vl-' not in r
    assert 'id="hdr"' in r  # checked counter moved
    assert 'id="vs-yt_vidB"' not in r

    # polling flag off but work still in flight (claim 2 is queued): poller is re-armed
    body["polling"] = "0"
    assert 'hx-trigger="every 3s' in client.post("/poll", data=body).text


def test_poll_stops_when_idle(env):
    client, sessions = env
    with sessions() as s:
        s.get(Video, V_RUNNING).extract_status = "done"
        for cid in (2, 3):
            s.get(Claim, cid).status = "unchecked"
        s.commit()
    r = client.post("/poll", data={"sigs": "{}", "ch": CH, "polling": "1"}).text
    assert '<div id="poller"' in r and "hx-trigger" not in r.split('id="poller"')[1].split(">")[0]


def test_html_is_escaped(env):
    client, _ = env
    panel = client.get(f"/video/{V_DONE}/takes").text
    assert "<script>alert(1)</script>" not in panel
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in panel


def test_non_http_evidence_url_is_not_a_link(env):
    client, _ = env
    panel = client.get(f"/video/{V_DONE}/takes").text
    assert 'href="https://example.com/btc"' in panel
    assert "javascript:" not in panel and 'href="not a url"' not in panel
    assert "Плохая ссылка" in panel and "Эфир от 2025" in panel


def test_footer_shows_llm_usage_and_failed_jobs(env):
    client, _ = env
    page = client.get("/").text
    assert "вызовов LLM 1" in page and "токенов 1 234" in page
    assert "ошибок: 1" in page and "no subtitles found" in page


# ---------------------------------------------------------------- ranking, plan, jobs panel

def ranked(sessions, n_extra_loud=0):
    """Mark takes of V_DONE: 3 key takes (prio 0.4 / 0.9 / none), one key take uncheckable, news items."""
    with sessions() as s:
        for cid, prio in ((1, 0.4), (2, 0.9), (11, None)):
            c = s.get(Claim, cid)
            c.key_take, c.priority, c.weight, c.suspicion = True, prio, 0.8, 0.2
            c.rank_reason = f"причина {cid} <b>"
        c = s.get(Claim, 10)  # uncheckable opinion, key but folded
        c.key_take, c.priority = True, 0.95
        s.get(Claim, 3).news_context = "ФРС <i>снизила</i> ставку"
        s.add(Claim(id=50, video_id=V_DONE, t_start=50, quote="q", text="НОВОСТЬ про ETF", type="fact",
                    origin="news", key_take=True, priority=0.99, checkable=True))
        s.get(Video, V_DONE).rank_status = "done"
        s.commit()


def order_in(html, ids):
    pos = [html.index(f'id="c-{i}"') for i in ids]
    return pos == sorted(pos)


def test_main_view_shows_only_key_takes_by_priority(env):
    client, sessions = env
    ranked(sessions)
    panel = client.get(f"/video/{V_DONE}/takes").text
    assert 'data-view="main"' in panel and 'data-uv="0"' in panel
    for cid in (1, 2, 11, 10):
        assert f'id="c-{cid}"' in panel
    assert 'id="c-3"' not in panel and 'id="c-4"' not in panel
    assert order_in(panel, [2, 1, 11, 10])  # 0.9, 0.4, null last; uncheckable folded at the end
    assert "Главное <b>4</b>" in panel and "Все <b>12</b>" in panel
    assert "Отметить главное" in panel and "Отметить все проверяемые" not in panel
    assert "причина 2 &lt;b&gt;" in panel and "<b>" not in panel.split("причина 2")[1].split("</span>")[0]
    assert 'data-tf="all"' not in panel  # type chips belong to the full list
    assert "ещё 1: мнения и общие слова" in panel
    row = client.get("/").text
    assert "тейков: 12 · главных 4 · проверено 7" in row


def test_all_view_by_time_with_filters_and_news_hidden(env):
    client, sessions = env
    ranked(sessions)
    panel = client.get(f"/video/{V_DONE}/takes?view=all").text
    assert 'data-view="all"' in panel and 'data-uv="1"' in panel
    assert 'data-tf="prediction"' in panel and "Отметить все проверяемые" in panel
    assert order_in(panel, [1, 2, 3, 4])
    assert 'id="c-50"' not in panel and "НОВОСТЬ" not in panel  # news is never a take
    assert "по поводу новости: ФРС &lt;i&gt;снизила&lt;/i&gt; ставку" in panel
    assert "<i>снизила</i>" not in panel
    assert "Все <b>12</b>" in panel  # news not counted
    assert "тейков 12" in client.get("/").text


def test_unranked_falls_back_to_all_with_cap_and_state(env):
    client, sessions = env
    with sessions() as s:
        s.get(Video, V_DONE).rank_status = "running"
        s.commit()
    panel = client.get(f"/video/{V_DONE}/takes").text
    assert 'data-view="all"' in panel and "оцениваем важность тейков…" in panel
    assert 'class="capli"' in panel and "показать ещё" in panel and "Главное" not in panel
    assert "оцениваем важность…" in client.get("/").text
    with sessions() as s:
        s.get(Video, V_DONE).rank_status = "none"
        s.commit()
    assert "Оценить важность" in client.get(f"/video/{V_DONE}/takes").text
    # the user can queue ranking; once
    client.post(f"/video/{V_DONE}/rank", data={})
    client.post(f"/video/{V_DONE}/rank", data={})
    assert count(sessions, Job, Job.kind == "rank") == 1
    with sessions() as s:
        assert s.get(Video, V_DONE).rank_status == "queued"


def test_recommended_block_order_reasons_and_estimates(env):
    client, sessions = env
    page = client.get("/").text
    assert "С чего начать" not in page and "Подобрать, какие ролики" in page
    with sessions() as s:
        s.get(Video, V_NONE).plan_rank, s.get(Video, V_NONE).plan_reason = 2, "Мало сомнительного <u>x</u>"
        s.get(Video, V_DONE).plan_rank, s.get(Video, V_DONE).plan_reason = 1, "Самый длинный разбор"
        s.commit()
    page = client.get("/").text
    block = page.split('id="rec"')[1].split('id="videos"')[0]
    assert "С чего начать" in block
    assert block.index("Самый длинный разбор") < block.index("Мало сомнительного")
    assert "&lt;u&gt;x&lt;/u&gt;" in block and "<u>x</u>" not in block
    assert "Выделить тейки · ≈ 6 мин" in block  # 6300 s = 11 chunks x 35 s
    assert page.count('class="recmark"') == 2
    with sessions() as s:
        s.add(Job(kind="plan", target=CH, status="running"))
        s.commit()
    assert "подбираем, какие ролики разобрать первыми…" in client.get("/").text


def seed_jobs(sessions):
    with sessions() as s:
        s.add(Job(id=101, kind="extract", target=V_RUNNING, status="running", progress="6/14",
                  started_at=datetime.now(UTC), est_seconds=540, tokens_in=40000, tokens_out=8000, cost_usd=0.03))
        s.add(Job(id=102, kind="check", target="1", status="queued"))
        s.add(Job(id=103, kind="list", target="https://www.youtube.com/@Cryptofriends/streams", status="queued"))
        s.add(Job(id=104, kind="extract", target=V_NONE, status="queued", est_tokens=220000))
        s.add(Job(id=105, kind="rank", target=V_DONE, status="queued", est_seconds=120))
        s.add(Job(id=106, kind="plan", target=CH, status="queued"))
        s.add(Job(id=107, kind="check", target="2", status="failed", error="нет сети <script>"))
        s.add(Job(id=108, kind="rank", target=V_DONE, status="canceled"))
        s.add(LLMCall(role="planner", provider="x", model="m", tokens_in=5000, tokens_out=500, cost_usd=0.11))
        s.add(LLMCall(role="checker", provider="x", model="m", tokens_in=100, tokens_out=100, cost_usd=0.001))
        s.commit()


def test_jobs_panel_rows_titles_order_and_totals(env):
    client, sessions = env
    seed_jobs(sessions)
    page = client.get("/").text
    strip = page.split('id="jobs"')[1].split("<header")[0]
    assert "выполняется 1" in strip and "в очереди 5" in strip and "примерно" in strip
    assert "сегодня 0,11 $ / 6,9 тыс. токенов" in " ".join(strip.split())
    assert ">Пауза<" in strip
    # title, progress, elapsed vs estimate, tokens, cost
    assert "Выделение тейков" in strip and "«Стрим про альты»" in strip
    assert "6/14" in strip and "из ≈ 9 мин" in strip and "48 тыс. токенов" in strip and "≈ 0,03 $" in strip
    assert "Подбор роликов" in strip and "Крипто-друзья" in strip and "Список роликов" in strip
    assert "Оценка важности" in strip and "«Большой разбор рынка: что будет с биткоином»" in strip
    assert "Проверка тейка" in strip and "«" + "&lt;script&gt;alert(1)&lt;/script&gt; BTC вырастет" in strip
    assert "≈ 6 мин · ≈ 220 тыс. токенов" in strip  # queued extract: fallback estimate + stored tokens
    # queue order: list, plan, rank, check, extract
    queue = strip.split("В очереди, в порядке выполнения")[1].split("Недавно завершённые")[0]
    pos = [queue.index(f'data-job="{i}"') for i in (103, 106, 105, 102, 104)]
    assert pos == sorted(pos)
    assert strip.index("Выполняется") < strip.index("В очереди") < strip.index("Недавно")
    # failed row shows the error, escaped; retry offered; canceled retry too
    assert "нет сети &lt;script&gt;" in strip and "<script>" not in strip
    assert 'hx-post="/jobs/107/retry"' in strip and 'hx-post="/jobs/108/retry"' in strip
    assert 'hx-post="/jobs/101/cancel"' in strip and 'hx-post="/jobs/107/cancel"' not in strip
    assert "Отменить всё в очереди (5)" in strip
    # totals by role
    assert "подбор" in strip and "проверка" in strip and "чтение" in strip


def test_job_cancel_sets_flag_only(env):
    client, sessions = env
    seed_jobs(sessions)
    r = client.post("/jobs/102/cancel", data={"sigs": "{}", "ch": CH})
    assert r.status_code == 200 and "отменяется" in r.text
    with sessions() as s:
        assert s.get(Job, 102).cancel_requested is True and s.get(Job, 102).status == "queued"
        assert s.get(Job, 101).cancel_requested is False
    # a finished job cannot be canceled
    client.post("/jobs/107/cancel", data={})
    with sessions() as s:
        assert s.get(Job, 107).cancel_requested is False
    client.post("/jobs/101/cancel", data={})  # running: flag only, worker stops it
    with sessions() as s:
        assert s.get(Job, 101).cancel_requested is True and s.get(Job, 101).status == "running"


def test_cancel_all_touches_only_queued(env):
    client, sessions = env
    seed_jobs(sessions)
    client.post("/jobs/cancel-queued", data={})
    with sessions() as s:
        flags = {j.id: j.cancel_requested for j in s.scalars(select(Job))}
    assert all(flags[i] for i in (102, 103, 104, 105, 106))
    assert not flags[101] and not flags[107] and not flags[108]


def test_retry_inserts_one_fresh_job_with_flags(env):
    client, sessions = env
    seed_jobs(sessions)
    before = count(sessions, Job)
    client.post("/jobs/107/retry", data={})
    client.post("/jobs/107/retry", data={})  # second click: already open, nothing new
    assert count(sessions, Job) == before + 1
    with sessions() as s:
        new = s.scalars(select(Job).where(Job.kind == "check", Job.target == "2", Job.status == "queued")).all()
        assert len(new) == 1 and s.get(Claim, 2).status == "queued"
    client.post("/jobs/108/retry", data={})  # canceled rank -> rank job + flag
    # job 105 is an open rank for the same video: busy, nothing inserted
    assert count(sessions, Job, Job.kind == "rank") == 2
    client.post("/jobs/101/retry", data={})  # running jobs cannot be retried
    assert count(sessions, Job) == before + 1


def test_pause_and_resume_toggle_the_setting(env):
    client, sessions = env
    assert ">Пауза<" in client.get("/").text
    r = client.post("/jobs/pause", data={"sigs": "{}", "ch": CH})
    assert "Продолжить" in r.text and "пауза" in r.text
    with sessions() as s:
        assert s.get(Setting, "paused").value == "1"
    assert ">Продолжить<" in client.get("/").text
    client.post("/jobs/resume", data={})
    with sessions() as s:
        assert s.get(Setting, "paused").value == "0"
    assert ">Пауза<" in client.get("/").text


def test_poll_updates_jobs_strip_and_polls_while_jobs_open(env):
    client, sessions = env
    import json
    with sessions() as s:
        for c in s.scalars(select(Claim).where(Claim.status.in_(("queued", "checking")))):
            c.status = "unchecked"
        s.get(Video, V_RUNNING).extract_status = "done"
        s.commit()
    known = sigs_of(client.get("/").text)
    body = {"sigs": json.dumps(known), "ch": CH, "nv": "5", "polling": "0"}
    assert 'hx-trigger="every 3s' not in client.post("/poll", data=body).text
    with sessions() as s:
        s.add(Job(kind="rank", target=V_DONE, status="queued"))
        s.commit()
    r = client.post("/poll", data=body).text
    assert 'id="jobs"' in r and 'hx-trigger="every 3s' in r
    body["polling"] = "1"
    known = {**known, **sigs_of(r)}
    body["sigs"] = json.dumps(known)
    assert 'id="jobs"' not in client.post("/poll", data=body).text


def test_check_errors_have_a_readable_shape(env, monkeypatch):
    client, sessions = env
    r = client.post("/check", data={"ids": ""})
    assert r.status_code == 400 and "Не выбрано" in r.text
    from claimcheck.web import queries

    def boom(*a, **k):
        raise RuntimeError("db is locked")

    monkeypatch.setattr(queries, "request_checks", boom)
    r = client.post("/check", data={"ids": "1"})
    assert r.status_code == 500 and r.headers["content-type"].startswith("text/plain")
    assert "Отметки сохранены" in r.text and "locked" not in r.text
    with sessions() as s:
        assert s.get(Claim, 1).status == "unchecked"


def test_extract_button_shows_estimate_and_new_text_is_escaped(env):
    client, sessions = env
    page = client.get("/").text
    assert "Выделить тейки · ≈ 6 мин" in page
    from claimcheck.web.app import est_text
    from claimcheck.web.queries import est_extract_seconds
    assert est_text(est_extract_seconds(9540)) == "≈ 9 мин"  # the 2h39m stream
    with sessions() as s:
        s.get(Video, V_NONE).plan_rank = 1
        s.get(Video, V_NONE).plan_reason = "<img src=x onerror=1>"
        s.add(Job(kind="extract", target=V_NONE, status="failed", error="<b>bad</b>"))
        s.get(Claim, 3).news_context = "<script>1</script>"
        s.get(Claim, 3).rank_reason = "<script>2</script>"
        s.get(Claim, 3).weight = 0.5
        s.commit()
    page = client.get("/").text + client.get(f"/video/{V_DONE}/takes?view=all").text
    for bad in ("<img src=x", "<b>bad</b>", "<script>1</script>", "<script>2</script>"):
        assert bad not in page


if __name__ == "__main__":
    target = Path(sys.argv[1])
    target.unlink(missing_ok=True)
    seed(target)
    print("seeded", target)
