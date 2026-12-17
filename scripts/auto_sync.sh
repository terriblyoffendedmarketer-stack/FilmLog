#!/bin/bash
# auto_sync.sh — Unattended FilmLog sync, keeps GitHub in step: pull, fold in website edits (apply_web_edits.py),
#   add new Jellyfin films (sync_jellyfin.py), commit filmlog.db, push.
# Runs in two places, same script:
#   - Mac: LaunchAgent com.filmlog.jellyfinsync (scripts/com.filmlog.jellyfinsync.plist), every hour + at login.
#   - GitHub Actions: .github/workflows/jellyfin-sync.yml, daily, the fallback when the Mac is off.
# Whichever runs first adds the new films; the other then finds nothing to do. Pushing to main redeploys Vercel.
#
# Usage: bash scripts/auto_sync.sh        (log on the Mac: ~/Library/Logs/filmlog-sync.log)
# Requires: git with push access to origin; TMDB_API_KEY in .env (Mac) or env (Actions); .venv on the Mac.
#
# Gotchas:
# - filmlog.db is binary: git can't merge two changed copies. So the sync's own changes are never merged: if the
#   push is rejected, they are thrown away, we pull, and the sync runs again (it is add-only and repeatable).
# - Your own LOCAL edits to filmlog.db (from running the app on the Mac) are committed and pushed FIRST, separately.
#   If those conflict with GitHub, nothing is discarded: it stops and shows a macOS notification.
# - Only runs on branch main with no rebase/merge in progress, so it never touches work in progress.
# - The global post-commit hook auto-pushes; GIT_NO_AUTOPUSH=1 turns it off here because we push ourselves.

set -u
cd "$(dirname "$0")/.." || exit 1
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"  # APPEND: prepending hid the Actions python (no dotenv)
export GIT_NO_AUTOPUSH=1
WHERE="${FILMLOG_SYNC_WHERE:-mac}"
PY=.venv/bin/python; [ -x "$PY" ] || PY=python3

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') [$WHERE] $*"; }
alert() {  # visible on the Mac; a failed run shows up as red in GitHub Actions
    log "ATTENTION: $*"
    command -v osascript >/dev/null && osascript -e "display notification \"$*\" with title \"FilmLog sync\"" 2>/dev/null
}

# One run at a time (a lock older than 2 hours is a leftover from a crash).
LOCK="${TMPDIR:-/tmp}/filmlog-autosync.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
    if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +120 2>/dev/null)" ]; then rmdir "$LOCK"; mkdir "$LOCK" || exit 0
    else log "another run is in progress"; exit 0; fi
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

branch=$(git symbolic-ref --short HEAD 2>/dev/null)
[ "$branch" = "main" ] || { log "not on main (on '$branch'), skipping"; exit 0; }
gd=$(git rev-parse --git-dir)
if [ -d "$gd/rebase-merge" ] || [ -d "$gd/rebase-apply" ] || [ -f "$gd/MERGE_HEAD" ]; then
    log "rebase/merge in progress, skipping"; exit 0
fi

online() { git ls-remote -q origin HEAD >/dev/null 2>&1; }
if ! online; then log "offline (GitHub not reachable), will retry next run"; exit 0; fi

push_with_rebase() {  # for commits that must NOT be discarded
    git push -q origin main 2>/dev/null && return 0
    if git pull -q --rebase --autostash origin main 2>/dev/null; then git push -q origin main 2>/dev/null && return 0; fi
    git rebase --abort 2>/dev/null
    return 1
}

# 1. Your own local edits to the database go to GitHub first, as their own commit.
if ! git diff --quiet -- filmlog.db; then
    git add filmlog.db && git commit -q -m "FilmLog: local edits (auto-saved by auto_sync.sh)"
    if ! push_with_rebase; then
        alert "Local FilmLog edits clash with GitHub. Nothing was lost; needs a manual look."
        exit 1
    fi
    log "pushed local edits"
fi

# 2. Up to 3 tries: pull, sync, commit, push. A rejected push means GitHub moved: drop our sync commit and redo.
for attempt in 1 2 3; do
    if ! git pull -q --rebase --autostash origin main; then
        git rebase --abort 2>/dev/null
        alert "Could not pull FilmLog from GitHub. Needs a manual look."
        exit 1
    fi
    # Website edits first (they were made on the copy that matches GitHub main), then new Jellyfin films.
    full=""; [ "$WHERE" = "github" ] && full="--full"   # daily full check; hourly Mac uses the cheap marker
    wout=$("$PY" scripts/apply_web_edits.py $full 2>&1); wcode=$?
    echo "$wout" | grep -E '^WEBEDITS|FAILED' | sed "s/^/  /"
    if [ $wcode -ne 0 ]; then
        echo "$wout" | tail -10
        alert "Some website edits could not be applied. They are kept safely; needs a manual look."
    fi
    webn=$(echo "$wout" | sed -n 's/^WEBEDITS applied=\([0-9]*\).*/\1/p')
    out=$("$PY" scripts/sync_jellyfin.py 2>&1); code=$?
    echo "$out" | grep -E '^\s+[+~?=!-]|^RESULT|^Jellyfin library|TMDB not reachable' | sed "s/^/  /"
    if [ $code -ne 0 ] && [ $code -ne 2 ]; then
        echo "$out" | tail -20
        git checkout -q -- filmlog.db
        alert "FilmLog sync crashed (exit $code). See the log."
        exit 1
    fi
    if git diff --quiet -- filmlog.db; then log "nothing new"; exit 0; fi

    added=$(echo "$out" | sed -n 's/^RESULT added=\([0-9]*\).*/\1/p')
    git add filmlog.db
    git commit -q -m "Sync: ${webn:-0} website edit(s), ${added:-0} new Jellyfin film(s) ($WHERE)" -m "Automatic run of scripts/auto_sync.sh."
    if git push -q origin main 2>/dev/null; then
        log "pushed: ${webn:-0} website edit(s), ${added:-0} new film(s)"; exit 0
    fi
    log "push rejected (GitHub moved on), redoing the sync on top of it (try $attempt)"
    git reset -q --soft HEAD~1 && git restore -q --staged filmlog.db && git checkout -q -- filmlog.db
done
alert "Could not push the FilmLog sync after 3 tries."
exit 1
