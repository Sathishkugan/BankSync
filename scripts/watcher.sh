#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname -- "$SCRIPT_DIR")"

PYTHON_EXEC="$REPO_ROOT/venv/bin/python"
CONFIG_SCRIPT="$REPO_ROOT/src/config.py"
PARSER_SCRIPT="$REPO_ROOT/src/parser.py"

mask_digits() {
    # Mirror src/log_config.py: mask hyphenated accounts and 9+ digit blocks (preserving 8-digit dates)
    printf '%s' "$1" | sed -E \
        -e 's/(^|[^0-9])([0-9])[0-9]{5}-[0-9]{2}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{5}-[0-9]{2}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{3}-[0-9]{4}-([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{2}-[0-9]{2}([0-9]{4})-[0-9]([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{4,}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g' \
        -e 's/(^|[^0-9])([0-9])[0-9]{4,}([0-9]{4})([^0-9]|$)/\1\2***\3\4/g'
}

mask_filename() {
    local name
    name="$(basename -- "$1")"
    mask_digits "$name"
}

mask_path() {
    local rendered="$1"
    if [[ -n "${HOME:-}" ]]; then
        if [[ "$rendered" == "$HOME" ]]; then
            rendered="~"
        elif [[ "$rendered" == "$HOME/"* ]]; then
            printf -v rendered '%s/%s' '~' "${rendered#"$HOME/"}"
        fi
    fi
    mask_digits "$rendered"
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

archive_pdf() {
    local src_pdf="$1"
    local base_name stem ext candidate ts suffix=0

    base_name="$(basename -- "$src_pdf")"
    candidate="$ARCHIVE_DIR/$base_name"

    if [[ -e "$candidate" ]]; then
        stem="${base_name%.*}"
        ext="${base_name##*.}"
        ts="$(date -u +%Y%m%dT%H%M%SZ)"
        candidate="$ARCHIVE_DIR/${stem}.${ts}.${ext}"
        while [[ -e "$candidate" ]]; do
            suffix=$((suffix + 1))
            candidate="$ARCHIVE_DIR/${stem}.${ts}.${suffix}.${ext}"
        done
    fi

    mv -n -- "$src_pdf" "$candidate"
    if [[ -e "$src_pdf" ]]; then
        log_error "Archive collision left $(mask_filename "$src_pdf") in input directory"
        return 1
    fi
    chmod 600 -- "$candidate"
}

process_pdf() {
    local pdf_file="$1"
    local base_name safe_name mime_type
    local -a parser_cmd

    base_name="$(basename -- "$pdf_file")"
    # Ignore hidden dotfiles, partials (.part/.crdownload/.tmp), symlinks, and foreign-owned files
    [[ "$base_name" != .* ]] || return 0
    [[ "${pdf_file,,}" == *.pdf ]] || return 0
    [[ -f "$pdf_file" && ! -L "$pdf_file" && -O "$pdf_file" ]] || return 0

    safe_name="$(mask_filename "$pdf_file")"

    # Lock down browser-downloaded PDF permissions immediately
    chmod 600 -- "$pdf_file"

    mime_type="$(file -b --mime-type -- "$pdf_file" 2>/dev/null || true)"
    if [[ "$mime_type" != "application/pdf" ]]; then
        log_warn "Skipping $safe_name — not a valid PDF (detected: ${mime_type:-unknown})"
        return 0
    fi

    parser_cmd=("$PYTHON_EXEC" "$PARSER_SCRIPT" "$pdf_file" "$OUTPUT_DIR")
    if [[ -n "$CFG_CONFIG_PATH" ]]; then
        parser_cmd+=("--config" "$CFG_CONFIG_PATH")
    fi

    log_info "Processing $safe_name"
    if "${parser_cmd[@]}"; then
        archive_pdf "$pdf_file"
        log_info "Archived $safe_name"
    else
        log_error "Failed to process $safe_name — left in input directory for review"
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

# Resolve isolated config and runtime paths (XDG defaults / [paths] / BANKSYNC_* overrides)
CFG_CONFIG_PATH=""
WATCH_DIR=""
OUTPUT_DIR=""
ARCHIVE_DIR=""

exec 3< <("$PYTHON_EXEC" "$CONFIG_SCRIPT" --watcher-paths)
resolver_pid=$!
IFS= read -r -d '' CFG_CONFIG_PATH <&3 || true
IFS= read -r -d '' WATCH_DIR <&3 || true
IFS= read -r -d '' OUTPUT_DIR <&3 || true
IFS= read -r -d '' ARCHIVE_DIR <&3 || true
exec 3<&-
if ! wait "$resolver_pid"; then
    log_error "Failed to resolve BankSync configuration paths."
    exit 1
fi

if [[ -z "$WATCH_DIR" || -z "$OUTPUT_DIR" || -z "$ARCHIVE_DIR" ]]; then
    log_error "Resolved watch, output, or archive path is empty."
    exit 1
fi

# Ensure runtime directories exist, are owned by the current user, and use 0700 permissions
for runtime_dir in "$WATCH_DIR" "$OUTPUT_DIR" "$ARCHIVE_DIR"; do
    mkdir -p -- "$runtime_dir"
    if [[ ! -d "$runtime_dir" || ! -O "$runtime_dir" ]]; then
        log_error "Runtime directory is missing or not owned by current user: $(mask_path "$runtime_dir")"
        exit 1
    fi
    chmod 700 -- "$runtime_dir"
done

# Warn if PDFs were left in the legacy repo-local input/ directory
LEGACY_INPUT_DIR="$REPO_ROOT/input"
if [[ -d "$LEGACY_INPUT_DIR" && "${WATCH_DIR%/}" != "$LEGACY_INPUT_DIR" ]]; then
    shopt -s nullglob nocaseglob
    legacy_pdfs=("$LEGACY_INPUT_DIR"/*.pdf)
    shopt -u nullglob nocaseglob
    if (( ${#legacy_pdfs[@]} > 0 )); then
        log_warn "Found ${#legacy_pdfs[@]} PDF(s) in legacy repo-local input/; move them to $(mask_path "$WATCH_DIR")."
    fi
fi

log_info "Watcher started (monitoring $(mask_path "$WATCH_DIR") for PDF statements)"

# Process any backlog PDFs already waiting in WATCH_DIR before listening for live events
shopt -s nullglob nocaseglob
for existing_pdf in "$WATCH_DIR"/*.pdf; do
    process_pdf "$existing_pdf"
done
shopt -u nullglob nocaseglob

inotifywait -q -m -e close_write -e moved_to --format "%w%f" "$WATCH_DIR" | while IFS= read -r NEW_FILE
do
    process_pdf "$NEW_FILE"
done
