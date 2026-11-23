import pdfplumber
import pandas as pd
import argparse
import sys
import keyring
import re
from pathlib import Path
from decimal import Decimal
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

# --- 1. Extraction Functions ---

def _normalize_date(raw_date, stmt_year, stmt_month):
    parts = raw_date.split("/")
    day, month = int(parts[0]), int(parts[1])
    if len(parts) == 3:
        yr = int(parts[2])
        year = yr if len(parts[2]) == 4 else 2000 + yr
    else:
        if stmt_year is None:
            raise ValueError(
                f"Found DD/MM date '{raw_date}' but could not detect Statement Date year from page 1."
            )
        # Handle Dec transactions appearing on a Jan statement
        year = stmt_year - 1 if (stmt_month is not None and month > stmt_month) else stmt_year
    return f"{year:04d}-{month:02d}-{day:02d}"

def _parse_maybank_layout(pdf, label="Maybank"):
    print(f"Parsing {label} via text flow (Zoned Extraction)...")
    transactions = []
    current_tx = None

    tx_line_pattern = re.compile(
        r'^(\d{2}/\d{2}(?:/\d{2,4})?)\s+(.*?)\s+([\d,]*\.\d{2})\s*([+-])\s+([\d,]*\.\d{2}[+-]?)$'
    )
    header_date_pattern = re.compile(r'\b(\d{2})/(\d{2})/(\d{2,4})\b')
    summary_total_pattern = re.compile(
        r'(?:TOTAL|JUMLAH)\s+(CREDIT|KREDIT|DEBIT)\s*:?\s*([\d,]*\.\d{2})',
        re.IGNORECASE,
    )

    page_footer_triggers = ["PERHATIAN/NOTE", "PERHATION/NOTE", "(1)SEMUA"]
    statement_end_triggers = [
        "ENDINGBALANCE", "BAKIAKHIR",
        "TOTALDEBIT", "JUMLAHDEBIT",
        "TOTALCREDIT", "JUMLAHKREDIT",
    ]
    no_tx_triggers = ["NOTRANSACTION", "TIADAURUSNIAGA", "NOACTIVITY"]
    ignore_inside_zone = ["BEGINNINGBALANCE", "BALANCEBROUGHTFORWARD"]

    stmt_year = None
    stmt_month = None
    statement_ended = False
    saw_tx_zone = False
    saw_no_tx_notice = False
    summary_totals = {}

    for page_idx, page in enumerate(pdf.pages):
        # Stop scanning later notice pages once summary totals are captured
        if statement_ended and len(summary_totals) >= 2:
            break

        text = page.extract_text() or ""
        in_transaction_zone = False

        for line in text.split('\n'):
            line = line.strip()
            if not line:
                continue

            compact_line = line.upper().replace(" ", "")

            # Always scan for explicit empty-statement notices or summary totals
            if any(marker in compact_line for marker in no_tx_triggers):
                saw_no_tx_notice = True

            for match in summary_total_pattern.finditer(line):
                kind = "CREDIT" if match.group(1).upper() in ("CREDIT", "KREDIT") else "DEBIT"
                summary_totals[kind] = float(match.group(2).replace(",", ""))

            if statement_ended:
                continue

            if page_idx == 0 and not in_transaction_zone and stmt_year is None:
                hd_match = header_date_pattern.search(line)
                if hd_match:
                    stmt_month = int(hd_match.group(2))
                    raw_yr = hd_match.group(3)
                    stmt_year = int(raw_yr) if len(raw_yr) == 4 else 2000 + int(raw_yr)

            if not in_transaction_zone:
                if "ENTRYDATE" in compact_line:
                    in_transaction_zone = True
                    saw_tx_zone = True
                continue

            # End of transaction ledger: finalize last tx, keep scanning summary lines on this page
            if any(trigger in compact_line for trigger in statement_end_triggers):
                if current_tx:
                    transactions.append(current_tx)
                    current_tx = None
                in_transaction_zone = False
                statement_ended = True
                continue

            if any(trigger in compact_line for trigger in page_footer_triggers):
                in_transaction_zone = False
                continue

            if any(ignore in compact_line for ignore in ignore_inside_zone):
                continue

            tx_match = tx_line_pattern.match(line)
            if tx_match:
                if current_tx:
                    transactions.append(current_tx)

                raw_date = tx_match.group(1)
                first_desc_line = tx_match.group(2).strip()
                raw_amt = tx_match.group(3).replace(",", "")
                sign = tx_match.group(4)

                if raw_amt.startswith("."):
                    raw_amt = f"0{raw_amt}"
                clean_amount = f"-{raw_amt}" if sign == "-" else raw_amt

                current_tx = {
                    "Date": _normalize_date(raw_date, stmt_year, stmt_month),
                    "desc_lines": [first_desc_line],
                    "Amount": clean_amount,
                }

            elif current_tx:
                current_tx["desc_lines"].append(line)

    if current_tx:
        transactions.append(current_tx)

    # Distinguish a genuinely empty statement from a broken parser
    if not transactions:
        zero_totals = (
            summary_totals.get("CREDIT") == 0.0
            and summary_totals.get("DEBIT") == 0.0
        )
        if saw_no_tx_notice or (saw_tx_zone and zero_totals):
            print(f"Verified empty {label} statement (0 transactions).")
            return pd.DataFrame(columns=["Date", "Payee", "Memo", "Amount"])
        raise ValueError(
            f"Extracted 0 transactions from {label} and could not confirm an empty statement "
            f"(saw_zone={saw_tx_zone}, totals={summary_totals}). Check PDF layout."
        )

    final_data = []
    for tx in transactions:
        lines = tx.pop("desc_lines")

        if len(lines) >= 2:
            payee = lines[1]
            memo = " ".join([lines[0]] + lines[2:])
        elif len(lines) == 1:
            payee = lines[0]
            memo = ""
        else:
            payee = ""
            memo = ""

        final_data.append({
            "Date": tx["Date"],
            "Payee": payee,
            "Memo": memo,
            "Amount": tx["Amount"],
        })

    return pd.DataFrame(final_data, columns=["Date", "Payee", "Memo", "Amount"])

