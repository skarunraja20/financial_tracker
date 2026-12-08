"""
Zerodha (Console) tradebook import: dated equity buys and sells, used for XIRR.

Download from Console → Reports → Tradebook, segment Equity, as XLSX or CSV. Console
allows a limited date range per download, so upload one file per period: trades are keyed
on the exchange trade ID, so overlapping or repeated uploads never double a trade.

Columns (XLSX header row is found below the client block; CSV uses snake_case names):
    Symbol | ISIN | Trade Date | Exchange | Segment | Series | Trade Type | Auction |
    Quantity | Price | Trade ID | Order ID | Order Execution Time

Trades are linked to saved stocks by ticker (or ISIN in the stock's notes) and to gold
ETFs saved as Gold MF. Trades of shares you no longer hold stay unlinked but still count
towards portfolio XIRR; they link automatically if the stock is added later.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd

from app.core.constants import FUND_CATEGORY_GOLD
from app.core.database import get_connection
from app.models import transactions as txn_model
from app.models.transactions import Txn

_MAX_BYTES = 50 * 1024 * 1024
TRADEBOOK_HEADERS = ["Symbol", "ISIN", "Trade Date", "Exchange", "Segment", "Series",
                     "Trade Type", "Auction", "Quantity", "Price", "Trade ID", "Order ID",
                     "Order Execution Time"]
_REQUIRED = {"symbol", "trade date", "trade type", "quantity", "price"}


@dataclass
class Trade:
    symbol: str
    isin: str
    date: str          # YYYY-MM-DD
    exchange: str
    side: str          # "buy" | "sell"
    quantity: float
    price: float
    trade_id: str
    order_id: str

    @property
    def key(self) -> str:
        if self.trade_id:
            return f"zerodha|{self.exchange}|{self.date}|{self.trade_id}|{self.order_id}"
        return f"zerodha|{self.exchange}|{self.date}|{self.symbol}|{self.side}|{self.quantity}|{self.price}"

    def to_txn(self) -> Txn:
        units = self.quantity if self.side == "buy" else -self.quantity
        return Txn(date=self.date, txn_type=txn_model.BUY if self.side == "buy" else txn_model.SELL,
                   amount=round(self.quantity * self.price, 2), units=units, price=self.price,
                   description=f"{self.side.title()} {self.symbol} on {self.exchange}")


@dataclass
class TradebookParse:
    trades: list[Trade]
    skipped_segments: int = 0
    duplicates_in_file: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def period(self) -> tuple[str, str]:
        dates = [t.date for t in self.trades]
        return (min(dates), max(dates)) if dates else ("", "")


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _blank(v) -> bool:
    try:
        if pd.isna(v):
            return True
    except (TypeError, ValueError):
        pass
    return str(v).strip() == ""


def _text(v) -> str:
    if _blank(v):
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _num(v) -> float:
    if _blank(v):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return 0.0


def _date(v) -> str:
    if _blank(v):
        return ""
    if isinstance(v, (datetime, pd.Timestamp)):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s[:19] if "%H" in fmt else s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _read(filepath: str) -> dict[str, pd.DataFrame]:
    try:
        size = os.path.getsize(filepath)
    except OSError as exc:
        raise ValueError(f"Cannot access file: {exc}") from exc
    if size > _MAX_BYTES:
        raise ValueError(f"File is too large ({size // (1024 * 1024)} MB). Maximum is 50 MB.")
    lower = filepath.lower()
    try:
        if lower.endswith(".csv"):
            return {"CSV": pd.read_csv(filepath, header=None, dtype=object)}
        if lower.endswith((".xlsx", ".xlsm")):
            return pd.read_excel(filepath, sheet_name=None, header=None, dtype=object,
                                 engine="openpyxl")
    except Exception as exc:
        raise ValueError(f"Could not read the file: {exc}") from exc
    raise ValueError("Upload the tradebook as .xlsx or .csv.")


def _find_header(df: pd.DataFrame):
    for r in range(min(60, len(df))):
        cols = {_norm(c): i for i, c in enumerate(df.iloc[r].tolist()) if not _blank(c)}
        if _REQUIRED.issubset(cols):
            return r, cols
    return None


def is_tradebook(filepath: str) -> bool:
    try:
        return any(_find_header(df) for df in _read(filepath).values()
                   if df is not None and not df.empty)
    except ValueError:
        return False


def parse_tradebook(filepath: str) -> TradebookParse:
    sheets = _read(filepath)
    trades: list[Trade] = []
    seen: set[str] = set()
    result = TradebookParse(trades=trades)
    found = False
    for _name, df in sheets.items():
        if df is None or df.empty:
            continue
        hit = _find_header(df)
        if not hit:
            continue
        found = True
        header_row, cols = hit

        def get(row, name):
            i = cols.get(name)
            return row[i] if i is not None and i < len(row) else None

        for r in range(header_row + 1, len(df)):
            row = df.iloc[r].tolist()
            symbol = _text(get(row, "symbol")).upper()
            side = _text(get(row, "trade type")).lower()
            date = _date(get(row, "trade date"))
            if not symbol or side not in ("buy", "sell") or not date:
                continue
            segment = _text(get(row, "segment")).upper()
            if segment and segment != "EQ":
                result.skipped_segments += 1     # F&O / currency / commodity
                continue
            t = Trade(symbol=symbol, isin=_text(get(row, "isin")).upper(), date=date,
                      exchange=_text(get(row, "exchange")).upper() or "NSE", side=side,
                      quantity=abs(_num(get(row, "quantity"))), price=_num(get(row, "price")),
                      trade_id=_text(get(row, "trade id")), order_id=_text(get(row, "order id")))
            if t.quantity <= 0:
                continue
            if t.key in seen:
                result.duplicates_in_file += 1
                continue
            seen.add(t.key)
            trades.append(t)
    if not found:
        raise ValueError(
            "This does not look like a Zerodha tradebook.\n\nExpected columns such as "
            "Symbol, Trade Date, Trade Type, Quantity and Price.\nDownload it from Console → "
            "Reports → Tradebook (segment: Equity).")
    trades.sort(key=lambda t: (t.date, t.symbol))
    return result


# ── Linking and saving ──────────────────────────────────────────────────────

def _targets(conn) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
    """Lookup maps: stock by ticker / ISIN, gold-ETF fund by name / ISIN."""
    stock_by_sym, stock_by_isin, etf_by_name, etf_by_isin = {}, {}, {}, {}
    isin_re = re.compile(r"\b(IN[A-Z0-9]{9}\d)\b")
    for s in conn.execute("SELECT id, ticker_symbol, notes, is_active FROM stocks "
                          "ORDER BY is_active DESC, id"):
        stock_by_sym.setdefault(s["ticker_symbol"].strip().upper(), s["id"])
        for isin in isin_re.findall((s["notes"] or "").upper()):
            stock_by_isin.setdefault(isin, s["id"])
    for f in conn.execute("SELECT id, fund_name, notes FROM mutual_funds WHERE fund_category = ? "
                          "ORDER BY is_active DESC, id", (FUND_CATEGORY_GOLD,)):
        etf_by_name.setdefault(f["fund_name"].strip().upper(), f["id"])
        for isin in isin_re.findall((f["notes"] or "").upper()):
            etf_by_isin.setdefault(isin, f["id"])
    return stock_by_sym, stock_by_isin, etf_by_name, etf_by_isin


def _link(sym: str, isin: str, maps) -> tuple[str, int | None]:
    stock_by_sym, stock_by_isin, etf_by_name, etf_by_isin = maps
    sid = stock_by_sym.get(sym) or (stock_by_isin.get(isin) if isin else None)
    if sid:
        return txn_model.ASSET_STOCK, sid
    mid = etf_by_name.get(sym) or (etf_by_isin.get(isin) if isin else None)
    if mid:
        return txn_model.ASSET_MF, mid
    return txn_model.ASSET_STOCK, None


def preview(parsed: TradebookParse) -> dict:
    """Counts for the confirmation dialog."""
    keys = [t.key for t in parsed.trades]
    saved = txn_model.existing_keys(keys)
    conn = get_connection()
    try:
        maps = _targets(conn)
    finally:
        conn.close()
    linked = unlinked = 0
    unlinked_syms: set[str] = set()
    for t in parsed.trades:
        if _link(t.symbol, t.isin, maps)[1]:
            linked += 1
        else:
            unlinked += 1
            unlinked_syms.add(t.symbol)
    lo, hi = parsed.period
    return {"total": len(keys), "new": len(keys) - len(saved), "linked": linked,
            "unlinked": unlinked, "unlinked_symbols": sorted(unlinked_syms),
            "from": lo, "to": hi,
            "buys": sum(1 for t in parsed.trades if t.side == "buy"),
            "sells": sum(1 for t in parsed.trades if t.side == "sell")}


def apply_import(parsed: TradebookParse) -> int:
    """Save new trades (one database transaction). Returns trades added."""
    conn = get_connection()
    try:
        with conn:
            maps = _targets(conn)
            added = 0
            for t in parsed.trades:
                atype, aid = _link(t.symbol, t.isin, maps)
                added += txn_model.insert_many(conn, atype, aid, [t.to_txn()], [t.key],
                                               txn_model.SRC_ZERODHA_TB, isin=t.isin,
                                               name=t.symbol)
            relink(conn)
        return added
    finally:
        conn.close()


def relink(conn=None) -> int:
    """Link saved tradebook rows that have no asset yet (stock added after the trades)."""
    own = conn is None
    if own:
        conn = get_connection()
    try:
        maps = _targets(conn)
        n = 0
        rows = conn.execute("SELECT id, name, isin FROM asset_transactions "
                            "WHERE source = ? AND asset_id IS NULL",
                            (txn_model.SRC_ZERODHA_TB,)).fetchall()
        for r in rows:
            atype, aid = _link((r["name"] or "").upper(), (r["isin"] or "").upper(), maps)
            if aid:
                conn.execute("UPDATE asset_transactions SET asset_type = ?, asset_id = ? "
                             "WHERE id = ?", (atype, aid, r["id"]))
                n += 1
        if own:
            conn.commit()
        return n
    finally:
        if own:
            conn.close()


def write_sample_file(path: str) -> None:
    """A tradebook in Console's XLSX layout, with dummy trades."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    bold = Font(bold=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Equity"
    ws.cell(row=7, column=2, value="Client ID").font = bold
    ws.cell(row=7, column=3, value="AB1234")
    ws.cell(row=9, column=2, value="Tradebook for Equity from 2025-04-01 to 2026-03-31").font = bold
    for c, h in enumerate(TRADEBOOK_HEADERS, start=2):
        ws.cell(row=14, column=c, value=h).font = bold
    rows = [
        ["INFY", "INE009A01021", "2025-04-03", "NSE", "EQ", "EQ", "buy", "false", 10, 1450.5,
         "1001", "1300000000000001", "2025-04-03T09:20:11"],
        ["GOLDBEES", "INF204KB17I5", "2025-06-10", "NSE", "EQ", "EQ", "buy", "false", 100, 78.4,
         "1002", "1300000000000002", "2025-06-10T10:02:45"],
        ["INFY", "INE009A01021", "2026-01-15", "NSE", "EQ", "EQ", "sell", "false", 4, 1610.0,
         "1003", "1300000000000003", "2026-01-15T14:11:09"],
    ]
    for r, row in enumerate(rows, start=15):
        for c, v in enumerate(row, start=2):
            ws.cell(row=r, column=c, value=v)
    for col in "BCDEFGHIJKLMN":
        ws.column_dimensions[col].width = 16
    wb.save(path)
