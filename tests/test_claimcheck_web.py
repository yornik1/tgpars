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
    assert 'href="/static/claimcheck.css"' in page and "htmx.org@1.9.12" in page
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


if __name__ == "__main__":
    target = Path(sys.argv[1])
    target.unlink(missing_ok=True)
    seed(target)
    print("seeded", target)
