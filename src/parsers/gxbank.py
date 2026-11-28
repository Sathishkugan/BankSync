"""GXBank statement parser using color-aware word extraction and 4-way Decimal checksums."""

import logging
import re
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

logger = logging.getLogger("banksync.parsers.gxbank")

_MONTH_MAP = {
    "jan": 1,
    "january": 1,
    "januari": 1,
    "feb": 2,
    "february": 2,
    "februari": 2,
    "mar": 3,
    "march": 3,
    "mac": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "mei": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "julai": 7,
    "aug": 8,
    "august": 8,
    "ogo": 8,
    "ogos": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "okt": 10,
    "oktober": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
    "dis": 12,
    "disember": 12,
}

_STMT_MONTH_RE = re.compile(r"^([A-Za-z]{3,9})\s+(\d{4})$")
_ROW_DATE_RE = re.compile(r"^(\d{1,2})\s+([A-Za-z]{3,9})(?:\s+(\d{4}))?$")
_TIME_RE = re.compile(r"^\d{1,2}:\d{2}\s*(?:AM|PM)$", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"^[+-]?[\d,]+\.\d{2}$")
_RM_SUMMARY_RE = re.compile(r"(-?)\s*RM\s*(-?[\d,]+\.\d{2})", re.IGNORECASE)
_PAGE_FOOTER_RE = re.compile(r"^page\s+\d+(?:\s*[-/]\s*\d+|\s+of\s+\d+)?$", re.IGNORECASE)

_STATEMENT_END_TRIGGERS = (
    "NOTE/PERHATIAN",
    "THEENTRIESANDBALANCE",
    "FORMOREHELP",
)
_NO_TX_TRIGGERS = (
    "NOTRANSACTION",
    "TIADAURUSNIAGA",
    "NOACTIVITY",
)


def _is_memo_color(color: object) -> bool:
    """Return True for GXBank's light lavender/grey memo color (#a7acce family)."""
    if color is None:
        return False
    if isinstance(color, (int, float)):
        return float(color) >= 0.45
    if isinstance(color, (list, tuple)) and all(isinstance(c, (int, float)) for c in color):
        if len(color) == 1:
            return float(color[0]) >= 0.45
        if len(color) == 3:
            r, g, b = (float(c) for c in color)
            return (0.299 * r + 0.587 * g + 0.114 * b) >= 0.45
        if len(color) == 4:
            c, m, y, k = (float(v) for v in color)
            r = (1.0 - c) * (1.0 - k)
            g = (1.0 - m) * (1.0 - k)
            b = (1.0 - y) * (1.0 - k)
            return (0.299 * r + 0.587 * g + 0.114 * b) >= 0.45
    return False


def _join_wrapped_lines(lines: list[str]) -> str:
    joined: list[str] = []
    for raw in lines:
        part = raw.strip()
        if not part:
            continue
        if joined and joined[-1].endswith("-") and not joined[-1].endswith(" -"):
            joined[-1] = f"{joined[-1]}{part}"
        else:
            joined.append(part)
    return " ".join(joined)


def _group_words_into_lines(
    words: list[dict[str, Any]], y_tolerance: float = 3.0
) -> list[dict[str, Any]]:
    sorted_words = sorted(words, key=lambda w: (w["top"], w["x0"]))
    lines: list[dict[str, Any]] = []
    for word in sorted_words:
        if not lines or abs(word["top"] - lines[-1]["top"]) > y_tolerance:
            lines.append({"top": word["top"], "words": [word]})
        else:
            lines[-1]["words"].append(word)
    for line in lines:
        line["words"].sort(key=lambda w: w["x0"])
    return lines


