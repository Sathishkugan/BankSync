# Security Policy & Privacy Architecture

Bank statements contain highly sensitive personally identifiable information (PII) and financial history. **BankSync** is engineered under a **strict offline, zero-leakage** threat model.

---

## Built-In Security Guarantees

| Control | Implementation |
| :--- | :--- |
| **100% Local Processing** | Zero outbound network requests, zero analytics/telemetry, and a minimal dependency tree (`pdfplumber` + `keyring` + Python standard library). |
| **Encrypted Credential Storage** | PDF decryption passwords are retrieved on demand from the OS keyring (`KWallet`, `GNOME Keyring`, `macOS Keychain`, or `Windows Credential Manager`) and are never written to disk or logged. |
| **Owner-Only Permissions & Atomic Writes** | Output CSVs are created in the target directory as `0600` temporary files, flushed with `os.fsync()`, and swapped atomically via `os.replace()`. `scripts/watcher.sh` enforces `umask 077`, locks `input/`, `output/`, and `archive/` to `0700`, and immediately `chmod 600`s incoming PDFs. |
| **PII-Safe Logging by Default** | Account numbers in filenames, local `/home/<user>` paths, raw transaction descriptions, and monetary amounts are omitted or masked in standard logs and `ValueError` messages. Unredacted diagnostics require `--debug-pii` and emit a prominent warning. |
| **Mathematical Integrity Checks** | Parsers reconcile extracted transactions against running balances and printed bank summary totals using exact `Decimal` arithmetic so layout changes fail loudly rather than silently dropping transactions. |

---

## Safe Usage Guidelines

- **Lock down data directories:** Keep `input/`, `output/`, and `archive/` at `0700`, keep `config.toml` at `0600`, and use full-disk encryption (LUKS, FileVault, or BitLocker).
- **Never share `--debug-pii` output verbatim:** If a bank changes its PDF layout and you need help debugging, manually redact all account numbers, names, references, and balances before sharing any snippet.
- **Never commit personal files:** `test_files/`, `input/`, `output/`, `archive/`, `config.toml`, `.debug_output/`, and all `*.pdf` / `*.csv` files are gitignored. Never use `git add -f`.
- **Use the dev debugger with care:** `tools/debugger.py` prints raw statement lines to your terminal and (with `--image`) saves `0600` table-debug PNGs inside `.debug_output/`, wiping them automatically on exit unless `--keep` is passed. If you use `--keep`, delete `.debug_output/` immediately after inspection.

---

## Contributor & Repository Hygiene

Before pushing any commit:

1. **Local `pre-commit` hook:** Blocks sensitive folders, financial file extensions, and 12-digit / hyphenated account patterns, and runs `gitleaks protect --staged`.
2. **Signed commits:** All commits should be SSH-signed (`commit.gpgsign = true`).
3. **Dependency audits:** Pin exact versions in `requirements.txt` and audit upgrades in an isolated virtual environment:
   ```bash
   pip-audit -r requirements.txt
   ```

---

## Reporting a Vulnerability

If you discover a security flaw, PII logging leak, or dependency vulnerability, **report it privately to the repository maintainer**—never attach real bank statements or unredacted CSVs to public issue descriptions.
