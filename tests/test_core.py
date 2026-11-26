import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from config import load_config, resolve_bank_type
from log_config import configure_logging, safe_filename
from parsers.cimb import _is_cimb_ref_token, _split_cimb_payee_memo, parse_cimb
from parsers.maybank import _normalize_date, _parse_signed_decimal


class TestLogConfig(unittest.TestCase):
    def setUp(self):
        configure_logging(verbose=False, debug_pii=False)

    def test_safe_filename_masks_accounts_and_preserves_dates(self):
        hyphen_acct = "-".join(("123" + "456", "789" + "012"))
        long_acct = "8001" + "2345" + "6789"

        self.assertEqual(
            safe_filename(f"/tmp/private/{hyphen_acct}_20251031.pdf"),
            "1***9012_20251031.pdf",
        )
        self.assertEqual(
            safe_filename(f"/tmp/private/{long_acct}_202610.pdf"),
            "8***6789_202610.pdf",
        )
        self.assertEqual(
            safe_filename("/tmp/private/eStatement_2026-10-31.pdf"),
            "eStatement_2026-10-31.pdf",
        )


class TestMaybankHelpers(unittest.TestCase):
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


class TestCimbTemplates(unittest.TestCase):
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
            _split_cimb_payee_memo(["I-FUNDS TR FROM SA", "Fund Transfer", "Bob Lim"], 1, "2026-01-01"),
            ("Bob Lim", "I-FUNDS TR FROM SA Fund Transfer"),
        )
        self.assertEqual(
            _split_cimb_payee_memo(["I-FUNDS TR TO SA", "Bob Lim", "Fund Transfer"], 1, "2026-01-01"),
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
        page1 = "\n".join([
            "Date Description Ref No Withdrawal Deposits Tax Balance",
            "Tarikh Diskripsi No. Rujukan Pengeluaran Deposit Cukai Baki",
            "(RM) (RM) (RM) (RM)",
            "OPENING BALANCE 100.00",
            "01/02/2026 BULK SETTLEMENT DR 40.00 60.00",
            "2026020101234567890",
            "260201*CXP001234567",
            "Important Notice / Notis Penting",
            "The Bank must be informed within 14 days.",
        ])
        page2 = "\n".join([
            "Statement of Account",
            "CIMB Islamic Bank Berhad",
            "Date Description Ref No Withdrawal Deposits Tax Balance",
            "Tarikh Diskripsi No. Rujukan Pengeluaran Deposit Cukai Baki",
            "(RM) (RM) (RM) (RM)",
            "02/02/2026 CREDIT PROFIT/HIBAH 5.00 65.00",
            "CLOSING BALANCE / BAKI PENUTUP 65.00",
        ])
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


class TestConfigRouting(unittest.TestCase):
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

    def test_unknown_bank_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.toml"
            cfg_path.write_text('[routing.prefixes]\n"9" = "unknownbank"\n', encoding="utf-8")
            cfg_path.chmod(0o600)
            with self.assertRaises(ValueError):
                load_config(cfg_path)


if __name__ == "__main__":
    unittest.main()