# BankSync

Offline-first Malaysian bank statement PDF-to-CSV converter built for clean imports into **KMyMoney**.

All parsing runs 100% locally with zero network calls, zero telemetry, OS-native encrypted password storage, external XDG data/config isolation, and exact `Decimal` checksum verification.

---

## Supported Banks

| Bank | Key | Status | Verification |
| :--- | :--- | :--- | :--- |
| **Maybank (Savings / Current)** | `maybank` | Supported | Row-by-row running balance + `ENDING BALANCE` + `TOTAL CREDIT` / `DEBIT` checksums |
| **MAE by Maybank2u** | `mae` | Supported | Same `Decimal` reconciliation + `DD/MM` year inference |
| **CIMB** | `cimb` | Supported | Balance-delta sign resolution + `CLOSING BALANCE` checksum + template dispatch |
| **GXBank** | `gxbank` | Supported | Color-aware column extraction + running balance + 4-way `Money in` / `Money out` / `Interest` / `Closing` `Decimal` checksums |

## Requirements

- **Python 3.11+** (uses stdlib `tomllib`, `csv`, `decimal`, `logging`)
- **OS keyring backend** (KWallet on KDE, GNOME Keyring / SecretService, macOS Keychain, or Windows Credential Manager)
- **Optional (Linux auto-watcher only):** `inotify-tools` and `file`

---

## Quick Start

### 1. Clone and Install Dependencies

```bash
git clone git@github.com:Sathishkugan/BankSync.git
cd BankSync
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. Configure Outside the Repository Workspace (Recommended)

Keep personal configuration, statements, and generated CSVs **outside** the repository workspace so workspace tools/agents never share a directory with your financial data:

```bash
install -d -m 700 ~/.config/banksync ~/.local/share/banksync/{input,output,archive}
cp config.example.toml ~/.config/banksync/config.toml
chmod 600 ~/.config/banksync/config.toml
```

Edit `~/.config/banksync/config.toml` and set the starting digit(s) of your statement filenames under `[routing.prefixes]`:

```toml
[routing.prefixes]
"1" = "maybank"
"0" = "mae"
"8" = "gxbank"
```

- **Config lookup precedence:** `--config <path>` > `BANKSYNC_CONFIG` env var > `$XDG_CONFIG_HOME/banksync/config.toml` (`~/.config/banksync/config.toml`) > repo-local `config.toml` (legacy fallback).
- **Runtime path overrides:** Customize `watch_dir`, `output_dir`, `archive_dir`, and `test_dir` under `[paths]` in `config.toml` or via `BANKSYNC_WATCH_DIR`, `BANKSYNC_OUTPUT_DIR`, `BANKSYNC_ARCHIVE_DIR`, and `BANKSYNC_TEST_DIR`.

### 3. Store Encrypted PDF Passwords in Your OS Keyring

Never store PDF passwords in plaintext files. Register them once in your OS credential store (only required for password-protected statements):

```bash
./venv/bin/keyring set banksync cimb
./venv/bin/keyring set banksync maybank
./venv/bin/keyring set banksync mae
./venv/bin/keyring set banksync gxbank
```

### 4. Convert a Statement

```bash
./venv/bin/python src/parser.py /path/to/statement.pdf ~/.local/share/banksync/output/
```

#### CLI Options

| Flag | Description |
| :--- | :--- |
| `--bank {maybank,mae,cimb,gxbank}` | Override automatic prefix routing for a single file |
| `--config /path/to/custom.toml` | Load an alternate TOML configuration file |
| `--dry-run` | Parse and verify all checksums without creating or writing CSV files |
| `-v`, `--verbose` | Show PII-safe debug logs (account numbers and `$HOME` paths remain masked) |
| `--debug-pii` | Local troubleshooting only; prints unredacted amounts/descriptions to `stderr` |
| `--version` | Show BankSync CLI version and exit |

> **Note:** Verified empty statements (0 transactions confirmed against bank summary totals) exit cleanly without generating empty CSV files.

---

## Importing Into KMyMoney

Generated CSVs use UTF-8 encoding with `\n` line endings and four columns:

```text
Date,Payee,Memo,Amount
```

- **Date:** `YYYY-MM-DD` (ISO 8601)
- **Amount:** Signed decimal (`-25.50` for debits/withdrawals, `100.00` for credits/deposits)

> **Tip:** Use KMyMoney's **Payees → Matching** rules to consolidate bank-truncated merchant and recipient names automatically on import.

---

## Optional: Linux Background Watcher (`systemd`)

On Linux, `scripts/watcher.sh` reads your external XDG/configured paths (defaulting to `~/.local/share/banksync/{input,output,archive}`), sweeps any backlog PDFs on startup, monitors `watch_dir` for newly written or moved PDFs, verifies `application/pdf` MIME types, rejects symlinks and foreign-owned files, writes `0600` CSVs to `output_dir`, and moves processed PDFs safely to `archive_dir` without overwriting collisions (failed files stay in `watch_dir`).

1. Install dependencies:
   - **Fedora:** `sudo dnf install inotify-tools file`
   - **Debian / Ubuntu:** `sudo apt install inotify-tools file`

2. Create `~/.config/systemd/user/banksync.service` (adjust paths if cloned elsewhere):

```ini
[Unit]
Description=BankSync PDF Statement Watcher
After=graphical-session.target

[Service]
Type=simple
ExecStart=%h/BankSync/scripts/watcher.sh
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=default.target
```

3. Enable and start the user service:

```bash
systemctl --user daemon-reload
systemctl --user enable --now banksync.service
journalctl --user -u banksync.service -n 20
```

---

## Verification & Testing

Run both the synthetic unit tests and (if local PDFs exist in `~/.local/share/banksync/test_files` or `--test-dir`) the full regression check:

```bash
./venv/bin/python scripts/verify_all.py
```

Run only the synthetic unit tests without local PDFs:

```bash
./venv/bin/python scripts/verify_all.py --unit-only
```

For contributor security hygiene, install the tracked pre-commit hook before making commits:

```bash
cp scripts/pre-commit .git/hooks/pre-commit
chmod 700 .git/hooks/pre-commit
```

---

## Project Structure

```text
BankSync/
├── .github/workflows/ci.yml # Automated unit tests, Ruff, ShellCheck, & security scans
├── config.example.toml      # Sample configuration template (copy to ~/.config/banksync/)
├── LICENSE                  # Copyright & proprietary license terms
├── pyproject.toml           # Project metadata, optional dev tools, & CLI entry point
├── requirements.txt         # Pinned runtime dependencies
├── ruff.toml                # Ruff lint configuration
├── SECURITY.md              # Threat model & privacy controls
├── scripts/
│   ├── pre-commit           # Tracked PII, artifact, & gitleaks commit guard
│   ├── verify_all.py        # Unit + local PDF regression runner
│   └── watcher.sh           # Linux inotifywait auto-processing daemon
├── src/
│   ├── config.py            # TOML config, XDG isolation, & prefix routing loader
│   ├── log_config.py        # PII-redacting logging setup
│   ├── parser.py            # CLI entry point & 0600 atomic CSV writer
│   ├── pdf_io.py            # Shared keyring-backed PDF unlock & validation
│   └── parsers/             # Bank-specific extraction modules
├── tests/
│   └── test_core.py         # Synthetic unit tests
└── tools/
    └── debugger.py          # Dev-only PDF text/word/table layout inspector
```

---

## Security

Read [SECURITY.md](SECURITY.md) before modifying the code, reporting a parsing bug, or running dev tools.

---

## License

Copyright (c) 2026 Sathishkugan — All Rights Reserved. See [LICENSE](LICENSE).
