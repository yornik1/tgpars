"""claimcheck unit tests: no network, no LLM."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from claimcheck import llm
from claimcheck.check import CheckFailed, CheckOut, EvidenceOut, apply_source_rule, check_claim
from claimcheck.extract import (
    Candidate,
    Chunk,
    Line,
    dedup,
    format_ts,
    make_chunks,
    make_lines,
    normalize,
    parse_ts,
    validate_claim,
)
from claimcheck.models import Channel, Claim, Evidence, Job, LLMCall, Video, make_sessions
from claimcheck.plan import plan_channel
from claimcheck.rank import rank_video
from claimcheck.worker import cancel_job, enqueue, estimate, requeue_running, run_once, set_paused
from tiktokpars.media import Cue


@pytest.fixture
def sessions(tmp_path: Path):
    return make_sessions(tmp_path / "t.db")


def _cues(seconds: int, step: int = 5) -> list[Cue]:
    return [Cue(t, t + step, f"слово{t}") for t in range(0, seconds, step)]


# --- timestamps and chunking ---------------------------------------------------------


def test_format_and_parse_ts():
    assert format_ts(79) == "01:19"
    assert format_ts(4789) == "1:19:49"
    assert parse_ts("1:19:49") == 4789
    assert parse_ts("[01:19]") == 79
    assert parse_ts("abc") is None
    assert parse_ts("5") is None


def test_lines_are_about_30_seconds():
    lines = make_lines(_cues(125))
    assert [ln.start for ln in lines] == [0, 30, 60, 90, 120]
    assert lines[0].text.startswith("слово0 слово5")


def test_chunks_are_about_10_minutes():
    chunks = make_chunks(_cues(1500))
    assert [c.start for c in chunks] == [0, 600, 1200]
    assert chunks[0].render().splitlines()[0].startswith("[00:00] ")


def test_chunk_render_uses_hours_past_an_hour():
    chunk = Chunk([Line(3725, "текст")])
    assert chunk.render() == "[1:02:05] текст"


# --- quote validation ----------------------------------------------------------------

CHUNK = Chunk([
    Line(0, "Привет, друзья. Сегодня разберём рынок."),
    Line(30, "Я считаю, что биткоин к концу года дойдёт до ста тысяч долларов, и это"),
    Line(60, "будет не последняя цель. Всё ещё впереди, ёлки-палки!"),
])
QUOTE = "биткоин к концу года дойдёт до ста тысяч долларов, и это будет не последняя цель"


def _raw(**kw):
    base = {"t": "00:30", "quote": QUOTE, "text": "Биткоин вырастет до 100 тысяч долларов.",
            "type": "prediction", "topic": "биткоин", "entity": "BTC", "due": "null",
            "checkable": True, "how_to_check": "цена"}
    base.update(kw)
    return base


def test_quote_accepted_and_snapped_to_line_start():
    cand = validate_claim(_raw(t="00:44"), CHUNK)
    assert cand is not None
    assert cand.t_start == 30  # the quote begins in the line at 00:30
    assert cand.due is None


def test_quote_tolerates_punctuation_case_and_yo():
    cand = validate_claim(_raw(quote=QUOTE.upper().replace("Ё", "Е").replace(",", "")), CHUNK)
    assert cand is not None


def test_quote_rejected_when_not_verbatim():
    assert validate_claim(_raw(quote="биткоин дойдёт до двухсот тысяч долларов к концу года"),
                          CHUNK) is None


def test_quote_rejected_when_too_short_or_bad_type():
    assert validate_claim(_raw(quote="Сегодня разберём рынок"), CHUNK) is None
    assert validate_claim(_raw(type="rumor"), CHUNK) is None


def test_opinion_is_never_checkable_and_due_only_for_predictions():
    cand = validate_claim(_raw(type="opinion", checkable=True, due="2027-01-01"), CHUNK)
    assert cand is not None and cand.checkable is False and cand.due is None
    pred = validate_claim(_raw(due="2027-01-01"), CHUNK)
    assert pred is not None and pred.due == "2027-01-01"


def test_normalize():
    assert normalize("  Ёлки-ПАЛКИ!  ") == "елки палки"


# --- dedup ---------------------------------------------------------------------------


def _cand(text: str, t: int, kind: str = "fact") -> Candidate:
    return Candidate(t, "q", text, kind, None, None, None, True, None)


def test_dedup_merges_near_identical_into_earliest():
    a = _cand("Биткоин упал ниже 60 тысяч долларов.", 100)
    b = _cand("Биткоин упал ниже 60 тысяч долларов", 50)
    c = _cand("Золото выросло на пять процентов.", 70)
    out = dedup([a, b, c])
    assert [x.t_start for x in out] == [50, 70]
    assert out[0].repeats == 2


def test_dedup_keeps_same_text_of_a_different_type_and_checks_earlier_chunks():
    kept = [_cand("Биткоин упал ниже 60 тысяч долларов.", 10)]
    out = dedup([_cand("Биткоин упал ниже 60 тысяч долларов.", 700, "prediction")], kept)
    assert len(out) == 1 and kept[0].repeats == 1
    assert dedup([_cand("Биткоин упал ниже 60 тысяч долларов.", 900)], kept) == []
    assert kept[0].repeats == 2


# --- check rules ---------------------------------------------------------------------


def test_fewer_than_two_sources_becomes_unverified():
    one = [EvidenceOut(url="https://a.example", seen="page"), EvidenceOut(url=None, quote="x")]
    two = [EvidenceOut(url="https://a.example", seen="page"), EvidenceOut(url="https://b.example")]
    assert apply_source_rule("confirmed", one) == "unverified"
    assert apply_source_rule("refuted", []) == "unverified"
    assert apply_source_rule("confirmed", two) == "confirmed"
    assert apply_source_rule("pending", []) == "pending"


class FakeAdapter:
    def __init__(self, payload: dict | str, *, ok: bool = True, system_error: bool = False):
        self.payload = payload
        self.ok, self.system_error = ok, system_error
        self.calls: list[dict] = []

    def complete(self, model, system, prompt, *, tools=(), max_turns=None, timeout, effort=None):
        self.calls.append({"model": model, "prompt": prompt, "tools": tools})
        text = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        return llm.RawResult(ok=self.ok, text=text, tokens_in=10, tokens_out=5,
                             error=None if self.ok else "boom", system_error=self.system_error)


CONFIG = {
    "roles": {"reader": ["fake:small", "fake:big"], "checker": ["fake:big"],
              "planner": ["fake:big"]},
    "limits": {"per_day": {"fake:small": 2}},
}


def _seed_claim(sessions) -> int:
    with sessions() as s:
        s.add(Channel(id="yt:@c", url="u"))
        s.add(Video(id="yt:v", channel_id="yt:@c", url="u", title="t"))
        claim = Claim(video_id="yt:v", t_start=5, quote="цитата", text="Биткоин вырастет.",
                      type="prediction", checkable=True)
        s.add(claim)
        s.commit()
        return claim.id


def test_check_stores_evidence_and_downgrades(sessions):
    cid = _seed_claim(sessions)
    adapter = FakeAdapter({"status": "confirmed", "note": "Нашёл.",
                           "evidence": [{"url": "https://a.example", "title": "A"}]})
    out = check_claim(sessions, cid, adapters={"fake": adapter}, config=CONFIG)
    assert out.status == "unverified"
    assert adapter.calls[0]["tools"] == ("WebSearch", "WebFetch")
    with sessions() as s:
        claim = s.get(Claim, cid)
        assert claim.status == "unverified" and claim.checked_at is not None
        assert [e.kind for e in s.query(Evidence).all()] == ["web_snippet"]


def test_check_failure_resets_claim(sessions):
    cid = _seed_claim(sessions)
    bad = FakeAdapter("", ok=False, system_error=True)
    with pytest.raises(Exception, match="boom"):
        check_claim(sessions, cid, adapters={"fake": bad}, config=CONFIG)
    with sessions() as s:
        assert s.get(Claim, cid).status == "unchecked"


# --- LLM layer -----------------------------------------------------------------------


class Out(BaseModel):
    x: int


def test_daily_limit_falls_back_to_next_model(sessions):
    adapter = FakeAdapter({"x": 1})
    models = []
    for _ in range(4):
        res = llm.run(sessions, "reader", "sys", "p", Out, adapters={"fake": adapter},
                      config=CONFIG)
        assert res.ok and res.data == Out(x=1)
        models.append(res.model)
    assert models == ["small", "small", "big", "big"]
    with sessions() as s:
        assert s.query(LLMCall).count() == 4


def test_all_models_over_limit_is_a_system_error(sessions):
    cfg = {"roles": {"reader": ["fake:small"]}, "limits": {"per_day": {"fake:small": 0}}}
    res = llm.run(sessions, "reader", "s", "p", Out, adapters={"fake": FakeAdapter({"x": 1})},
                  config=cfg)
    assert not res.ok and res.system_error


def test_schema_failure_retries_once_then_fails(sessions):
    adapter = FakeAdapter({"x": "not a number"})
    res = llm.run(sessions, "checker", "s", "p", Out, adapters={"fake": adapter}, config=CONFIG)
    assert not res.ok and not res.system_error and "schema" in (res.error or "")
    assert len(adapter.calls) == 2 and "Проблема" in adapter.calls[1]["prompt"]
    with sessions() as s:
        assert s.query(LLMCall).count() == 2


def test_system_error_falls_through_to_next_provider(sessions):
    bad = FakeAdapter("", ok=False, system_error=True)
    res = llm.run(sessions, "checker", "s", "p", Out, adapters={"fake": bad}, config=CONFIG)
    assert not res.ok and res.system_error


def test_openai_adapter_refuses_tools():
    with pytest.raises(ValueError, match="tools"):
        llm.OpenAIHttpAdapter("http://x", "k").complete("m", "s", "p", tools=("WebSearch",),
                                                        timeout=1)


# --- queue ---------------------------------------------------------------------------


def test_enqueue_refuses_duplicates_and_sets_statuses(sessions):
    cid = _seed_claim(sessions)
    enqueue(sessions, "check", str(cid))
    with pytest.raises(ValueError, match="already"):
        enqueue(sessions, "check", str(cid))
    enqueue(sessions, "extract", "yt:v")
    with pytest.raises(ValueError, match="already"):
        enqueue(sessions, "extract", "yt:v")
    with sessions() as s:
        assert s.get(Claim, cid).status == "queued"
        assert s.get(Video, "yt:v").extract_status == "queued"


def test_run_once_runs_check_job_and_requeues_running(sessions):
    cid = _seed_claim(sessions)
    job = enqueue(sessions, "check", str(cid))
    with sessions() as s:
        s.get(Job, job.id).status = "running"
        s.commit()
    assert requeue_running(sessions) == 1
    adapter = FakeAdapter({"status": "pending", "note": "Срок не наступил.", "evidence": []})
    assert run_once(sessions, adapters={"fake": adapter}, config=CONFIG) is True
    with sessions() as s:
        assert s.get(Job, job.id).status == "done"
        assert s.get(Claim, cid).status == "pending"
    assert run_once(sessions, adapters={"fake": adapter}, config=CONFIG) is False


def test_check_out_schema_rejects_unknown_status():
    with pytest.raises(ValueError):
        CheckOut.model_validate({"status": "maybe", "note": "", "evidence": []})


# --- news vs own ---------------------------------------------------------------------


def test_news_origin_is_never_checkable_and_bad_origin_means_own():
    news = validate_claim(_raw(origin="news", checkable=True, type="fact"), CHUNK)
    assert news is not None and news.origin == "news" and news.checkable is False
    own = validate_claim(_raw(origin="own", news_context="Взлом биржи X."), CHUNK)
    assert own.origin == "own" and own.checkable and own.news_context == "Взлом биржи X."
    assert validate_claim(_raw(origin="weird"), CHUNK).origin == "own"


# --- rank and plan -------------------------------------------------------------------


def _seed_takes(sessions, n: int = 3, **kw) -> list[int]:
    with sessions() as s:
        s.add(Channel(id="yt:@c", url="u"))
        s.add(Video(id="yt:v", channel_id="yt:@c", url="u", title="t"))
        rows = [Claim(video_id="yt:v", t_start=i * 10, quote="q", text=f"тейк {i}",
                      type="fact", checkable=i != 1, **kw) for i in range(n)]
        s.add_all(rows)
        s.add(Claim(video_id="yt:v", t_start=99, quote="q", text="новость", type="fact",
                    origin="news"))
        s.commit()
        return [r.id for r in rows]


def test_rank_priority_ignores_invented_ids_and_keeps_skipped_null(sessions):
    ids = _seed_takes(sessions)
    payload = {"takes": [{"id": ids[0], "weight": 0.8, "suspicion": 0.5, "reason": "цифры"},
                         {"id": ids[1], "weight": 2, "suspicion": 0.2},
                         {"id": 9999, "weight": 1, "suspicion": 1}],
               "key": [ids[1], ids[0], 9999, ids[0]]}
    stats = rank_video(sessions, "yt:v", adapters={"fake": FakeAdapter(payload)}, config=CONFIG)
    assert stats.error is None and stats.ranked == 2 and stats.key == 1
    with sessions() as s:
        a, b, c = (s.get(Claim, i) for i in ids)
        assert a.priority == round(0.8 * (0.5 + 0.5), 3) == 0.8
        assert a.rank_reason == "цифры" and a.key_take is True
        assert b.weight == 1.0 and b.priority == round(1.0 * 0.7, 3)
        assert b.key_take is False  # not checkable: cannot be a key take
        assert c.weight is None and c.priority is None
        assert s.get(Video, "yt:v").rank_status == "done"
        assert s.query(Claim).filter(Claim.origin == "news", Claim.weight.isnot(None)).count() == 0


def test_rank_sends_only_own_takes_and_reports_truncation(sessions, monkeypatch):
    _seed_takes(sessions)
    monkeypatch.setattr("claimcheck.rank.MAX_TAKES", 2)
    adapter = FakeAdapter({"takes": [], "key": []})
    stats = rank_video(sessions, "yt:v", adapters={"fake": adapter}, config=CONFIG)
    assert stats.truncated and stats.sent == 2 and stats.total == 3
    assert "новость" not in adapter.calls[0]["prompt"]


def test_plan_stores_ranks_and_clears_old_ones(sessions):
    with sessions() as s:
        s.add(Channel(id="yt:@c", url="u"))
        for i, st in enumerate(["none", "none", "done"]):
            s.add(Video(id=f"yt:{i}", channel_id="yt:@c", url="u", title=f"v{i}", position=i,
                        extract_status=st, plan_rank=3 if i == 0 else None, plan_reason="old"))
        s.commit()
    payload = {"videos": [{"id": "yt:1", "rank": 1, "reason": "прогнозы"},
                          {"id": "yt:2", "rank": 2, "reason": "уже разобрано"},
                          {"id": "yt:nope", "rank": 3, "reason": "выдумано"}]}
    stats = plan_channel(sessions, "yt:@c", adapters={"fake": FakeAdapter(payload)}, config=CONFIG)
    assert stats.picks == [("yt:1", 1, "прогнозы")]
    with sessions() as s:
        assert s.get(Video, "yt:1").plan_rank == 1 and s.get(Video, "yt:1").plan_reason == "прогнозы"
        assert s.get(Video, "yt:0").plan_rank is None and s.get(Video, "yt:0").plan_reason is None
        assert s.get(Video, "yt:2").plan_rank is None


# --- check: refusals and the page rule -----------------------------------------------


def test_check_refuses_news_and_uncheckable_claims(sessions):
    ids = _seed_takes(sessions)
    with sessions() as s:
        news_id = s.query(Claim).filter(Claim.origin == "news").one().id
    adapter = FakeAdapter({"status": "pending", "note": "", "evidence": []})
    for cid in (news_id, ids[1]):
        with pytest.raises(CheckFailed, match="not"):
            check_claim(sessions, cid, adapters={"fake": adapter}, config=CONFIG)
        with pytest.raises(ValueError, match="not checkable"):
            enqueue(sessions, "check", str(cid))
    assert adapter.calls == []


def test_snippet_only_evidence_cannot_confirm(sessions):
    cid = _seed_claim(sessions)
    ev = [{"url": "https://a.example", "seen": "snippet"}, {"url": "https://b.example", "seen": "snippet"}]
    out = check_claim(sessions, cid, adapters={"fake": FakeAdapter(
        {"status": "confirmed", "note": "Нашёл.", "evidence": ev})}, config=CONFIG)
    assert out.status == "unverified" and "сниппет" in out.note
    ev[1]["seen"] = "page"
    out = check_claim(sessions, cid, adapters={"fake": FakeAdapter(
        {"status": "refuted", "note": "Нашёл.", "evidence": ev})}, config=CONFIG)
    assert out.status == "refuted"
    with sessions() as s:
        assert sorted(e.kind for e in s.query(Evidence).all()) == ["web_page", "web_snippet"]


# --- jobs: cancel, pause, order, totals, estimates -----------------------------------


def test_cancel_queued_job_never_runs_and_restores_flag(sessions):
    cid = _seed_claim(sessions)
    job = enqueue(sessions, "check", str(cid))
    assert cancel_job(sessions, job.id) == "canceled"
    adapter = FakeAdapter({"status": "pending", "note": "", "evidence": []})
    assert run_once(sessions, adapters={"fake": adapter}, config=CONFIG) is False
    with sessions() as s:
        assert s.get(Job, job.id).status == "canceled" and s.get(Job, job.id).finished_at
        assert s.get(Claim, cid).status == "unchecked"
    assert adapter.calls == []


class CancelAfterFirstCall(FakeAdapter):
    def complete(self, *a, **kw):
        res = super().complete(*a, **kw)
        with self.sessions() as s:
            s.query(Job).update({Job.cancel_requested: True})
            s.commit()
        return res


@pytest.mark.parametrize("claims, expected", [([], "none"), ("one", "done")])
def test_cancel_running_extract_between_chunks_restores_flag(sessions, monkeypatch, claims, expected):
    with sessions() as s:
        s.add(Channel(id="yt:@c", url="u"))
        s.add(Video(id="yt:v", channel_id="yt:@c", url="u", title="t"))
        s.commit()
    monkeypatch.setattr("claimcheck.extract.ensure_transcript", lambda sess, video: _cues(1500))
    quote = "слово0 слово5 слово10 слово15 слово20 слово25"
    payload = {"claims": [] if not claims else [
        {"t": "00:00", "origin": "own", "quote": quote, "text": "Тейк.", "type": "fact",
         "checkable": True}]}
    adapter = CancelAfterFirstCall(payload)
    adapter.sessions = sessions
    job = enqueue(sessions, "extract", "yt:v")
    assert run_once(sessions, adapters={"fake": adapter}, config=CONFIG) is True
    assert len(adapter.calls) == 1  # chunks 2 and 3 never started
    with sessions() as s:
        j = s.get(Job, job.id)
        assert j.status == "canceled" and j.progress == "1/3"
        assert s.get(Video, "yt:v").extract_status == expected
        assert s.query(Job).filter(Job.kind == "rank").count() == 0


def test_pause_stops_job_pickup(sessions):
    cid = _seed_claim(sessions)
    enqueue(sessions, "check", str(cid))
    adapter = FakeAdapter({"status": "pending", "note": "", "evidence": []})
    set_paused(sessions, True)
    assert run_once(sessions, adapters={"fake": adapter}, config=CONFIG) is False
    assert adapter.calls == []
    set_paused(sessions, False)
    assert run_once(sessions, adapters={"fake": adapter}, config=CONFIG) is True


def test_pick_order_is_plan_rank_check_extract(sessions):
    cid = _seed_claim(sessions)
    with sessions() as s:
        s.add(Video(id="yt:w", channel_id="yt:@c", url="u", title="w"))
        s.commit()
    for kind, target in [("extract", "yt:w"), ("check", str(cid)), ("rank", "yt:v"),
                         ("plan", "yt:@c")]:
        enqueue(sessions, kind, target)
    adapter = FakeAdapter({"status": "pending", "note": "", "evidence": [], "takes": [],
                           "key": [], "videos": []})
    while run_once(sessions, adapters={"fake": adapter}, config=CONFIG):
        pass
    with sessions() as s:
        ran = [j.kind for j in s.query(Job).order_by(Job.started_at, Job.id)]
    assert ran == ["plan", "rank", "check", "extract"]


def test_run_once_picks_the_short_job_before_older_extract(sessions):
    cid = _seed_claim(sessions)
    ext = enqueue(sessions, "extract", "yt:v")
    chk = enqueue(sessions, "check", str(cid))
    adapter = FakeAdapter({"status": "pending", "note": "", "evidence": []})
    run_once(sessions, adapters={"fake": adapter}, config=CONFIG)
    with sessions() as s:
        assert s.get(Job, chk.id).status == "done" and s.get(Job, ext.id).status == "queued"


def test_job_totals_equal_sum_of_its_llm_calls(sessions):
    cid = _seed_claim(sessions)
    job = enqueue(sessions, "check", str(cid))
    run_once(sessions, adapters={"fake": FakeAdapter(
        {"status": "pending", "note": "", "evidence": []})}, config=CONFIG)
    with sessions() as s:
        rows = s.query(LLMCall).filter(LLMCall.job_id == job.id).all()
        j = s.get(Job, job.id)
        assert len(rows) == 1 and j.tokens_in == 10 and j.tokens_out == 5
        assert j.started_at is not None and j.finished_at is not None
    # a second call of the same job (e.g. the next chunk) is added to the running total
    llm.run(sessions, "checker", "s", "p", Out, job_id=job.id,
            adapters={"fake": FakeAdapter({"x": 1})}, config=CONFIG)
    with sessions() as s:
        rows = s.query(LLMCall).filter(LLMCall.job_id == job.id).all()
        j = s.get(Job, job.id)
        assert j.tokens_in == sum(r.tokens_in for r in rows) == 20
        assert j.tokens_out == sum(r.tokens_out for r in rows) == 10


def test_estimates_use_fallback_then_history(sessions):
    _seed_claim(sessions)
    with sessions() as s:
        s.get(Video, "yt:v").duration = 3000  # 5 chunks
        s.commit()
    assert estimate(sessions, "extract", "yt:v") == (35 * 5, 14_000 * 5)
    assert estimate(sessions, "check", "1") == (60, 15_000)
    assert estimate(sessions, "plan", "yt:@c") == (40, 12_000)
    with sessions() as s:
        s.add_all([LLMCall(role="reader", provider="p", model="m", duration_ms=20_000,
                           tokens_in=900, tokens_out=100),
                   LLMCall(role="reader", provider="p", model="m", duration_ms=40_000,
                           tokens_in=1900, tokens_out=100),
                   LLMCall(role="planner", provider="p", model="m", duration_ms=10_000,
                           tokens_in=500, tokens_out=500)])
        s.commit()
    assert estimate(sessions, "extract", "yt:v") == (30 * 5, 1500 * 5)
    assert estimate(sessions, "rank", "yt:v") == (10, 1000)
    job = enqueue(sessions, "extract", "yt:v")
    assert job.est_seconds == 150 and job.est_tokens == 7500
