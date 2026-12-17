# filmlog/jellyfin_source.py — One place that says where FilmLog reads Jellyfin data from.
#
# Two copies of the same files exist:
#   - the LIVE Jellyfin setup folder on the Mac (~/jellyfin-mac-setup), rewritten every 5 min by its
#     LaunchAgent (com.jellyfin.librarysync), which also builds the Film Library page and pushes to GitHub;
#   - the GitHub copy of that repo (what the Film Library page and the GitHub Actions fallback see).
# library.json: whichever copy has the newer "synced_at" wins (local if GitHub can't be reached; GitHub
# if the folder doesn't exist, e.g. in GitHub Actions). film_comments.json: local first, else GitHub.
#
# Usage: from filmlog.jellyfin_source import load_library, load_comments
# Requires: nothing beyond the standard library.
#
# Gotchas:
# - ~/Documents/Claude Code/Jellyfin Mac/jellyfin-mac-setup is an OLD clone (610 commits behind in
#   Dec 2026). FilmLog read from it and silently froze at 7 Nov. Never point at it again.
# - Override with FILMLOG_JELLYFIN_DIR if the setup folder ever moves.

import json
import os
import urllib.request
from pathlib import Path

JELLYFIN_DIR = Path(os.getenv("FILMLOG_JELLYFIN_DIR", str(Path.home() / "jellyfin-mac-setup")))
GITHUB_RAW = "https://raw.githubusercontent.com/terriblyoffendedmarketer-stack/jellyfin-mac-setup/master/"


def _local(name: str):
    p = JELLYFIN_DIR / name
    if not p.exists():
        return None
    with open(p) as f:
        return json.load(f)


def _github(name: str, timeout: int = 20):
    try:
        with urllib.request.urlopen(GITHUB_RAW + name, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def load_library() -> tuple[dict, str]:
    """Return (library, where_it_came_from). Raises if neither copy is available."""
    local = _local("library.json")
    remote = _github("library.json", timeout=10 if local else 30)
    if local and remote:
        if (remote.get("synced_at") or "") > (local.get("synced_at") or ""):
            return remote, "GitHub (newer than the Mac copy)"
        return local, str(JELLYFIN_DIR / "library.json")
    if local:
        return local, str(JELLYFIN_DIR / "library.json") + " (GitHub not reachable)"
    if remote:
        return remote, "GitHub"
    raise RuntimeError("No Jellyfin library.json: local folder missing and GitHub not reachable")


def load_comments() -> tuple[dict, str]:
    local = _local("film_comments.json")
    if local is not None:
        return local, str(JELLYFIN_DIR / "film_comments.json")
    remote = _github("film_comments.json")
    if remote is not None:
        return remote, "GitHub"
    return {}, "nowhere (no local copy, GitHub not reachable)"
