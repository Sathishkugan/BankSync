"""BankSync CLI entry point and atomic CSV writer."""

import argparse
import contextlib
import csv
import logging
import os
import stat
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from config import load_config, resolve_bank_type
from log_config import configure_logging, is_debug_pii, safe_display_path, safe_filename
from parsers import BANK_REGISTRY
from pdf_io import open_pdf

__version__ = "1.1.0"

logger = logging.getLogger("banksync.cli")

CSV_COLUMNS = ("Date", "Payee", "Memo", "Amount")


def _fsync_directory(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    with contextlib.suppress(OSError):
        os.fsync(dir_fd)
    os.close(dir_fd)


def _write_csv_atomic(output_file: Path, rows: list[dict[str, str]]) -> None:
    out_dir = output_file.parent
    if output_file.is_symlink():
        raise ValueError(
            f"Refusing to overwrite symlinked output path: {safe_filename(output_file)}"
        )

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=out_dir,
            prefix=f".{output_file.stem}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            writer = csv.DictWriter(tmp_file, fieldnames=CSV_COLUMNS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        os.replace(tmp_path, output_file)
        if os.name == "posix":
            os.chmod(output_file, 0o600)
        _fsync_directory(out_dir)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _validate_output_dir(out_path: Path, *, dry_run: bool) -> None:
    if out_path.exists() and not out_path.is_dir():
        raise ValueError(f"Output path is not a directory: {safe_display_path(out_path)}")

    if not dry_run:
        out_path.mkdir(mode=0o700, parents=True, exist_ok=True)

    if os.name == "posix" and out_path.exists():
        st = out_path.stat()
        if st.st_uid != os.geteuid():
            raise ValueError(
                f"Output directory is not owned by the current user: {safe_display_path(out_path)}"
            )
        if not dry_run and (stat.S_IMODE(st.st_mode) & 0o077):
            logger.warning(
                "Output directory has permissions broader than 0700; "
                "consider running 'chmod 700' on it."
            )


def process_statement(
    pdf_path: str | Path,
    output_dir: str | Path,
    bank_override: str | None = None,
    config_path: str | Path | None = None,
    *,
    dry_run: bool = False,
) -> Path | None:
    """Parse and verify a PDF bank statement, writing a 0600 KMyMoney CSV unless dry_run."""
    old_umask = os.umask(0o077) if os.name == "posix" else None
    try:
        path = Path(pdf_path)
        masked_name = safe_filename(path)
        if not path.is_file():
            raise FileNotFoundError(f"Input file not found: {masked_name}")

        out_path = Path(output_dir)
        _validate_output_dir(out_path, dry_run=dry_run)

        cfg = load_config(config_path)
        bank_type = resolve_bank_type(path.name, cfg["prefixes"], bank_override=bank_override)

        if not bank_type:
            raise ValueError(
                f"Unrecognized filename prefix for {masked_name}. "
                "Configure [routing.prefixes] in config.toml or pass --bank."
            )

        entry = BANK_REGISTRY[bank_type]
        logger.debug("Routing %s -> bank='%s' (%s)", masked_name, bank_type, entry["label"])
        unlocked_pdf = open_pdf(path, bank_type, cfg["keyring_service"])

        try:
            rows = entry["parser"](unlocked_pdf, label=entry["label"])
            if not rows:
                logger.info("Skipping CSV output for verified empty statement: %s", masked_name)
                return None

            tx_word = "transaction" if len(rows) == 1 else "transactions"
            if dry_run:
                logger.info(
                    "Dry run verified %s (%d %s; no CSV written)",
                    masked_name,
                    len(rows),
                    tx_word,
                )
                return None

            output_file = out_path / f"{path.stem}_{bank_type}.csv"
            if output_file.resolve().parent != out_path.resolve():
                raise ValueError(f"Refusing unsafe output filename for {masked_name}")
            _write_csv_atomic(output_file, rows)
            logger.info("Generated %s (%d %s)", safe_filename(output_file), len(rows), tx_word)
            return output_file
        finally:
            unlocked_pdf.close()
    finally:
        if old_umask is not None:
            os.umask(old_umask)


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the BankSync CLI argument parser."""
    parser = argparse.ArgumentParser(description="Bank Statement PDF to CSV Converter")
    parser.add_argument("input_pdf", help="Path to the downloaded bank PDF")
    parser.add_argument("output_dir", help="Directory to save the resulting CSV")
    parser.add_argument("--bank", choices=list(BANK_REGISTRY.keys()), help="Optional bank override")
    parser.add_argument("--config", help="Optional path to custom TOML config file")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and verify statement checksums without writing CSV output",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable PII-safe debug logs")
    parser.add_argument(
        "--debug-pii",
        action="store_true",
        help="Include sensitive financial details in logs/errors (local troubleshooting only)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning a POSIX exit code."""
    if os.name == "posix":
        os.umask(0o077)

    args = build_arg_parser().parse_args(argv)
    configure_logging(verbose=args.verbose, debug_pii=args.debug_pii)

    try:
        process_statement(
            args.input_pdf,
            args.output_dir,
            bank_override=args.bank,
            config_path=args.config,
            dry_run=args.dry_run,
        )
    except (ValueError, TypeError, FileNotFoundError) as e:
        logger.error("%s", e)
        return 1
    except Exception as e:
        if is_debug_pii():
            logger.exception("Unexpected error processing %s", safe_filename(args.input_pdf))
        else:
            logger.error(
                "Unexpected %s while processing %s (re-run with --debug-pii for traceback)",
                type(e).__name__,
                safe_filename(args.input_pdf),
            )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
