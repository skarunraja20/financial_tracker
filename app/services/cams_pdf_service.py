"""
CAMS / KFintech Consolidated Account Statement (CAS) PDF import.

The "detailed" CAS from camsonline.com (Statements → CAS - CAMS+KFintech) covers any
period, unlike MF Central's 3-year Excel. Each scheme block looks like:

    Folio No: 20125730 / 72        PAN: ...        KYC: OK  PAN: OK
    <holder name>
    HINNPT-HDFC Nifty 50 Index Fund - Direct Plan (...) (Non-Demat) - ISIN: INF179K01WM1(Advisor:
    INA200005166)                                                    Registrar : CAMS
     Nominee 1: ...
                                                          Opening Unit Balance: 0.000
    13-Sep-2022   Purchase-BSE - Online        14,999.25     87.833    170.7708     87.833
    13-Sep-2022   *** Stamp Duty ***                0.75
    02-Aug-2023   *Redemption ... less STT    (15,000.00) (1,129.529)  13.28   18,711.825
    Closing Unit Balance: 6,726.260  NAV on 07-Dec-2026: INR 253.7528  Total Cost Value:
    14,50,000.00  Market Value on 07-Dec-2026: INR 17,06,807.31

Text is extracted with pypdf in layout mode (columns stay apart). The PDF is protected
with the password the investor chose when requesting it.
"""

from __future__ import annotations

import os
import re
from datetime import datetime

from app.models.transactions import Txn, classify_mf, SRC_CAMS_PDF
from app.services.cas_import_service import (
    CasHolding, ParseResult, classify, _norm_folio,
)
from app.core.constants import FUND_CATEGORY_EQUITY

_MAX_BYTES = 50 * 1024 * 1024

_DATE = r"\d{2}-[A-Za-z]{3}-\d{4}"
_RE_PERIOD = re.compile(rf"({_DATE})\s+To\s+({_DATE})")
_RE_FOLIO = re.compile(r"Folio No\s*:\s*([0-9A-Za-z/ ]+?)(?:\s{2,}|\s+PAN|\s*$)")
_RE_SCHEME_START = re.compile(r"^\s*[A-Z0-9]{2,15}-\S")
_RE_ISIN = re.compile(r"ISIN\s*:\s*([A-Z]{2}[A-Z0-9]{9}\d)")
_RE_OPENING = re.compile(r"Opening Unit Balance\s*:\s*([\d,.\-()]+)")
_RE_CLOSING = re.compile(
    r"Closing Unit Balance\s*:\s*([\d,.\-()]+).*?NAV on\s*(" + _DATE + r")\s*:\s*INR\s*([\d,.]+)"
    r"(?:.*?Total Cost Value\s*:\s*([\d,.\-()]+))?"
    r"(?:.*?Market Value on\s*" + _DATE + r"\s*:\s*INR\s*([\d,.\-()]+))?")
_RE_TXN = re.compile(rf"^\s*({_DATE})\s+(.*)$")
_RE_NUM = re.compile(r"^\(?-?[\d,]*\d\.\d+\)?$")


class PdfPasswordError(ValueError):
    """Raised when the PDF needs a password, or the given one is wrong."""


def _date(text: str) -> str:
    return datetime.strptime(text.strip(), "%d-%b-%Y").strftime("%Y-%m-%d")


def _num(text: str) -> float:
    s = text.strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace(",", "")
    val = float(s) if s not in ("", "-") else 0.0
    return -val if neg else val


