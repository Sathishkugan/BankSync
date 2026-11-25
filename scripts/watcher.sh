#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname -- "$SCRIPT_DIR")"

WATCH_DIR="$REPO_ROOT/input"
OUTPUT_DIR="$REPO_ROOT/output"
ARCHIVE_DIR="$REPO_ROOT/archive"
PYTHON_EXEC="$REPO_ROOT/venv/bin/python"
PARSER_SCRIPT="$REPO_ROOT/src/parser.py"

mask_filename() {
    local name
    name="$(basename -- "$1")"
    # Mirror src/log_config.py: mask 6-6 hyphenated accounts and 9+ digit blocks (preserving 8-digit dates)
    printf '%s' "$name" | sed -E \
        -e 's/(^|[^0-9])([0-9])[0-9]{5}-[0-9]{2}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{5}-[0-9]{2}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{4,}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{4,}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g'
}

log_info() {
    printf 'INFO [banksync.watcher] %s\n' "$1" >&2
}

log_warn() {
    printf 'WARNING [banksync.watcher] %s\n' "$1" >&2
}

log_error() {
    printf 'ERROR [banksync.watcher] %s\n' "$1" >&2
}

# Preflight checks
if ! command -v inotifywait >/dev/null 2>&1; then
    log_error "inotifywait not found. Install inotify-tools first."
    exit 1
fi

if [[ ! -x "$PYTHON_EXEC" ]]; then
    log_error "Virtual environment Python not found at venv/bin/python."
    exit 1
fi

# Ensure runtime directories exist with owner-only (0700) permissions
mkdir -p -- "$WATCH_DIR" "$OUTPUT_DIR" "$ARCHIVE_DIR"
chmod 700 -- "$WATCH_DIR" "$OUTPUT_DIR" "$ARCHIVE_DIR"

log_info "Watcher started (monitoring input/ for PDF statements)"

inotifywait -q -m -e close_write -e moved_to --format "%w%f" "$WATCH_DIR" | while IFS= read -r NEW_FILE
do
    # Ignore non-PDFs, browser partials (.part/.crdownload/.tmp), and vanished files
    [[ "${NEW_FILE,,}" == *.pdf ]] || continue
    [[ -f "$NEW_FILE" ]] || continue

    SAFE_NAME="$(mask_filename "$NEW_FILE")"

    # Lock down browser-downloaded PDF permissions immediately
    chmod 600 -- "$NEW_FILE"

    MIME_TYPE="$(file -b --mime-type -- "$NEW_FILE" 2>/dev/null || true)"
    if [[ "$MIME_TYPE" != "application/pdf" ]]; then
        log_warn "Skipping $SAFE_NAME — not a valid PDF (detected: ${MIME_TYPE:-unknown})"
        continue
    fi

    log_info "Processing $SAFE_NAME"
    if "$PYTHON_EXEC" "$PARSER_SCRIPT" "$NEW_FILE" "$OUTPUT_DIR"; then
        mv -- "$NEW_FILE" "$ARCHIVE_DIR/"
        log_info "Archived $SAFE_NAME"
    else
        log_error "Failed to process $SAFE_NAME — left in input/ for review"
    fi
done