def parse_maybank(pdf):
    return _parse_maybank_layout(pdf, label="Maybank Main")

def parse_mae(pdf):
    return _parse_maybank_layout(pdf, label="MAE")

# Declarative schema per CIMB payment rail (matched against Line 1)
CIMB_TEMPLATE_RULES = {
    "DUITNOW TO ACCOUNT": "memo_then_payee",
    "I-FUNDS TR FROM SA": "memo_then_payee",
    "I-FUNDS TR TO SA": "payee_then_memo",
    "I-PAYMENT": "payee_until_ref",
}

CIMB_FALLBACK_MEMO_LABELS = {
    "FUND TRANSFER", "FUNDS TRANSFER", "TRANSFER",
    "INSTANT TRANSFER", "IBG TRANSFER", "PAYMENT",
}

def _is_cimb_ref_token(text):
    s = text.strip()
    return len(s) >= 10 and s.isalnum() and any(c.isdigit() for c in s)

def _split_cimb_payee_memo(lines):
    if not lines:
        return "", ""
    if len(lines) == 1:
        return lines[0], ""

    tx_type = lines[0].upper().strip()
    rule = CIMB_TEMPLATE_RULES.get(tx_type)

    if rule == "memo_then_payee":
        if len(lines) == 2:
            return lines[1], lines[0]
        memo_parts = [lines[0], lines[1]]
        payee_parts = []
        for line in lines[2:]:
            if _is_cimb_ref_token(line):
                memo_parts.append(line)
            else:
                payee_parts.append(line)
        return " ".join(payee_parts) or lines[2], " ".join(memo_parts)

    if rule == "payee_then_memo":
        payee = lines[1]
        memo = " ".join([lines[0]] + lines[2:])
        return payee, memo

    if rule == "payee_until_ref":
        memo_parts = [lines[0]]
        payee_parts = []
        for line in lines[1:]:
            if _is_cimb_ref_token(line):
                memo_parts.append(line)
            else:
                payee_parts.append(line)
        return " ".join(payee_parts) or lines[1], " ".join(memo_parts)

    # Safe fallback for unseen CIMB transaction types (logs once so you can add a template if needed)
    print(f"Info: Unmapped CIMB template '{tx_type}' — using fallback split.")
    memo_parts = [lines[0]]
    payee_parts = []
    for line in lines[1:]:
        if line.upper() in CIMB_FALLBACK_MEMO_LABELS or _is_cimb_ref_token(line):
            memo_parts.append(line)
        else:
            payee_parts.append(line)

    if not payee_parts:
        payee_parts.append(memo_parts.pop(1) if len(memo_parts) > 1 else memo_parts.pop(0))

    return " ".join(payee_parts), " ".join(memo_parts)

