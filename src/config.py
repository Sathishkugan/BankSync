import logging
import os
import stat
import tomllib
from pathlib import Path

from parsers import BANK_REGISTRY

logger = logging.getLogger("banksync.config")

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.toml"
DEFAULT_KEYRING_SERVICE = "banksync"


def _build_default_prefix_map():
    prefixes = {}
    for bank_key, meta in BANK_REGISTRY.items():
        for prefix in meta.get("default_prefixes", ()):
            prefixes[prefix.lower()] = bank_key
    return prefixes


def load_config(config_path=None):
    prefixes = _build_default_prefix_map()
    keyring_service = DEFAULT_KEYRING_SERVICE

    explicit = config_path is not None
    path = Path(config_path) if explicit else DEFAULT_CONFIG_PATH

    if not path.exists():
        if explicit:
            raise FileNotFoundError(f"Config file not found: {path.name}")
        logger.debug("No config.toml found; using built-in universal defaults only")
        return {"prefixes": prefixes, "keyring_service": keyring_service}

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
        raise ValueError(f"[routing] in {path.name} must be a table.")

    user_prefixes = routing.get("prefixes", {})
    if not isinstance(user_prefixes, dict):
        raise ValueError(f"[routing.prefixes] in {path.name} must be a table.")

    for raw_prefix, raw_bank in user_prefixes.items():
        prefix = str(raw_prefix).strip().lower()
        bank_key = str(raw_bank).strip().lower()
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
        raise ValueError(f"[keyring] in {path.name} must be a table.")
    if "service" in keyring_cfg:
        service = str(keyring_cfg["service"]).strip()
        if not service:
            raise ValueError(f"[keyring].service in {path.name} cannot be empty.")
        keyring_service = service

    return {"prefixes": prefixes, "keyring_service": keyring_service}


def resolve_bank_type(filename, prefix_map, bank_override=None):
    if bank_override:
        if bank_override not in BANK_REGISTRY:
            raise ValueError(f"No parser registered for bank: {bank_override}")
        return bank_override

    lower_name = filename.lower()
    # Longest-prefix-first so multi-digit prefixes take priority over single-char rules
    for prefix, bank_key in sorted(prefix_map.items(), key=lambda kv: len(kv[0]), reverse=True):
        if lower_name.startswith(prefix):
            return bank_key

    return None