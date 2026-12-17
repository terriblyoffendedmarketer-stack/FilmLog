# scripts/backfill_genres.py — Fills in missing TMDB genres (and missing runtime/overview/backdrop) for films.
# Usage: .venv/bin/python scripts/backfill_genres.py [--dry-run]
# Requires: TMDB_API_KEY in .env. Only fills empty fields; never overwrites anything already set.
#
# Gotchas:
# - Written after sync_jellyfin.py stored NULL genres for 124 films (read "genres" instead of
#   "tmdb_genres"). TV rows need get_tv_details, movie rows get_movie_details; "anime" rows can be
#   either, so try movie first, then TV, and keep whichever returns the same title.

import sys
import json
import time
import argparse
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")
from filmlog import db, tmdb


def main(dry_run: bool):
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT tmdb_id, title, media_type FROM films "
            "WHERE tmdb_genres IS NULL OR tmdb_genres IN ('', '[]', 'null')").fetchall()
    print(f"Films with no genres: {len(rows)}")
    fixed = 0
    for tid, title, mt in rows:
        fetchers = [tmdb.get_tv_details] if mt == "tv" else [tmdb.get_movie_details]
        if mt == "anime":
            fetchers = [tmdb.get_movie_details, tmdb.get_tv_details]
        d = None
        for f in fetchers:
            try:
                cand = f(tid)
            except Exception:
                continue
            if cand and (cand["title"].lower() == (title or "").lower() or len(fetchers) == 1):
                d = cand
                break
        time.sleep(0.15)
        if not d or not d.get("tmdb_genres"):
            print(f"  ? {title} ({tid}): nothing from TMDB")
            continue
        print(f"  + {title}: {', '.join(d['tmdb_genres'])}")
        if dry_run:
            continue
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE films SET tmdb_genres = ?, runtime = COALESCE(runtime, ?), overview = COALESCE(NULLIF(overview, ''), ?),"
                " backdrop_url = COALESCE(backdrop_url, ?) WHERE tmdb_id = ?",
                (json.dumps(d["tmdb_genres"]), d.get("runtime"), d.get("overview"), d.get("backdrop_url"), tid))
            conn.commit()
        fixed += 1
    print(f"Filled: {fixed}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    main(ap.parse_args().dry_run)
