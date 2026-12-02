import contextlib
import io
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from keyring.errors import KeyringError
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfminer.pdfparser import PDFSyntaxError
from pdfplumber.utils.exceptions import PdfminerException

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from config import load_config, resolve_bank_type
from config import main as config_main
from log_config import configure_logging, pii_detail, safe_display_path, safe_filename
from parser import main as cli_main
from parser import process_statement
from parsers.cimb import _is_cimb_ref_token, _split_cimb_payee_memo, parse_cimb
from parsers.gxbank import _is_memo_color, _join_wrapped_lines, parse_gxbank
from parsers.maybank import _normalize_date, _parse_signed_decimal, parse_maybank_family
from pdf_io import open_pdf


class TestLogConfig(unittest.TestCase):
    def setUp(self):
        configure_logging(verbose=False, debug_pii=False)

    def test_safe_filename_masks_accounts_and_preserves_dates(self):
        hyphen_acct = "-".join(("123" + "456", "789" + "012"))
        long_acct = "8001" + "2345" + "6789"

        self.assertEqual(
            safe_filename(f"/mnt/vault/{hyphen_acct}_20251031.pdf"),
            "1***9012_20251031.pdf",
        )
        self.assertEqual(
            safe_filename(f"/mnt/vault/{long_acct}_202610.pdf"),
            "8***6789_202610.pdf",
        )
        self.assertEqual(
            safe_filename("/mnt/vault/eStatement_2026-10-31.pdf"),
            "eStatement_2026-10-31.pdf",
        )

    def test_safe_filename_additional_patterns_and_debug_pii(self):
        grouped_acct = "-".join(("41" + "11", "22" + "22", "33" + "33"))
        ten_digit_hyphen = "512-345678-9"
        self.assertEqual(safe_filename(f"{grouped_acct}.pdf"), "4***3333.pdf")
        self.assertEqual(safe_filename(f"{ten_digit_hyphen}.pdf"), "5***6789.pdf")

        configure_logging(verbose=False, debug_pii=True)
        self.assertEqual(safe_filename(f"/mnt/vault/{grouped_acct}.pdf"), f"{grouped_acct}.pdf")

    def test_pii_detail_redaction(self):
        self.assertEqual(pii_detail("amt=10.00"), " (re-run with --debug-pii to inspect)")
        configure_logging(verbose=False, debug_pii=True)
        self.assertEqual(pii_detail("amt=10.00"), " [amt=10.00]")

    def test_safe_display_path_collapses_home_and_masks_digits(self):
        long_acct = "8001" + "2345" + "6789"
        fake_home = Path("/srv/banksync-home")
        target = fake_home / "vault" / f"{long_acct}_202610.pdf"
        with patch("log_config.Path.home", return_value=fake_home):
            self.assertEqual(safe_display_path(target), "~/vault/8***6789_202610.pdf")
            configure_logging(verbose=False, debug_pii=True)
            self.assertEqual(safe_display_path(target), str(target))


