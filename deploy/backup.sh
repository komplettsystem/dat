#!/usr/bin/env bash
# Nightly backup of what cannot be rebuilt, run ON THE SERVER as root: the learned mappings (store), the customers'
# and jobs' files (config), the databases (tokens, usage, flags, invitation requests) and the customers' own jobs and layouts, with restic
# (https://restic.net): encrypted, versioned, and a snapshot can be restored or compared with another. Not in the backup: the one-day cache of
# uploads and results (customer rows, rebuilt by uploading again) and the temporary folder.
# The place the copies go is the operator's choice and is set in /opt/data-transformer/state/backup.env, which holds RESTIC_REPOSITORY and
# RESTIC_PASSWORD_FILE (or RESTIC_PASSWORD) and whatever login the repository needs. Keep the password OUTSIDE the server too: without it the copies are useless.
# Snapshots are kept 14 days; the privacy page says so, and deleted data can stay in a snapshot until it expires.
set -euo pipefail
ROOT="${DT_ROOT:-/opt/data-transformer}"
ENVFILE="${DT_BACKUP_ENV:-$ROOT/state/backup.env}"
if [ -f "$ENVFILE" ]; then set -a; . "$ENVFILE"; set +a; fi
: "${RESTIC_REPOSITORY:?set RESTIC_REPOSITORY in $ENVFILE (where the backups go)}"
[ -n "${RESTIC_PASSWORD_FILE:-}" ] || [ -n "${RESTIC_PASSWORD:-}" ] || { echo "set RESTIC_PASSWORD_FILE (or RESTIC_PASSWORD) in $ENVFILE" >&2; exit 1; }
DATA="$ROOT/state/data"
[ -d "$DATA" ] || { echo "no data folder at $DATA" >&2; exit 1; }
STAGE="$ROOT/state/backup-staging"
trap 'rm -rf "$STAGE"' EXIT
rm -rf "$STAGE"; mkdir -p "$STAGE"
# A copy of each database made by SQLite itself, so a write during the backup cannot leave a torn file.
for db in "$DATA"/state/*.db; do
  [ -f "$db" ] || continue
  python3 - "$db" "$STAGE/$(basename "$db")" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
done
PATHS=("$STAGE")
for p in store config state; do [ -d "$DATA/$p" ] && PATHS+=("$DATA/$p"); done
restic backup --tag data-transformer --exclude "$DATA/state/cache" --exclude "$DATA/state/*.db*" --exclude "$DATA/tmp" "${PATHS[@]}"
restic forget --tag data-transformer --keep-daily 14 --prune
