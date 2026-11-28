"""TOML configuration loading and longest-prefix bank routing."""

import logging
import os
import stat
import tomllib
from pathlib import Path
from typing import TypedDict

from parsers import BANK_REGISTRY

logger = logging.getLogger("banksync.config")

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.toml"
DEFAULT_KEYRING_SERVICE = "banksync"


class BankSyncConfig(TypedDict):
    """Normalized configuration returned by load_config()."""

    prefixes: dict[str, str]
    keyring_service: str


def _build_default_prefix_map() -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for bank_key, meta in BANK_REGISTRY.items():
        for prefix in meta.get("default_prefixes", ()):
            prefixes[prefix.lower()] = bank_key
    return prefixes


def load_config(config_path: str | Path | None = None) -> BankSyncConfig:
    """Load routing prefixes and keyring settings from TOML or built-in defaults."""
    prefixes = _build_default_prefix_map()
    keyring_service = DEFAULT_KEYRING_SERVICE

    if config_path is not None:
        explicit = True
        path = Path(config_path)
    else:
        explicit = False
        path = DEFAULT_CONFIG_PATH

    if not path.exists():
        if explicit:
            raise FileNotFoundError(f"Config file not found: {path.name}")
        logger.debug("No config.toml found; using built-in universal defaults only")
        return {"prefixes": prefixes, "keyring_service": keyring_service}

    if not path.is_file():
        raise ValueError(f"Config path is not a regular file: {path.name}")

    if os.name == "posix" and (stat.S_IMODE(path.stat().st_mode) & 0o077):
        logger.warning(
            "Config file '%s' has permissions broader than 0600; run 'chmod 600 %s'.",
            path.name,
            path.name,
        )

    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"Invalid TOML syntax in {path.name}: {e}") from e

    routing = data.get("routing", {})
    if not isinstance(routing, dict):
        raise TypeError(f"[routing] in {path.name} must be a table.")

    user_prefixes = routing.get("prefixes", {})
    if not isinstance(user_prefixes, dict):
        raise TypeError(f"[routing.prefixes] in {path.name} must be a table.")

    for raw_prefix, raw_bank in user_prefixes.items():
        if not isinstance(raw_bank, str):
            raise TypeError(
                f"Bank value for prefix '{raw_prefix}' in {path.name} [routing.prefixes] "
                "must be a string."
            )
        prefix = str(raw_prefix).strip().lower()
        bank_key = raw_bank.strip().lower()
        if not prefix:
            raise ValueError(f"Empty routing prefix in {path.name}.")
        if bank_key not in BANK_REGISTRY:
            raise ValueError(
                f"Unknown bank '{bank_key}' in {path.name} [routing.prefixes]. "
                f"Valid banks: {sorted(BANK_REGISTRY.keys())}"
            )
        prefixes[prefix] = bank_key

    keyring_cfg = data.get("keyring", {})
    if not isinstance(keyring_cfg, dict):
        raise TypeError(f"[keyring] in {path.name} must be a table.")
    if "service" in keyring_cfg:
        raw_service = keyring_cfg["service"]
        if not isinstance(raw_service, str):
            raise TypeError(f"[keyring].service in {path.name} must be a string.")
        service = raw_service.strip()
        if not service:
            raise ValueError(f"[keyring].service in {path.name} cannot be empty.")
        keyring_service = service

    return {"prefixes": prefixes, "keyring_service": keyring_service}


def resolve_bank_type(
    filename: str,
    prefix_map: dict[str, str],
    bank_override: str | None = None,
) -> str | None:
    """Resolve a bank registry key via explicit override or longest-prefix match."""
    if bank_override is not None:
        normalized = bank_override.strip().lower()
        if normalized not in BANK_REGISTRY:
            raise ValueError(f"No parser registered for bank: {bank_override}")
        return normalized

    lower_name = Path(filename).name.lower()
    # Longest-prefix-first so multi-digit prefixes take priority over single-char rules
    for prefix, bank_key in sorted(prefix_map.items(), key=lambda kv: (-len(kv[0]), kv[0])):
        if lower_name.startswith(prefix):
            return bank_key

    return None
