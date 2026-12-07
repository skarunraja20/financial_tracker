"""
Zerodha (Console) holdings report import for stocks.

Reads the "holdings-<CLIENTID>.xlsx" file downloaded from
Console → Portfolio → Holdings → Download (XLSX).

Layout (as of 2026):
    sheets "Equity", "Mutual Funds", "Combined"
    a client-ID block and a summary block at the top, then a header row:
    Symbol | ISIN | Sector | Quantity Available | Quantity Discrepant | Quantity Long Term |
    Quantity Pledged (Margin) | Quantity Pledged (Loan) | Average Price |
    Previous Closing Price | Unrealized P&L | Unrealized P&L Pct.

Only the Equity sheet is imported (Combined repeats it; Zerodha Coin mutual funds come
in through the CAS upload). Gold/silver ETFs go to Gold Mutual Funds so that they count
as Gold in the allocation; everything else goes to Stocks.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

import pandas as pd

from app.core.constants import FUND_CATEGORY_GOLD
from app.core.database import get_connection
from app.models import equity as equity_model
from app.models import mutual_fund as mf_model

_MAX_BYTES = 50 * 1024 * 1024
ZERODHA_TAG = "Imported from Zerodha holdings"

SECTION_STOCKS = "stocks"
SECTION_GOLD_MF = "gold_mf"

# Header row of the Equity sheet, used for detection and for the Settings reference file
ZERODHA_HEADERS = [
    "Symbol", "ISIN", "Sector", "Quantity Available", "Quantity Discrepant",
    "Quantity Long Term", "Quantity Pledged (Margin)", "Quantity Pledged (Loan)",
    "Average Price", "Previous Closing Price", "Unrealized P&L", "Unrealized P&L Pct.",
]
_REQUIRED = {"symbol", "quantity available", "average price", "previous closing price"}


@dataclass
class ZerodhaHolding:
    symbol: str
    isin: str
    sector: str
    quantity: float
    long_term_qty: float
    avg_price: float
    close_price: float
    section: str = SECTION_STOCKS

    @property
    def invested(self) -> float:
        return self.quantity * self.avg_price

    @property
    def present(self) -> float:
        return self.quantity * self.close_price


@dataclass
class ZerodhaParse:
    holdings: list[ZerodhaHolding]
    client_id: str = ""
    sheet_name: str = ""
    summary_invested: float | None = None
    summary_present: float | None = None
    skipped_zero: list[str] = field(default_factory=list)


@dataclass
class ZerodhaPlanRow:
    holding: ZerodhaHolding
    stock_id: int | None      # matching stock (by ticker), if any
    gold_mf_id: int | None    # matching gold MF (by ISIN or name), if any


@dataclass
class ZerodhaPlan:
    rows: list[ZerodhaPlanRow]
    stocks_to_inactivate: list[dict]   # active stocks not in this report
    etfs_to_inactivate: list[dict]     # Zerodha-imported gold ETFs not in this report


# ── Helpers ─────────────────────────────────────────────────────────────────

def _norm(text) -> str:
    return re.sub(r"[^a-z0-9&()%.]+", " ", str(text or "").strip().lower()).strip()


def _blank(v) -> bool:
    try:
        if pd.isna(v):
            return True
    except (TypeError, ValueError):
        pass
    return str(v).strip() in ("", "-")


def _num(v) -> float:
    if _blank(v):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("₹", "").strip())
    except ValueError:
        return 0.0


def is_gold_etf(symbol: str, sector: str) -> bool:
    sym = (symbol or "").upper()
    is_etf = "ETF" in (sector or "").upper() or "ETF" in sym or sym.endswith("BEES")
    return is_etf and ("GOLD" in sym or "SILVER" in sym)


def _read_sheets(filepath: str) -> dict[str, pd.DataFrame]:
    try:
        size = os.path.getsize(filepath)
    except OSError as exc:
        raise ValueError(f"Cannot access file: {exc}") from exc
    if size > _MAX_BYTES:
        raise ValueError(f"File is too large ({size // (1024 * 1024)} MB). Maximum is 50 MB.")
    if not filepath.lower().endswith((".xlsx", ".xlsm")):
        raise ValueError("Zerodha holdings reports are .xlsx files.")
    try:
        return pd.read_excel(filepath, sheet_name=None, header=None, dtype=object,
                             engine="openpyxl")
    except Exception as exc:
        raise ValueError(f"Could not read the file: {exc}") from exc


def _find_header(df: pd.DataFrame) -> tuple[int, dict[str, int]] | None:
    for r in range(min(60, len(df))):
        cols = {_norm(c): i for i, c in enumerate(df.iloc[r].tolist()) if not _blank(c)}
        if _REQUIRED.issubset(cols):
            return r, cols
    return None


def _pick_sheet(sheets: dict[str, pd.DataFrame]):
    """Prefer the Equity sheet; fall back to any sheet with the holdings header."""
    ordered = sorted(sheets.items(), key=lambda kv: (kv[0].strip().lower() != "equity",
                                                     kv[0].strip().lower() == "combined"))
    for name, df in ordered:
        if name.strip().lower() == "mutual funds" or df is None or df.empty:
            continue
        hit = _find_header(df)
        if hit:
            return name, df, hit[0], hit[1]
    return None


def is_zerodha_holdings(filepath: str) -> bool:
    """True if the file looks like a Zerodha Console holdings report."""
    if not filepath.lower().endswith((".xlsx", ".xlsm")):
        return False
    try:
        return _pick_sheet(_read_sheets(filepath)) is not None
    except ValueError:
        return False


# ── Parsing ─────────────────────────────────────────────────────────────────

def parse_zerodha_holdings(filepath: str) -> ZerodhaParse:
    sheets = _read_sheets(filepath)
    picked = _pick_sheet(sheets)
    if not picked:
        raise ValueError(
            "This is not a Zerodha holdings report.\n\nExpected a sheet with the columns "
            "'Symbol', 'Quantity Available', 'Average Price' and 'Previous Closing Price'.\n"
            "Download it from Zerodha Console → Portfolio → Holdings → Download (XLSX)."
        )
    name, df, header_row, cols = picked

    # Client ID and summary sit above the header as label/value pairs
    client_id, inv, pres = "", None, None
    for r in range(header_row):
        cells = [c for c in df.iloc[r].tolist() if not _blank(c)]
        if len(cells) >= 2:
            label = _norm(cells[0])
            if label == "client id":
                client_id = str(cells[1]).strip()
            elif label == "invested value":
                inv = _num(cells[1])
            elif label == "present value":
                pres = _num(cells[1])

    def get(row, key):
        i = cols.get(key)
        return row[i] if i is not None and i < len(row) else None

    holdings: list[ZerodhaHolding] = []
    skipped: list[str] = []
    for r in range(header_row + 1, len(df)):
        row = df.iloc[r].tolist()
        symbol = "" if _blank(get(row, "symbol")) else str(get(row, "symbol")).strip()
        if not symbol or symbol.lower().startswith("total"):
            continue
        qty = sum(_num(get(row, k)) for k in ("quantity available", "quantity discrepant",
                                             "quantity pledged (margin)",
                                             "quantity pledged (loan)"))
        if qty <= 0:
            skipped.append(symbol)
            continue
        sector = "" if _blank(get(row, "sector")) else str(get(row, "sector")).strip()
        h = ZerodhaHolding(
            symbol=symbol.upper(),
            isin="" if _blank(get(row, "isin")) else str(get(row, "isin")).strip().upper(),
            sector=sector,
            quantity=qty,
            long_term_qty=_num(get(row, "quantity long term")),
            avg_price=_num(get(row, "average price")),
            close_price=_num(get(row, "previous closing price")),
        )
        if is_gold_etf(h.symbol, sector):
            h.section = SECTION_GOLD_MF
        holdings.append(h)

    holdings.sort(key=lambda h: (h.section != SECTION_STOCKS, h.symbol))
    return ZerodhaParse(holdings=holdings, client_id=client_id, sheet_name=name,
                        summary_invested=inv, summary_present=pres, skipped_zero=skipped)


# ── Matching ────────────────────────────────────────────────────────────────

def build_plan(holdings: list[ZerodhaHolding]) -> ZerodhaPlan:
    stocks = equity_model.get_all_stocks(active_only=False)
    by_ticker = {s["ticker_symbol"].strip().upper(): s for s in stocks}
    gold_mfs = [f for f in mf_model.get_all() if f["fund_category"] == FUND_CATEGORY_GOLD]

    def find_mf(h: ZerodhaHolding):
        for f in gold_mfs:
            notes = (f.get("notes") or "").upper()
            if (h.isin and h.isin in notes) or f["fund_name"].strip().upper() == h.symbol:
                return f
        return None

    rows, used_stock, used_mf = [], set(), set()
    for h in holdings:
        s = by_ticker.get(h.symbol)
        m = find_mf(h)
        sid = s["id"] if s and s["id"] not in used_stock else None
        mid = m["id"] if m and m["id"] not in used_mf else None
        if sid:
            used_stock.add(sid)
        if mid:
            used_mf.add(mid)
        rows.append(ZerodhaPlanRow(h, sid, mid))

    stocks_out = [s for s in stocks if s["is_active"] and s["id"] not in used_stock]
    etfs_out = [f for f in gold_mfs if f["is_active"] and f["id"] not in used_mf
                and ZERODHA_TAG in (f.get("notes") or "")]
    return ZerodhaPlan(rows=rows, stocks_to_inactivate=stocks_out, etfs_to_inactivate=etfs_out)


# ── Records ─────────────────────────────────────────────────────────────────

def _notes(h: ZerodhaHolding, client_id: str) -> str:
    parts = [ZERODHA_TAG + (f" ({client_id})" if client_id else "")]
    if h.isin:
        parts.append(f"ISIN: {h.isin}")
    if h.sector:
        parts.append(f"Sector: {h.sector}")
    return "\n".join(parts)


def stock_record(h: ZerodhaHolding, existing: dict | None, client_id: str,
                 encrypt=None) -> dict:
    """Stocks row; on update keeps the name, exchange, purchase date, demat ref and notes."""
    if existing:
        base = {
            "company_name": existing["company_name"],
            "exchange": existing.get("exchange") or "NSE",
            "purchase_date": existing.get("purchase_date") or "",
            "demat_account": existing.get("demat_account") or "",
            "notes": existing.get("notes") or "",
        }
    else:
        demat = f"Zerodha {client_id}".strip()
        base = {
            "company_name": h.symbol,
            "exchange": "NSE",
            "purchase_date": "",
            "demat_account": encrypt(demat) if encrypt else demat,
            "notes": _notes(h, client_id),
        }
    return {
        **base,
        "ticker_symbol": h.symbol[:20],
        "quantity": h.quantity,
        "avg_buy_price": round(h.avg_price, 4),
        "purchase_value": round(h.invested, 2),
        "current_price": round(h.close_price, 4),
        "is_active": 1,
    }


def gold_mf_record(h: ZerodhaHolding, existing: dict | None, client_id: str) -> dict:
    """Gold MF row for a gold/silver ETF; on update keeps the name, notes and dates."""
    return {
        "fund_name": existing["fund_name"] if existing else h.symbol,
        "amfi_code": (existing or {}).get("amfi_code") or "",
        "folio_number": (existing or {}).get("folio_number") or "",
        "fund_category": FUND_CATEGORY_GOLD,
        "units": h.quantity,
        "avg_nav": round(h.avg_price, 4),
        "purchase_value": round(h.invested, 2),
        "current_nav": round(h.close_price, 4),
        "current_value": None,
        "purchase_date": (existing or {}).get("purchase_date") or "",
        "notes": (existing or {}).get("notes") or _notes(h, client_id),
    }


def apply_import(new_stocks: list[dict], stock_updates: list[tuple[int, dict]],
                 stock_inactivate: list[int], new_mfs: list[dict],
                 mf_updates: list[tuple[int, dict]], mf_inactivate: list[int]) -> dict:
    """Write everything in a single transaction."""
    conn = get_connection()
    try:
        with conn:
            s = equity_model.apply_holdings_import(new_stocks, stock_updates, stock_inactivate,
                                                   conn=conn)
            m = mf_model.apply_cas_import(new_mfs, mf_updates, mf_inactivate, conn=conn)
        return {"stocks": s, "gold_mf": m}
    finally:
        conn.close()


# ── Reference sample (Settings → Import File Formats) ───────────────────────

def write_sample_file(path: str) -> None:
    """Write a Zerodha-style holdings .xlsx with dummy data, in the exact layout we read."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    rows = [
        ["RELIANCE", "INE002A01018", "OIL & GAS", 10, 0, 10, 0, 0, 2340.5, 2985.6],
        ["INFY", "INE009A01021", "SOFTWARE SERVICES", 15, 0, 12, 0, 0, 1420.0, 1610.25],
        ["GOLDBEES", "INF204KB17I5", "ETF", 100, 0, 0, 0, 0, 55.2, 72.4],
    ]
    inv = sum(r[3] * r[8] for r in rows)
    pres = sum(r[3] * r[9] for r in rows)

    wb = Workbook()
    for title in ("Equity", "Mutual Funds", "Combined"):
        ws = wb.active if title == "Equity" else wb.create_sheet(title)
        ws.title = title
        ws["B7"], ws["C7"] = "Client ID", "AB1234"
        ws["B11"] = f"{title} Holdings Statement as on 2026-01-01"
        ws["B11"].font = Font(bold=True)
        ws["B13"] = "Summary"
        if title == "Mutual Funds":
            ws.append([])
            continue
        ws["B15"], ws["C15"] = "Invested Value", round(inv, 2)
        ws["B16"], ws["C16"] = "Present Value", round(pres, 2)
        ws["B17"], ws["C17"] = "Unrealized P&L", round(pres - inv, 2)
        ws["B18"], ws["C18"] = "Unrealized P&L Pct.", round((pres - inv) / inv * 100, 4)
        for c, h in enumerate(ZERODHA_HEADERS, start=2):
            ws.cell(row=23, column=c, value=h).font = Font(bold=True)
        for r, row in enumerate(rows, start=24):
            q, avg, close = row[3], row[8], row[9]
            pnl = q * (close - avg)
            for c, v in enumerate(row + [round(pnl, 2), round(pnl / (q * avg) * 100, 4)], start=2):
                ws.cell(row=r, column=c, value=v)
    wb.save(path)
