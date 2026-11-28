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
    # Mirror src/log_config.py: mask hyphenated accounts and 9+ digit blocks (preserving 8-digit dates)
    printf '%s' "$name" | sed -E \
        -e 's/(^|[^0-9])([0-9])[0-9]{5}-[0-9]{2}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{5}-[0-9]{2}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{3}-[0-9]{4}-([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{2}-[0-9]{2}([0-9]{4})-[0-9]([^0-9]|$)/\1\2***\3\4/g' \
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

process_pdf() {
    local pdf_file="$1"
    local base_name safe_name mime_type

    base_name="$(basename -- "$pdf_file")"
    # Ignore hidden dotfiles, partials (.part/.crdownload/.tmp), symlinks, and vanished files
    [[ "$base_name" != .* ]] || return 0
    [[ "${pdf_file,,}" == *.pdf ]] || return 0
    [[ -f "$pdf_file" && ! -L "$pdf_file" ]] || return 0

    safe_name="$(mask_filename "$pdf_file")"

    # Lock down browser-downloaded PDF permissions immediately
    chmod 600 -- "$pdf_file"

    mime_type="$(file -b --mime-type -- "$pdf_file" 2>/dev/null || true)"
    if [[ "$mime_type" != "application/pdf" ]]; then
        log_warn "Skipping $safe_name — not a valid PDF (detected: ${mime_type:-unknown})"
        return 0
    fi

    log_info "Processing $safe_name"
    if "$PYTHON_EXEC" "$PARSER_SCRIPT" "$pdf_file" "$OUTPUT_DIR"; then
        mv -- "$pdf_file" "$ARCHIVE_DIR/"
        log_info "Archived $safe_name"
    else
        log_error "Failed to process $safe_name — left in input/ for review"
    fi
}

# Preflight checks
if ! command -v inotifywait >/dev/null 2>&1; then
    log_error "inotifywait not found. Install inotify-tools first."
    exit 1
fi

if ! command -v file >/dev/null 2>&1; then
    log_error "'file' command not found. Install file utility first."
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

# Process any backlog PDFs already in input/ before listening for live events
shopt -s nullglob nocaseglob
for existing_pdf in "$WATCH_DIR"/*.pdf; do
    process_pdf "$existing_pdf"
done
shopt -u nullglob nocaseglob

inotifywait -q -m -e close_write -e moved_to --format "%w%f" "$WATCH_DIR" | while IFS= read -r NEW_FILE
do
    process_pdf "$NEW_FILE"
done
