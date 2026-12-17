# scripts/test_web_edits.py — Proves website edits survive: two separate "server instances" + the Mac merge step.
# Usage: .venv/bin/python scripts/test_web_edits.py      (touches only temp copies; real filmlog.db untouched)
# Requires: flask etc. from requirements.txt. Uses a local folder instead of Vercel Blob (FILMLOG_EDITS_DIR).
#
# What it checks: instance A (owner) saves notes, a rating, a new journal + an edit of it, and GET pages record
# nothing; instance B (fresh copy of the DB, like a new server) shows all of it; apply_web_edits.py folds the
# same edits into a third copy (the Mac/GitHub step) with identical ids; replaying twice changes nothing.

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

CHILD = r'''
import os, sys, json
sys.path.insert(0, os.environ["ROOT"])
from app import app
c = app.test_client()
step = os.environ["STEP"]
out = {}
if step == "A":
    c.post("/login", data={"password": os.getenv("FILMLOG_PASSWORD", "")})
    before = len(os.listdir(os.environ["FILMLOG_EDITS_DIR"]))
    for p in ["/", "/films", "/enrich", "/tonight", "/journal", "/films/680"]:
        c.get(p)
    out["get_edits"] = len(os.listdir(os.environ["FILMLOG_EDITS_DIR"])) - before
    r = c.post("/films/680/notes", data={"personal_notes": "WEB TEST NOTE"}); out["notes"] = r.status_code
    r = c.post("/films/680/rating", data={"rating": "4"}); out["rating"] = r.status_code
    r = c.post("/journal/new", data={"title": "WEB TEST JOURNAL", "content": "first", "type": "musing"})
    out["journal"] = r.status_code
    from filmlog import db
    with db.raw_connection() as conn:
        jid = conn.execute("SELECT id FROM journals WHERE title='WEB TEST JOURNAL'").fetchone()[0]
    r = c.post(f"/journal/{jid}/edit", data={"title": "WEB TEST JOURNAL", "content": "edited", "type": "musing"})
    out["journal_edit"] = r.status_code
    out["jid"] = jid
if step == "B":
    c.get("/films")  # any request triggers the replay
from filmlog import db
with db.raw_connection() as conn:
    r = conn.execute("SELECT personal_notes, rating FROM user_films WHERE tmdb_id=680").fetchone()
    j = conn.execute("SELECT id, content FROM journals WHERE title='WEB TEST JOURNAL'").fetchone()
    out["state"] = [r[0], r[1], (j[0], j[1]) if j else None]
print("JSON" + json.dumps(out))
'''


def run(step, data_dir, edits_dir, extra=None):
    env = {**os.environ, "ROOT": str(ROOT), "STEP": step, "FILMLOG_DATA_DIR": str(data_dir),
           "FILMLOG_EDITS_DIR": str(edits_dir), **(extra or {})}
    env.pop("VERCEL", None)
    p = subprocess.run([PY, "-c", CHILD], env=env, capture_output=True, text=True, cwd=ROOT)
    line = [l for l in p.stdout.splitlines() if l.startswith("JSON")]
    if not line:
        print(p.stdout[-2000:], p.stderr[-3000:])
        raise SystemExit(f"step {step} crashed")
    return json.loads(line[0][4:])


def main():
    tmp = Path(tempfile.mkdtemp(prefix="webedits-"))
    edits = tmp / "edits"
    for d in "ABC":
        (tmp / d).mkdir()
        shutil.copy2(ROOT / "filmlog.db", tmp / d / "filmlog.db")
    ok = True

    a = run("A", tmp / "A", edits)
    print("A:", a)
    if a["get_edits"] != 0:
        print("FAIL: plain page views recorded edits:", a["get_edits"]); ok = False
    for k in ("notes", "rating", "journal", "journal_edit"):
        if a[k] >= 400:
            print(f"FAIL: {k} returned {a[k]}"); ok = False

    b = run("B", tmp / "B", edits)
    print("B:", b)
    if b["state"] != a["state"]:
        print("FAIL: instance B differs from A"); ok = False

    env = {**os.environ, "FILMLOG_DATA_DIR": str(tmp / "C"), "FILMLOG_EDITS_DIR": str(edits)}
    for i in (1, 2):
        p = subprocess.run([PY, "scripts/apply_web_edits.py"], env=env, capture_output=True, text=True, cwd=ROOT)
        print(f"apply #{i}:", p.stdout.strip().splitlines()[-1] if p.stdout.strip() else p.stderr[-500:])
    c = sqlite3.connect(tmp / "C" / "filmlog.db")
    r = c.execute("SELECT personal_notes, rating FROM user_films WHERE tmdb_id=680").fetchone()
    j = c.execute("SELECT id, content FROM journals WHERE title='WEB TEST JOURNAL'").fetchall()
    fails = c.execute("SELECT count(*) FROM web_edits_applied WHERE error IS NOT NULL").fetchone()[0]
    state_c = [r[0], r[1], list(j[0]) if j else None]
    print("C:", state_c, "journal rows:", len(j), "failed edits:", fails)
    if state_c != [a["state"][0], a["state"][1], list(a["state"][2])] or len(j) != 1 or fails:
        print("FAIL: Mac merge differs"); ok = False

    print("PASS" if ok else "FAILED", "| edits stored:", len(list(edits.glob('*.json'))), "| temp:", tmp)
    shutil.rmtree(tmp, ignore_errors=True) if ok else None
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
