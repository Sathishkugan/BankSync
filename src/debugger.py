import pdfplumber
import argparse
import keyring
import tempfile
import sys
from pathlib import Path
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

def debug_pdf(pdf_path, password, page_num=0):
    path = Path(pdf_path)
    pdf = None

    # 1. Graceful fallback for unencrypted vs encrypted PDFs
    try:
        # Try as an unencrypted web download first
        pdf = pdfplumber.open(path)
    except (PDFPasswordIncorrect, PdfminerException):
        # If it throws a password error, it is encrypted. Apply the KWallet password.
        try:
            pdf = pdfplumber.open(path, password=password)
        except Exception as e:
            print(f"Failed to open PDF even with KWallet password: {e}", file=sys.stderr)
            sys.exit(1)
    except Exception as e:
        print(f"Unexpected error opening PDF: {e}", file=sys.stderr)
        sys.exit(1)

    # 2. Render the debug image
    with pdf:
        page = pdf.pages[page_num]

        # Format: (x0_left, top_y, x1_right, bottom_y)
        # Adjust these to tightly wrap your exact table area
        BOUNDING_BOX = (0, 250, page.width, 780)

        # Mask the page: The engine can no longer see anything outside this box
        cropped_page = page.crop(BOUNDING_BOX)

        im = cropped_page.to_image(resolution=150)

        # Run the hybrid strategy ONLY inside the cropped space
        im.debug_tablefinder({
            "vertical_strategy": "lines",
            "horizontal_strategy": "text",
            "intersection_tolerance": 15
        })

        temp_dir = Path(tempfile.mkdtemp())
        debug_img_path = temp_dir / f"debug_{path.stem}_page{page_num}.png"
        im.save(debug_img_path)

        print(f"Saved visual debug map to {debug_img_path}")
        print(f"Original Page: W={page.width}, H={page.height}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("pdf", help="Path to PDF")
    parser.add_argument("bank", choices=["maybank", "mae", "cimb", "gxbank", "tng"], help="Bank type")    parser.add_argument("--page", type=int, default=0, help="Page number to debug (0-indexed)")
    args = parser.parse_args()

    pwd = keyring.get_password("banksync", args.bank)
    if not pwd:
        print(f"No password found in KWallet for {args.bank}.")
        print(f"Set it via: keyring set banksync {args.bank}")
        sys.exit(1)

    debug_pdf(args.pdf, pwd, args.page)