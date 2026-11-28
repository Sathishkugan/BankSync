"""CIMB statement parser using balance-delta sign resolution and template rules."""

import logging
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from log_config import pii_detail

from ._common import ZERO, build_csv_row, normalize_decimal

logger = logging.getLogger("banksync.parsers.cimb")

CIMB_TEMPLATE_RULES = {
    "DUITNOW TO ACCOUNT": "memo_then_payee",
    "I-FUNDS TR FROM SA": "memo_then_payee",
    "I-FUNDS TR TO SA": "payee_then_memo",
    "I-PAYMENT": "payee_until_ref",
    "BULK SETTLEMENT DR": "payee_until_ref",
    "BULK SETTLEMENT CR": "payee_until_ref",
    "MYDEBIT PURCHASE": "payee_until_ref",
}

CIMB_FALLBACK_MEMO_LABELS = {
    "FUND TRANSFER",
    "FUNDS TRANSFER",
    "TRANSFER",
    "INSTANT TRANSFER",
    "IBG TRANSFER",
    "PAYMENT",
}

_DATE_RE = re.compile(r"^(\d{2}/\d{2}/\d{4})\s*(.*)$")
_TRIPLE_AMT_RE = re.compile(
    r"^(?:(.*?)\s+)?(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})$"
)
_PAIR_AMT_RE = re.compile(r"^(?:(.*?)\s+)?(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})$")
_SINGLE_AMT_RE = re.compile(r"(-?[\d,]+\.\d{2})\s*$")
_PAGE_NUM_RE = re.compile(r"^(?:page|muka\s+surat)\s+\d+", re.IGNORECASE)

_FOOTER_CONTAINS_TRIGGERS = (
    "IMPORTANTNOTICE",
    "NOTISPENTING",
    "THEBANKMUSTBEINFORMED",
    "YOUCANTRANSFERFUNDS",
    "FORMOREINFORMATION",
    "ENDOFSTATEMENT",
    "AKHIRPENYATA",
    "PROTECTEDBYPIDM",
    "DILINDUNGIOLEHPIDM",
    "SILASEMAK",
)
_FOOTER_PREFIX_TRIGGERS = (
    "CIMBBANKBERHAD",
    "CIMBISLAMICBANKBERHAD",
    "PLEASENOTE",
    "PERHATIAN",
)
_HEADER_NOISE = (
    "TARIKH",
    "DISKRIPSI",
    "NO.RUJUKAN",
    "PENGELUARAN",
    "SIMPANAN",
    "DEPOSIT",
    "CUKAI",
    "BAKI",
    "BALANCEBROUGHTFORWARD",
)


def _is_cimb_ref_token(text: str) -> bool:
    s = text.strip()
    if len(s) < 10 or " " in s:
        return False
    if not all(c.isalnum() or c in "*-_/" for c in s):
        return False
    return sum(c.isdigit() for c in s) >= 4


def _split_cimb_payee_memo(lines: list[str], row_idx: int, tx_date: str) -> tuple[str, str]:
    if not lines:
        return "", ""
    if len(lines) == 1:
        return lines[0], ""

    tx_type = lines[0].upper().strip()
    rule = CIMB_TEMPLATE_RULES.get(tx_type)

    if rule == "memo_then_payee":
        text_lines: list[str] = []
        ref_tokens: list[str] = []
        for line in lines[1:]:
            if _is_cimb_ref_token(line):
                ref_tokens.append(line)
            else:
                text_lines.append(line)

        if not text_lines:
            return lines[0], " ".join(ref_tokens)

        payee = text_lines[-1]
        memo_parts = [lines[0], *text_lines[:-1], *ref_tokens]
        return payee, " ".join(memo_parts)

    if rule == "payee_then_memo":
        payee = lines[1]
        memo = " ".join([lines[0], *lines[2:]])
        return payee, memo

    if rule == "payee_until_ref":
        memo_parts = [lines[0]]
        payee_parts: list[str] = []
        for line in lines[1:]:
            if _is_cimb_ref_token(line):
                memo_parts.append(line)
            else:
                payee_parts.append(line)
        if not payee_parts:
            return memo_parts.pop(0), " ".join(memo_parts)
        return " ".join(payee_parts), " ".join(memo_parts)

    logger.warning(
        "Unmapped CIMB template at row %d (%s) — using fallback split%s",
        row_idx,
        tx_date,
        pii_detail(f"tx_type={tx_type!r}"),
    )
    memo_parts = [lines[0]]
    payee_parts = []
    for line in lines[1:]:
        if line.upper() in CIMB_FALLBACK_MEMO_LABELS or _is_cimb_ref_token(line):
            memo_parts.append(line)
        else:
            payee_parts.append(line)

    if not payee_parts:
        payee_parts.append(memo_parts.pop(0))

    return " ".join(payee_parts), " ".join(memo_parts)


def _extract_amounts(text_str: str) -> tuple[str, Decimal, Decimal, Decimal] | None:
    m3 = _TRIPLE_AMT_RE.match(text_str)
    if m3:
        return (
            (m3.group(1) or "").strip(),
            normalize_decimal(m3.group(2)),
            normalize_decimal(m3.group(3)),
            normalize_decimal(m3.group(4)),
        )
    m2 = _PAIR_AMT_RE.match(text_str)
    if m2:
        return (
            (m2.group(1) or "").strip(),
            normalize_decimal(m2.group(2)),
            ZERO,
            normalize_decimal(m2.group(3)),
        )
    return None


def _apply_parsed_amounts(
    tx: dict[str, Any],
    parsed_amts: tuple[str, Decimal, Decimal, Decimal],
) -> None:
    desc_part, amt, tax, bal = parsed_amts
    if desc_part:
        tx["desc_lines"].append(desc_part)
    tx["amount"] = amt
    tx["tax"] = tax
    tx["balance"] = bal


