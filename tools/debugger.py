#!/usr/bin/env python3
"""Dev-only PDF layout inspector for building and troubleshooting BankSync parsers.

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

REPO_ROOT = Path(__file__).resolve().parent.parent
DEBUG_DIR = REPO_ROOT / ".debug_output"
sys.path.insert(0, str(REPO_ROOT / "src"))

from config import load_config
from log_config import configure_logging
from parsers import BANK_REGISTRY
from pdf_io import open_pdf


def inspect_pdf(
    pdf_path: str | Path,
    bank_type: str,
    page_num: int,
    render_image: bool,
    keep_files: bool,
    *,
    show_words: bool = False,
    config_path: str | None = None,
) -> None:
    """Inspect extracted text or word coordinates/colors for one PDF page."""
    old_umask = os.umask(0o077) if os.name == "posix" else None
    created_debug_dir = False
    pdf = None

    try:
        path = Path(pdf_path)
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {path}")

        print(
            "WARNING: Dev-only tool. Terminal output contains raw statement text — "
            "redact all PII before sharing.",
            file=sys.stderr,
        )

        cfg = load_config(config_path)
        pdf = open_pdf(path, bank_type, cfg["keyring_service"], mask_name=False)

        total_pages = len(pdf.pages)
        if page_num < 1 or page_num > total_pages:
            raise ValueError(f"Page {page_num} out of range (PDF has {total_pages} pages).")

        page = pdf.pages[page_num - 1]
        print(f"--- {path.name} | Page {page_num}/{total_pages} ---")

        if show_words:
            words = page.extract_words(extra_attrs=["non_stroking_color"]) or []
            for idx, word in enumerate(words):
                print(
                    f"{idx:03d}: x0={word['x0']:.1f} x1={word['x1']:.1f} "
                    f"top={word['top']:.1f} color={word.get('non_stroking_color')!r} "
                    f"text={word['text']!r}"
                )
        else:
            lines = (page.extract_text() or "").splitlines()
            for idx, line in enumerate(lines):
                print(f"{idx:03d}: {line!r}")

        if render_image:
            DEBUG_DIR.mkdir(mode=0o700, exist_ok=True)
            if os.name == "posix":
                os.chmod(DEBUG_DIR, 0o700)
            created_debug_dir = True

            img_path = DEBUG_DIR / f"{bank_type}_page_{page_num}.png"
            page.to_image(resolution=150).debug_tablefinder().save(img_path, format="PNG")
            if os.name == "posix":
                os.chmod(img_path, 0o600)

            print(f"\nSaved 0600 table-debug image to: {img_path}", file=sys.stderr)
            if not keep_files:
                try:
                    input("Press Enter when finished inspecting to delete debug images... ")
                except (KeyboardInterrupt, EOFError):
                    print(file=sys.stderr)
    finally:
        if pdf is not None:
            pdf.close()
        if created_debug_dir and not keep_files and DEBUG_DIR.exists():
            shutil.rmtree(DEBUG_DIR)
            print("Cleaned up .debug_output/", file=sys.stderr)
        if old_umask is not None:
            os.umask(old_umask)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Hardened BankSync PDF layout debugger")
    parser.add_argument("input_pdf", help="Path to PDF statement")
    parser.add_argument(
        "bank", choices=list(BANK_REGISTRY.keys()), help="Bank type for keyring lookup"
    )
    parser.add_argument("--config", help="Optional path to custom TOML config file")
    parser.add_argument("--page", type=int, default=1, help="1-based page number (default: 1)")
    parser.add_argument(
        "--words",
        action="store_true",
        help="Dump word bounding boxes and colors (useful for column parsers like GXBank)",
    )
    parser.add_argument("--image", action="store_true", help="Render 0600 tablefinder PNG")
    parser.add_argument(
        "--keep",
        action="store_true",
        help="Do not auto-delete .debug_output/ on exit (remember to wipe manually)",
    )
    args = parser.parse_args()
    configure_logging(verbose=False, debug_pii=True)

    try:
        inspect_pdf(
            args.input_pdf,
            args.bank,
            args.page,
            args.image,
            args.keep,
            show_words=args.words,
            config_path=args.config,
        )
    except (ValueError, TypeError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
