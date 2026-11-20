"""«Разведка»: find channels for the feed and give each a trial score.

Usage:
    tiktokpars-scout find [--topic "…" …] [--limit 12]   # web search -> new candidates
    tiktokpars-scout add @name yt:@name <link> …          # candidates by hand
    tiktokpars-scout eval [--id N] [--max N]              # evaluate queued (or one) candidates
    tiktokpars-scout list [--json]                        # candidates and the feed's baseline

``find`` and ``add`` only queue; ``eval`` does the work (listing, whisper, one Sonnet
call per trial card). The web tab «Разведка» does the same with buttons.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from ..config import load_settings
from ..distill import scout
from ..service import Store


def _print_list(store: Store) -> None:
    with store.sessions() as session:
        items = scout.listing(session, include_hidden=True)
        base = scout.baseline(session)
    print("Каналы ленты (средняя оценка карточек · карточек ≥7 · всего):")
    for b in base:
        print(f"  @{b['username']:<20} {b['avg_score'] if b['avg_score'] is not None else '–':>4}"
              f" · {b['good_n']} · {b['cards']}")
    print("\nКандидаты:")
    for c in items:
        score = f"{c['avg_score']:.1f}" if c["avg_score"] is not None else "–"
        print(f"  [{c['id']:>3}] {c['label']:<24} {c['status']:<8} оценка {score:>4}"
              f" · ≥7: {c['good_n'] or 0}/{c['sample_n'] or 0}"
              f" · 30д: {c['posts_30d'] if c['posts_30d'] is not None else '–'}"
              f" · медиана просмотров {c['median_views'] or '–'}")
        for s in c["samples"][:3]:
            print(f"        {s['score']:.0f}/10 {s['headline'] or ''}"[:160])
        if c["error"]:
            print(f"        ошибка: {c['error']}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-scout", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find", help="web search for new candidate channels")
    f.add_argument("--topic", action="append", default=[], help="topic (repeatable)")
    f.add_argument("--limit", type=int, default=scout.FIND_LIMIT)
    a = sub.add_parser("add", help="add candidates by hand")
    a.add_argument("channels", nargs="+")
    e = sub.add_parser("eval", help="evaluate queued candidates")
    e.add_argument("--id", type=int, help="queue and evaluate only this candidate")
    e.add_argument("--max", type=int, help="evaluate at most N candidates")
    ls = sub.add_parser("list", help="show candidates and the feed's baseline")
    ls.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    store = Store(load_settings())
    if args.cmd == "find":
        result = scout.find(store, topics=args.topic, limit=args.limit)
        print(json.dumps(result, ensure_ascii=False, indent=1))
    elif args.cmd == "add":
        print(json.dumps(scout.add(store, args.channels), ensure_ascii=False, indent=1))
    elif args.cmd == "eval":
        if args.id is not None:
            if not scout.queue(store, args.id):
                print(f"кандидат {args.id} не найден, уже оценивается или в ленте", file=sys.stderr)
                return 1
            print(json.dumps(scout.evaluate(store, args.id, progress=print), ensure_ascii=False))
        else:
            print(scout.run_queue(store, progress=print, max_items=args.max))
    elif args.cmd == "list":
        if args.json:
            with store.sessions() as session:
                out = {"candidates": scout.listing(session, include_hidden=True),
                       "baseline": scout.baseline(session)}
            print(json.dumps(out, ensure_ascii=False, indent=1))
        else:
            _print_list(store)
    return 0


if __name__ == "__main__":
    sys.exit(main())
