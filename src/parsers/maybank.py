"""Maybank and MAE statement parser using zoned text flow and Decimal checksums."""

import logging
import re
from datetime import date
from decimal import Decimal
from typing import Any

from log_config import pii_detail

from ._common import (
    ZERO,
    build_csv_row,
    format_iso_date,
    infer_statement_year,
    normalize_decimal,
)

logger = logging.getLogger("banksync.parsers.maybank")

_TX_LINE_RE = re.compile(
    r"^(\d{2}/\d{2}(?:/\d{2,4})?)\s+(?:(.*?)\s+)?([\d,]*\.\d{2})\s*([+-])\s+(-?[\d,]*\.\d{2}[+-]?)$"
)
_HEADER_DATE_RE = re.compile(r"\b(\d{2})/(\d{2})/(\d{2,4})\b")
_BEGINNING_BAL_RE = re.compile(
    r"(?:BEGINNING\s+BALANCE|BAKI\s+AWAL)\s*:?\s*(?:RM\s*)?(-?[\d,]*\.\d{2}[+-]?)",
    re.IGNORECASE,
)
_ENDING_BAL_RE = re.compile(
    r"(?:ENDING\s+BALANCE|BAKI\s+AKHIR)\s*:?\s*(?:RM\s*)?(-?[\d,]*\.\d{2}[+-]?)",
    re.IGNORECASE,
)
_SUMMARY_TOTAL_RE = re.compile(
    r"(?:TOTAL|JUMLAH)\s+(CREDIT|KREDIT|DEBIT)\s*:?\s*(?:RM\s*)?([\d,]*\.\d{2})",
    re.IGNORECASE,
)

_PAGE_FOOTER_TRIGGERS = ("PERHATIAN/NOTE", "PERHATION/NOTE", "(1)SEMUA")
_NO_TX_TRIGGERS = ("NOTRANSACTION", "TIADAURUSNIAGA", "NOACTIVITY")
_IGNORE_INSIDE_ZONE = (
    "BEGINNINGBALANCE",
    "BALANCEBROUGHTFORWARD",
    "BAKIAWAL",
    "BAKIDIBAWAKEHADAPAN",
)


def _parse_signed_decimal(raw_str: str) -> Decimal:
    s = raw_str.strip().replace(",", "")
    if s.endswith("-"):
        s = f"-{s[:-1]}"
    elif s.endswith("+"):
        s = s[:-1]
    if s.startswith("."):
        s = f"0{s}"
    elif s.startswith("-."):
        s = f"-0{s[1:]}"
    return normalize_decimal(s)


def _normalize_date(raw_date: str, stmt_year: int | None, stmt_month: int | None) -> str:
    parts = raw_date.split("/")
    day, month = int(parts[0]), int(parts[1])
    if len(parts) == 3:
        yr = int(parts[2])
        year = yr if len(parts[2]) == 4 else 2000 + yr
    else:
        year = infer_statement_year(month, stmt_year, stmt_month, raw_date)
    return format_iso_date(year, month, day, raw_date)


def _detect_header_date(line: str) -> tuple[int, int] | None:
    """Extract a valid (year, month) from page 1 header lines, preferring the end of a range."""
    candidates: list[tuple[int, int]] = []
    for match in _HEADER_DATE_RE.finditer(line):
        day = int(match.group(1))
        month = int(match.group(2))
        raw_yr = match.group(3)
        year = int(raw_yr) if len(raw_yr) == 4 else 2000 + int(raw_yr)
        try:
            date(year, month, day)
        except ValueError:
            continue
        candidates.append((year, month))
    return candidates[-1] if candidates else None


