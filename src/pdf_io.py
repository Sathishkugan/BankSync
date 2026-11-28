"""Shared PDF decryption and validation helpers backed by the OS keyring."""

import logging
from pathlib import Path
from typing import Any

import keyring
import pdfplumber
from keyring.errors import KeyringError
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

from log_config import pii_detail, safe_filename

logger = logging.getLogger("banksync.pdf")


def _unwrap_pdfminer_error(exc: Exception) -> Exception:
    if isinstance(exc, PdfminerException) and exc.args and isinstance(exc.args[0], Exception):
        return exc.args[0]
    return exc


def _is_password_error(exc: Exception) -> bool:
    inner = _unwrap_pdfminer_error(exc)
    return isinstance(inner, PDFPasswordIncorrect)


def _describe_pdf_open_error(inner: Exception, display_name: str) -> str:
    if isinstance(inner, PDFEncryptionError):
        return f"{display_name} uses an unsupported PDF encryption scheme ({type(inner).__name__})"
    return f"{display_name} is not a valid or readable PDF ({type(inner).__name__})"


def open_pdf(
    path: str | Path,
    bank_type: str,
    keyring_service: str,
    *,
    mask_name: bool = True,
) -> Any:
    """Open a bank statement PDF, querying the OS keyring only when encrypted."""
    pdf_path = Path(path)
    display_name = safe_filename(pdf_path) if mask_name else pdf_path.name

    try:
        return pdfplumber.open(pdf_path)
    except (PDFPasswordIncorrect, PdfminerException) as exc:
        if not _is_password_error(exc):
            inner = _unwrap_pdfminer_error(exc)
            raise ValueError(_describe_pdf_open_error(inner, display_name)) from None
        logger.debug(
            "PDF %s appears encrypted; querying keyring for '%s'",
            display_name,
            bank_type,
        )

    try:
        pwd = keyring.get_password(keyring_service, bank_type)
    except KeyringError as exc:
        raise ValueError(
            f"OS keyring unavailable while unlocking {display_name} "
            f"for '{bank_type}'{pii_detail(type(exc).__name__)}"
        ) from None

    if not pwd:
        raise ValueError(
            f"{display_name} is encrypted, but no keyring password found for '{bank_type}'. "
            f"Run: keyring set {keyring_service} {bank_type}"
        )

    try:
        return pdfplumber.open(pdf_path, password=pwd)
    except (PDFPasswordIncorrect, PdfminerException) as exc:
        if _is_password_error(exc):
            raise ValueError(
                f"Incorrect keyring password for '{bank_type}' on {display_name}"
            ) from None
        inner = _unwrap_pdfminer_error(exc)
        raise ValueError(
            f"{display_name} could not be parsed after unlocking ({type(inner).__name__})"
        ) from None
