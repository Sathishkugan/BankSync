"""Shared Decimal, date-validation, and row-building utilities for bank parsers."""

from datetime import date
from decimal import Decimal

ZERO = Decimal("0.00")


def normalize_decimal(raw_str: str) -> Decimal:
    """Parse a comma-formatted decimal string and normalize negative zero to 0.00."""
    val = Decimal(raw_str.strip().replace(",", ""))
    return ZERO if val == ZERO else val


def format_iso_date(year: int, month: int, day: int, raw_label: str = "") -> str:
    """Validate calendar components and format as YYYY-MM-DD."""
    try:
        return date(year, month, day).isoformat()
    except ValueError as exc:
        detail = f" '{raw_label}'" if raw_label else ""
        raise ValueError(
            f"Invalid calendar date{detail}: {year:04d}-{month:02d}-{day:02d}"
        ) from exc


def infer_statement_year(
    month: int,
    stmt_year: int | None,
    stmt_month: int | None,
    raw_label: str,
) -> int:
    """Infer transaction year from statement header month/year, handling Dec->Jan rollover."""
    if stmt_year is None:
        raise ValueError(
            f"Found partial date '{raw_label}' but could not detect "
            "Statement Date year from page 1."
        )
    if stmt_month is not None and month > stmt_month:
        return stmt_year - 1
    return stmt_year


def build_csv_row(iso_date: str, payee: str, memo: str, amount: Decimal) -> dict[str, str]:
    """Construct a normalized KMyMoney CSV row dictionary."""
    return {
        "Date": iso_date,
        "Payee": payee,
        "Memo": memo,
        "Amount": f"{amount:.2f}",
    }