def parse_cimb(pdf: Any, label: str = "CIMB") -> list[dict[str, str]]:
    """Parse a CIMB PDF statement and resolve debit/credit signs from balance deltas."""
    logger.info("Parsing %s via text flow + balance-delta sign resolution", label)
    transactions: list[dict[str, Any]] = []
    current_tx: dict[str, Any] | None = None

    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    statement_ended = False
    saw_tx_zone = False

    for page in pdf.pages:
        if statement_ended:
            break

        text = page.extract_text() or ""
        in_tx_zone = False

        for raw_line in text.split("\n"):
            line = raw_line.strip()
            if not line:
                continue

            compact = line.upper().replace(" ", "")

            if not in_tx_zone:
                if ("DATE" in compact and "BALANCE" in compact) or (
                    "TARIKH" in compact and "BAKI" in compact
                ):
                    in_tx_zone = True
                    saw_tx_zone = True
                    continue
                if "OPENINGBALANCE" in compact or "BAKIPEMBUKAAN" in compact:
                    in_tx_zone = True
                    saw_tx_zone = True
                else:
                    continue

            if "CLOSINGBALANCE" in compact or "BAKIPENUTUP" in compact:
                if current_tx:
                    transactions.append(current_tx)
                    current_tx = None
                m = _SINGLE_AMT_RE.search(line)
                if m:
                    closing_balance = normalize_decimal(m.group(1))
                statement_ended = True
                break

            is_footer = (
                _PAGE_NUM_RE.match(line) is not None
                or any(t in compact for t in _FOOTER_CONTAINS_TRIGGERS)
                or compact.startswith(_FOOTER_PREFIX_TRIGGERS)
            )
            if is_footer:
                break

            if "OPENINGBALANCE" in compact or "BAKIPEMBUKAAN" in compact:
                if opening_balance is None:
                    m = _SINGLE_AMT_RE.search(line)
                    if m:
                        opening_balance = normalize_decimal(m.group(1))
                continue

            if compact.replace("(MYR)", "").replace("(RM)", "") == "" or (
                not _DATE_RE.match(line) and sum(1 for h in _HEADER_NOISE if h in compact) >= 2
            ):
                continue

            date_match = _DATE_RE.match(line)
            if date_match:
                if current_tx:
                    transactions.append(current_tx)

                raw_date = date_match.group(1)
                rest = date_match.group(2).strip()

                current_tx = {
                    "Date": raw_date,
                    "desc_lines": [],
                    "amount": None,
                    "tax": ZERO,
                    "balance": None,
                }

                parsed_amts = _extract_amounts(rest)
                if parsed_amts:
                    _apply_parsed_amounts(current_tx, parsed_amts)
                elif rest:
                    current_tx["desc_lines"].append(rest)

            elif current_tx:
                if current_tx["balance"] is None:
                    parsed_amts = _extract_amounts(line)
                    if parsed_amts:
                        _apply_parsed_amounts(current_tx, parsed_amts)
                        continue
                current_tx["desc_lines"].append(line)

    if current_tx:
        transactions.append(current_tx)

    if not transactions:
        if (
            saw_tx_zone
            and opening_balance is not None
            and closing_balance is not None
            and opening_balance == closing_balance
        ):
            logger.info("Verified empty %s statement (0 transactions)", label)
            return []
        detail = f"open={opening_balance}, close={closing_balance}"
        raise ValueError(
            f"Extracted 0 transactions from {label} and could not verify empty statement "
            f"(saw_zone={saw_tx_zone}, has_open={opening_balance is not None}, "
            f"has_close={closing_balance is not None}){pii_detail(detail)}"
        )

    if opening_balance is None:
        raise ValueError(f"Could not detect {label} OPENING BALANCE to resolve transaction signs.")

    prev_balance = opening_balance
    final_data: list[dict[str, str]] = []

    for idx, tx in enumerate(transactions, start=1):
        if tx["amount"] is None or tx["balance"] is None:
            detail = f"desc_lines={tx['desc_lines']!r}"
            raise ValueError(
                f"Missing amount/balance for {label} transaction at row {idx} ({tx['Date']})"
                f"{pii_detail(detail)}"
            )

        delta = tx["balance"] - prev_balance
        amt = tx["amount"]
        tax = tx["tax"]

        if delta in (amt - tax, -(amt + tax)):
            signed_amount = delta
        else:
            detail = (
                f"desc={tx['desc_lines']!r}, prev={prev_balance:.2f}, amt={amt:.2f}, "
                f"tax={tax:.2f}, curr={tx['balance']:.2f}, delta={delta:.2f}"
            )
            raise ValueError(
                f"{label} balance mismatch at row {idx} ({tx['Date']}){pii_detail(detail)}"
            )

        prev_balance = tx["balance"]
        iso_date = datetime.strptime(tx["Date"], "%d/%m/%Y").strftime("%Y-%m-%d")
        payee, memo = _split_cimb_payee_memo(tx["desc_lines"], idx, iso_date)
        if tax != ZERO:
            memo = f"{memo} (Tax: {tax:.2f})".strip()

        final_data.append(build_csv_row(iso_date, payee, memo, signed_amount))

    if closing_balance is None:
        raise ValueError(f"{label} checksum verification failed: could not detect CLOSING BALANCE.")

    if prev_balance != closing_balance:
        detail = f"computed={prev_balance:.2f}, printed={closing_balance:.2f}"
        raise ValueError(f"{label} closing balance checksum failed{pii_detail(detail)}")

    logger.debug(
        "%s checksums passed (%d transaction(s) across %d page(s))",
        label,
        len(final_data),
        len(pdf.pages),
    )
    return final_data
