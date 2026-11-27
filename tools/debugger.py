#!/usr/bin/env python3
"""Dev-only PDF layout inspector for building new BankSync parsers.

Security notes:
- Never writes statement images to /tmp.
- Enforces owner-only permissions (0700 dirs, 0600 files).
- Automatically wipes generated debug PNGs on exit unless --keep is passed.
"""

import argparse
import os
import shutil
import sys
from pathlib import Path

import keyring
import pdfplumber
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

REPO_ROOT = Path(__file__).resolve().parent.parent
DEBUG_DIR = REPO_ROOT / ".debug_output"
sys.path.insert(0, str(REPO_ROOT / "src"))

from config import load_config
from parsers import BANK_REGISTRY


def _open_pdf(path, bank_type, keyring_service):
    try:
        return pdfplumber.open(path)
    except (PDFPasswordIncorrect, PdfminerException):
        pass

    pwd = keyring.get_password(keyring_service, bank_type)
    if not pwd:
        raise ValueError(
            f"{path.name} is encrypted, but no keyring entry exists for '{bank_type}'."
        )

    try:
        return pdfplumber.open(path, password=pwd)
    except (PDFPasswordIncorrect, PdfminerException):
        raise ValueError(f"Incorrect keyring password for '{bank_type}' on {path.name}.") from None


def inspect_pdf(pdf_path, bank_type, page_num, render_image, keep_files):
    os.umask(0o077)
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    print(
        "WARNING: Dev-only tool. Terminal output contains raw statement text — "
        "redact all PII before sharing.",
        file=sys.stderr,
    )

    pdf = _open_pdf(path, bank_type, load_config()["keyring_service"])
    created_debug_dir = False

    try:
        total_pages = len(pdf.pages)
        if page_num < 1 or page_num > total_pages:
            raise ValueError(f"Page {page_num} out of range (PDF has {total_pages} pages).")

        page = pdf.pages[page_num - 1]
        print(f"--- {path.name} | Page {page_num}/{total_pages} ---")

        lines = (page.extract_text() or "").splitlines()
        for idx, line in enumerate(lines):
            print(f"{idx:03d}: {line!r}")

        if render_image:
            DEBUG_DIR.mkdir(mode=0o700, exist_ok=True)
            os.chmod(DEBUG_DIR, 0o700)
            created_debug_dir = True

            img_path = DEBUG_DIR / f"{bank_type}_page_{page_num}.png"
            page.to_image(resolution=150).debug_tablefinder().save(img_path, format="PNG")
            os.chmod(img_path, 0o600)

            print(f"\nSaved 0600 table-debug image to: {img_path}", file=sys.stderr)
            if not keep_files:
                try:
                    input("Press Enter when finished inspecting to delete debug images... ")
                except KeyboardInterrupt:
                    print(file=sys.stderr)
    finally:
        pdf.close()
        if created_debug_dir and not keep_files and DEBUG_DIR.exists():
            shutil.rmtree(DEBUG_DIR)
            print("Cleaned up .debug_output/", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Hardened BankSync PDF layout debugger")
    parser.add_argument("input_pdf", help="Path to PDF statement")
    parser.add_argument(
        "bank", choices=list(BANK_REGISTRY.keys()), help="Bank type for keyring lookup"
    )
    parser.add_argument("--page", type=int, default=1, help="1-based page number (default: 1)")
    parser.add_argument("--image", action="store_true", help="Render 0600 tablefinder PNG")
    parser.add_argument(
        "--keep",
        action="store_true",
        help="Do not auto-delete .debug_output/ on exit (remember to wipe manually)",
    )
    args = parser.parse_args()

    try:
        inspect_pdf(args.input_pdf, args.bank, args.page, args.image, args.keep)
    except (ValueError, TypeError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