class TestMaybankHelpers(unittest.TestCase):
    def setUp(self):
        configure_logging(verbose=False, debug_pii=False)

    def test_parse_signed_decimal(self):
        self.assertEqual(_parse_signed_decimal("1,234.50+"), Decimal("1234.50"))
        self.assertEqual(_parse_signed_decimal(".50-"), Decimal("-0.50"))
        self.assertEqual(_parse_signed_decimal("0.00-"), Decimal("0.00"))

    def test_normalize_date_formats_and_year_rollover(self):
        self.assertEqual(_normalize_date("08/08/25", None, None), "2025-08-08")
        self.assertEqual(_normalize_date("08/08/2025", None, None), "2025-08-08")
        self.assertEqual(_normalize_date("15/09", 2026, 9), "2026-09-15")
        # December transaction on a January statement rolls back one year
        self.assertEqual(_normalize_date("31/12", 2026, 1), "2025-12-31")

        with self.assertRaises(ValueError):
            _normalize_date("31/02/2026", None, None)
        with self.assertRaises(ValueError):
            _normalize_date("15/09", None, None)

    def test_maybank_multipage_cross_year_and_checksums(self):
        page1 = textwrap.dedent(
            """\
            STATEMENT PERIOD: 15/12/25 - 14/01/26
            ENTRY DATE TRANSACTION DESCRIPTION AMOUNT BALANCE
            BEGINNING BALANCE 100.00
            31/12 FPX PAYMENT 25.50- 74.50
            ACME COFFEE
            REF 101
            PERHATIAN/NOTE
            Ignored footer text"""
        )
        page2 = textwrap.dedent(
            """\
            ENTRY DATE TRANSACTION DESCRIPTION AMOUNT BALANCE
            05/01 DUITNOW CR 50.00+ 124.50
            ALICE TAN
            TOTAL DEBIT REFERENCE
            ENDING BALANCE 124.50
            TOTAL CREDIT : 50.00
            TOTAL DEBIT : 25.50"""
        )
        fake_pdf = SimpleNamespace(
            pages=[
                SimpleNamespace(extract_text=lambda: page1),
                SimpleNamespace(extract_text=lambda: page2),
            ]
        )
        rows = parse_maybank_family(fake_pdf, label="MAE")
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0],
            {
                "Date": "2025-12-31",
                "Payee": "ACME COFFEE",
                "Memo": "FPX PAYMENT REF 101",
                "Amount": "-25.50",
            },
        )
        self.assertEqual(
            rows[1],
            {
                "Date": "2026-01-05",
                "Payee": "ALICE TAN",
                "Memo": "DUITNOW CR TOTAL DEBIT REFERENCE",
                "Amount": "50.00",
            },
        )

    def test_maybank_empty_statement_and_checksum_errors(self):
        empty_page = textwrap.dedent(
            """\
            STATEMENT DATE : 31/01/26
            ENTRY DATE TRANSACTION DESCRIPTION AMOUNT BALANCE
            BEGINNING BALANCE 250.00
            NO TRANSACTION FOR THIS PERIOD
            ENDING BALANCE 250.00
            TOTAL CREDIT : 0.00
            TOTAL DEBIT : 0.00"""
        )
        fake_empty = SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: empty_page)])
        self.assertEqual(parse_maybank_family(fake_empty, label="Maybank Main"), [])

        bad_empty = empty_page.replace("ENDING BALANCE 250.00", "ENDING BALANCE 260.00")
        with self.assertRaises(ValueError):
            parse_maybank_family(
                SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: bad_empty)]),
                label="Maybank Main",
            )

        bad_row_page = textwrap.dedent(
            """\
            STATEMENT DATE : 31/01/26
            ENTRY DATE TRANSACTION DESCRIPTION AMOUNT BALANCE
            BEGINNING BALANCE 100.00
            05/01/26 FPX PAYMENT 20.00- 75.00
            ENDING BALANCE 75.00"""
        )
        with self.assertRaises(ValueError) as ctx:
            parse_maybank_family(
                SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: bad_row_page)]),
                label="Maybank Main",
            )
        self.assertNotIn("75.00", str(ctx.exception))
        self.assertIn("--debug-pii", str(ctx.exception))


