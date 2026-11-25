import logging
import re
from decimal import Decimal

from log_config import pii_detail

logger = logging.getLogger("banksync.parsers.maybank")
ZERO = Decimal("0.00")


def _parse_signed_decimal(raw_str):
    s = raw_str.strip().replace(",", "")
    if s.endswith("-"):
        s = f"-{s[:-1]}"
    elif s.endswith("+"):
        s = s[:-1]
    if s.startswith("."):
        s = f"0{s}"
    elif s.startswith("-."):
        s = f"-0{s[1:]}"
    val = Decimal(s)
    return ZERO if val == ZERO else val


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
        year = stmt_year - 1 if (stmt_month is not None and month > stmt_month) else stmt_year
    return f"{year:04d}-{month:02d}-{day:02d}"


def _parse_maybank_layout(pdf, label="Maybank"):
    logger.info("Parsing %s via zoned text flow + Decimal checksums", label)
    transactions = []
    current_tx = None

    tx_line_pattern = re.compile(
        r'^(\d{2}/\d{2}(?:/\d{2,4})?)\s+(.*?)\s+([\d,]*\.\d{2})\s*([+-])\s+(-?[\d,]*\.\d{2}[+-]?)$'
    )
    header_date_pattern = re.compile(r'\b(\d{2})/(\d{2})/(\d{2,4})\b')
    beginning_bal_pattern = re.compile(
        r'(?:BEGINNING\s+BALANCE|BAKI\s+AWAL)\s*:?\s*(?:RM\s*)?(-?[\d,]*\.\d{2}[+-]?)',
        re.IGNORECASE,
    )
    ending_bal_pattern = re.compile(
        r'(?:ENDING\s+BALANCE|BAKI\s+AKHIR)\s*:?\s*(?:RM\s*)?(-?[\d,]*\.\d{2}[+-]?)',
        re.IGNORECASE,
    )
    summary_total_pattern = re.compile(
        r'(?:TOTAL|JUMLAH)\s+(CREDIT|KREDIT|DEBIT)\s*:?\s*(?:RM\s*)?([\d,]*\.\d{2})',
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
    beginning_balance = None
    ending_balance = None
    statement_ended = False
    saw_tx_zone = False
    saw_no_tx_notice = False
    summary_totals = {}

    for page_idx, page in enumerate(pdf.pages):
        if statement_ended and len(summary_totals) >= 2 and ending_balance is not None:
            break

        text = page.extract_text() or ""
        in_transaction_zone = False

        for line in text.split('\n'):
            line = line.strip()
            if not line:
                continue

            compact_line = line.upper().replace(" ", "")

            if any(marker in compact_line for marker in no_tx_triggers):
                saw_no_tx_notice = True

            for match in summary_total_pattern.finditer(line):
                kind = "CREDIT" if match.group(1).upper() in ("CREDIT", "KREDIT") else "DEBIT"
                summary_totals[kind] = _parse_signed_decimal(match.group(2))

            if ending_balance is None:
                eb_match = ending_bal_pattern.search(line)
                if eb_match:
                    ending_balance = _parse_signed_decimal(eb_match.group(1))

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
                if beginning_balance is None:
                    bb_match = beginning_bal_pattern.search(line)
                    if bb_match:
                        beginning_balance = _parse_signed_decimal(bb_match.group(1))
                continue

            tx_match = tx_line_pattern.match(line)
            if tx_match:
                if current_tx:
                    transactions.append(current_tx)

                raw_date = tx_match.group(1)
                first_desc_line = tx_match.group(2).strip()
                amount = _parse_signed_decimal(f"{tx_match.group(3)}{tx_match.group(4)}")
                balance = _parse_signed_decimal(tx_match.group(5))

                current_tx = {
                    "Date": _normalize_date(raw_date, stmt_year, stmt_month),
                    "desc_lines": [first_desc_line],
                    "amount": amount,
                    "balance": balance,
                }

            elif current_tx:
                current_tx["desc_lines"].append(line)

    if current_tx:
        transactions.append(current_tx)

    # Empty statement verification
    if not transactions:
        zero_totals = (
            summary_totals.get("CREDIT") == ZERO
            and summary_totals.get("DEBIT") == ZERO
        )
        if saw_no_tx_notice or (saw_tx_zone and zero_totals):
            if (
                beginning_balance is not None
                and ending_balance is not None
                and beginning_balance != ending_balance
            ):
                detail = f"beginning={beginning_balance:.2f}, ending={ending_balance:.2f}"
                raise ValueError(
                    f"{label} empty-statement balance mismatch{pii_detail(detail)}"
                )
            logger.info("Verified empty %s statement (0 transactions)", label)
            return []

        detail = f"totals={summary_totals}"
        raise ValueError(
            f"Extracted 0 transactions from {label} and could not confirm an empty statement "
            f"(saw_zone={saw_tx_zone}, summary_keys={sorted(summary_totals.keys())})"
            f"{pii_detail(detail)}"
        )

    # 1. Row-by-row running balance verification
    prev_balance = beginning_balance
    for idx, tx in enumerate(transactions, start=1):
        if prev_balance is not None:
            expected_balance = prev_balance + tx["amount"]
            if expected_balance != tx["balance"]:
                detail = (
                    f"prev={prev_balance:.2f}, amt={tx['amount']:.2f}, "
                    f"expected={expected_balance:.2f}, printed={tx['balance']:.2f}"
                )
                raise ValueError(
                    f"{label} running balance mismatch at row {idx} ({tx['Date']})"
                    f"{pii_detail(detail)}"
                )
        prev_balance = tx["balance"]

    # 2. Statement-level checksums
    if not summary_totals and ending_balance is None:
        raise ValueError(
            f"{label} checksum verification failed: could not detect "
            f"ENDING BALANCE or TOTAL CREDIT/DEBIT summary lines."
        )

    if ending_balance is not None and prev_balance != ending_balance:
        detail = f"computed={prev_balance:.2f}, printed={ending_balance:.2f}"
        raise ValueError(
            f"{label} ending balance checksum failed{pii_detail(detail)}"
        )

    computed_credit = sum((tx["amount"] for tx in transactions if tx["amount"] > ZERO), ZERO)
    computed_debit = sum((-tx["amount"] for tx in transactions if tx["amount"] < ZERO), ZERO)

    if "CREDIT" in summary_totals and computed_credit != summary_totals["CREDIT"]:
        detail = f"computed={computed_credit:.2f}, printed={summary_totals['CREDIT']:.2f}"
        raise ValueError(
            f"{label} TOTAL CREDIT checksum failed{pii_detail(detail)}"
        )

    if "DEBIT" in summary_totals and computed_debit != summary_totals["DEBIT"]:
        detail = f"computed={computed_debit:.2f}, printed={summary_totals['DEBIT']:.2f}"
        raise ValueError(
            f"{label} TOTAL DEBIT checksum failed{pii_detail(detail)}"
        )

    logger.debug(
        "%s checksums passed (%d transactions across %d pages)",
        label,
        len(transactions),
        len(pdf.pages),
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
            "Amount": f"{tx['amount']:.2f}",
        })

    return final_data


def parse_maybank(pdf):
    return _parse_maybank_layout(pdf, label="Maybank Main")


def parse_mae(pdf):
    return _parse_maybank_layout(pdf, label="MAE")