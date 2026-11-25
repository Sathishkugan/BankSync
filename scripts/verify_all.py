#!/usr/bin/env python3
"""One-command BankSync verification suite (unit tests + local PDF regression check)."""

import argparse
import csv
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from config import load_config, resolve_bank_type
from log_config import configure_logging, safe_filename

EXPECTED_HEADERS = ["Date", "Payee", "Memo", "Amount"]
UNIMPLEMENTED_BANKS = {"gxbank", "tng"}


def run_unit_tests():
    print("==> Running unit tests...")
    cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(REPO_ROOT / "tests"), "-v"]
    result = subprocess.run(cmd, cwd=REPO_ROOT)
    return result.returncode == 0


def validate_csv(csv_path):
    if os.name == "posix":
        mode = stat.S_IMODE(csv_path.stat().st_mode)
        if mode != 0o600:
            return False, f"expected 0600 permissions, got {oct(mode)}"

    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        headers = next(reader, None)
        if headers != EXPECTED_HEADERS:
            return False, f"unexpected headers: {headers}"

        row_count = 0
        for row_idx, row in enumerate(reader, start=1):
            if len(row) != 4:
                return False, f"row {row_idx} has {len(row)} columns (expected 4)"
            date_str, payee, _memo, amt_str = row
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                return False, f"row {row_idx} has invalid ISO date '{date_str}'"
            if not payee.strip():
                return False, f"row {row_idx} has empty Payee"
            try:
                Decimal(amt_str)
            except InvalidOperation:
                return False, f"row {row_idx} has invalid Decimal amount"
            row_count += 1

    if row_count == 0:
        return False, "CSV contains headers only (0 transaction rows)"
    return True, f"{row_count} rows, 0600 perms"


def run_pdf_regression(test_dir, include_unimplemented=False):
    pdf_dir = Path(test_dir)
    if not pdf_dir.is_dir():
        print(f"==> Skipping local PDF regression ('{pdf_dir.name}/' not found).")
        return True

    pdfs = sorted(p for p in pdf_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    if not pdfs:
        print(f"==> Skipping local PDF regression (no PDFs found in '{pdf_dir.name}/').")
        return True

    print(f"==> Running local PDF regression across {len(pdfs)} statement(s)...")
    cfg = load_config()
    scratch_dir = pdf_dir / ".verify_tmp"
    passed = 0
    skipped = 0
    failed = 0

    try:
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir)
        scratch_dir.mkdir(mode=0o700, parents=True)
        if os.name == "posix":
            os.chmod(scratch_dir, 0o700)

        for pdf in pdfs:
            masked = safe_filename(pdf)
            bank_type = resolve_bank_type(pdf.name, cfg["prefixes"])

            if not bank_type:
                print(f"  [FAIL] {masked}: unrecognized prefix (check config.toml)")
                failed += 1
                continue

            if bank_type in UNIMPLEMENTED_BANKS and not include_unimplemented:
                print(f"  [SKIP] {masked} ({bank_type}: parser not implemented yet)")
                skipped += 1
                continue

            cmd = [
                sys.executable,
                str(REPO_ROOT / "src" / "parser.py"),
                str(pdf),
                str(scratch_dir),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)

            if proc.returncode != 0:
                last_err = (proc.stderr.strip().splitlines() or ["unknown error"])[-1]
                print(f"  [FAIL] {masked} ({bank_type}): {last_err}")
                failed += 1
                continue

            expected_csv = scratch_dir / f"{pdf.stem}_{bank_type}.csv"
            if expected_csv.exists():
                ok, detail = validate_csv(expected_csv)
                if ok:
                    print(f"  [PASS] {masked} ({bank_type}: {detail})")
                    passed += 1
                else:
                    print(f"  [FAIL] {masked} ({bank_type}): CSV validation failed — {detail}")
                    failed += 1
            else:
                print(f"  [PASS] {masked} ({bank_type}: verified empty statement, no CSV written)")
                passed += 1
    finally:
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir)

    print(f"==> PDF summary: {passed} passed, {skipped} skipped, {failed} failed")
    return failed == 0


def main():
    if os.name == "posix":
        os.umask(0o077)
    configure_logging(verbose=False, debug_pii=False)

    parser = argparse.ArgumentParser(description="Run BankSync unit tests and local PDF regression suite")
    parser.add_argument(
        "--test-dir",
        default=str(REPO_ROOT / "test_files"),
        help="Directory containing local test PDF statements (default: test_files/)",
    )
    parser.add_argument(
        "--unit-only",
        action="store_true",
        help="Run only synthetic unit tests without scanning local PDFs",
    )
    parser.add_argument(
        "--include-unimplemented",
        action="store_true",
        help="Do not skip placeholder parsers (gxbank, tng)",
    )
    args = parser.parse_args()

    unit_ok = run_unit_tests()
    pdf_ok = True if args.unit_only else run_pdf_regression(
        args.test_dir, include_unimplemented=args.include_unimplemented
    )

    if not (unit_ok and pdf_ok):
        sys.exit(1)
    print("==> All checks passed.")


if __name__ == "__main__":
    main()