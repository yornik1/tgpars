"""Calibrate ``dedup_threshold``: list card pairs in the grey zone for manual labelling.

    python -m tiktokpars.scripts.calibrate_dedup [--low 0.70] [--high 0.95]

Takes every distill card that has an embedding, prints the pairs whose cosine
lies in [low, high] (most similar first) and writes the same list to
``data/tiktok/reports/dedup-calibration-<date>.md`` with an empty «та же тема?»
column. Mark each pair, then set the threshold just above the highest cosine
of a pair marked «нет» (no false merges), in the «Каналы» tab or with
``pipeline_settings``.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from sqlalchemy import select

from ..config import load_settings
from ..db.models import Analysis
from ..distill import settings as cfg
from ..distill.dedup import from_bytes
from ..service import Store

MIN_CARDS = 30


def grey_pairs(cards: list[Analysis], low: float, high: float) -> list[tuple[float, Analysis, Analysis]]:
    import numpy as np

    vectors = []
    for card in cards:
        v = from_bytes(card.embedding)
        norm = float(np.linalg.norm(v))
        vectors.append(v / norm if norm else v)
    pairs = []
    for i in range(len(cards)):
        for j in range(i + 1, len(cards)):
            if vectors[i].shape != vectors[j].shape:
                continue
            cosine = float(vectors[i] @ vectors[j])
            if low <= cosine <= high:
                pairs.append((cosine, cards[i], cards[j]))
    pairs.sort(key=lambda p: -p[0])
    return pairs


def _cell(text: str | None) -> str:
    return (text or "").replace("|", "/").replace("\n", " ")[:140]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="calibrate_dedup", description=__doc__.split("\n")[0])
    p.add_argument("--low", type=float, default=0.70)
    p.add_argument("--high", type=float, default=0.95)
    args = p.parse_args(argv)

    settings = load_settings()
    store = Store(settings)
    with store.sessions() as session:
        cards = list(session.scalars(
            select(Analysis).where(Analysis.kind == "distill", Analysis.embedding.is_not(None))
            .order_by(Analysis.id)
        ))
        without = session.query(Analysis).filter(
            Analysis.kind == "distill", Analysis.embedding.is_(None)).count()
    current = cfg.get(store.sessions, "dedup_threshold")

    summary = (f"Карточек с эмбеддингом: {len(cards)} (без эмбеддинга: {without}). "
               f"Текущий порог: {current}. Окно: косинус {args.low}–{args.high}.")
    lines = [f"# Калибровка склейки карточек — {date.today().isoformat()}", "", summary, ""]
    if len(cards) < MIN_CARDS:
        msg = (f"Мало карточек для калибровки: {len(cards)} < {MIN_CARDS}. "
               "Пары ниже — только для ориентира; повторите, когда карточек станет больше.")
        print(msg)
        lines += [f"**{msg}**", ""]
    pairs = grey_pairs(cards, args.low, args.high)
    lines += ["| косинус | карточка A | карточка B | та же тема? |", "|---|---|---|---|"]
    for cosine, a, b in pairs:
        print(f"{cosine:.3f}  [{a.video_id}] {_cell(a.headline)}\n       [{b.video_id}] {_cell(b.headline)}")
        lines.append(f"| {cosine:.3f} | {_cell(a.headline)} (`{a.video_id}`) | "
                     f"{_cell(b.headline)} (`{b.video_id}`) |  |")
    if not pairs:
        print("Пар в серой зоне нет.")
        lines.append("| — | пар в серой зоне нет | | |")
    lines += ["", "Порог = чуть выше самого большого косинуса среди пар с ответом «нет»."]

    out = Path(settings.reports_dir) / f"dedup-calibration-{date.today().isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n{len(pairs)} пар; отчёт: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
