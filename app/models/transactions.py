"""Dated buy/sell transactions for mutual funds and stocks (the input for XIRR).

Rows come from CAS statements (CAMS PDF, MF Central Excel) and the Zerodha tradebook.
Uploads may overlap or repeat, so every row carries a dedup_key and is inserted with
INSERT OR IGNORE: uploading the same period twice, or a CAMS PDF and an MF Central file
covering the same months, never doubles a transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.core.database import get_connection

ASSET_MF = "mutual_fund"
ASSET_STOCK = "stock"

# Transaction types
BUY = "BUY"            # purchase, SIP, switch-in: cash out
SELL = "SELL"          # redemption, switch-out: cash in
CHARGE = "CHARGE"      # stamp duty, STT, TDS: cash out
DIVIDEND = "DIVIDEND"  # dividend / IDCW paid out: cash in
REINVEST = "REINVEST"  # dividend reinvested: units, no cash
BONUS = "BONUS"        # bonus / merger / split units: no cash

SRC_CAMS_PDF = "cams_pdf"
SRC_MFC_EXCEL = "mfcentral_excel"
SRC_ZERODHA_TB = "zerodha_tradebook"


@dataclass
class Txn:
    """One parsed transaction, before it is linked to a saved asset."""
    date: str              # YYYY-MM-DD
    txn_type: str
    amount: float          # positive
    units: float = 0.0     # signed
    price: float | None = None
    description: str = ""


def classify_mf(description: str, units: float, amount: float) -> str | None:
    """Transaction type for a CAS row, or None for information-only rows."""
    d = (description or "").lower()
    words = set(d.replace("*", " ").split())
    if not units and amount and ("stamp duty" in d or words & {"stt", "tds"}):
        return CHARGE      # redemptions say "less STT" too, so units must be zero here
    if units > 0:
        if "reinvest" in d:
            return REINVEST
        if not amount or any(w in d for w in ("bonus", "merger", "consolidation", "split")):
            return BONUS
        return BUY
    if units < 0:
        return SELL
    if amount and any(w in d for w in ("dividend", "idcw", "payout")):
        return DIVIDEND
    return None


def cash_flow(txn_type: str, amount: float) -> float:
    """Investor's cash flow: negative = money invested, positive = money received."""
    if txn_type in (BUY, CHARGE):
        return -abs(amount)
    if txn_type in (SELL, DIVIDEND):
        return abs(amount)
    return 0.0


def dedup_keys(prefix: str, txns: list[Txn]) -> list[str]:
    """Stable keys for a list of transactions of one asset.

    Unit-bearing rows are keyed on units (identical in CAMS and MF Central; amounts differ
    because MF Central nets stamp duty), other rows on amount. Identical rows on the same
    day (e.g. two equal SIP instalments) get an occurrence number, so both are kept.
    """
    seen: dict[str, int] = {}
    keys = []
    for t in txns:
        side = "in" if t.txn_type in (BUY, REINVEST, BONUS) else (
            "out" if t.txn_type == SELL else t.txn_type.lower())
        val = f"u{abs(t.units):.3f}" if t.units else f"a{abs(t.amount):.2f}"
        base = f"{prefix}|{t.date}|{side}|{val}"
        seen[base] = seen.get(base, 0) + 1
        keys.append(f"{base}#{seen[base]}")
    return keys


def mf_key_prefix(fund_id: int) -> str:
    return f"mf:{fund_id}"


def insert_many(conn, asset_type: str, asset_id: int | None, txns: list[Txn], keys: list[str],
                source: str, folio: str = "", isin: str = "", name: str = "") -> int:
    """INSERT OR IGNORE the rows inside the caller's transaction. Returns rows added."""
    now = datetime.now().isoformat()
    added = 0
    for t, key in zip(txns, keys):
        cur = conn.execute(
            "INSERT OR IGNORE INTO asset_transactions (asset_type, asset_id, folio_number, isin, "
            "name, txn_date, txn_type, amount, units, price, description, source, dedup_key, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (asset_type, asset_id, folio or "", isin or "", (name or "")[:200], t.date,
             t.txn_type, round(abs(t.amount), 2), round(t.units, 4), t.price,
             (t.description or "")[:200], source, key, now),
        )
        added += cur.rowcount
    return added


def existing_keys(keys: list[str]) -> set[str]:
    """Which of these keys are already saved (for previews)."""
    if not keys:
        return set()
    conn = get_connection()
    try:
        found: set[str] = set()
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            q = f"SELECT dedup_key FROM asset_transactions WHERE dedup_key IN ({','.join('?' * len(chunk))})"
            found.update(r[0] for r in conn.execute(q, chunk).fetchall())
        return found
    finally:
        conn.close()


def get_all(asset_type: str | None = None) -> list[dict]:
    conn = get_connection()
    try:
        q = "SELECT * FROM asset_transactions"
        params: list = []
        if asset_type:
            q += " WHERE asset_type = ?"
            params.append(asset_type)
        q += " ORDER BY txn_date, id"
        return [dict(r) for r in conn.execute(q, params).fetchall()]
    finally:
        conn.close()


def get_for_asset(asset_type: str, asset_id: int) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM asset_transactions WHERE asset_type = ? AND asset_id = ? "
            "ORDER BY txn_date, id", (asset_type, asset_id)).fetchall()]
    finally:
        conn.close()


def delete_for_asset(conn, asset_type: str, asset_id: int) -> None:
    conn.execute("DELETE FROM asset_transactions WHERE asset_type = ? AND asset_id = ?",
                 (asset_type, asset_id))


def count_by_source() -> dict[str, int]:
    conn = get_connection()
    try:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT source, COUNT(*) FROM asset_transactions GROUP BY source").fetchall()}
    finally:
        conn.close()
