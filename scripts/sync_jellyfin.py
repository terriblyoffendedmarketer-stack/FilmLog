# scripts/sync_jellyfin.py — Adds new Jellyfin titles to the FilmLog watchlist and merges Jellyfin comments.
#
# Usage:
#   cd ~/Documents/"Claude Code"/FilmLog
#   .venv/bin/python scripts/sync_jellyfin.py            # do it
#   .venv/bin/python scripts/sync_jellyfin.py --dry-run  # only list what would be added
#   Normally run unattended by scripts/auto_sync.sh (Mac hourly + GitHub Actions daily), which commits
#   and pushes filmlog.db; the live Vercel app redeploys from GitHub main. Exit code 2 = TMDB unreachable.
#
# Requires: TMDB_API_KEY in .env. Jellyfin data comes from filmlog/jellyfin_source.py
#   (~/jellyfin-mac-setup, the live folder its LaunchAgent updates every 5 min; GitHub copy as fallback).
#
# Rules:
#   - TMDB id priority: OVERRIDES (hand-checked) > Jellyfin's own id (library.json "tmdb_id", set by
#     Identify) > title search. So fixing a match with Jellyfin's Identify button reaches FilmLog here.
#   - Never changes a film you already have (watched stays watched, notes untouched). When Jellyfin
#     re-identifies a title, the old entry is removed ONLY if it is an untouched auto-import.
#   - Every Jellyfin title it has resolved once is remembered in the jellyfin_links table, so a film
#     you later delete from FilmLog is not re-added, and differently-spelled titles skip TMDB next time.
#
# Gotchas:
#   - Jellyfin names differ from TMDB titles ("Leon" vs "Léon", "Dev.D", "Mom" vs "Young Mom"). Title
#     matching alone misses them; the old version then INSERTED a second row for the same tmdb_id
#     (31 duplicates, cleaned 2026-12-17). Always check the resolved tmdb_id against user_films.
#   - get_movie_details() returns genres under "tmdb_genres", not "genres". Reading "genres" stored NULL.
#   - Series must be searched with search_tv; movie and TV ids are separate TMDB namespaces but share
#     films.tmdb_id here, so a TV id that equals an existing movie's id is skipped, not merged.
#   - macOS file names may be Unicode NFD: "투 제니" from Jellyfin != the same text typed here. NFC first.
#   - Release-tag junk ("[1080p]", "(Dub)", ".x264", "Complete Box Set BRRip") must be stripped first.

import re
import sys
import unicodedata
import time
import argparse
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

from filmlog import db, tmdb
from filmlog.jellyfin_source import load_library, load_comments


def clean_title(raw_title: str) -> tuple[str, int | None]:
    """Clean filename/tag noise from Jellyfin titles and extract year if embedded."""
    title = raw_title.strip()

    year = None
    m = re.search(r'\((\d{4})(?:-\d{4})?\)\s*$', title)
    if m:
        year = int(m.group(1))
        title = title[:m.start()].strip()

    title = re.sub(r'\[.*?\]', '', title)
    title = re.sub(r'\((Dub|HD|Anime|Original|Short Film\)?|Season \d+)\)', '', title, flags=re.IGNORECASE)
    title = re.sub(r'\((\d{4})(?:-\d{4})?\)', '', title)  # leftover year ranges like LOST (2004-2010)
    title = re.sub(r'\b(Complete Box Set|BRRip|WEBRip|BluRay|ENG Sub|\+)\b.*$', '', title, flags=re.IGNORECASE)
    title = re.sub(r'[\s\.\-_](x264|x265|HEVC|DVDrip|BD|1080p|720p)\b.*$', '', title, flags=re.IGNORECASE)
    title = re.sub(r'\s+S\d{1,2}$', '', title)  # "Attack On Titan S2"
    # dots/underscores between words become spaces, but keep "Dev.D", "E.T.", "Adaptation."
    if ' ' not in title and (title.count('.') >= 2 or '_' in title) and not re.search(r'\b\w\.\w\.', title):
        title = title.replace('.', ' ').replace('_', ' ')
    title = re.sub(r'\s+', ' ', title).strip(' -')
    return title, year


# Jellyfin name -> ("movie"|"tv", TMDB id), checked by hand 2026-12-17. For names TMDB search gets
# wrong ("Punch" -> Sucker Punch, "Mom" -> Young Mom) or can't find (anthology parts, odd file names).
OVERRIDES = {
    "Punch": ("movie", 91078),                                   # Korean Wandeuki, not Sucker Punch
    "Mom": ("movie", 404604),                                    # Sridevi, Hindi, not Young Mom (Jellyfin: Secret Superstar, needs Identify)
    "Shahid": ("movie", 128206),                                 # Hansal Mehta 2013 (Jellyfin: 2024 German doc, needs Identify)
    "Albert Pinto Ko Gussa Kyun Aata Hai (1980)": ("movie", 87168),  # the 1980/81 original, not the 2019 remake
    "Beasts Clinging to the Straw": ("movie", 571648),           # TMDB: Beasts Clawing at Straws
    "Kanchana Seetha - Epic Retelling of the Ramayana (1978)": ("movie", 256641),
    "Steins;Gate Live Stage Adptation": ("movie", 760827),      # LIVING ADV: Steins;Gate
    "Walking with the Light": ("movie", 371659),                 # Bokura wa aruku, tada soredake
    "Bubbles & Stars": ("movie", 651878),                        # parts of Shuruaat Ka Interval (2014)
    "Final Interval": ("movie", 651878),
    "The Gatekeeper": ("movie", 651878),
    "Mulk": ("movie", 526090),                                   # Anubhav Sinha's Hindi film, not the 2018 English short
    "Amagi Brillant Park": ("tv", 65332),                        # misspelt folder name
    "Review Notebook of My Embarrassing Days": ("tv", 256938),  # a 2018 web series on TMDB, one file here
    "TO JENNY I 투 제니- Ep.1": ("tv", 80744),
    "TO JENNY I 투 제니- Ep.2": ("tv", 80744),
}


