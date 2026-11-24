import re


def _normalize_date(raw_date, stmt_year, stmt_month):
    parts = raw_date.split("/")
    day, month = int(parts[0]), int(parts[1])
    if len(parts) == 3:
        yr = int(parts[2])
        year = yr if len(parts[2]) == 4 else 2000 + yr
    else:
        if stmt_year is None:
            raise ValueError(
                f"Found DD/MM date '{raw_date}' but could not detect Statement Date year from page 1."
            )
        year = stmt_year - 1 if (stmt_month is not None and month > stmt_month) else stmt_year
    return f"{year:04d}-{month:02d}-{day:02d}"


def _parse_maybank_layout(pdf, label="Maybank"):
    print(f"Parsing {label} via text flow (Zoned Extraction)...")
    transactions = []
    current_tx = None

    tx_line_pattern = re.compile(
        r'^(\d{2}/\d{2}(?:/\d{2,4})?)\s+(.*?)\s+([\d,]*\.\d{2})\s*([+-])\s+([\d,]*\.\d{2}[+-]?)$'
    )
    header_date_pattern = re.compile(r'\b(\d{2})/(\d{2})/(\d{2,4})\b')
    summary_total_pattern = re.compile(
        r'(?:TOTAL|JUMLAH)\s+(CREDIT|KREDIT|DEBIT)\s*:?\s*([\d,]*\.\d{2})',
        re.IGNORECASE,
    )

    page_footer_triggers = ["PERHATIAN/NOTE", "PERHATION/NOTE", "(1)SEMUA"]
    statement_end_triggers = [
        "ENDINGBALANCE", "BAKIAKHIR",
        "TOTALDEBIT", "JUMLAHDEBIT",
        "TOTALCREDIT", "JUMLAHKREDIT",
    ]
    no_tx_triggers = ["NOTRANSACTION", "TIADAURUSNIAGA", "NOACTIVITY"]
    ignore_inside_zone = ["BEGINNINGBALANCE", "BALANCEBROUGHTFORWARD"]

    stmt_year = None
    stmt_month = None
    statement_ended = False
    saw_tx_zone = False
    saw_no_tx_notice = False
    summary_totals = {}

    for page_idx, page in enumerate(pdf.pages):
        if statement_ended and len(summary_totals) >= 2:
            break

        text = page.extract_text() or ""
        in_transaction_zone = False

        for line in text.split('\n'):
            line = line.strip()
            if not line:
                continue

            compact_line = line.upper().replace(" ", "")

            if any(marker in compact_line for marker in no_tx_triggers):
                saw_no_tx_notice = True

            for match in summary_total_pattern.finditer(line):
                kind = "CREDIT" if match.group(1).upper() in ("CREDIT", "KREDIT") else "DEBIT"
                summary_totals[kind] = float(match.group(2).replace(",", ""))

            if statement_ended:
                continue

            if page_idx == 0 and not in_transaction_zone and stmt_year is None:
                hd_match = header_date_pattern.search(line)
                if hd_match:
                    stmt_month = int(hd_match.group(2))
                    raw_yr = hd_match.group(3)
                    stmt_year = int(raw_yr) if len(raw_yr) == 4 else 2000 + int(raw_yr)

            if not in_transaction_zone:
                if "ENTRYDATE" in compact_line:
                    in_transaction_zone = True
                    saw_tx_zone = True
                continue

            if any(trigger in compact_line for trigger in statement_end_triggers):
                if current_tx:
                    transactions.append(current_tx)
                    current_tx = None
                in_transaction_zone = False
                statement_ended = True
                continue

            if any(trigger in compact_line for trigger in page_footer_triggers):
                in_transaction_zone = False
                continue

            if any(ignore in compact_line for ignore in ignore_inside_zone):
                continue

            tx_match = tx_line_pattern.match(line)
            if tx_match:
                if current_tx:
                    transactions.append(current_tx)

                raw_date = tx_match.group(1)
                first_desc_line = tx_match.group(2).strip()
                raw_amt = tx_match.group(3).replace(",", "")
                sign = tx_match.group(4)

                if raw_amt.startswith("."):
                    raw_amt = f"0{raw_amt}"
                clean_amount = f"-{raw_amt}" if sign == "-" else raw_amt

                current_tx = {
                    "Date": _normalize_date(raw_date, stmt_year, stmt_month),
                    "desc_lines": [first_desc_line],
                    "Amount": clean_amount,
                }

            elif current_tx:
                current_tx["desc_lines"].append(line)

    if current_tx:
        transactions.append(current_tx)

    if not transactions:
        zero_totals = (
            summary_totals.get("CREDIT") == 0.0
            and summary_totals.get("DEBIT") == 0.0
        )
        if saw_no_tx_notice or (saw_tx_zone and zero_totals):
            print(f"Verified empty {label} statement (0 transactions).")
            return []
        raise ValueError(
            f"Extracted 0 transactions from {label} and could not confirm an empty statement "
            f"(saw_zone={saw_tx_zone}, totals={summary_totals}). Check PDF layout."
        )

    final_data = []
    for tx in transactions:
        lines = tx.pop("desc_lines")

        if len(lines) >= 2:
            payee = lines[1]
            memo = " ".join([lines[0]] + lines[2:])
        elif len(lines) == 1:
            payee = lines[0]
            memo = ""
        else:
            payee = ""
            memo = ""

        final_data.append({
            "Date": tx["Date"],
            "Payee": payee,
            "Memo": memo,
            "Amount": tx["Amount"],
        })

    return final_data


def parse_maybank(pdf):
    return _parse_maybank_layout(pdf, label="Maybank Main")


def parse_mae(pdf):
    return _parse_maybank_layout(pdf, label="MAE")