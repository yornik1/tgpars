"""Keep tests independent of the project's .env.

Settings also read ``.env``; when it switches the live pipeline to another LLM backend
(``TT_LLM_BACKEND=vibe``) tests that build a default ``Settings`` would call the real
CLI. Environment variables win over ``.env``, so pin the default here; tests that need
Vibe pass ``TT_LLM_BACKEND="vibe"`` to ``Settings`` explicitly.
"""

import pytest


@pytest.fixture(autouse=True)
def _llm_backend_claude(monkeypatch):
    monkeypatch.setenv("TT_LLM_BACKEND", "claude")
