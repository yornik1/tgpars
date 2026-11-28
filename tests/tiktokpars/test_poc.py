from __future__ import annotations

import json
import subprocess
import sys

import pytest
from sqlalchemy import select

from tests.tiktokpars.test_pipeline import FIXTURES, _add_video, _analysis, _items, env  # noqa: F401
from tiktokpars.db.models import Analysis, Feedback, LLMCall
from tiktokpars.distill import feed, pipeline, poc, queue
from tiktokpars.distill import settings as cfg
from tiktokpars.distill.llm import build_argv


@pytest.fixture
def penv(env, tmp_path, monkeypatch):  # noqa: F811 - the imported fixture
    settings = env.store.settings
    monkeypatch.setattr(settings, "factory_script", str(FIXTURES / "fake_factory.py"))
    monkeypatch.setattr(settings, "prototypes_dir", str(tmp_path / "prototypes"))
    return env


def _card_and_dig(store, vid, headline="Cursor agent за вечер"):
    with store.sessions() as session:
        session.add(Analysis(video_id=vid, kind="distill", json=json.dumps({"headline": headline}),
                             useful=True, score=8, headline=headline, category="ai_tools"))
        session.add(Analysis(video_id=vid, kind="dig", json=json.dumps(
            {"verdict": "ok", "poc_worth": True, "poc_brief": "собрать демо"})))
        session.commit()


