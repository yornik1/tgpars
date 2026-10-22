"""Dedup threshold: the default separates hand-made duplicate / different pairs
with the real local bge-m3, and the calibration script lists grey-zone pairs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tiktokpars.db.models import Analysis
from tiktokpars.distill import dedup
from tiktokpars.distill.settings import DEFAULTS

PAIRS = Path(__file__).parent / "fixtures" / "dedup_pairs.json"


def test_default_threshold_separates_fixture_pairs():
    np = pytest.importorskip("numpy")
    pytest.importorskip("sentence_transformers")
    pairs = json.loads(PAIRS.read_text(encoding="utf-8"))["pairs"]
    embedder = dedup.BgeEmbedder(idle_unload_s=5)
    first = embedder.encode(["проверка"])
    if first is None:  # model not in the local cache: the only allowed skip
        pytest.skip("bge-m3 is not available locally")
    threshold = DEFAULTS["dedup_threshold"]
    same, different = [], []
    for p in pairs:
        va, vb = embedder.encode([dedup.card_text(p["a"]), dedup.card_text(p["b"])])
        cosine = float(np.dot(va, vb))
        (same if p["label"] == "same" else different).append(cosine)
    embedder.unload()
    assert max(different) < threshold, (different, threshold)  # no false merges
    assert sum(c >= threshold for c in same) >= len(same) // 2, (same, threshold)


def test_calibration_script_reports_grey_pairs(tmp_path, monkeypatch, capsys):
    from tiktokpars.config import Settings
    from tiktokpars.scripts import calibrate_dedup
    from tiktokpars.service import Store

    monkeypatch.setenv("TT_DATABASE_URL", f"sqlite:///{tmp_path / 'c.db'}")
    monkeypatch.setenv("TT_DATA_DIR", str(tmp_path))
    store = Store(Settings())
    vectors = {"a": [1.0, 0.0], "b": [0.8, 0.6], "c": [0.0, 1.0]}  # a·b = 0.8, others outside
    with store.sessions() as s:
        for vid, vec in vectors.items():
            s.add(Analysis(video_id=vid, kind="distill", json="{}", useful=True,
                           headline=f"заголовок {vid}", embedding=dedup.to_bytes(vec)))
        s.commit()
    assert calibrate_dedup.main([]) == 0
    out = capsys.readouterr().out
    assert "Мало карточек" in out and "0.800" in out and "1 пар" in out
    report = next((tmp_path / "reports").glob("dedup-calibration-*.md")).read_text(encoding="utf-8")
    assert "заголовок a" in report and "заголовок b" in report and "заголовок c" not in report