# Jellyfin titles that are NOT on TMDB at all: stay Jellyfin-only, never looked up or reported.
NOT_ON_TMDB = {
    "Action Drama Cut (Kannada)",   # PSBT short documentary (checked 2026-12-17)
}


def _ensure_links_table():
    with db.get_connection() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS jellyfin_links ("
            " jellyfin_key TEXT PRIMARY KEY,"   # lower(clean title)|year
            " tmdb_id INTEGER,"                 # NULL = looked up, no TMDB match
            " jellyfin_name TEXT,"
            " linked_at TEXT DEFAULT (datetime('now')))"
        )
        conn.commit()


def _resolve(title: str, year: int | None, is_series: bool, forced_id: int | None = None) -> dict | None:
    if forced_id:
        return tmdb.get_tv_details(forced_id) if is_series else tmdb.get_movie_details(forced_id)
    search = tmdb.search_tv if is_series else tmdb.search_movies
    candidates = search(title, year) or (search(title) if year else [])
    if not candidates:
        return None
    match = next((c for c in candidates if year and c.get("year") == year), candidates[0])
    details = tmdb.get_tv_details(match["tmdb_id"]) if is_series else tmdb.get_movie_details(match["tmdb_id"])
    return details or match


def _retire(old_tid: int, wanted: set):
    """Old match was wrong. Remove its FilmLog entry only if it is an untouched auto-import; else keep it."""
    if old_tid in wanted:
        return
    with db.get_connection() as conn:
        rows = conn.execute("SELECT id, status, source, personal_notes, rating, hall_of_fame, jellyfin_notes FROM user_films"
                            " WHERE tmdb_id = ?", (old_tid,)).fetchall()
        untouched = rows and all(
            r[1] == "watchlist" and r[2] in ("jellyfin", "harddrive_import") and r[4] is None and not r[5]
            and (r[3] or "").strip() in ("", "On hard drive.") for r in rows)
        if untouched:
            conn.execute("DELETE FROM user_films WHERE tmdb_id = ?", (old_tid,))
            print(f"  - removed wrong auto-added entry {old_tid}")
        elif rows:
            print(f"  · kept {old_tid}: it has your notes/rating or came from your own lists")
        conn.execute("DELETE FROM jellyfin_links WHERE tmdb_id = ?", (old_tid,))
        conn.commit()


