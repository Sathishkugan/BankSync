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
from log_config import configure_logging, safe_display_path, safe_filename

EXPECTED_HEADERS = ["Date", "Payee", "Memo", "Amount"]


def run_unit_tests() -> bool:
    """Execute the synthetic unittest suite."""
    print("==> Running unit tests...")
    cmd = [
        sys.executable,
        "-m",
        "unittest",
        "discover",
        "-s",
        str(REPO_ROOT / "tests"),
        "-v",
    ]
    result = subprocess.run(cmd, check=False, cwd=REPO_ROOT)  # noqa: S603
    return result.returncode == 0


def validate_csv(csv_path: Path) -> tuple[bool, str]:
    """Validate permissions, encoding/line-endings, headers, and field types of an output CSV."""
    if os.name == "posix":
        mode = stat.S_IMODE(csv_path.stat().st_mode)
        if mode != 0o600:
            return False, f"expected 0600 permissions, got {oct(mode)}"

    raw_bytes = csv_path.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return False, "unexpected UTF-8 BOM"
    if b"\r\n" in raw_bytes:
        return False, "unexpected CRLF line endings (expected LF)"

    with open(csv_path, encoding="utf-8", newline="") as f:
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
    row_label = "row" if row_count == 1 else "rows"
    return True, f"{row_count} {row_label}, 0600 perms"


def _resolve_regression_dir(explicit_test_dir: str | None, configured_dir: Path) -> Path:
    if explicit_test_dir is not None:
        return Path(explicit_test_dir).expanduser()
    if configured_dir.is_dir():
        return configured_dir
    legacy_dir = REPO_ROOT / "test_files"
    if legacy_dir.is_dir():
        return legacy_dir
    return configured_dir


def run_pdf_regression(
    explicit_test_dir: str | None,
    *,
    config_path: str | None = None,
    check_golden: bool = True,
) -> bool:
    """Run parser.py end-to-end across any local PDFs in the resolved fixture directory."""
    cfg = load_config(config_path)
    pdf_dir = _resolve_regression_dir(explicit_test_dir, cfg["paths"]["test_dir"])

    if not pdf_dir.is_dir():
        print(f"==> Skipping local PDF regression ({safe_display_path(pdf_dir)} not found).")
        return True

    pdfs = sorted(p for p in pdf_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    if not pdfs:
        print(f"==> Skipping local PDF regression (no PDFs found in {safe_display_path(pdf_dir)}).")
        return True

    if pdf_dir.resolve().is_relative_to(REPO_ROOT.resolve()):
        print(
            f"==> NOTE: PDF fixtures in {safe_display_path(pdf_dir)} reside inside the repo; "
            "move them to ~/.local/share/banksync/test_files for workspace isolation."
        )

    print(
        f"==> Running local PDF regression across {len(pdfs)} statement(s) "
        f"in {safe_display_path(pdf_dir)}..."
    )
    scratch_dir = pdf_dir / ".verify_tmp"
    passed = 0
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

            cmd = [
                sys.executable,
                str(REPO_ROOT / "src" / "parser.py"),
                str(pdf),
                str(scratch_dir),
            ]
            if cfg["config_path"] is not None:
                cmd.extend(["--config", str(cfg["config_path"])])
            proc = subprocess.run(cmd, check=False, capture_output=True, text=True)  # noqa: S603

            if proc.returncode != 0:
                last_err = (proc.stderr.strip().splitlines() or ["unknown error"])[-1]
                print(f"  [FAIL] {masked} ({bank_type}): {last_err}")
                failed += 1
                continue

            expected_csv = scratch_dir / f"{pdf.stem}_{bank_type}.csv"
            if expected_csv.exists():
                ok, detail = validate_csv(expected_csv)
                if not ok:
                    print(f"  [FAIL] {masked} ({bank_type}): CSV validation failed — {detail}")
                    failed += 1
                    continue

                golden_csv = pdf_dir / f"{pdf.stem}_{bank_type}.csv"
                if check_golden and golden_csv.is_file():
                    if expected_csv.read_bytes() != golden_csv.read_bytes():
                        print(
                            f"  [FAIL] {masked} ({bank_type}): "
                            "output differs from golden CSV snapshot"
                        )
                        failed += 1
                        continue
                    detail = f"{detail}, golden match"

                print(f"  [PASS] {masked} ({bank_type}: {detail})")
                passed += 1
            else:
                print(f"  [PASS] {masked} ({bank_type}: verified empty statement, no CSV written)")
                passed += 1
    finally:
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir)

    print(f"==> PDF summary: {passed} passed, {failed} failed")
    return failed == 0


def main() -> None:
    """Parse flags and run requested verification checks."""
    if os.name == "posix":
        os.umask(0o077)
    configure_logging(verbose=False, debug_pii=False)

    parser = argparse.ArgumentParser(
        description="Run BankSync unit tests and local PDF regression suite"
    )
    parser.add_argument(
        "--test-dir",
        default=None,
        help="Directory with test PDFs (default: XDG test_files or repo fallback)",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to custom TOML config file",
    )
    parser.add_argument(
        "--unit-only",
        action="store_true",
        help="Run only synthetic unit tests without scanning local PDFs",
    )
    parser.add_argument(
        "--skip-golden",
        action="store_true",
        help="Validate CSV schema/permissions without comparing against golden CSV snapshots",
    )
    args = parser.parse_args()

    unit_ok = run_unit_tests()
    pdf_ok = (
        True
        if args.unit_only
        else run_pdf_regression(
            args.test_dir,
            config_path=args.config,
            check_golden=not args.skip_golden,
        )
    )

    if not (unit_ok and pdf_ok):
        sys.exit(1)
    print("==> All checks passed.")


if __name__ == "__main__":
    main()