def _detect_column_bounds(line_words: list[dict[str, Any]]) -> dict[str, float] | None:
    """Extract x-coordinate column boundaries from the GXBank English table header."""
    lower_texts = [w["text"].lower() for w in line_words]
    if not (
        "date" in lower_texts
        and "transaction" in lower_texts
        and "closing" in lower_texts
        and "balance" in lower_texts
    ):
        return None

    money_idxs = [i for i, t in enumerate(lower_texts) if t == "money"]
    if len(money_idxs) < 2:
        return None

    desc_idx = lower_texts.index("transaction")
    interest_idx = lower_texts.index("interest") if "interest" in lower_texts else None
    closing_idx = lower_texts.index("closing")
    if interest_idx is None:
        return None

    if not (desc_idx < money_idxs[0] < money_idxs[1] < interest_idx < closing_idx):
        return None

    def _span_x1(start_idx: int, next_idx: int) -> float:
        return float(max(w["x1"] for w in line_words[start_idx:next_idx]))

    desc_x0 = line_words[desc_idx]["x0"]
    in_x0 = line_words[money_idxs[0]]["x0"]
    in_x1 = _span_x1(money_idxs[0], money_idxs[1])
    out_x0 = line_words[money_idxs[1]]["x0"]
    out_x1 = _span_x1(money_idxs[1], interest_idx)
    int_x0 = line_words[interest_idx]["x0"]
    int_x1 = _span_x1(interest_idx, closing_idx)
    bal_x0 = line_words[closing_idx]["x0"]

    return {
        "desc_start": desc_x0 - 4.0,
        "num_start": in_x0 - 6.0,
        "in_out_split": (in_x1 + out_x0) / 2.0,
        "out_int_split": (out_x1 + int_x0) / 2.0,
        "int_bal_split": (int_x1 + bal_x0) / 2.0,
    }


def _bucket_line_words(
    line_words: list[dict[str, Any]], bounds: dict[str, float]
) -> dict[str, list[dict[str, Any]]]:
    buckets: dict[str, list[dict[str, Any]]] = {
        "date": [],
        "desc": [],
        "money_in": [],
        "money_out": [],
        "interest": [],
        "balance": [],
    }
    for w in line_words:
        x0 = w["x0"]
        cx = (x0 + w["x1"]) / 2.0
        if x0 < bounds["desc_start"]:
            buckets["date"].append(w)
        elif x0 < bounds["num_start"]:
            buckets["desc"].append(w)
        elif cx < bounds["in_out_split"]:
            buckets["money_in"].append(w)
        elif cx < bounds["out_int_split"]:
            buckets["money_out"].append(w)
        elif cx < bounds["int_bal_split"]:
            buckets["interest"].append(w)
        else:
            buckets["balance"].append(w)
    return buckets


def _parse_col_amount(words: list[dict[str, Any]]) -> tuple[Decimal | None, list[str]]:
    if not words:
        return None, []
    rm_val: Decimal | None = None
    extra_tokens: list[str] = []
    for w in words:
        token = w["text"].strip()
        if rm_val is None and _AMOUNT_RE.match(token):
            rm_val = normalize_decimal(token)
        else:
            extra_tokens.append(token)
    return rm_val, extra_tokens


def _split_desc_words_by_color(desc_words: list[dict[str, Any]]) -> tuple[str, str]:
    payee_part = " ".join(
        w["text"] for w in desc_words if not _is_memo_color(w.get("non_stroking_color"))
    ).strip()
    memo_part = " ".join(
        w["text"] for w in desc_words if _is_memo_color(w.get("non_stroking_color"))
    ).strip()
    return payee_part, memo_part


def _resolve_row_amount(
    in_amt: Decimal | None,
    out_amt: Decimal | None,
    int_amt: Decimal | None,
    label: str,
    iso_date: str,
) -> tuple[str | None, Decimal | None]:
    populated: list[tuple[str, Decimal]] = []
    if in_amt is not None:
        populated.append(("IN", abs(in_amt)))
    if out_amt is not None:
        populated.append(("OUT", -abs(out_amt)))
    if int_amt is not None:
        populated.append(("INTEREST", abs(int_amt)))

    if len(populated) == 1:
        return populated[0]
    if len(populated) > 1:
        detail = f"in={in_amt}, out={out_amt}, interest={int_amt}"
        raise ValueError(
            f"{label} row on {iso_date} has multiple amount columns populated{pii_detail(detail)}"
        )
    return None, None


