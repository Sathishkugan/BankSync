import argparse
import csv
import logging
import os
import stat
import sys
import tempfile
from pathlib import Path

import keyring
import pdfplumber
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

from config import load_config, resolve_bank_type
from log_config import configure_logging, is_debug_pii, safe_filename
from parsers import BANK_REGISTRY

logger = logging.getLogger("banksync.cli")

CSV_COLUMNS = ("Date", "Payee", "Memo", "Amount")


def _open_pdf(path, bank_type, keyring_service):
    masked_name = safe_filename(path)
    try:
        return pdfplumber.open(path)
    except (PDFPasswordIncorrect, PdfminerException):
        logger.debug(
            "PDF %s appears encrypted; querying keyring for '%s'",
            masked_name,
            bank_type,
        )

    pwd = keyring.get_password(keyring_service, bank_type)
    if not pwd:
        raise ValueError(
            f"{masked_name} is encrypted, but no keyring password found for '{bank_type}'. "
            f"Run: keyring set {keyring_service} {bank_type}"
        )

    try:
        return pdfplumber.open(path, password=pwd)
    except (PDFPasswordIncorrect, PdfminerException):
        raise ValueError(f"Incorrect keyring password for '{bank_type}' on {masked_name}") from None


def _write_csv_atomic(output_file, rows):
    out_dir = output_file.parent
    tmp_path = None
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
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def process_statement(pdf_path, output_dir, bank_override=None, config_path=None):
    if os.name == "posix":
        os.umask(0o077)

    path = Path(pdf_path)
    masked_name = safe_filename(path)
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {masked_name}")

    out_path = Path(output_dir)
    out_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and (stat.S_IMODE(out_path.stat().st_mode) & 0o077):
        logger.warning(
            "Output directory has permissions broader than 0700; "
            "consider running 'chmod 700' on it."
        )

    cfg = load_config(config_path)
    bank_type = resolve_bank_type(path.name, cfg["prefixes"], bank_override=bank_override)

    if not bank_type:
        raise ValueError(
            f"Unrecognized filename prefix for {masked_name}. "
            f"Configure [routing.prefixes] in config.toml or pass --bank."
        )

    entry = BANK_REGISTRY[bank_type]
    logger.debug("Routing %s -> bank='%s' (%s)", masked_name, bank_type, entry["label"])
    unlocked_pdf = _open_pdf(path, bank_type, cfg["keyring_service"])

    try:
        rows = entry["parser"](unlocked_pdf, label=entry["label"])
        if not rows:
            logger.info("Skipping CSV output for verified empty statement: %s", masked_name)
            return

        output_file = out_path / f"{path.stem}_{bank_type}.csv"
        _write_csv_atomic(output_file, rows)
        logger.info("Generated %s (%d transactions)", safe_filename(output_file), len(rows))
    finally:
        unlocked_pdf.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bank Statement PDF to CSV Converter")
    parser.add_argument("input_pdf", help="Path to the downloaded bank PDF")
    parser.add_argument("output_dir", help="Directory to save the resulting CSV")
    parser.add_argument("--bank", choices=list(BANK_REGISTRY.keys()), help="Optional bank override")
    parser.add_argument("--config", help="Optional path to custom TOML config file")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable PII-safe debug logs")
    parser.add_argument(
        "--debug-pii",
        action="store_true",
        help="Include sensitive financial details in logs/errors (local troubleshooting only)",
    )
    args = parser.parse_args()

    configure_logging(verbose=args.verbose, debug_pii=args.debug_pii)

    try:
        process_statement(
            args.input_pdf,
            args.output_dir,
            bank_override=args.bank,
            config_path=args.config,
        )
    except (ValueError, TypeError, FileNotFoundError) as e:
        logger.error("%s", e)
        sys.exit(1)
    except Exception as e:
        if is_debug_pii():
            logger.exception("Unexpected error processing %s", safe_filename(args.input_pdf))
        else:
            logger.error(
                "Unexpected %s while processing %s (re-run with --debug-pii for traceback)",
                type(e).__name__,
                safe_filename(args.input_pdf),
            )
        sys.exit(1)
