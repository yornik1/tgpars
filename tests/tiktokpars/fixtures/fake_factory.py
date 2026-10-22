"""Stand-in for the burn skill's factory_db.py with the same CLI and exit codes
(claim: exit 3 + "REJECT: slug|genre" on stderr). Stdlib only."""
import argparse
import json
import sqlite3
import sys

p = argparse.ArgumentParser()
p.add_argument("--db", required=True)
sub = p.add_subparsers(dest="cmd", required=True)
sub.add_parser("init")
sub.add_parser("list").add_argument("--status")
c = sub.add_parser("claim")
for name in ("slug", "genre", "lane", "pitch", "window"):
    c.add_argument(f"--{name}", default="")
m = sub.add_parser("mark")
m.add_argument("--slug", required=True)
m.add_argument("--status", required=True)
a = p.parse_args()

db = sqlite3.connect(a.db)
db.execute("CREATE TABLE IF NOT EXISTS prototypes(id INTEGER PRIMARY KEY, slug TEXT UNIQUE,"
           " genre TEXT, status TEXT)")
if a.cmd == "init":
    print("factory db ready")
elif a.cmd == "list":
    rows = db.execute("SELECT id, slug, genre, status FROM prototypes ORDER BY id").fetchall()
    print(json.dumps([dict(zip(("id", "slug", "genre", "status"), r)) for r in rows]))
elif a.cmd == "claim":
    taken = db.execute("SELECT slug, genre FROM prototypes WHERE status IN"
                       " ('claimed','building','built')").fetchall()
    if a.slug in {t[0] for t in taken}:
        print(f"REJECT: slug '{a.slug}' taken", file=sys.stderr)
        sys.exit(3)
    if a.genre in {t[1] for t in taken}:
        print(f"REJECT: genre '{a.genre}' taken", file=sys.stderr)
        sys.exit(3)
    nid = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM prototypes").fetchone()[0]
    db.execute("INSERT INTO prototypes VALUES (?,?,?, 'claimed')", (nid, a.slug, a.genre))
    db.commit()
    print(f"CLAIMED {nid:03d}-{a.slug} [{a.genre}] by {a.window}")
elif a.cmd == "mark":
    db.execute("UPDATE prototypes SET status=? WHERE slug=?", (a.status, a.slug))
    db.commit()
    print(f"{a.slug} -> {a.status}")