def parse_maybank_family(pdf: Any, label: str = "Maybank") -> list[dict[str, str]]:
    """Parse a Maybank or MAE PDF statement and verify running and summary balances."""
    logger.info("Parsing %s via zoned text flow + Decimal checksums", label)
    transactions: list[dict[str, Any]] = []
    current_tx: dict[str, Any] | None = None

    stmt_year: int | None = None
    stmt_month: int | None = None
    beginning_balance: Decimal | None = None
    ending_balance: Decimal | None = None
    statement_ended = False
    saw_tx_zone = False
    saw_no_tx_notice = False
    summary_totals: dict[str, Decimal] = {}

    for page_idx, page in enumerate(pdf.pages):
        if statement_ended and len(summary_totals) >= 2 and ending_balance is not None:
            break

        text = page.extract_text() or ""
        in_transaction_zone = False

        for raw_line in text.split("\n"):
            line = raw_line.strip()
            if not line:
                continue

            compact_line = line.upper().replace(" ", "")

            if any(marker in compact_line for marker in _NO_TX_TRIGGERS):
                saw_no_tx_notice = True

            for match in _SUMMARY_TOTAL_RE.finditer(line):
                kind = "CREDIT" if match.group(1).upper() in ("CREDIT", "KREDIT") else "DEBIT"
                summary_totals[kind] = _parse_signed_decimal(match.group(2))

            if ending_balance is None:
                eb_match = _ENDING_BAL_RE.search(line)
                if eb_match:
                    ending_balance = _parse_signed_decimal(eb_match.group(1))

            if statement_ended:
                continue

            if page_idx == 0 and not in_transaction_zone and stmt_year is None:
                detected_date = _detect_header_date(line)
                if detected_date is not None:
                    stmt_year, stmt_month = detected_date

            if not in_transaction_zone:
                if "ENTRYDATE" in compact_line:
                    in_transaction_zone = True
                    saw_tx_zone = True
                continue

            is_statement_end = (
                _ENDING_BAL_RE.search(line) is not None
                or _SUMMARY_TOTAL_RE.search(line) is not None
            )
            if is_statement_end:
                if current_tx:
                    transactions.append(current_tx)
                    current_tx = None
                in_transaction_zone = False
                statement_ended = True
                continue

            if any(trigger in compact_line for trigger in _PAGE_FOOTER_TRIGGERS):
                in_transaction_zone = False
                continue

            if any(ignore in compact_line for ignore in _IGNORE_INSIDE_ZONE):
                if beginning_balance is None:
                    bb_match = _BEGINNING_BAL_RE.search(line)
                    if bb_match:
                        beginning_balance = _parse_signed_decimal(bb_match.group(1))
                continue

            tx_match = _TX_LINE_RE.match(line)
            if tx_match:
                if current_tx:
                    transactions.append(current_tx)

                raw_date = tx_match.group(1)
                first_desc_line = (tx_match.group(2) or "").strip()
                amount = _parse_signed_decimal(f"{tx_match.group(3)}{tx_match.group(4)}")
                balance = _parse_signed_decimal(tx_match.group(5))

                current_tx = {
                    "Date": _normalize_date(raw_date, stmt_year, stmt_month),
                    "desc_lines": [first_desc_line] if first_desc_line else [],
                    "amount": amount,
                    "balance": balance,
                }

            elif current_tx:
                current_tx["desc_lines"].append(line)

    if current_tx:
        transactions.append(current_tx)

    # Empty statement verification
    if not transactions:
        zero_totals = summary_totals.get("CREDIT") == ZERO and summary_totals.get("DEBIT") == ZERO
        if saw_no_tx_notice or (saw_tx_zone and zero_totals):
            if (
                beginning_balance is not None
                and ending_balance is not None
                and beginning_balance != ending_balance
            ):
                detail = f"beginning={beginning_balance:.2f}, ending={ending_balance:.2f}"
                raise ValueError(f"{label} empty-statement balance mismatch{pii_detail(detail)}")
            logger.info("Verified empty %s statement (0 transactions)", label)
            return []

        detail = f"totals={summary_totals}"
        raise ValueError(
            f"Extracted 0 transactions from {label} and could not confirm an empty statement "
            f"(saw_zone={saw_tx_zone}, summary_keys={sorted(summary_totals.keys())})"
            f"{pii_detail(detail)}"
        )

    # 1. Row-by-row running balance verification
    has_full_summary = (
        ending_balance is not None and "CREDIT" in summary_totals and "DEBIT" in summary_totals
    )
    if beginning_balance is None and not has_full_summary:
        raise ValueError(
            f"Could not detect {label} BEGINNING BALANCE or full summary totals for verification."
        )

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
        raise ValueError(f"{label} ending balance checksum failed{pii_detail(detail)}")

    computed_credit = sum((tx["amount"] for tx in transactions if tx["amount"] > ZERO), ZERO)
    computed_debit = sum((-tx["amount"] for tx in transactions if tx["amount"] < ZERO), ZERO)

    if "CREDIT" in summary_totals and computed_credit != summary_totals["CREDIT"]:
        detail = f"computed={computed_credit:.2f}, printed={summary_totals['CREDIT']:.2f}"
        raise ValueError(f"{label} TOTAL CREDIT checksum failed{pii_detail(detail)}")

    if "DEBIT" in summary_totals and computed_debit != summary_totals["DEBIT"]:
        detail = f"computed={computed_debit:.2f}, printed={summary_totals['DEBIT']:.2f}"
        raise ValueError(f"{label} TOTAL DEBIT checksum failed{pii_detail(detail)}")

    logger.debug(
        "%s checksums passed (%d transaction(s) across %d page(s))",
        label,
        len(transactions),
        len(pdf.pages),
    )

    final_data: list[dict[str, str]] = []
    for tx in transactions:
        lines = tx["desc_lines"]

        if len(lines) >= 2:
            payee = lines[1]
            memo = " ".join([lines[0], *lines[2:]])
        elif len(lines) == 1:
            payee = lines[0]
            memo = ""
        else:
            payee = ""
            memo = ""

        final_data.append(build_csv_row(tx["Date"], payee, memo, tx["amount"]))

    return final_data
