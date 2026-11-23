#!/bin/bash

WATCH_DIR="$HOME/BankSync/input"
OUTPUT_DIR="$HOME/BankSync/output"
ARCHIVE_DIR="$HOME/BankSync/archive"
PYTHON_EXEC="$HOME/BankSync/venv/bin/python"
PARSER_SCRIPT="$HOME/BankSync/src/parser.py"

echo "Watching $WATCH_DIR for new PDFs..."

source "$HOME/BankSync/venv/bin/activate"

inotifywait -m -e close_write --format "%w%f" "$WATCH_DIR" | while read -r NEW_FILE
do
    if [[ "$NEW_FILE" == *.pdf ]]; then
        if ! file "$NEW_FILE" | grep -qi "PDF document"; then
            echo "Skipping $NEW_FILE — not a valid PDF yet."
            continue
        fi

        echo "Processing $NEW_FILE..."
        "$PYTHON_EXEC" "$PARSER_SCRIPT" "$NEW_FILE" "$OUTPUT_DIR"
        EXIT_CODE=$?

        if [ $EXIT_CODE -eq 0 ]; then
            mv "$NEW_FILE" "$ARCHIVE_DIR/"
            echo "Moved original to archive."
        else
            echo "Failed to process $NEW_FILE. Left in input directory."
        fi
    fi
done