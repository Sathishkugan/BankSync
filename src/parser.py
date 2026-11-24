import argparse
import csv
import sys
from pathlib import Path

import keyring
import pdfplumber
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

from parsers import (
    parse_cimb,
    parse_gxbank,
    parse_mae,
    parse_maybank,
    parse_tng,
)

CSV_COLUMNS = ("Date", "Payee", "Memo", "Amount")

PREFIX_MAP = {
    "1": "maybank",
    "0": "mae",
    "t": "tng",
    "e": "cimb",
    "8": "gxbank",
}

PARSERS = {
    "maybank": parse_maybank,
    "mae": parse_mae,
    "cimb": parse_cimb,
    "gxbank": parse_gxbank,
    "tng": parse_tng,
}


def _open_pdf(path, bank_type):
    try:
        return pdfplumber.open(path)
    except (PDFPasswordIncorrect, PdfminerException):
        pass

    pwd = keyring.get_password("banksync", bank_type)
    if not pwd:
        raise ValueError(
            f"{path.name} is encrypted, but no KWallet password found for '{bank_type}'. "
            f"Run: keyring set banksync {bank_type}"
        )

    try:
        return pdfplumber.open(path, password=pwd)
    except (PDFPasswordIncorrect, PdfminerException):
        raise ValueError(f"Incorrect KWallet password for '{bank_type}' on {path.name}")


def process_statement(pdf_path, output_dir, bank_override=None):
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    prefix = path.name[:1].lower()
    bank_type = bank_override or PREFIX_MAP.get(prefix)

    if not bank_type:
        raise ValueError(
            f"Unrecognized filename prefix '{prefix}' for {path.name}. "
            f"Expected one of {list(PREFIX_MAP.keys())} or pass --bank."
        )

    parser_fn = PARSERS.get(bank_type)
    if parser_fn is None:
        raise ValueError(f"No parser registered for bank: {bank_type}")

    unlocked_pdf = _open_pdf(path, bank_type)

    try:
        rows = parser_fn(unlocked_pdf)
        if not rows:
            print(f"Skipping CSV output for verified empty statement: {path.name}")
            return

        output_file = out_path / f"{path.stem}_{bank_type}.csv"
        with open(output_file, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)

        print(f"Successfully generated {output_file}")
    finally:
        unlocked_pdf.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bank Statement PDF to CSV Converter")
    parser.add_argument("input_pdf", help="Path to the downloaded bank PDF")
    parser.add_argument("output_dir", help="Directory to save the resulting CSV")
    parser.add_argument("--bank", choices=list(PARSERS.keys()), help="Optional bank override")
    args = parser.parse_args()

    try:
        process_statement(args.input_pdf, args.output_dir, bank_override=args.bank)
    except (ValueError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error processing {args.input_pdf}: {repr(e)}", file=sys.stderr)
        sys.exit(1)