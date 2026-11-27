import logging
import re
import sys
from pathlib import Path

LOGGER_ROOT = "banksync"

_STATE = {"debug_pii": False}
_ACCOUNT_HYPHEN_RE = re.compile(r"(?<!\d)\d{6}-\d{6}(?!\d)")
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{9,}(?!\d)")


def _mask_digits(match):
    val = match.group(0)
    return f"{val[0]}***{val[-4:]}"


def configure_logging(verbose=False, debug_pii=False):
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


def is_debug_pii():
    return _STATE["debug_pii"]


def pii_detail(detail):
    if _STATE["debug_pii"]:
        return f" [{detail}]"
    return " (re-run with --debug-pii to inspect)"


def safe_filename(path_or_name):
    name = Path(path_or_name).name
    if _STATE["debug_pii"]:
        return name
    masked = _ACCOUNT_HYPHEN_RE.sub(_mask_digits, name)
    return _LONG_DIGITS_RE.sub(_mask_digits, masked)
