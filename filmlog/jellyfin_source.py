# filmlog/jellyfin_source.py — One place that says where FilmLog reads Jellyfin data from.
#
# Reads library.json / film_comments.json from the LIVE Jellyfin setup folder (~/jellyfin-mac-setup),
# which its LaunchAgent (com.jellyfin.librarysync, every 5 min) rewrites and pushes to GitHub.
# If that folder or file is missing (other machine, folder moved), falls back to the GitHub copy.
# Same file that builds the Film Library page, so FilmLog and the Film Library always agree.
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


def _load(name: str) -> tuple[dict, str]:
    """Return (data, where_it_came_from)."""
    local = JELLYFIN_DIR / name
    if local.exists():
        with open(local) as f:
            return json.load(f), str(local)
    with urllib.request.urlopen(GITHUB_RAW + name, timeout=30) as r:
        return json.loads(r.read().decode("utf-8")), GITHUB_RAW + name


def load_library() -> tuple[dict, str]:
    return _load("library.json")


def load_comments() -> tuple[dict, str]:
    return _load("film_comments.json")
