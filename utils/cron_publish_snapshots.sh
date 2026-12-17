#!/usr/bin/env bash
# Send finished prod snapshots (capture_prod_run.py) to the MAAP team bucket,
# from the host that captured them. For cron.
#
# It runs where the snapshots are and where a MAAP token already is (e.g. the
# host that runs cron_mur_maap.sh), so nothing goes through a laptop. The
# destination is <team bucket>/regression, looked up from the token's own
# authorized S3 paths -- no bucket or host name is written here or in the
# crontab. See stage_prod_snapshot.py publish.
#
# Safe to run often: a snapshot already in S3 is skipped, one still being
# captured (run.json status != complete) waits for the next run, and a lock
# makes an overlapping run exit.
#
#   MUR_SNAP_ROOT   capture_prod_run.py's --snap-root (required)
#   MUR_REPO        checkout to run from (default ~/mur)
#   MUR_LOGDIR      default ~/mur-maap-logs
#   MUR_PYTHON / MUR_UV / MUR_TOKEN_FILE   as for cron_mur_maap.sh
#
# Anything after the script name is passed to `publish`, e.g. --snapshot-only
# (no L2P granules; enough for compare_maap_prod_inputs.py --prod-snapshot).
#
# Crontab, an hour after capture_prod_run.py watch usually finishes; the
# next hours catch a late one:
#   30 13-18 * * *  MUR_SNAP_ROOT=/path/to/mur_snapshots ~/mur/utils/cron_publish_snapshots.sh
#
# Try it the way cron will run it, without uploading (this lists what would
# be sent; it does not use the token -- upload_static_resources.py --check
# tests that):
#   env -i HOME=$HOME MUR_SNAP_ROOT=/path/to/mur_snapshots \
#       ~/mur/utils/cron_publish_snapshots.sh --dry-run
set -euo pipefail

REPO="${MUR_REPO:-$HOME/mur}"
LOGDIR="${MUR_LOGDIR:-$HOME/mur-maap-logs}"
SNAP_ROOT="${MUR_SNAP_ROOT:-}"

mkdir -p "$LOGDIR"
LOG="$LOGDIR/publish_snapshots_$(date -u '+%Y-%m').txt"
# A dry run reports to the terminal; a real one to the log, the only record
# cron keeps.
DRY=0
for arg in "$@"; do [[ "$arg" == "--dry-run" ]] && DRY=1; done
(( DRY )) || exec >>"$LOG" 2>&1 </dev/null

fail() { echo "ERROR: $1"; exit "${2:-1}"; }
[[ -n "$SNAP_ROOT" ]] || fail "MUR_SNAP_ROOT is not set" 78

# The token: mur_maap/auth.py reads MAAP_PGT or ~/.maap-token (MUR_TOKEN_FILE)
# itself, so nothing is read here and the value never reaches ps or the log.

RUN=()
if [[ -n "${MUR_PYTHON:-}" ]]; then
    RUN=("$MUR_PYTHON")
else
    UV="${MUR_UV:-}"
    if [[ -z "$UV" ]]; then
        for candidate in "$HOME/.local/bin/uv" /usr/local/bin/uv /usr/bin/uv \
                         "$(command -v uv 2>/dev/null || true)"; do
            [[ -n "$candidate" && -x "$candidate" ]] && { UV="$candidate"; break; }
        done
    fi
    if [[ -n "$UV" ]]; then
        RUN=("$UV" run --extra maap --directory "$REPO" python)
    elif [[ -x "$REPO/.venv/bin/python" ]]; then
        RUN=("$REPO/.venv/bin/python")
    else
        fail "found neither uv nor $REPO/.venv/bin/python; set MUR_PYTHON" 78
    fi
fi

cd "$REPO"
echo "=== $(date -u '+%Y-%m-%dT%H:%M:%SZ') publish (snap root $SNAP_ROOT) ==="
"${RUN[@]}" utils/stage_prod_snapshot.py publish --snap-root "$SNAP_ROOT" "$@"
