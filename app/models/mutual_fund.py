"""Shared mutual fund CRUD (debt, equity, gold categories)."""

from datetime import datetime
from app.core.database import get_connection


def _now() -> str:
    return datetime.now().isoformat()


def get_by_category(category: str, active_only: bool = True) -> list[dict]:
    conn = get_connection()
    try:
        q = "SELECT * FROM mutual_funds WHERE fund_category = ?"
        params = [category]
        if active_only:
            q += " AND is_active = 1"
        q += " ORDER BY fund_name"
        return [dict(r) for r in conn.execute(q, params).fetchall()]
    finally:
        conn.close()


def get_all_active() -> list[dict]:
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM mutual_funds WHERE is_active = 1 ORDER BY fund_category, fund_name"
        ).fetchall()]
    finally:
        conn.close()


def get_by_id(fund_id: int) -> dict | None:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM mutual_funds WHERE id = ?", (fund_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def add(data: dict) -> int:
    now = _now()
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO mutual_funds (fund_name, amfi_code, fund_category, units, avg_nav, "
            "purchase_value, current_nav, current_value, purchase_date, folio_number, is_active, notes, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                data["fund_name"], data.get("amfi_code", ""), data["fund_category"],
                data.get("units", 0), data.get("avg_nav", 0), data.get("purchase_value", 0),
                data.get("current_nav", 0), data.get("current_value"),
                data.get("purchase_date", ""),
                data.get("folio_number", ""), data.get("notes", ""), now, now,
            ),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def update(fund_id: int, data: dict) -> None:
    now = _now()
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE mutual_funds SET fund_name=?, amfi_code=?, fund_category=?, units=?, avg_nav=?, "
            "purchase_value=?, current_nav=?, current_value=?, purchase_date=?, folio_number=?, is_active=?, notes=?, updated_at=? "
            "WHERE id=?",
            (
                data["fund_name"], data.get("amfi_code", ""), data["fund_category"],
                data.get("units", 0), data.get("avg_nav", 0), data.get("purchase_value", 0),
                data.get("current_nav", 0), data.get("current_value"),
                data.get("purchase_date", ""),
                data.get("folio_number", ""), data.get("is_active", 1),
                data.get("notes", ""), now, fund_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def update_nav(fund_id: int, new_nav: float) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE mutual_funds SET current_nav = ?, updated_at = ? WHERE id = ?",
            (new_nav, _now(), fund_id),
        )
        conn.commit()
    finally:
        conn.close()


def delete(fund_id: int) -> None:
    conn = get_connection()
    try:
        conn.execute("DELETE FROM asset_transactions WHERE asset_type = 'mutual_fund' "
                     "AND asset_id = ?", (fund_id,))
        conn.execute("DELETE FROM mutual_funds WHERE id = ?", (fund_id,))
        conn.commit()
    finally:
        conn.close()


def get_all() -> list[dict]:
    """Every mutual fund row, active and inactive."""
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM mutual_funds ORDER BY fund_category, fund_name"
        ).fetchall()]
    finally:
        conn.close()


def apply_cas_import(new_rows: list[dict], updates: list[tuple[int, dict]],
                     inactivate_ids: list[int], conn=None) -> dict:
    """Insert, update and deactivate funds from a CAS upload in one transaction.

    Pass `conn` to join a caller's transaction (the caller commits and closes it).
    Returns counts {"added", "updated", "inactivated"} and "new_ids" (same order as new_rows).
    """
    from contextlib import nullcontext
    now = _now()
    own = conn is None
    if own:
        conn = get_connection()
    try:
        with (conn if own else nullcontext()):
            new_ids = []
            for d in new_rows:
                cur = conn.execute(
                    "INSERT INTO mutual_funds (fund_name, amfi_code, fund_category, units, avg_nav, "
                    "purchase_value, current_nav, current_value, purchase_date, folio_number, "
                    "is_active, notes, statement_date, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (d["fund_name"], d.get("amfi_code", ""), d["fund_category"],
                     d.get("units", 0), d.get("avg_nav", 0), d.get("purchase_value", 0),
                     d.get("current_nav", 0), d.get("current_value"), d.get("purchase_date", ""),
                     d.get("folio_number", ""), d.get("is_active", 1), d.get("notes", ""),
                     d.get("statement_date"), now, now),
                )
                new_ids.append(cur.lastrowid)
            for fund_id, d in updates:
                conn.execute(
                    "UPDATE mutual_funds SET fund_name=?, amfi_code=?, fund_category=?, units=?, "
                    "avg_nav=?, purchase_value=?, current_nav=?, current_value=?, purchase_date=?, "
                    "folio_number=?, is_active=?, notes=?, statement_date=?, updated_at=? "
                    "WHERE id=?",
                    (d["fund_name"], d.get("amfi_code", ""), d["fund_category"],
                     d.get("units", 0), d.get("avg_nav", 0), d.get("purchase_value", 0),
                     d.get("current_nav", 0), d.get("current_value"), d.get("purchase_date", ""),
                     d.get("folio_number", ""), d.get("is_active", 1), d.get("notes", ""),
                     d.get("statement_date"), now, fund_id),
                )
            for fund_id in inactivate_ids:
                conn.execute(
                    "UPDATE mutual_funds SET is_active = 0, updated_at = ? WHERE id = ?",
                    (now, fund_id),
                )
        return {"added": len(new_rows), "updated": len(updates),
                "inactivated": len(inactivate_ids), "new_ids": new_ids}
    finally:
        if own:
            conn.close()
