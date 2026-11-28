# Security Policy & Privacy Architecture

Bank statements contain highly sensitive personally identifiable information (PII) and financial history. **BankSync** is engineered under a **strict offline, zero-leakage, workspace-isolated** threat model.

---

## Built-In Security Guarantees

| Control | Implementation |
| :--- | :--- |
| **100% Local Processing** | Zero outbound network requests, zero analytics/telemetry, and a minimal dependency tree (`pdfplumber` + `keyring` + Python standard library). |
| **Workspace Code/Data Separation** | Default runtime directories (`~/.local/share/banksync/{input,output,archive,test_files}`) and user configuration (`~/.config/banksync/config.toml`) live outside the repository workspace so workspace-scoped tools or AI agents never share a directory with real statements. BankSync warns explicitly if configured paths or `config.toml` remain inside the repo. |
| **Encrypted Credential Storage** | PDF decryption passwords are retrieved on demand from the OS keyring (`KWallet`, `GNOME Keyring`, `macOS Keychain`, or `Windows Credential Manager`) only when a PDF raises `PDFPasswordIncorrect`, and are never written to disk or logged. |
| **Owner-Only Permissions, Ownership Checks & Atomic Writes** | Output CSVs are created in the target directory as `0600` temporary files, flushed with `os.fsync()`, swapped atomically via `os.replace()`, and directory-synced. Symlinked output paths and foreign-owned config/output directories are rejected. `scripts/watcher.sh` enforces `umask 077`, locks `watch_dir`, `output_dir`, and `archive_dir` to `0700`, rejects symlinks and foreign-owned files, verifies `application/pdf` MIME types, archives without overwriting collisions, and immediately `chmod 600`s incoming PDFs. |
| **PII-Safe Logging by Default** | Account numbers in filenames, `$HOME` prefixes (`/home/<user>` collapsed to `~`), raw transaction descriptions, raw exception strings, and monetary amounts are omitted or masked in standard logs and error messages. Unredacted diagnostics require `--debug-pii` and emit a prominent warning. |
| **Mathematical Integrity Checks** | Parsers reconcile extracted transactions against running balances and printed bank summary totals using exact `Decimal` arithmetic and calendar date validation so layout changes or truncated PDFs fail loudly rather than silently dropping transactions. |

---

## Safe Usage Guidelines

- **Keep data outside the repository:** Store `config.toml` under `~/.config/banksync/config.toml` (`0600`) and keep statements, CSV outputs, archives, and regression fixtures under `~/.local/share/banksync/` (`0700`) or an external encrypted vault—not inside the `BankSync/` git clone.
- **Lock down data directories:** Keep all BankSync data/config directories at `0700`, keep `config.toml` at `0600`, and use full-disk encryption (LUKS, FileVault, or BitLocker).
- **Never share `--debug-pii` output verbatim:** If a bank changes its PDF layout and you need help debugging, manually redact all account numbers, names, references, and balances before sharing any snippet.
- **Never commit personal files:** `test_files/`, `input/`, `output/`, `archive/`, `logs/`, `config.toml`, `.env*`, `.debug_output/`, and all `*.pdf` / `*.csv` files are gitignored. Never use `git add -f`.
- **Use the dev debugger with care:** `tools/debugger.py` prints raw statement lines/words to your terminal and (with `--image`) saves `0600` table-debug PNGs inside `.debug_output/`, wiping them automatically on exit unless `--keep` is passed. If you use `--keep`, delete `.debug_output/` immediately after inspection.

---

## Contributor & Repository Hygiene

Before pushing any commit:

1. **Install the tracked `pre-commit` hook:** Blocks sensitive folders, local config files, financial extensions, and 12–16 digit / hyphenated account patterns, and runs `gitleaks protect --staged`:
   ```bash
   cp scripts/pre-commit .git/hooks/pre-commit
   chmod 700 .git/hooks/pre-commit
   ```
2. **Signed commits:** All commits should be SSH-signed (`commit.gpgsign = true`).
3. **Dependency audits:** Pin exact versions in `requirements.txt` and audit upgrades in an isolated virtual environment:
   ```bash
   pip-audit -r requirements.txt
   ```

---

## Reporting a Vulnerability

If you discover a security flaw, PII logging leak, or dependency vulnerability, **report it privately to the repository maintainer**—never attach real bank statements or unredacted CSVs to public issue descriptions.
