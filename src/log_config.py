"""PII-safe logging configuration and filename/path redaction helpers."""

import logging
import re
import sys
from pathlib import Path

LOGGER_ROOT = "banksync"

_STATE = {"debug_pii": False}
_ACCOUNT_HYPHEN_RE = re.compile(
    r"(?<!\d)(?:\d{6}-\d{6}|\d{4}-\d{4}-\d{4}|\d{3}-\d{6}-\d|\d{2}-\d{7}-\d)(?!\d)"
)
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{9,}(?!\d)")


def _mask_digits(match: re.Match[str]) -> str:
    digits = "".join(c for c in match.group(0) if c.isdigit())
    return f"{digits[0]}***{digits[-4:]}"


def configure_logging(verbose: bool = False, debug_pii: bool = False) -> logging.Logger:
    """Configure root BankSync logger with PII-safe defaults."""
    _STATE["debug_pii"] = bool(debug_pii)

    # Suppress harmless pdfminer font-metadata warnings (e.g. missing FontBBox)
    logging.getLogger("pdfminer").setLevel(logging.ERROR)

    logger = logging.getLogger(LOGGER_ROOT)
    logger.setLevel(logging.DEBUG if (verbose or _STATE["debug_pii"]) else logging.INFO)
    logger.propagate = False

    if logger.handlers:
        logger.handlers.clear()

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
    logger.addHandler(handler)

    if _STATE["debug_pii"]:
        logger.warning(
            "PII DEBUG MODE ENABLED: Sensitive financial details may be printed to stderr. "
            "Never enable in systemd or share unredacted output."
        )

    return logger


def is_debug_pii() -> bool:
    """Return True when unredacted PII diagnostics are explicitly enabled."""
    return _STATE["debug_pii"]


def pii_detail(detail: str) -> str:
    """Format diagnostic detail only when --debug-pii is active."""
    if _STATE["debug_pii"]:
        return f" [{detail}]"
    return " (re-run with --debug-pii to inspect)"


def safe_filename(path_or_name: str | Path) -> str:
    """Return basename with account-like digit sequences masked unless --debug-pii is enabled."""
    name = Path(path_or_name).name
    if _STATE["debug_pii"]:
        return name
    masked = _ACCOUNT_HYPHEN_RE.sub(_mask_digits, name)
    return _LONG_DIGITS_RE.sub(_mask_digits, masked)


def safe_display_path(path_or_str: str | Path) -> str:
    """Collapse $HOME to '~' and mask account digits unless --debug-pii is enabled."""
    path = Path(path_or_str)
    if _STATE["debug_pii"]:
        return str(path)
    try:
        rel = path.relative_to(Path.home())
        rendered = "~" if str(rel) == "." else f"~/{rel}"
    except ValueError:
        rendered = str(path)
    masked = _ACCOUNT_HYPHEN_RE.sub(_mask_digits, rendered)
    return _LONG_DIGITS_RE.sub(_mask_digits, masked)
