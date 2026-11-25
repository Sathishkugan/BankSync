import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from config import load_config, resolve_bank_type
from log_config import configure_logging, safe_filename
from parsers.cimb import _is_cimb_ref_token, _split_cimb_payee_memo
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