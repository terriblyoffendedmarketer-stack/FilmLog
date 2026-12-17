# scripts/apply_web_edits.py — Folds edits saved on the live website into the real filmlog.db.
# Usage: .venv/bin/python scripts/apply_web_edits.py [--full]   (auto_sync.sh runs it before the Jellyfin sync)
#   Default checks a cheap "latest edit" marker first; --full always lists every stored edit (GitHub daily run).
# Requires: BLOB_READ_WRITE_TOKEN in .env / env (or FILMLOG_EDITS_DIR for tests); vercel-blob installed.
# Output last line: "WEBEDITS applied=N failed=N skipped=N". Exit 1 if any edit failed to apply (it is then
# kept, with its error, in table web_edits_applied; the edit file itself stays in Blob untouched).
#
# Gotchas:
# - Must run BEFORE sync_jellyfin.py in the same pass: edits were made on the deployed copy, which matches
#   GitHub main, so replaying them first keeps the same starting point.
# - Edits are never deleted from Blob here: they are the backup. Replays skip ids already applied.

import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

from filmlog import db, web_edits


def main() -> int:
    if web_edits.backend() is None:
        print("WEBEDITS applied=0 failed=0 skipped=0 (no edit store configured)")
        return 0
    conn = db.raw_connection()
    try:
        r = web_edits.apply_pending(conn, log=print, full="--full" in sys.argv)
    finally:
        conn.close()
    print(f"WEBEDITS applied={r['applied']} failed={r['failed']} skipped={r['skipped']}")
    return 1 if r["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