class TestCimbTemplates(unittest.TestCase):
    def setUp(self):
        configure_logging(verbose=False, debug_pii=False)

    def test_ref_token_detection(self):
        self.assertTrue(_is_cimb_ref_token("ctt2rjthm05tc08bede0"))
        self.assertFalse(_is_cimb_ref_token("SDN BHD"))
        self.assertFalse(_is_cimb_ref_token("Transfer"))

    def test_single_line_promotes_to_payee(self):
        self.assertEqual(
            _split_cimb_payee_memo(["CDM CASH DEPOSIT"], 1, "2026-01-01"),
            ("CDM CASH DEPOSIT", ""),
        )

    def test_duitnow_custom_reference(self):
        lines = ["DUITNOW TO ACCOUNT", "Transfer Alice", "Alice Tan"]
        self.assertEqual(
            _split_cimb_payee_memo(lines, 1, "2026-01-01"),
            ("Alice Tan", "DUITNOW TO ACCOUNT Transfer Alice"),
        )

    def test_ifunds_from_and_to_sa(self):
        self.assertEqual(
            _split_cimb_payee_memo(
                ["I-FUNDS TR FROM SA", "Fund Transfer", "Bob Lim"], 1, "2026-01-01"
            ),
            ("Bob Lim", "I-FUNDS TR FROM SA Fund Transfer"),
        )
        self.assertEqual(
            _split_cimb_payee_memo(
                ["I-FUNDS TR TO SA", "Bob Lim", "Fund Transfer"], 1, "2026-01-01"
            ),
            ("Bob Lim", "I-FUNDS TR TO SA Fund Transfer"),
        )

    def test_ipayment_wrapped_merchant_and_ref_token(self):
        lines = [
            "I-PAYMENT",
            "FPXPAY ACME WEB SOLUTIONS",
            "SDN BH",
            "ctt2rjthm05tc08bede0",
        ]
        self.assertEqual(
            _split_cimb_payee_memo(lines, 1, "2026-01-01"),
            ("FPXPAY ACME WEB SOLUTIONS SDN BH", "I-PAYMENT ctt2rjthm05tc08bede0"),
        )

    def test_ref_token_allows_asterisk_and_rejects_merchants(self):
        self.assertTrue(_is_cimb_ref_token("251120*CXP001455120"))
        self.assertFalse(_is_cimb_ref_token("99SPEEDMART"))

    def test_duitnow_multiline_memo_keeps_final_line_as_payee(self):
        lines = ["DUITNOW TO ACCOUNT", "Withdrawal", "ALICE", "ALICE TAN MEI LING"]
        self.assertEqual(
            _split_cimb_payee_memo(lines, 1, "2026-01-01"),
            ("ALICE TAN MEI LING", "DUITNOW TO ACCOUNT Withdrawal ALICE"),
        )

    def test_bulk_settlement_ref_only_promotes_tx_type_to_payee(self):
        lines = ["BULK SETTLEMENT DR", "2025112001201091235", "251120*CXP001455120"]
        self.assertEqual(
            _split_cimb_payee_memo(lines, 1, "2026-01-01"),
            ("BULK SETTLEMENT DR", "2025112001201091235 251120*CXP001455120"),
        )

    def test_multipage_footer_and_rm_header_do_not_leak(self):
        page1 = textwrap.dedent(
            """\
            Date Description Ref No Withdrawal Deposits Tax Balance
            Tarikh Diskripsi No. Rujukan Pengeluaran Deposit Cukai Baki
            (RM) (RM) (RM) (RM)
            OPENING BALANCE 100.00
            01/02/2026 BULK SETTLEMENT DR 40.00 60.00
            2026020101234567890
            260201*CXP001234567
            Important Notice / Notis Penting
            The Bank must be informed within 14 days."""
        )
        page2 = textwrap.dedent(
            """\
            Statement of Account
            CIMB Islamic Bank Berhad
            Date Description Ref No Withdrawal Deposits Tax Balance
            Tarikh Diskripsi No. Rujukan Pengeluaran Deposit Cukai Baki
            (RM) (RM) (RM) (RM)
            02/02/2026 CREDIT PROFIT/HIBAH 5.00 65.00
            CLOSING BALANCE / BAKI PENUTUP 65.00"""
        )
        fake_pdf = SimpleNamespace(
            pages=[
                SimpleNamespace(extract_text=lambda: page1),
                SimpleNamespace(extract_text=lambda: page2),
            ]
        )
        rows = parse_cimb(fake_pdf)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Payee"], "BULK SETTLEMENT DR")
        self.assertNotIn("Important Notice", rows[0]["Memo"])
        self.assertNotIn("(RM)", rows[0]["Memo"])
        self.assertEqual(rows[1]["Payee"], "CREDIT PROFIT/HIBAH")
        self.assertEqual(rows[1]["Amount"], "5.00")

    def test_bulk_settlement_cr_and_mydebit_purchase(self):
        self.assertEqual(
            _split_cimb_payee_memo(
                ["BULK SETTLEMENT CR", "2026020101234567890", "260201*CXP001234567"],
                1,
                "2026-02-01",
            ),
            ("BULK SETTLEMENT CR", "2026020101234567890 260201*CXP001234567"),
        )
        self.assertEqual(
            _split_cimb_payee_memo(
                ["MYDEBIT PURCHASE", "ACME MART KL", "5289****1234"],
                1,
                "2026-02-01",
            ),
            ("ACME MART KL", "MYDEBIT PURCHASE 5289****1234"),
        )

    def test_cimb_tax_malay_labels_and_transfer_to_cimb_islamic(self):
        page = textwrap.dedent(
            """\
            Tarikh Diskripsi No. Rujukan Pengeluaran Deposit Cukai Baki
            BAKI PEMBUKAAN 100.00
            03/02/2026 DUITNOW TO ACCOUNT 10.00 1.00 89.00
            Transfer
            CIMB ISLAMIC RECIPIENT
            04/02/2026 SERVICE REFUND 20.00 0.00 109.00
            BAKI PENUTUP 109.00"""
        )
        rows = parse_cimb(SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: page)]))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Payee"], "CIMB ISLAMIC RECIPIENT")
        self.assertEqual(rows[0]["Amount"], "-11.00")
        self.assertIn("(Tax: 1.00)", rows[0]["Memo"])
        self.assertEqual(rows[1]["Amount"], "20.00")

    def test_cimb_truncated_statement_and_empty_checks(self):
        truncated = textwrap.dedent(
            """\
            Date Description Balance
            OPENING BALANCE 100.00
            01/02/2026 ATM WITHDRAWAL 20.00 80.00"""
        )
        with self.assertRaises(ValueError):
            parse_cimb(SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: truncated)]))

        empty_stmt = textwrap.dedent(
            """\
            Date Description Balance
            OPENING BALANCE 100.00
            CLOSING BALANCE 100.00"""
        )
        self.assertEqual(
            parse_cimb(SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: empty_stmt)])),
            [],
        )


