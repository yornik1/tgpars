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


@pytest.fixture(autouse=True)
def _no_background_scout(monkeypatch):
    """A dry burn starts a channel search in a background thread; in tests that thread
    would outlive its test and touch the next one. Tests that need it patch it back."""
    from tiktokpars.distill import burn

    class _Off:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass
    monkeypatch.setattr(burn, "_thread", _Off)
