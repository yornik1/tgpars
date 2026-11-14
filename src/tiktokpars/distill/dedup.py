"""Glue near-duplicate cards together: the same idea from several videos = one cluster.

Each distill card's ``headline + theses`` is embedded once (local bge-m3, never
downloaded: offline / ``local_files_only``) and stored as float32 bytes in
``analyses.embedding``. A new card joins the cluster of the most similar card
of the last 14 days when the cosine is at/above ``dedup_threshold``; otherwise
it starts its own cluster (``cluster_id`` = its own analysis id).

Without the model (not cached, torch broken) cards are glued only when their
category and normalized headline are equal.

The model takes ~2.3 GB, so it is loaded lazily and unloaded after 10 minutes
without use. The embedding call runs outside any DB transaction.
"""

from __future__ import annotations

import gc
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Analysis, as_utc

log = logging.getLogger("tiktokpars.distill.dedup")

MODEL_ID = "BAAI/bge-m3"
WINDOW = timedelta(days=14)
IDLE_UNLOAD_S = 600
RETRY_LOAD_S = 3600

Sessions = Callable[[], Session]


class Embedder(Protocol):
    def encode(self, texts: list[str]) -> list[Sequence[float]] | None:
        """One vector per text, or None when the model is unavailable."""


def _release_torch_cache() -> None:
    """Hand the freed model memory back to macOS.

    Dropping the model frees its tensors only inside PyTorch's caching allocator:
    on Apple Silicon ~3 GB of Metal buffers stayed mapped to the daemon for days
    after the "unload" until the cache was emptied.
    """
    try:
        import torch
    except Exception:  # noqa: BLE001 - torch missing/broken: nothing to release
        return
    try:
        if torch.backends.mps.is_available():
            torch.mps.empty_cache()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception as exc:  # noqa: BLE001 - best effort, never break the daemon
        log.warning("could not empty the torch cache: %s", exc)


class BgeEmbedder:
    """Lazy local bge-m3 via sentence-transformers; unloads itself when idle."""

    def __init__(self, model_id: str = MODEL_ID, idle_unload_s: float = IDLE_UNLOAD_S) -> None:
        self.model_id = model_id
        self.idle_unload_s = idle_unload_s
        self._model = None
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._failed_at: float | None = None

    def _load(self):
        if self._model is not None:
            return self._model
        if self._failed_at is not None and time.monotonic() - self._failed_at < RETRY_LOAD_S:
            return None
        # Never reach the network: the model must already be in ~/.cache/huggingface.
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        try:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_id, local_files_only=True)
        except Exception as exc:  # noqa: BLE001 - no model = fallback clustering, not a crash
            log.warning("embedding model %s unavailable (%s); clustering by headline",
                        self.model_id, exc)
            self._failed_at = time.monotonic()
            return None
        log.info("embedding model %s loaded", self.model_id)
        return self._model

    def _schedule_unload(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(self.idle_unload_s, self.unload)
        self._timer.daemon = True
        self._timer.start()

    def unload(self) -> None:
        with self._lock:
            if self._model is None:
                return
            self._model = None
            gc.collect()
            _release_torch_cache()
            log.info("embedding model %s unloaded (idle)", self.model_id)

    def encode(self, texts: list[str]) -> list[Sequence[float]] | None:
        with self._lock:
            model = self._load()
            if model is None:
                return None
            vectors = model.encode(texts, normalize_embeddings=True)
            self._schedule_unload()
        return [list(map(float, v)) for v in vectors]


_default: BgeEmbedder | None = None


def default_embedder() -> BgeEmbedder:
    global _default
    if _default is None:
        _default = BgeEmbedder()
    return _default


# --- vectors ------------------------------------------------------------------


def to_bytes(vector: Sequence[float]) -> bytes:
    import numpy as np

    return np.asarray(vector, dtype=np.float32).tobytes()


def from_bytes(blob: bytes):
    import numpy as np

    return np.frombuffer(blob, dtype=np.float32)


def _unit(vector):
    import numpy as np

    v = np.asarray(vector, dtype=np.float32)
    norm = float(np.linalg.norm(v))
    return v / norm if norm else v


def card_text(card: dict) -> str:
    """What is compared: the headline and the theses (not the score or tools)."""
    theses = card.get("theses") or []
    if isinstance(theses, str):
        theses = [theses]
    return "\n".join([str(card.get("headline") or ""), *(str(t) for t in theses)]).strip()


def normalize_headline(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()


# --- clustering ---------------------------------------------------------------




def assign_cluster(
    sessions: Sessions,
    analysis_id: int,
    embedder: Embedder | None,
    threshold: float,
    now: datetime | None = None,
) -> int | None:
    """Embed a distill card and set its ``cluster_id``; returns the cluster id."""
    now = as_utc(now or datetime.now(UTC))
    with sessions() as session:
        card = session.get(Analysis, analysis_id)
        if card is None:
            return None
        try:
            data = json.loads(card.json)
        except ValueError:
            data = {}
        text = card_text(data) or card.headline or ""
        category, headline = card.category, card.headline

    vector = None
    if embedder is not None and text:
        try:
            got = embedder.encode([text])
            vector = _unit(got[0]) if got else None
        except Exception as exc:  # noqa: BLE001 - a broken model must not lose the card
            log.warning("embedding failed for analysis %s: %s", analysis_id, exc)

    since = now - WINDOW
    with sessions() as session:
        card = session.get(Analysis, analysis_id)
        if card is None:
            return None
        others = session.scalars(
            select(Analysis).where(
                Analysis.kind == "distill",
                Analysis.id != analysis_id,
                Analysis.created_at >= since,
                Analysis.cluster_id.is_not(None),
            )
        ).all()
        cluster_id = None
        if vector is not None:
            card.embedding = to_bytes(vector)
            best = threshold
            for other in others:
                if not other.embedding:
                    continue
                other_vec = from_bytes(other.embedding)
                if other_vec.shape != vector.shape:
                    continue
                cosine = float(_unit(other_vec) @ vector)
                if cosine >= best:
                    best, cluster_id = cosine, other.cluster_id
        else:
            key = normalize_headline(headline)
            for other in others:
                if key and other.category == category and normalize_headline(other.headline) == key:
                    cluster_id = other.cluster_id
                    break
        card.cluster_id = cluster_id if cluster_id is not None else card.id
        session.commit()
        return card.cluster_id