class TestConfigRouting(unittest.TestCase):
    def setUp(self):
        configure_logging(verbose=False, debug_pii=False)

    def test_longest_prefix_first_and_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.toml"
            cfg_path.write_text(
                '[keyring]\nservice = "banksync"\n\n'
                '[routing.prefixes]\n"1" = "maybank"\n"16" = "mae"\n',
                encoding="utf-8",
            )
            cfg_path.chmod(0o600)
            cfg = load_config(cfg_path)

            self.assertEqual(resolve_bank_type("1600_stmt.pdf", cfg["prefixes"]), "mae")
            self.assertEqual(resolve_bank_type("1400_stmt.pdf", cfg["prefixes"]), "maybank")
            self.assertEqual(resolve_bank_type("eStatement.pdf", cfg["prefixes"]), "cimb")
            self.assertEqual(resolve_bank_type("any.pdf", cfg["prefixes"], "CIMB"), "cimb")

    def test_unknown_bank_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.toml"
            cfg_path.write_text('[routing.prefixes]\n"9" = "unknownbank"\n', encoding="utf-8")
            cfg_path.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(cfg_path)

    def test_config_error_paths_and_permission_warning(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with self.assertRaises(FileNotFoundError):
                load_config(tmp_path / "missing.toml")
            with self.assertRaises(ValueError):
                load_config(tmp_path)

            bad_toml = tmp_path / "bad.toml"
            bad_toml.write_text("[routing\n", encoding="utf-8")
            bad_toml.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(bad_toml)

            bad_type = tmp_path / "bad_type.toml"
            bad_type.write_text('[routing.prefixes]\n"1" = 123\n', encoding="utf-8")
            bad_type.chmod(0o600)
            with self.assertRaises(TypeError):
                load_config(bad_type)

            broad_cfg = tmp_path / "broad.toml"
            broad_cfg.write_text('[keyring]\nservice = "custom"\n', encoding="utf-8")
            broad_cfg.chmod(0o644)
            with self.assertLogs("banksync.config", level="WARNING") as logs:
                cfg = load_config(broad_cfg)
            self.assertEqual(cfg["keyring_service"], "custom")
            self.assertTrue(any("0600" in msg for msg in logs.output))

    def test_xdg_isolation_env_overrides_and_validation(self):
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "BANKSYNC_CONFIG",
                "BANKSYNC_WATCH_DIR",
                "BANKSYNC_OUTPUT_DIR",
                "BANKSYNC_ARCHIVE_DIR",
                "BANKSYNC_TEST_DIR",
                "XDG_CONFIG_HOME",
                "XDG_DATA_HOME",
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            xdg_cfg_home = tmp_path / "xdg_cfg"
            xdg_data_home = tmp_path / "xdg_data"
            cfg_dir = xdg_cfg_home / "banksync"
            cfg_dir.mkdir(mode=0o700, parents=True)
            xdg_cfg = cfg_dir / "config.toml"
            xdg_cfg.write_text(
                '[paths]\nwatch_dir = "~/custom_in"\n[routing.prefixes]\n"7" = "cimb"\n',
                encoding="utf-8",
            )
            xdg_cfg.chmod(0o600)

            env = {
                **clean_env,
                "HOME": str(tmp_path),
                "XDG_CONFIG_HOME": str(xdg_cfg_home),
                "XDG_DATA_HOME": str(xdg_data_home),
            }
            with patch.dict(os.environ, env, clear=True):
                cfg = load_config()
                self.assertEqual(cfg["config_path"], xdg_cfg)
                self.assertEqual(cfg["paths"]["watch_dir"], tmp_path / "custom_in")
                self.assertEqual(cfg["paths"]["output_dir"], xdg_data_home / "banksync" / "output")
                self.assertEqual(cfg["prefixes"]["7"], "cimb")

                # Env override beats [paths] in config
                with patch.dict(
                    os.environ,
                    {**env, "BANKSYNC_OUTPUT_DIR": str(tmp_path / "env_out")},
                    clear=True,
                ):
                    cfg_env = load_config()
                    self.assertEqual(cfg_env["paths"]["output_dir"], tmp_path / "env_out")

                # Missing BANKSYNC_CONFIG fails loudly instead of falling back
                with (
                    patch.dict(
                        os.environ,
                        {**env, "BANKSYNC_CONFIG": str(tmp_path / "missing.toml")},
                        clear=True,
                    ),
                    self.assertRaises(FileNotFoundError),
                ):
                    load_config()

                # --watcher-paths outputs 4 null-delimited fields cleanly
                buf = io.BytesIO()
                fake_stdout = SimpleNamespace(buffer=buf)
                with patch("config.sys.stdout", fake_stdout):
                    rc = config_main(["--watcher-paths"])
                self.assertEqual(rc, 0)
                fields = buf.getvalue().decode("utf-8").split("\0")
                self.assertEqual(
                    fields,
                    [
                        str(xdg_cfg),
                        str(tmp_path / "custom_in"),
                        str(xdg_data_home / "banksync" / "output"),
                        str(xdg_data_home / "banksync" / "archive"),
                        "",
                    ],
                )

    def test_unknown_keys_control_chars_and_repo_isolation_warning(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            bad_section = tmp_path / "bad_section.toml"
            bad_section.write_text('[path]\nwatch_dir = "/tmp/x"\n', encoding="utf-8")
            bad_section.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(bad_section)

            bad_path_key = tmp_path / "bad_path.toml"
            bad_path_key.write_text('[paths]\nwatch = "/tmp/x"\n', encoding="utf-8")
            bad_path_key.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(bad_path_key)

            valid_cfg = tmp_path / "valid.toml"
            valid_cfg.write_text('[keyring]\nservice = "banksync"\n', encoding="utf-8")
            valid_cfg.chmod(0o600)

            with (
                patch.dict(os.environ, {"BANKSYNC_WATCH_DIR": str(tmp_path / "bad\npath")}),
                self.assertRaises(ValueError),
            ):
                load_config(valid_cfg)

            with (
                patch.dict(os.environ, {"BANKSYNC_WATCH_DIR": str(REPO_ROOT / "input")}),
                self.assertLogs("banksync.config", level="WARNING") as logs,
            ):
                load_config(valid_cfg)
            self.assertTrue(any("inside the repository workspace" in m for m in logs.output))

            real_stat = Path.stat
            with (
                patch.object(
                    Path,
                    "stat",
                    lambda self, **kwargs: (  # Python 3.12+ passes follow_symlinks
                        os.stat_result((0o100600, 0, 0, 1, os.geteuid() + 1, 0, 0, 0, 0, 0))
                        if self == valid_cfg
                        else real_stat(self, **kwargs)
                    ),
                ),
                self.assertRaises(ValueError),
            ):
                load_config(valid_cfg)


class TestGxBankParser(unittest.TestCase):
    PRIMARY_RGB = (0.157, 0.204, 0.529)
    MEMO_RGB = (0.663, 0.682, 0.812)

    def setUp(self):
        configure_logging(verbose=False, debug_pii=False)

    def _w(self, text, x0, top, color=None, width=None):
        w = width if width is not None else max(len(text) * 5.0, 10.0)
        return {
            "text": text,
            "x0": float(x0),
            "x1": float(x0 + w),
            "top": float(top),
            "bottom": float(top + 10.0),
            "non_stroking_color": self.PRIMARY_RGB if color is None else color,
        }

    def _header_words(self, top):
        return [
            self._w("Date", 30, top, width=25),
            self._w("Transaction", 95, top, width=55),
            self._w("description", 155, top, width=55),
            self._w("Money", 280, top, width=30),
            self._w("in", 312, top, width=10),
            self._w("(RM)", 324, top, width=24),
            self._w("Money", 360, top, width=30),
            self._w("out", 392, top, width=16),
            self._w("(RM)", 410, top, width=24),
            self._w("Interest", 445, top, width=36),
            self._w("earned", 483, top, width=32),
            self._w("(RM)", 517, top, width=24),
            self._w("Closing", 550, top, width=35),
            self._w("balance", 587, top, width=35),
            self._w("(RM)", 624, top, width=24),
        ]

    def test_color_classification_and_line_joining(self):
        self.assertFalse(_is_memo_color(self.PRIMARY_RGB))
        self.assertTrue(_is_memo_color(self.MEMO_RGB))
        self.assertEqual(
            _join_wrapped_lines(["Premium payment MICMY-", "032111"]),
            "Premium payment MICMY-032111",
        )
        self.assertEqual(
            _join_wrapped_lines(["Duitnow - Account", "number", "Fan"]),
            "Duitnow - Account number Fan",
        )

    def test_multipage_color_split_fx_note_interest_and_checksums(self):
        page1_words = [
            self._w("October", 30, 40),
            self._w("2026", 75, 40),
            self._w("RM50.00", 30, 70),
            self._w("RM20.00", 120, 70),
            self._w("RM0.05", 210, 70),
            self._w("RM130.05", 300, 70),
            self._w("Money", 30, 84),
            self._w("in", 65, 84),
            self._w("Money", 120, 84),
            self._w("out", 155, 84),
            self._w("Interest", 210, 84),
            self._w("earned", 255, 84),
            self._w("Closing", 300, 84),
            self._w("balance", 345, 84),
            *self._header_words(110),
            self._w("Tarikh", 30, 122),
            self._w("Baki", 550, 122),
            # Opening balance
            self._w("1", 30, 140),
            self._w("Oct", 40, 140),
            self._w("2026", 60, 140),
            self._w("Opening", 95, 140),
            self._w("balance", 140, 140),
            self._w("100.00", 580, 140),
            self._w("12:00", 30, 152, color=self.MEMO_RGB),
            self._w("AM", 60, 152, color=self.MEMO_RGB),
            # Tx 1: FX card spend with -USD note in Money out column
            self._w("2", 30, 170),
            self._w("Oct", 42, 170),
            self._w("PROTON", 95, 170),
            self._w("WILMINGTON", 140, 170),
            self._w("-20.00", 390, 170),
            self._w("80.00", 580, 170),
            self._w("09:15", 30, 182, color=self.MEMO_RGB),
            self._w("AM", 60, 182, color=self.MEMO_RGB),
            self._w("GX", 95, 182, color=self.MEMO_RGB),
            self._w("Card", 112, 182, color=self.MEMO_RGB),
            self._w("-USD4.50", 390, 182, color=self.MEMO_RGB),
            # Page 1 footer
            self._w("GX", 30, 750),
            self._w("Bank", 48, 750),
            self._w("Berhad", 78, 750),
            self._w("Page", 30, 765),
            self._w("1-2", 60, 765),
        ]

        page2_words = [
            *self._header_words(40),
            self._w("Tarikh", 30, 52),
            self._w("Baki", 550, 52),
            # Tx 2: Multi-line payee + multi-line memo + hyphen join
            self._w("5", 30, 80),
            self._w("Oct", 42, 80),
            self._w("ALICE", 95, 80),
            self._w("+50.00", 305, 80),
            self._w("130.00", 580, 80),
            self._w("03:10", 30, 92, color=self.MEMO_RGB),
            self._w("PM", 60, 92, color=self.MEMO_RGB),
            self._w("TAN", 95, 92, color=self.PRIMARY_RGB),
            self._w("Duitnow", 95, 104, color=self.MEMO_RGB),
            self._w("-", 138, 104, color=self.MEMO_RGB),
            self._w("Account", 148, 104, color=self.MEMO_RGB),
            self._w("REF-", 95, 116, color=self.MEMO_RGB),
            self._w("9988", 95, 128, color=self.MEMO_RGB),
            # Tx 3: Interest earned column
            self._w("6", 30, 150),
            self._w("Oct", 42, 150),
            self._w("Interest", 95, 150),
            self._w("earned", 140, 150),
            self._w("0.05", 490, 150),
            self._w("130.05", 580, 150),
            # Footer totals row
            self._w("+50.00", 305, 180),
            self._w("-20.00", 390, 180),
            self._w("0.05", 490, 180),
            self._w("130.05", 580, 180),
            # Note boilerplate
            self._w("Note/Perhatian", 30, 210),
        ]

        fake_pdf = SimpleNamespace(
            pages=[
                SimpleNamespace(extract_words=lambda **_: page1_words),
                SimpleNamespace(extract_words=lambda **_: page2_words),
            ]
        )
        rows = parse_gxbank(fake_pdf)
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            rows[0],
            {
                "Date": "2026-10-02",
                "Payee": "PROTON WILMINGTON",
                "Memo": "GX Card -USD4.50",
                "Amount": "-20.00",
            },
        )
        self.assertEqual(
            rows[1],
            {
                "Date": "2026-10-05",
                "Payee": "ALICE TAN",
                "Memo": "Duitnow - Account REF-9988",
                "Amount": "50.00",
            },
        )
        self.assertEqual(
            rows[2],
            {
                "Date": "2026-10-06",
                "Payee": "Interest earned",
                "Memo": "",
                "Amount": "0.05",
            },
        )

    def test_gxbank_empty_statement_and_error_guards(self):
        empty_words = [
            self._w("October", 30, 40),
            self._w("2026", 75, 40),
            *self._header_words(110),
            self._w("1", 30, 140),
            self._w("Oct", 40, 140),
            self._w("2026", 60, 140),
            self._w("Opening", 95, 140),
            self._w("balance", 140, 140),
            self._w("100.00", 580, 140),
            self._w("No", 95, 170),
            self._w("transactions", 115, 170),
            self._w("0.00", 305, 190),
            self._w("0.00", 390, 190),
            self._w("0.00", 490, 190),
            self._w("100.00", 580, 190),
        ]
        self.assertEqual(
            parse_gxbank(
                SimpleNamespace(pages=[SimpleNamespace(extract_words=lambda **_: empty_words)])
            ),
            [],
        )

        # Continuation line with two populated amount columns must fail loudly
        bad_cont = [
            self._w("October", 30, 40),
            self._w("2026", 75, 40),
            *self._header_words(110),
            self._w("1", 30, 140),
            self._w("Oct", 40, 140),
            self._w("2026", 60, 140),
            self._w("Opening", 95, 140),
            self._w("balance", 140, 140),
            self._w("100.00", 580, 140),
            self._w("2", 30, 170),
            self._w("Oct", 42, 170),
            self._w("MERCHANT", 95, 170),
            self._w("50.00", 305, 182),
            self._w("-10.00", 390, 182),
            self._w("90.00", 580, 182),
        ]
        with self.assertRaises(ValueError):
            parse_gxbank(
                SimpleNamespace(pages=[SimpleNamespace(extract_words=lambda **_: bad_cont)])
            )


class TestPdfIoAndCli(unittest.TestCase):
    def setUp(self):
        configure_logging(verbose=False, debug_pii=False)

    def test_open_pdf_distinguishes_corrupt_vs_encrypted(self):
        corrupt_exc = PdfminerException(PDFSyntaxError("No /Root object!"))
        with (
            patch("pdf_io.pdfplumber.open", side_effect=corrupt_exc),
            patch("pdf_io.keyring.get_password") as mock_kr,
        ):
            with self.assertRaises(ValueError) as ctx:
                open_pdf("broken.pdf", "cimb", "banksync")
            self.assertIn("not a valid or readable PDF", str(ctx.exception))
            mock_kr.assert_not_called()

        enc_exc = PdfminerException(PDFPasswordIncorrect())
        with (
            patch("pdf_io.pdfplumber.open", side_effect=enc_exc),
            patch("pdf_io.keyring.get_password", return_value=None),
        ):
            with self.assertRaises(ValueError) as ctx:
                open_pdf("eStatement20260101-123456789.pdf", "cimb", "banksync")
            self.assertIn("keyring set banksync cimb", str(ctx.exception))
            self.assertIn("1***6789", str(ctx.exception))

        fake_pdf = SimpleNamespace(close=lambda: None)
        with (
            patch("pdf_io.pdfplumber.open", side_effect=[enc_exc, fake_pdf]),
            patch("pdf_io.keyring.get_password", return_value="secret"),
        ):
            self.assertIs(open_pdf("locked.pdf", "cimb", "banksync"), fake_pdf)

        with (
            patch("pdf_io.pdfplumber.open", side_effect=[enc_exc, enc_exc]),
            patch("pdf_io.keyring.get_password", return_value="wrong"),
        ):
            with self.assertRaises(ValueError) as ctx:
                open_pdf("locked.pdf", "cimb", "banksync")
            self.assertIn("Incorrect keyring password", str(ctx.exception))

        with (
            patch("pdf_io.pdfplumber.open", side_effect=enc_exc),
            patch("pdf_io.keyring.get_password", side_effect=KeyringError("locked")),
        ):
            with self.assertRaises(ValueError) as ctx:
                open_pdf("locked.pdf", "cimb", "banksync")
            self.assertIn("OS keyring unavailable", str(ctx.exception))

    def test_process_statement_atomic_permissions_dry_run_and_cli(self):
        cimb_text = textwrap.dedent(
            """\
            Date Description Balance
            OPENING BALANCE 100.00
            01/02/2026 ATM WITHDRAWAL 20.00 80.00
            CLOSING BALANCE 80.00"""
        )
        fake_pdf = SimpleNamespace(
            pages=[SimpleNamespace(extract_text=lambda: cimb_text)],
            close=lambda: None,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            cfg_path = tmp_path / "config.toml"
            cfg_path.write_text('[keyring]\nservice = "banksync"\n', encoding="utf-8")
            cfg_path.chmod(0o600)
            pdf_file = tmp_path / "eStatement20260201-123456789.pdf"
            pdf_file.write_bytes(b"%PDF-1.4\n")
            out_dir = tmp_path / "out"

            with patch("parser.open_pdf", return_value=fake_pdf):
                dry_res = process_statement(pdf_file, out_dir, config_path=cfg_path, dry_run=True)
                self.assertIsNone(dry_res)
                self.assertFalse(out_dir.exists())

                out_csv = process_statement(pdf_file, out_dir, config_path=cfg_path)

            if out_csv is None:
                self.fail("Expected CSV path from process_statement()")
            self.assertTrue(out_csv.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(out_csv.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(out_dir.stat().st_mode), 0o700)
            raw = out_csv.read_bytes()
            self.assertNotIn(b"\r\n", raw)
            self.assertEqual(
                raw.decode("utf-8"),
                "Date,Payee,Memo,Amount\n2026-02-01,ATM WITHDRAWAL,,-20.00\n",
            )
            self.assertEqual(list(out_dir.glob("*.tmp")), [])

            # Output path pointing to a regular file must fail cleanly
            not_a_dir = tmp_path / "regular_file"
            not_a_dir.write_text("x", encoding="utf-8")
            with self.assertRaises(ValueError):
                process_statement(pdf_file, not_a_dir, config_path=cfg_path)

            # Symlink at target output CSV path must be refused
            sym_dir = tmp_path / "sym_out"
            sym_dir.mkdir(mode=0o700)
            victim = tmp_path / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            (sym_dir / "eStatement20260201-123456789_cimb.csv").symlink_to(victim)
            with (
                patch("parser.open_pdf", return_value=fake_pdf),
                self.assertRaises(ValueError),
            ):
                process_statement(pdf_file, sym_dir, config_path=cfg_path)
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")

            # Foreign-owned output directory must be refused
            real_stat = Path.stat
            with (
                patch.object(
                    Path,
                    "stat",
                    lambda self, **kwargs: (  # Python 3.12+ passes follow_symlinks
                        os.stat_result((0o040700, 0, 0, 1, os.geteuid() + 1, 0, 0, 0, 0, 0))
                        if self == out_dir
                        else real_stat(self, **kwargs)
                    ),
                ),
                self.assertRaises(ValueError),
            ):
                process_statement(pdf_file, out_dir, config_path=cfg_path)

            # CLI exit codes and PII-safe unexpected exception handling
            stderr_buf = io.StringIO()
            with (
                patch("parser.process_statement", side_effect=RuntimeError("/secret/path/12345")),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc = cli_main([str(pdf_file), str(out_dir)])
            self.assertEqual(rc, 1)
            self.assertNotIn("/secret/path", stderr_buf.getvalue())
            self.assertIn("Unexpected RuntimeError", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