def sync_library(dry_run: bool = False):
    print("=" * 60)
    print("FilmLog <- Jellyfin sync" + ("  (DRY RUN)" if dry_run else ""))
    print("=" * 60)

    lib, where = load_library()
    items = lib.get("items", [])
    print(f"Jellyfin library: {len(items)} items, exported {lib.get('synced_at')} from {where}")

    _ensure_links_table()
    with db.get_connection() as conn:
        by_title = {}
        film_type = {}
        for tid, t, y, mt in conn.execute("SELECT tmdb_id, lower(title), year, media_type FROM films"):
            by_title[(t.strip(), y)] = tid
            by_title.setdefault((t.strip(), None), tid)
            film_type[tid] = mt
        have = {r[0] for r in conn.execute("SELECT DISTINCT tmdb_id FROM user_films")}
        links = {k: v for k, v in conn.execute("SELECT jellyfin_key, tmdb_id FROM jellyfin_links")}

    # Every TMDB id this library points at (Jellyfin's own ids + OVERRIDES): never retire one of these.
    wanted = set()
    for it in items:
        f = OVERRIDES.get(unicodedata.normalize("NFC", it.get("name", "")))
        if f:
            wanted.add(f[1])
        elif it.get("tmdb_id"):
            wanted.add(int(it["tmdb_id"]))

    added, already, unmatched, repointed = [], 0, [], []
    failed = False
    for item in items:
        raw = item.get("name", "")
        y = item.get("year")
        if y and len(str(y)) > 4:
            y = int(str(y)[:4])  # YYYYMMDD
        title, extracted = clean_title(raw)
        year = y or extracted
        is_series = item.get("type") == "Series"
        key = f"{title.lower()}|{year or ''}"
        if unicodedata.normalize("NFC", raw) in NOT_ON_TMDB:
            already += 1
            continue
        forced = OVERRIDES.get(unicodedata.normalize("NFC", raw))  # macOS names can be NFD (Korean!)
        if forced:
            is_series = forced[0] == "tv"
        # Hand-checked OVERRIDES beat Jellyfin (it can be wrong until you press Identify), Jellyfin beats guessing.
        known_id = forced[1] if forced else (int(item["tmdb_id"]) if item.get("tmdb_id") else None)

        linked = links.get(key)
        if linked is not None and (known_id is None or linked == known_id):
            already += 1                       # resolved on an earlier run (even if since deleted)
            continue
        if linked is not None:                 # Jellyfin / OVERRIDES now say it is a different film
            repointed.append((raw, linked, known_id))
            if not dry_run:
                _retire(linked, wanted)

        tid = known_id or by_title.get((title.lower(), year)) or by_title.get((title.lower(), None))
        if tid and tid in have:
            already += 1
            if not dry_run:
                with db.get_connection() as conn:
                    conn.execute("INSERT OR REPLACE INTO jellyfin_links (jellyfin_key, tmdb_id, jellyfin_name) VALUES (?,?,?)", (key, tid, raw))
                    conn.commit()
            continue

        if dry_run:
            added.append(f"{raw}  ->  search TMDB {'TV' if is_series else 'movie'}: '{title}' ({year or '?'})")
            continue

        try:
            match = _resolve(title, year, is_series, known_id)
        except Exception as e:                  # offline / TMDB down: stop cleanly, next run picks it up
            print(f"  ! TMDB not reachable ({type(e).__name__}: {e}); stopping, will retry next run")
            failed = True
            break
        time.sleep(0.2)
        if not match:
            unmatched.append(raw)
            continue  # not remembered: retried next run (cheap), so a later fix or OVERRIDES entry applies

        tid = match["tmdb_id"]
        want_type = "tv" if is_series else "movie"
        clash = film_type.get(tid) in (("tv",) if want_type == "movie" else ("movie",))
        if clash:
            print(f"  ! skipped {raw}: TMDB {want_type} id {tid} collides with an existing {film_type[tid]}")
            unmatched.append(raw)
            continue

        with db.get_connection() as conn:
            conn.execute("INSERT OR REPLACE INTO jellyfin_links (jellyfin_key, tmdb_id, jellyfin_name) VALUES (?,?,?)", (key, tid, raw))
            conn.commit()
        if tid in have:                         # different spelling of a film you already have
            already += 1
            print(f"  = {raw}  is  {match['title']} ({match.get('year')}), already in FilmLog")
            continue

        if tid not in film_type:
            db.upsert_film(
                tmdb_id=tid, title=match["title"], year=match.get("year"), runtime=match.get("runtime"),
                language=match.get("language"), country=match.get("country"),
                poster_url=match.get("poster_url"), backdrop_url=match.get("backdrop_url"),
                tmdb_genres=match.get("tmdb_genres"), media_type=want_type, overview=match.get("overview"),
            )
            film_type[tid] = want_type
        db.add_user_film(tmdb_id=tid, status="watchlist", source="jellyfin")
        have.add(tid)
        added.append(f"{match['title']} ({match.get('year')})  [from: {raw}]")

    if repointed:
        print(f"\nRe-identified (Jellyfin's TMDB id or OVERRIDES differ from the old match): {len(repointed)}")
        for raw, a, b in repointed:
            print(f"  ~ {raw}: {a} -> {b}")
    print(f"\n{'Would look up' if dry_run else 'Added to watchlist'}: {len(added)}")
    for a in added:
        print("  + " + a)
    if unmatched:
        print(f"\nNo TMDB match (fix by hand in the app): {len(unmatched)}")
        for u in unmatched:
            print("  ? " + u)
    print(f"\nAlready in FilmLog: {already}")

    if not dry_run:
        merge_comments(by_title)
    print(f"RESULT added={len(added)} repointed={len(repointed)} failed={int(failed)}")  # read by auto_sync.sh
    return 2 if failed else 0


def merge_comments(by_title: dict):
    comments, where = load_comments()
    n = 0
    with db.get_connection() as conn:
        for _cat, film_dict in comments.items():
            for raw, comment in film_dict.items():
                if not (comment or "").strip():
                    continue
                t, y = clean_title(raw)
                tid = by_title.get((t.lower(), y)) or by_title.get((t.lower(), None))
                if not tid:
                    row = conn.execute("SELECT tmdb_id FROM jellyfin_links WHERE jellyfin_key LIKE ? AND tmdb_id IS NOT NULL",
                                       (t.lower() + "|%",)).fetchone()
                    tid = row[0] if row else None
                if not tid:
                    continue
                cur = conn.execute(
                    "UPDATE user_films SET jellyfin_notes = ? WHERE tmdb_id = ? AND (jellyfin_notes IS NULL OR trim(jellyfin_notes) = '')",
                    (comment.strip(), tid))
                n += cur.rowcount
        conn.commit()
    print(f"Jellyfin comments added to films that had none: {n}  (from {where})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    sys.exit(sync_library(dry_run=ap.parse_args().dry_run))