def _normalize_gxbank_date(
    day_str: str,
    month_str: str,
    year_str: str | None,
    stmt_year: int | None,
    stmt_month: int | None,
) -> str:
    month = _MONTH_MAP.get(month_str.lower())
    if month is None:
        raise ValueError(f"Unrecognized GXBank month name '{month_str}'.")
    day = int(day_str)
    raw_label = f"{day_str} {month_str}"
    year = (
        int(year_str)
        if year_str is not None
        else infer_statement_year(month, stmt_year, stmt_month, raw_label)
    )
    return format_iso_date(year, month, day, f"{raw_label} {year}".strip())


def _parse_summary_bar(prev_line_text: str) -> dict[str, Decimal] | None:
    matches = _RM_SUMMARY_RE.findall(prev_line_text)
    if len(matches) != 4:
        return None
    vals: list[Decimal] = []
    for neg_prefix, num_str in matches:
        val = normalize_decimal(num_str)
        if neg_prefix == "-" and val > ZERO:
            val = -val
        vals.append(val)
    return {
        "IN": abs(vals[0]),
        "OUT": abs(vals[1]),
        "INTEREST": abs(vals[2]),
        "CLOSING": vals[3],
    }


def parse_gxbank(pdf: Any, label: str = "GXBank") -> list[dict[str, str]]:
    """Parse a GXBank PDF statement using color-aware columns and 4-way Decimal checksums."""
    logger.info("Parsing %s via color-aware column extraction + Decimal checksums", label)

    transactions: list[dict[str, Any]] = []
    current_tx: dict[str, Any] | None = None
    in_opening_row = False

    stmt_year: int | None = None
    stmt_month: int | None = None
    opening_balance: Decimal | None = None
    summary_card: dict[str, Decimal] | None = None
    footer_totals: dict[str, Decimal] | None = None
    statement_ended = False
    saw_tx_zone = False
    saw_no_tx_notice = False

    for page_idx, page in enumerate(pdf.pages):
        if statement_ended:
            break

        words = page.extract_words(extra_attrs=["non_stroking_color"]) or []
        lines = _group_words_into_lines(words)

        bounds: dict[str, float] | None = None
        prev_line_text = ""

        for line in lines:
            line_words = line["words"]
            full_text = " ".join(w["text"] for w in line_words).strip()
            if not full_text:
                continue
            compact = full_text.upper().replace(" ", "")

            if any(m in compact for m in _NO_TX_TRIGGERS):
                saw_no_tx_notice = True

            if bounds is None:
                if page_idx == 0:
                    if stmt_year is None:
                        sm_match = _STMT_MONTH_RE.match(full_text)
                        if sm_match and sm_match.group(1).lower() in _MONTH_MAP:
                            stmt_month = _MONTH_MAP[sm_match.group(1).lower()]
                            stmt_year = int(sm_match.group(2))
                    if (
                        summary_card is None
                        and "MONEYIN" in compact
                        and "MONEYOUT" in compact
                        and "INTERESTEARNED" in compact
                        and "CLOSINGBALANCE" in compact
                    ):
                        summary_card = _parse_summary_bar(prev_line_text)

                detected = _detect_column_bounds(line_words)
                if detected is not None:
                    bounds = detected
                    saw_tx_zone = True
                prev_line_text = full_text
                continue

            # Statement-end boilerplate (Note/Perhatian)
            if any(t in compact for t in _STATEMENT_END_TRIGGERS):
                if current_tx:
                    transactions.append(current_tx)
                    current_tx = None
                statement_ended = True
                break

            # Per-page footer (GX Bank Berhad / Page 1-2)
            if _PAGE_FOOTER_RE.match(full_text) or compact.startswith("GXBANKBERHAD"):
                break

            # Skip repeated Malay sub-header row
            if "TARIKH" in compact and ("BAKI" in compact or "BUTIRURUSNIAGA" in compact):
                continue

            buckets = _bucket_line_words(line_words, bounds)
            date_text = " ".join(w["text"] for w in buckets["date"]).strip()
            desc_words = buckets["desc"]
            desc_text = " ".join(w["text"] for w in desc_words).strip()
            desc_compact = desc_text.upper().replace(" ", "")

            in_amt, in_extra = _parse_col_amount(buckets["money_in"])
            out_amt, out_extra = _parse_col_amount(buckets["money_out"])
            int_amt, int_extra = _parse_col_amount(buckets["interest"])
            bal_amt, _ = _parse_col_amount(buckets["balance"])

            # Totals row at the end of the table (no date, no description, numeric summary)
            if (
                not date_text
                and not desc_words
                and bal_amt is not None
                and sum(v is not None for v in (in_amt, out_amt, int_amt)) >= 1
            ):
                if current_tx:
                    transactions.append(current_tx)
                    current_tx = None
                footer_totals = {
                    "IN": abs(in_amt) if in_amt is not None else ZERO,
                    "OUT": abs(out_amt) if out_amt is not None else ZERO,
                    "INTEREST": abs(int_amt) if int_amt is not None else ZERO,
                    "CLOSING": bal_amt,
                }
                statement_ended = True
                break

            # Opening balance row
            if "OPENINGBALANCE" in desc_compact or "BAKIPEMBUKAAN" in desc_compact:
                if bal_amt is not None:
                    opening_balance = bal_amt
                dm = _ROW_DATE_RE.match(date_text)
                if dm and dm.group(3) and stmt_year is None:
                    stmt_year = int(dm.group(3))
                    stmt_month = _MONTH_MAP.get(dm.group(2).lower())
                in_opening_row = True
                continue

            # New transaction row (date in Date column)
            date_match = _ROW_DATE_RE.match(date_text)
            if date_match:
                if current_tx:
                    transactions.append(current_tx)
                in_opening_row = False

                iso_date = _normalize_gxbank_date(
                    date_match.group(1),
                    date_match.group(2),
                    date_match.group(3),
                    stmt_year,
                    stmt_month,
                )

                tx_kind, tx_amount = _resolve_row_amount(in_amt, out_amt, int_amt, label, iso_date)
                payee_part, memo_part = _split_desc_words_by_color(desc_words)

                payee_lines = [payee_part] if payee_part else []
                memo_lines = [memo_part] if memo_part else []
                extra_fx = in_extra + out_extra + int_extra
                if extra_fx:
                    memo_lines.append(" ".join(extra_fx))

                current_tx = {
                    "Date": iso_date,
                    "payee_lines": payee_lines,
                    "memo_lines": memo_lines,
                    "kind": tx_kind,
                    "amount": tx_amount,
                    "balance": bal_amt,
                }
                continue

            # Ignore timestamp line belonging to Opening balance
            if in_opening_row and not desc_words and (not date_text or _TIME_RE.match(date_text)):
                continue

            # Continuation line belonging to the current transaction
            if current_tx:
                if current_tx["amount"] is None:
                    tx_kind, tx_amount = _resolve_row_amount(
                        in_amt, out_amt, int_amt, label, current_tx["Date"]
                    )
                    if tx_amount is not None:
                        current_tx["kind"] = tx_kind
                        current_tx["amount"] = tx_amount
                if current_tx["balance"] is None and bal_amt is not None:
                    current_tx["balance"] = bal_amt

                payee_part, memo_part = _split_desc_words_by_color(desc_words)
                if payee_part:
                    current_tx["payee_lines"].append(payee_part)
                if memo_part:
                    current_tx["memo_lines"].append(memo_part)

                extra_fx = in_extra + out_extra + int_extra
                if extra_fx:
                    current_tx["memo_lines"].append(" ".join(extra_fx))

    if current_tx:
        transactions.append(current_tx)

    reference_totals = footer_totals or summary_card

    # 1. Empty statement verification
    if not transactions:
        closing_ref = reference_totals["CLOSING"] if reference_totals else None
        zero_activity = (
            reference_totals is not None
            and reference_totals["IN"] == ZERO
            and reference_totals["OUT"] == ZERO
            and reference_totals["INTEREST"] == ZERO
        )
        if saw_no_tx_notice:
            if (
                opening_balance is not None
                and closing_ref is not None
                and opening_balance != closing_ref
            ):
                detail = f"opening={opening_balance:.2f}, closing={closing_ref:.2f}"
                raise ValueError(f"{label} empty-statement balance mismatch{pii_detail(detail)}")
            logger.info("Verified empty %s statement (0 transactions)", label)
            return []
        if (
            saw_tx_zone
            and opening_balance is not None
            and closing_ref is not None
            and opening_balance == closing_ref
            and zero_activity
        ):
            logger.info("Verified empty %s statement (0 transactions)", label)
            return []
        detail = f"open={opening_balance}, totals={reference_totals}"
        raise ValueError(
            f"Extracted 0 transactions from {label} and could not confirm an empty statement "
            f"(saw_zone={saw_tx_zone}, has_open={opening_balance is not None})"
            f"{pii_detail(detail)}"
        )

    if opening_balance is None:
        raise ValueError(
            f"Could not detect {label} Opening balance for running-balance verification."
        )

    # 2. Row-by-row running balance verification
    prev_balance = opening_balance
    for idx, tx in enumerate(transactions, start=1):
        if tx["amount"] is None or tx["balance"] is None:
            raise ValueError(
                f"Missing amount or balance for {label} transaction at row {idx} ({tx['Date']})"
            )
        expected = prev_balance + tx["amount"]
        if expected != tx["balance"]:
            detail = (
                f"prev={prev_balance:.2f}, amt={tx['amount']:.2f}, "
                f"expected={expected:.2f}, printed={tx['balance']:.2f}"
            )
            raise ValueError(
                f"{label} running balance mismatch at row {idx} ({tx['Date']}){pii_detail(detail)}"
            )
        prev_balance = tx["balance"]

    # 3. Statement-level totals verification (table footer and/or page 1 summary card)
    if reference_totals is None:
        raise ValueError(
            f"{label} checksum verification failed: "
            "could not detect summary totals or closing balance."
        )

    computed_in = sum((tx["amount"] for tx in transactions if tx["kind"] == "IN"), ZERO)
    computed_out = sum((-tx["amount"] for tx in transactions if tx["kind"] == "OUT"), ZERO)
    computed_int = sum((tx["amount"] for tx in transactions if tx["kind"] == "INTEREST"), ZERO)

    for source_name, totals in (
        ("footer totals", footer_totals),
        ("summary card", summary_card),
    ):
        if totals is None:
            continue
        if prev_balance != totals["CLOSING"]:
            detail = f"computed={prev_balance:.2f}, printed={totals['CLOSING']:.2f}"
            raise ValueError(
                f"{label} closing balance mismatch against {source_name}{pii_detail(detail)}"
            )
        if computed_in != totals["IN"]:
            detail = f"computed={computed_in:.2f}, printed={totals['IN']:.2f}"
            raise ValueError(
                f"{label} Money in checksum failed against {source_name}{pii_detail(detail)}"
            )
        if computed_out != totals["OUT"]:
            detail = f"computed={computed_out:.2f}, printed={totals['OUT']:.2f}"
            raise ValueError(
                f"{label} Money out checksum failed against {source_name}{pii_detail(detail)}"
            )
        if computed_int != totals["INTEREST"]:
            detail = f"computed={computed_int:.2f}, printed={totals['INTEREST']:.2f}"
            raise ValueError(
                f"{label} Interest earned checksum failed against {source_name}{pii_detail(detail)}"
            )

    logger.debug(
        "%s checksums passed (%d transaction(s) across %d page(s))",
        label,
        len(transactions),
        len(pdf.pages),
    )

    final_data: list[dict[str, str]] = []
    for tx in transactions:
        payee = _join_wrapped_lines(tx["payee_lines"])
        memo = _join_wrapped_lines(tx["memo_lines"])
        if not payee and memo:
            payee, memo = memo, ""

        final_data.append(build_csv_row(tx["Date"], payee, memo, tx["amount"]))

    return final_data