def is_pdf(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def needs_password(path: str) -> bool:
    import pypdf
    return pypdf.PdfReader(path).is_encrypted


def extract_text(path: str, password: str = "") -> list[str]:
    """Return the layout-mode text of each page. Raises PdfPasswordError when locked."""
    import logging
    import pypdf

    size = os.path.getsize(path)
    if size > _MAX_BYTES:
        raise ValueError(f"File is too large ({size // (1024 * 1024)} MB). Maximum is 50 MB.")
    logging.getLogger("pypdf").setLevel(logging.ERROR)   # "rotated text" noise
    try:
        reader = pypdf.PdfReader(path)
    except Exception as exc:
        raise ValueError(f"This is not a readable PDF file.\n\n{exc}") from exc
    if reader.is_encrypted:
        if not password:
            raise PdfPasswordError("This statement is password-protected.")
        try:
            ok = reader.decrypt(password)
        except Exception as exc:
            raise ValueError(f"Could not decrypt the PDF: {exc}") from exc
        if not ok:
            raise PdfPasswordError("The password is not correct.")
    return [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]


def _clean_scheme(text: str) -> str:
    """'HINNPT-HDFC Nifty 50 ... (Non-Demat) - ISIN: ...' → 'HDFC Nifty 50 ...'."""
    s = re.sub(r"\s+", " ", text)
    s = re.split(r"\s*-?\s*ISIN\s*:", s)[0]
    s = re.sub(r"Registrar\s*:.*$", "", s)
    s = re.sub(r"\(\s*Non[- ]?Demat\s*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^[A-Z0-9]{2,15}-", "", s.strip())
    return re.sub(r"\s+", " ", s).strip(" -")


def _parse_txn_line(line: str) -> Txn | None:
    m = _RE_TXN.match(line)
    if not m:
        return None
    date, rest = m.group(1), m.group(2)
    tokens = rest.split()
    nums: list[str] = []
    while tokens and _RE_NUM.match(tokens[-1]) and len(nums) < 4:
        nums.insert(0, tokens.pop())
    desc = " ".join(tokens).strip()
    amount = units = 0.0
    price = None
    if len(nums) == 4:            # amount, units, price, unit balance
        amount, units, price = _num(nums[0]), _num(nums[1]), _num(nums[2])
    elif len(nums) == 3:          # amount, units, price (no balance shown)
        amount, units, price = _num(nums[0]), _num(nums[1]), _num(nums[2])
    elif len(nums) == 1:          # charge / payout: amount only
        amount = _num(nums[0])
    elif len(nums) == 2:          # units + balance (bonus etc.)
        units = _num(nums[0])
    ttype = classify_mf(desc, units, amount)
    if ttype is None:
        return None
    return Txn(date=_date(date), txn_type=ttype, amount=abs(amount), units=units,
               price=price, description=desc)


def parse_cams_pdf(path: str, password: str = "") -> ParseResult:
    pages = extract_text(path, password)
    lines = [ln for page in pages for ln in page.splitlines()]
    if not any("Consolidated Account Statement" in ln for ln in lines[:40]):
        raise ValueError("This PDF does not look like a CAMS / KFintech Consolidated Account "
                         "Statement (CAS).")

    period_from = period_to = ""
    for ln in lines[:40]:
        m = _RE_PERIOD.search(ln)
        if m:
            period_from, period_to = _date(m.group(1)), _date(m.group(2))
            break

    schemes: list[CasHolding] = []
    folio = ""
    amc = ""
    cur: CasHolding | None = None
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        stripped = ln.strip()

        m = _RE_FOLIO.search(ln)
        if m and stripped.startswith("Folio"):
            # "20125730 / 72" → "20125730": MF Central and manual entries omit the suffix
            folio = re.sub(r"\s+", "", m.group(1)).split("/")[0]
            cur = None
            i += 1
            continue

        if stripped.endswith("Mutual Fund") and len(stripped) < 60 and not _RE_TXN.match(ln) \
                and "Cost Value" not in ln:
            amc = stripped
            i += 1
            continue

        if folio and cur is None and _RE_SCHEME_START.match(ln) and not _RE_TXN.match(ln):
            # Scheme name may wrap: join lines until the ISIN line is complete / nominee line
            block = [stripped]
            j = i + 1
            while j < n and j < i + 4 and not _RE_ISIN.search(" ".join(block)):
                nxt = lines[j].strip()
                if not nxt or "Nominee" in nxt or "Opening Unit Balance" in nxt:
                    break
                block.append(nxt)
                j += 1
            text = " ".join(block)
            isin_m = _RE_ISIN.search(text)
            name = _clean_scheme(text)
            cur = CasHolding(fund_name=name, folio_number=folio, units=0.0, invested=0.0,
                             current_nav=0.0, market_value=None,
                             isin=isin_m.group(1) if isin_m else "", amc=amc)
            i = j
            continue

        if cur is not None:
            m = _RE_OPENING.search(ln)
            if m:
                cur.opening_units = _num(m.group(1))
                i += 1
                continue
            m = _RE_CLOSING.search(ln)
            if not m and "Closing Unit Balance" in ln and i + 1 < n:
                m = _RE_CLOSING.search(ln + " " + lines[i + 1])     # wrapped closing line
            if m:
                cur.units = _num(m.group(1))
                cur.nav_date = _date(m.group(2))
                cur.current_nav = _num(m.group(3))
                cur.invested = _num(m.group(4)) if m.group(4) else 0.0
                cur.market_value = _num(m.group(5)) if m.group(5) else cur.units * cur.current_nav
                name_cat = classify(cur.fund_name)
                cur.category = name_cat or FUND_CATEGORY_EQUITY
                schemes.append(cur)
                cur = None
                i += 1
                continue
            t = _parse_txn_line(ln)
            if t:
                cur.transactions.append(t)
        i += 1

    if not schemes:
        raise ValueError("No schemes were found in this CAS PDF. Make sure it is the detailed "
                         "CAMS / KFintech statement (with transactions).")

    holdings, history_only, skipped_zero = [], [], []
    for h in schemes:
        if abs(h.units) > 0.0005 and h.invested > 0.005:
            holdings.append(h)
        elif h.transactions:
            history_only.append(h)
        else:
            skipped_zero.append(h.fund_name)
    holdings.sort(key=lambda h: (h.category, h.fund_name.lower()))

    warnings = []
    with_opening = [h.fund_name for h in schemes if abs(h.opening_units) > 0.0005]
    if with_opening:
        warnings.append(
            f"{len(with_opening)} scheme(s) already had units on {period_from or 'the start date'} "
            "(opening balance). Their earlier purchases are not in this statement; upload an "
            "older statement too for complete XIRR.")
    return ParseResult(
        holdings=holdings, skipped_zero=skipped_zero, sheet_name="CAMS PDF",
        warnings=warnings, folios={_norm_folio(h.folio_number) for h in schemes},
        history_only=history_only, period_from=period_from, period_to=period_to,
        source=SRC_CAMS_PDF,
    )

