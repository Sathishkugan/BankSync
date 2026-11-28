"""TOML configuration loading, XDG path isolation, and longest-prefix bank routing."""

import argparse
import logging
import os
import stat
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypedDict

from log_config import configure_logging, safe_display_path
from parsers import BANK_REGISTRY

logger = logging.getLogger("banksync.config")

REPO_ROOT = Path(__file__).resolve().parent.parent
LEGACY_CONFIG_PATH = REPO_ROOT / "config.toml"
DEFAULT_KEYRING_SERVICE = "banksync"

_ALLOWED_TOP_KEYS = frozenset({"keyring", "paths", "routing"})
_ALLOWED_KEYRING_KEYS = frozenset({"service"})
_ALLOWED_ROUTING_KEYS = frozenset({"prefixes"})
_ALLOWED_PATH_KEYS = frozenset({"watch_dir", "output_dir", "archive_dir", "test_dir"})


class PathsConfig(TypedDict):
    """Filesystem directories for automated watching, output, archiving, and test fixtures."""

    watch_dir: Path
    output_dir: Path
    archive_dir: Path
    test_dir: Path


class BankSyncConfig(TypedDict):
    """Normalized configuration returned by load_config()."""

    config_path: Path | None
    prefixes: dict[str, str]
    keyring_service: str
    paths: PathsConfig


def _xdg_config_home() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config"


def _xdg_data_home() -> Path:
    raw = os.environ.get("XDG_DATA_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local" / "share"


def default_config_path() -> Path:
    """Return the primary XDG user config path outside the repository workspace."""
    return _xdg_config_home() / "banksync" / "config.toml"


def default_data_paths() -> PathsConfig:
    """Return default XDG data directories outside the repository workspace."""
    data_root = _xdg_data_home() / "banksync"
    return {
        "watch_dir": data_root / "input",
        "output_dir": data_root / "output",
        "archive_dir": data_root / "archive",
        "test_dir": data_root / "test_files",
    }


def _is_inside_repo(path: Path) -> bool:
    return path.resolve().is_relative_to(REPO_ROOT.resolve())


def _normalize_user_path(raw: object, setting_name: str) -> Path:
    if not isinstance(raw, str):
        raise TypeError(f"{setting_name} must be a string path.")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{setting_name} cannot be empty.")
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"{setting_name} contains invalid control characters.")
    return Path(cleaned).expanduser()


def _check_posix_owner_and_mode(path: Path, expected_mode: int, label: str) -> None:
    if os.name != "posix":
        return
    st = path.stat()
    if st.st_uid != os.geteuid():
        raise ValueError(f"{label} '{path.name}' is not owned by the current user.")
    if stat.S_IMODE(st.st_mode) & 0o077:
        mode_str = f"{expected_mode:04o}"
        chmod_arg = f"{expected_mode:o}"
        logger.warning(
            "%s '%s' has permissions broader than %s; run 'chmod %s' on it.",
            label,
            safe_display_path(path),
            mode_str,
            chmod_arg,
        )


def _resolve_config_location(
    config_path: str | Path | None = None,
) -> tuple[Path | None, str]:
    if config_path is not None:
        return _normalize_user_path(str(config_path), "--config"), "cli"

    env_cfg = os.environ.get("BANKSYNC_CONFIG")
    if env_cfg is not None and env_cfg.strip():
        return _normalize_user_path(env_cfg, "BANKSYNC_CONFIG"), "env"

    xdg_cfg = default_config_path()
    if xdg_cfg.exists() or xdg_cfg.is_symlink():
        return xdg_cfg, "xdg"

    if LEGACY_CONFIG_PATH.exists() or LEGACY_CONFIG_PATH.is_symlink():
        return LEGACY_CONFIG_PATH, "legacy"

    return None, "defaults"


def _build_default_prefix_map() -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for bank_key, meta in BANK_REGISTRY.items():
        for prefix in meta.get("default_prefixes", ()):
            prefixes[prefix.lower()] = bank_key
    return prefixes


def _validate_unknown_keys(
    table: Mapping[Any, object], allowed: frozenset[str], context: str
) -> None:
    unknown = sorted(str(k) for k in set(table.keys()) - allowed)
    if unknown:
        raise ValueError(f"Unknown key(s) in {context}: {', '.join(unknown)}")