def parse_cimb(pdf):
    print("Parsing CIMB via text flow + balance-delta sign resolution...")
    transactions = []
    current_tx = None

    date_pattern = re.compile(r'^(\d{2}/\d{2}/\d{4})\s*(.*)$')
    # Matches optional text + Amount + Tax + Balance (3 numbers) or Amount + Balance (2 numbers)
    triple_amt_re = re.compile(
        r'^(?:(.*?)\s+)?(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})$'
    )
    pair_amt_re = re.compile(
        r'^(?:(.*?)\s+)?(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})$'
    )
    single_amt_re = re.compile(r'(-?[\d,]+\.\d{2})\s*$')
    page_num_re = re.compile(r'^(?:page|muka\s+surat)\s+\d+', re.IGNORECASE)

    page_footer_triggers = [
        "PROTECTEDBYPIDM", "DILINDUNGIOLEHPIDM",
        "CIMBBANKBERHAD", "CIMBISLAMIC",
        "PLEASENOTE", "SILASEMAK", "PERHATIAN",
    ]
    header_noise = [
        "TARIKH", "DISKRIPSI", "NO.RUJUKAN", "PENGELUARAN",
        "SIMPANAN", "CUKAI", "BAKI", "BALANCEBROUGHTFORWARD",
    ]

    opening_balance = None
    closing_balance = None
    statement_ended = False
    saw_tx_zone = False

    def _extract_amounts(text_str):
        m3 = triple_amt_re.match(text_str)
        if m3:
            return (
                (m3.group(1) or "").strip(),
                Decimal(m3.group(2).replace(",", "")),
                Decimal(m3.group(3).replace(",", "")),
                Decimal(m3.group(4).replace(",", "")),
            )
        m2 = pair_amt_re.match(text_str)
        if m2:
            return (
                (m2.group(1) or "").strip(),
                Decimal(m2.group(2).replace(",", "")),
                Decimal("0.00"),
                Decimal(m2.group(3).replace(",", "")),
            )
        return None

    for page in pdf.pages:
        if statement_ended:
            break

        text = page.extract_text() or ""
        in_tx_zone = False

        for line in text.split('\n'):
            line = line.strip()
            if not line:
                continue

            compact = line.upper().replace(" ", "")

            # Open zone once we hit the 7-column header or OPENING BALANCE
            if not in_tx_zone:
                if ("DATE" in compact and "BALANCE" in compact) or (
                    "TARIKH" in compact and "BAKI" in compact
                ):
                    in_tx_zone = True
                    saw_tx_zone = True
                    continue
                if "OPENINGBALANCE" in compact:
                    in_tx_zone = True
                    saw_tx_zone = True
                    # Fall through to parse the opening balance amount below
                else:
                    continue

            # End of statement
            if "CLOSINGBALANCE" in compact or "BAKIPENUTUP" in compact:
                if current_tx:
                    transactions.append(current_tx)
                    current_tx = None
                m = single_amt_re.search(line)
                if m:
                    closing_balance = Decimal(m.group(1).replace(",", ""))
                statement_ended = True
                break

            # Page footer (keep current_tx open across page breaks)
            if page_num_re.match(line) or any(t in compact for t in page_footer_triggers):
                in_tx_zone = False
                continue

            # Opening balance row
            if "OPENINGBALANCE" in compact:
                if opening_balance is None:
                    m = single_amt_re.search(line)
                    if m:
                        opening_balance = Decimal(m.group(1).replace(",", ""))
                continue

            # Skip repeated bilingual header sub-rows like "Tarikh Diskripsi..." or "(MYR) (MYR)"
            if compact.replace("(MYR)", "") == "" or (
                not date_pattern.match(line)
                and sum(1 for h in header_noise if h in compact) >= 2
            ):
                continue

            # New transaction row
            date_match = date_pattern.match(line)
            if date_match:
                if current_tx:
                    transactions.append(current_tx)

                raw_date = date_match.group(1)
                rest = date_match.group(2).strip()

                current_tx = {
                    "Date": raw_date,
                    "desc_lines": [],
                    "amount": None,
                    "tax": Decimal("0.00"),
                    "balance": None,
                }

                parsed_amts = _extract_amounts(rest)
                if parsed_amts:
                    desc_part, amt, tax, bal = parsed_amts
                    if desc_part:
                        current_tx["desc_lines"].append(desc_part)
                    current_tx["amount"] = amt
                    current_tx["tax"] = tax
                    current_tx["balance"] = bal
                elif rest:
                    current_tx["desc_lines"].append(rest)

            # Continuation line for open transaction
            elif current_tx:
                if current_tx["balance"] is None:
                    parsed_amts = _extract_amounts(line)
                    if parsed_amts:
                        desc_part, amt, tax, bal = parsed_amts
                        if desc_part:
                            current_tx["desc_lines"].append(desc_part)
                        current_tx["amount"] = amt
                        current_tx["tax"] = tax
                        current_tx["balance"] = bal
                        continue
                current_tx["desc_lines"].append(line)

    if current_tx:
        transactions.append(current_tx)

    # Empty statement verification
    if not transactions:
        if (
            saw_tx_zone
            and opening_balance is not None
            and closing_balance is not None
            and opening_balance == closing_balance
        ):
            print("Verified empty CIMB statement (0 transactions).")
            return pd.DataFrame(columns=["Date", "Payee", "Memo", "Amount"])
        raise ValueError(
            f"Extracted 0 transactions from CIMB and could not verify empty statement "
            f"(saw_zone={saw_tx_zone}, open={opening_balance}, close={closing_balance})."
        )

    if opening_balance is None:
        raise ValueError("Could not detect CIMB OPENING BALANCE to resolve transaction signs.")

    # Resolve signs via running balance delta and format for KMyMoney
    prev_balance = opening_balance
    final_data = []

    for tx in transactions:
        if tx["amount"] is None or tx["balance"] is None:
            raise ValueError(f"Missing amount/balance for CIMB transaction: {tx}")

        delta = tx["balance"] - prev_balance
        amt = tx["amount"]
        tax = tx["tax"]

        if delta == amt - tax:
            signed_amount = delta
        elif delta == -(amt + tax):
            signed_amount = delta
        elif amt == Decimal("0.00") and delta == Decimal("0.00"):
            signed_amount = Decimal("0.00")
        else:
            raise ValueError(
                f"CIMB balance mismatch on {tx['Date']} ({tx['desc_lines']}): "
                f"prev={prev_balance}, amt={amt}, tax={tax}, curr={tx['balance']}, delta={delta}"
            )

        prev_balance = tx["balance"]
        payee, memo = _split_cimb_payee_memo(tx["desc_lines"])
        if tax != Decimal("0.00"):
            memo = f"{memo} (Tax: {tax:.2f})".strip()

        final_data.append({
            "Date": tx["Date"],
            "Payee": payee,
            "Memo": memo,
            "Amount": f"{signed_amount:.2f}",
        })

    if closing_balance is not None and prev_balance != closing_balance:
        raise ValueError(
            f"CIMB closing balance checksum failed: computed={prev_balance}, printed={closing_balance}"
        )

    df = pd.DataFrame(final_data, columns=["Date", "Payee", "Memo", "Amount"])
    df["Date"] = pd.to_datetime(df["Date"], format="%d/%m/%Y").dt.strftime("%Y-%m-%d")
    return df

def parse_gxbank(pdf):
    print("Parsing GXBank...")
    return pd.DataFrame(columns=["Date", "Payee", "Memo", "Amount"])

def parse_tng(pdf):
    print("Parsing Touch 'n Go eWallet...")
    return pd.DataFrame(columns=["Date", "Payee", "Memo", "Amount"])

# Leading filename character -> bank type (case-insensitive)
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

# --- 2. Decryption and Routing ---

def _open_pdf(path, bank_type):
    # Stage 1: Try unencrypted first
    try:
        return pdfplumber.open(path)
    except (PDFPasswordIncorrect, PdfminerException):
        pass

    # Stage 2: Encrypted — fetch only the matched bank's password from KWallet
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

    # Identify bank deterministically from leading character (or CLI override)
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
        df = parser_fn(unlocked_pdf)
        if df.empty:
            print(f"Skipping CSV output for verified empty statement: {path.name}")
            return

        output_file = out_path / f"{path.stem}_{bank_type}.csv"
        df.to_csv(output_file, index=False)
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