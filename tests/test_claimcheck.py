"""claimcheck unit tests: no network, no LLM."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from claimcheck import llm
from claimcheck.check import CheckOut, EvidenceOut, apply_source_rule, check_claim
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
from claimcheck.worker import enqueue, requeue_running, run_once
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
    one = [EvidenceOut(url="https://a.example"), EvidenceOut(url=None, quote="x")]
    two = [EvidenceOut(url="https://a.example"), EvidenceOut(url="https://b.example")]
    assert apply_source_rule("confirmed", one) == "unverified"
    assert apply_source_rule("refuted", []) == "unverified"
    assert apply_source_rule("confirmed", two) == "confirmed"
    assert apply_source_rule("pending", []) == "pending"


class FakeAdapter:
    def __init__(self, payload: dict | str, *, ok: bool = True, system_error: bool = False):
        self.payload = payload
        self.ok, self.system_error = ok, system_error
        self.calls: list[dict] = []

    def complete(self, model, system, prompt, *, tools=(), max_turns=None, timeout):
        self.calls.append({"model": model, "prompt": prompt, "tools": tools})
        text = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        return llm.RawResult(ok=self.ok, text=text, tokens_in=10, tokens_out=5,
                             error=None if self.ok else "boom", system_error=self.system_error)


CONFIG = {
    "roles": {"reader": ["fake:small", "fake:big"], "judge": ["fake:big"]},
    "limits": {"per_day": {"fake:small": 2}},
}


def _seed_claim(sessions) -> int:
    with sessions() as s:
        s.add(Channel(id="yt:@c", url="u"))
        s.add(Video(id="yt:v", channel_id="yt:@c", url="u", title="t"))
        claim = Claim(video_id="yt:v", t_start=5, quote="цитата", text="Биткоин вырастет.",
                      type="prediction")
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
        assert [e.kind for e in s.query(Evidence).all()] == ["web"]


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
    res = llm.run(sessions, "judge", "s", "p", Out, adapters={"fake": adapter}, config=CONFIG)
    assert not res.ok and not res.system_error and "schema" in (res.error or "")
    assert len(adapter.calls) == 2 and "Проблема" in adapter.calls[1]["prompt"]
    with sessions() as s:
        assert s.query(LLMCall).count() == 2


def test_system_error_falls_through_to_next_provider(sessions):
    bad = FakeAdapter("", ok=False, system_error=True)
    res = llm.run(sessions, "judge", "s", "p", Out, adapters={"fake": bad}, config=CONFIG)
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
