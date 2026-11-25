# BankSync

Offline-first Malaysian bank statement PDF-to-CSV converter built for clean imports into **KMyMoney**.

All parsing runs 100% locally with zero network calls, zero telemetry, OS-native encrypted password storage, and exact `Decimal` checksum verification.

---

## Supported Banks

| Bank | Key | Status | Verification |
| :--- | :--- | :--- | :--- |
| **Maybank (Savings / Current)** | `maybank` | Supported | Row-by-row running balance + `ENDING BALANCE` + `TOTAL CREDIT` / `DEBIT` checksums |
| **MAE by Maybank2u** | `mae` | Supported | Same `Decimal` reconciliation + `DD/MM` year inference |
| **CIMB** | `cimb` | Supported | Balance-delta sign resolution + `CLOSING BALANCE` checksum + template dispatch |
| **GXBank** | `gxbank` | Planned | Placeholder |
| **Touch 'n Go eWallet** | `tng` | Planned | Placeholder |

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
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure Statement Filename Prefixes

BankSync routes statements automatically using the leading character(s) of the PDF filename. Universal prefixes (`e` for CIMB, `t` for TNG) work out of the box; map your own account prefixes in a local `config.toml` (gitignored):

```bash
cp config.example.toml config.toml
chmod 600 config.toml
```

Edit `config.toml` and set the starting digit(s) of your statement filenames under `[routing.prefixes]`:

```toml
[routing.prefixes]
"1" = "maybank"
"0" = "mae"
```

### 3. Store Encrypted PDF Passwords in Your OS Keyring

Never store PDF passwords in plaintext files. Register them once in your OS credential store (only required for password-protected statements):

```bash
keyring set banksync cimb
keyring set banksync maybank
keyring set banksync mae
```

### 4. Convert a Statement

```bash
mkdir -m 700 -p output
venv/bin/python src/parser.py /path/to/statement.pdf output/
```

#### CLI Options

| Flag | Description |
| :--- | :--- |
| `--bank {maybank,mae,cimb,gxbank,tng}` | Override automatic prefix routing for a single file |
| `--config /path/to/custom.toml` | Load an alternate TOML configuration file |
| `-v`, `--verbose` | Show PII-safe debug logs (account numbers and local paths remain masked) |
| `--debug-pii` | Local troubleshooting only; prints unredacted amounts/descriptions to `stderr` |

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

On Linux, `scripts/watcher.sh` monitors `input/`, parses newly downloaded or moved PDFs automatically, writes `0600` CSVs to `output/`, and moves processed PDFs to `archive/` (failed files remain in `input/`).

1. Install `inotify-tools`:
   - **Fedora:** `sudo dnf install inotify-tools`
   - **Debian / Ubuntu:** `sudo apt install inotify-tools`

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

Run both the synthetic unit tests and (if local PDFs are present in `test_files/`) the full regression check:

```bash
venv/bin/python scripts/verify_all.py
```

Run only the unit tests without local PDFs:

```bash
venv/bin/python scripts/verify_all.py --unit-only
```

---

## Project Structure

```text
BankSync/
├── config.example.toml     # Sample configuration template
├── requirements.txt        # Python dependencies
├── scripts/
│   ├── verify_all.py       # Unit + local PDF regression runner
│   └── watcher.sh          # Linux inotifywait auto-processing daemon
├── src/
│   ├── config.py           # TOML config & routing loader
│   ├── log_config.py       # PII-redacting logging setup
│   ├── parser.py           # CLI entry point & CSV writer
│   └── parsers/            # Bank-specific extraction modules
├── tests/
│   └── test_core.py        # Synthetic unit tests
└── tools/
    └── debugger.py         # Dev-only PDF layout inspector
```

---

## Security

Read [SECURITY.md](SECURITY.md) before modifying the code, reporting a parsing bug, or running dev tools.