def load_config(config_path: str | Path | None = None) -> BankSyncConfig:
    """Load routing prefixes, keyring settings, and data paths with XDG workspace isolation."""
    prefixes = _build_default_prefix_map()
    keyring_service = DEFAULT_KEYRING_SERVICE
    defaults = default_data_paths()
    resolved_paths: dict[str, Path] = {
        "watch_dir": defaults["watch_dir"],
        "output_dir": defaults["output_dir"],
        "archive_dir": defaults["archive_dir"],
        "test_dir": defaults["test_dir"],
    }

    path, source_kind = _resolve_config_location(config_path)

    if path is None:
        logger.debug("No config.toml found; using built-in defaults and XDG data paths")
    else:
        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {safe_display_path(path)}")

        if not path.is_file():
            raise ValueError(f"Config path is not a regular file: {safe_display_path(path)}")

        if path.parent.name == "banksync":
            _check_posix_owner_and_mode(path.parent, 0o700, "Config directory")
        _check_posix_owner_and_mode(path, 0o600, "Config file")

        if source_kind == "legacy":
            logger.warning(
                "Using repo-local config.toml; for stronger isolation from workspace tools, "
                "move it to %s.",
                safe_display_path(default_config_path()),
            )

        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"Invalid TOML syntax in {path.name}: {e}") from e

        _validate_unknown_keys(data, _ALLOWED_TOP_KEYS, path.name)

        routing = data.get("routing", {})
        if not isinstance(routing, dict):
            raise TypeError(f"[routing] in {path.name} must be a table.")
        _validate_unknown_keys(routing, _ALLOWED_ROUTING_KEYS, f"{path.name} [routing]")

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
        _validate_unknown_keys(keyring_cfg, _ALLOWED_KEYRING_KEYS, f"{path.name} [keyring]")
        if "service" in keyring_cfg:
            raw_service = keyring_cfg["service"]
            if not isinstance(raw_service, str):
                raise TypeError(f"[keyring].service in {path.name} must be a string.")
            service = raw_service.strip()
            if not service:
                raise ValueError(f"[keyring].service in {path.name} cannot be empty.")
            keyring_service = service

        paths_cfg = data.get("paths", {})
        if not isinstance(paths_cfg, dict):
            raise TypeError(f"[paths] in {path.name} must be a table.")
        _validate_unknown_keys(paths_cfg, _ALLOWED_PATH_KEYS, f"{path.name} [paths]")
        for key in ("watch_dir", "output_dir", "archive_dir", "test_dir"):
            if key in paths_cfg:
                resolved_paths[key] = _normalize_user_path(
                    paths_cfg[key], f"{path.name} [paths].{key}"
                )

    env_overrides: tuple[tuple[str, str], ...] = (
        ("watch_dir", "BANKSYNC_WATCH_DIR"),
        ("output_dir", "BANKSYNC_OUTPUT_DIR"),
        ("archive_dir", "BANKSYNC_ARCHIVE_DIR"),
        ("test_dir", "BANKSYNC_TEST_DIR"),
    )
    for key, env_var in env_overrides:
        raw_env = os.environ.get(env_var)
        if raw_env is not None and raw_env.strip():
            resolved_paths[key] = _normalize_user_path(raw_env, env_var)

    for key in ("watch_dir", "output_dir", "archive_dir"):
        if _is_inside_repo(resolved_paths[key]):
            logger.warning(
                "Configured %s (%s) is inside the repository workspace; "
                "store statements outside the repo for strict workspace isolation.",
                key,
                safe_display_path(resolved_paths[key]),
            )

    paths: PathsConfig = {
        "watch_dir": resolved_paths["watch_dir"],
        "output_dir": resolved_paths["output_dir"],
        "archive_dir": resolved_paths["archive_dir"],
        "test_dir": resolved_paths["test_dir"],
    }

    return {
        "config_path": path,
        "prefixes": prefixes,
        "keyring_service": keyring_service,
        "paths": paths,
    }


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


def main(argv: Sequence[str] | None = None) -> int:
    """CLI helper for printing null-delimited runtime paths to shell wrappers."""
    parser = argparse.ArgumentParser(description="BankSync configuration & path resolver")
    parser.add_argument("--config", help="Optional path to custom TOML config file")
    parser.add_argument(
        "--watcher-paths",
        action="store_true",
        help="Emit null-delimited config, watch, output, and archive paths for watcher.sh",
    )
    args = parser.parse_args(argv)
    configure_logging(verbose=False, debug_pii=False)

    if not args.watcher_paths:
        parser.print_help(sys.stderr)
        return 2

    try:
        cfg = load_config(args.config)
    except (ValueError, TypeError, FileNotFoundError) as exc:
        logger.error("%s", exc)
        return 1

    fields = [
        str(cfg["config_path"]) if cfg["config_path"] is not None else "",
        str(cfg["paths"]["watch_dir"]),
        str(cfg["paths"]["output_dir"]),
        str(cfg["paths"]["archive_dir"]),
    ]
    for field in fields:
        if any(ch in field for ch in ("\x00", "\n", "\r")):
            logger.error("Resolved path contains unsupported control characters.")
            return 1

    sys.stdout.buffer.write(("\0".join(fields) + "\0").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
