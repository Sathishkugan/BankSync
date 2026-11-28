"""Bank parser registry mapping configured bank keys to parser callables."""

from collections.abc import Callable
from typing import TypedDict

from .cimb import parse_cimb
from .gxbank import parse_gxbank
from .maybank import parse_maybank_family


class BankEntry(TypedDict):
    """Metadata and parser entry for a supported bank."""

    label: str
    parser: Callable[..., list[dict[str, str]]]
    default_prefixes: tuple[str, ...]


BANK_REGISTRY: dict[str, BankEntry] = {
    "maybank": {
        "label": "Maybank Main",
        "parser": parse_maybank_family,
        "default_prefixes": (),
    },
    "mae": {
        "label": "MAE",
        "parser": parse_maybank_family,
        "default_prefixes": (),
    },
    "cimb": {
        "label": "CIMB",
        "parser": parse_cimb,
        "default_prefixes": ("e",),
    },
    "gxbank": {
        "label": "GXBank",
        "parser": parse_gxbank,
        "default_prefixes": (),
    },
}

__all__ = ["BANK_REGISTRY", "BankEntry"]