def _factory_rows(settings):
    out = subprocess.run(
        [sys.executable, settings.factory_script, "--db",
         str(poc.Factory(settings).db), "list"], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_no_poc_without_button(penv):
    store = penv.store
    _add_video(store, "v1")
    _card_and_dig(store, "v1")
    queue.enqueue(store.sessions, "v1", "dig")
    pipeline.run_once(store, stages=("dig",))
    assert ("v1", "poc") not in _items(store)


def test_poc_button_builds_prototype(penv):
    store = penv.store
    _add_video(store, "v123456")
    _card_and_dig(store, "v123456")
    assert feed.apply_feedback(store.sessions, "v123456", "poc")["enqueued"] == ["poc"]
    events = []
    pipeline.run_once(store, stages=("poc",), on_event=lambda k, **d: events.append((k, d)))

    assert _items(store)[("v123456", "poc")].status == "done"
    result = json.loads(_analysis(store, "v123456", "poc").json)
    assert result["slug"] == "cursor-agent-123456"
    assert result["path"].endswith("001-cursor-agent-123456")
    assert "server.py" in result["files_on_disk"]
    rows = _factory_rows(store.settings)
    assert rows == [{"id": 1, "slug": "cursor-agent-123456", "genre": "tt-v123456",
                     "status": "built"}]
    assert [k for k, _ in events].count("poc_ready") == 1
    # The model ran inside the prototype folder, restricted, without Bash.
    call = json.loads(min(penv.dump.glob("call-*.json")).read_text())  # the build, not the report
    assert call["cwd"] == result["path"]
    assert "--restricted" in call["argv"] and not any("Bash" in a for a in call["argv"])
    with store.sessions() as session:
        # the build, then the plain-language report on it
        assert [c.stage for c in session.scalars(select(LLMCall))] == ["poc", "poc_report"]


def test_pause_skips_only_prototypes_nobody_pressed(penv):
    store = penv.store
    _add_video(store, "v123456")
    _card_and_dig(store, "v123456")
    queue.enqueue(store.sessions, "v123456", "poc")  # queued by the system, not by 🧪
    cfg.set_value(store.sessions, "poc_enabled", 0)
    pipeline.run_once(store, stages=("poc",))

    item = _items(store)[("v123456", "poc")]
    assert (item.status, item.error) == ("skipped", "прототипы на паузе")
    assert not poc.Factory(store.settings).db.exists()  # no prototype was claimed
    with store.sessions() as session:
        assert list(session.scalars(select(LLMCall))) == []


def test_pressed_prototype_builds_even_when_paused(penv):
    store = penv.store
    _add_video(store, "v123456")
    _card_and_dig(store, "v123456")
    cfg.set_value(store.sessions, "poc_enabled", 0)
    assert feed.apply_feedback(store.sessions, "v123456", "poc")["enqueued"] == ["poc"]
    pipeline.run_once(store, stages=("poc",))
    assert _items(store)[("v123456", "poc")].status == "done"


def test_slug_collision_gets_suffix_not_skipped(penv):
    store = penv.store
    settings = store.settings
    factory = poc.Factory(settings)
    # Another prototype already uses the slug this video would get.
    first = factory.claim("other", None)
    assert first.slug == "idea-other"
    subprocess.run([sys.executable, settings.factory_script, "--db", str(factory.db), "claim",
                    "--slug", "cursor-agent-123456", "--genre", "burn-genre"], check=True,
                   capture_output=True)
    claim = factory.claim("v123456", "Cursor agent за вечер")
    assert claim.slug == "cursor-agent-123456-2"


def test_restart_after_claim_reuses_folder(penv):
    store = penv.store
    _add_video(store, "v123456")
    _card_and_dig(store, "v123456")
    factory = poc.Factory(store.settings)
    claimed = factory.claim("v123456", "Cursor agent за вечер")  # killed right after this
    with store.sessions() as session:
        session.add(Feedback(video_id="v123456", kind="poc"))
        session.commit()
    queue.enqueue(store.sessions, "v123456", "poc", bypass_limit=True)
    pipeline.run_once(store, stages=("poc",))
    result = json.loads(_analysis(store, "v123456", "poc").json)
    assert result["path"] == str(claimed.folder)
    assert len(_factory_rows(store.settings)) == 1


def test_missing_factory_script_is_an_item_error(penv, monkeypatch):
    store = penv.store
    monkeypatch.setattr(store.settings, "factory_script", "/nonexistent/factory_db.py")
    _add_video(store, "v9")
    _card_and_dig(store, "v9")
    queue.enqueue(store.sessions, "v9", "poc", bypass_limit=True)
    pipeline.run_once(store, stages=("poc",))
    item = _items(store)[("v9", "poc")]
    assert item.status == "queued" and "factory_db.py" in (item.error or "")


def test_poc_argv_never_has_bash():
    argv = build_argv("poc", "opus", "sys", tools=("Read", "Write", "Edit"), max_turns=40,
                      restricted=True)
    assert "--restricted" in argv and "Bash" not in " ".join(argv)
    with pytest.raises(ValueError):
        build_argv("poc", "opus", "sys", tools=("Read", "Bash"), restricted=True)


def test_slugify():
    assert poc.slugify("Cursor + MCP: агент за вечер", "7428123456") == "cursor-mcp-123456"
    assert poc.slugify("Только русский текст", "abc") == "idea-abc"


def test_poc_report_is_stored_with_a_known_status(penv, monkeypatch):
    store = penv.store
    _add_video(store, "v123456")
    _card_and_dig(store, "v123456")
    folder = store.settings.prototypes_dir
    from pathlib import Path
    d = Path(folder) / "001-x"
    d.mkdir(parents=True)
    (d / "README.md").write_text("# X\n\nДемо.")
    with store.sessions() as session:
        session.add(Analysis(video_id="v123456", kind="poc", json=json.dumps({"path": str(d), "slug": "x"})))
        session.commit()
    from tiktokpars.distill.llm import LLMResult
    monkeypatch.setattr(pipeline, "run_claude", lambda *a, **k: LLMResult(ok=True, data={
        "question": "Правда ли?", "status": "weird", "answer": "Ответа нет: выдумано.", "how": ["a", ""]}))
    rep = pipeline.make_poc_report(store, "v123456")
    assert rep["status"] == "demo" and rep["how"] == ["a"]
    with store.sessions() as session:
        stored = json.loads(session.scalar(select(Analysis).where(Analysis.kind == "poc")).json)
    assert stored["report"]["answer"] == "Ответа нет: выдумано." and stored["slug"] == "x"


def test_check_py_runs_after_build_with_vibe_logging_off(tmp_path):
    (tmp_path / "check.py").write_text(
        "import json, os\n"
        "json.dump({'answer': 'Да: 3 из 3'}, open('result.json', 'w'))\n"
        "print('vibe log', os.environ.get('VIBE_SESSION_LOGGING__ENABLED'))\n"
        "print('key', os.environ.get('ANTHROPIC_API_KEY'))\n")
    import os
    os.environ["ANTHROPIC_API_KEY"] = "secret"
    try:
        out = pipeline.run_poc_check(tmp_path)
    finally:
        os.environ.pop("ANTHROPIC_API_KEY")
    assert out["ok"] and out["has_result"]
    assert "vibe log false" in out["output"] and "key None" in out["output"]  # no keys leak in
    assert pipeline.run_poc_check(tmp_path / "none") is None


def test_rebuild_message_carries_the_demo_report():
    from tiktokpars.distill.prompts import poc_message
    msg = poc_message({"headline": "H"}, {"poc_brief": "B"},
                      {"status": "demo", "answer": "Ответа нет", "fake": "ответы моделей"})
    assert msg.startswith("## ПЕРЕСБОРКА") and "ответы моделей" in msg and "check.py" in msg
    assert not poc_message({"headline": "H"}, {}, {"status": "real"}).startswith("## ПЕРЕСБОРКА")


def test_agent_cli_path_finds_claude_and_vibe_dirs(tmp_path):
    from types import SimpleNamespace

    from tiktokpars.distill.llm import agent_cli_path
    s = SimpleNamespace(claude_bin="/opt/homebrew/bin/claude", vibe_bin="/Users/x/.local/bin/vibe")
    path = agent_cli_path(s, base="/usr/bin:/bin")
    assert path.split(":")[:2] == ["/opt/homebrew/bin", "/Users/x/.local/bin"]
    assert path.endswith("/usr/bin:/bin")
