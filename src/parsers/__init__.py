from .cimb import parse_cimb
from .gxbank import parse_gxbank
from .maybank import parse_maybank_family
from .tng import parse_tng

BANK_REGISTRY = {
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
    "tng": {
        "label": "Touch 'n Go",
        "parser": parse_tng,
        "default_prefixes": ("t",),
    },
}

__all__ = ["BANK_REGISTRY"]