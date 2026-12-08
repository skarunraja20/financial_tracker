"""
CAS (Consolidated Account Statement) Excel import for mutual funds.

Built for the MF Central / CAMS + KFintech holdings statement exported as Excel.
Because the exact layout varies between statement versions, the parser does not
rely on fixed positions: it scans every sheet for a header row and maps columns
by their names (scheme, folio, units, cost/invested value, NAV, market value).

Flow:
    holdings = parse_cas_file(path)          # list[CasHolding], zero-invested removed
    plan     = build_import_plan(holdings)   # matches against existing funds
    result   = mf_model.apply_cas_import(...)  (called from the UI after preview)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

import pandas as pd

from app.core.constants import FUND_CATEGORY_DEBT, FUND_CATEGORY_EQUITY, FUND_CATEGORY_GOLD
from app.models import mutual_fund as mf_model
from app.models.transactions import Txn, SRC_MFC_EXCEL

_MAX_BYTES = 50 * 1024 * 1024
_HEADER_SCAN_ROWS = 60


# ── Column aliases (compared after _norm()) ─────────────────────────────────

_ALIASES: dict[str, list[str]] = {
    "scheme": ["scheme name", "scheme", "fund name", "scheme description",
               "schemename", "scheme details", "mutual fund scheme", "fund"],
    "amc": ["amc name", "amc", "fund house", "mutual fund", "amc code"],
    "folio": ["folio no", "folio number", "folio", "foliono", "folio num", "folio no s"],
    "isin": ["isin", "isin no", "isin code", "scheme isin"],
    "amfi": ["amfi code", "amfi", "amfi scheme code"],
    "units": ["units", "closing units", "unit balance", "balance units", "closing balance units",
              "no of units", "closing balance", "unit", "total units", "current units",
              "closing unit balance", "units held"],
    "cost": ["cost value", "invested value", "investment value", "invested amount", "total cost",
             "cost", "purchase value", "amount invested", "total invested", "investment amount",
             "invested", "cost of investment", "total investment", "investment cost",
             "cost value inr", "invested value inr", "purchase cost"],
    "nav": ["nav", "current nav", "latest nav", "nav value", "nav inr", "nav rs",
            "market nav", "closing nav"],
    "nav_date": ["nav date", "valuation date", "as on date", "nav as on"],
    "value": ["market value", "current value", "valuation", "market value inr", "current market value",
              "market value rs", "current value inr", "value", "present value", "valuation inr",
              "current valuation"],
    "category": ["scheme category", "asset class", "category", "asset type", "scheme type",
                 "fund type", "type", "asset category", "sub category", "scheme sub category",
                 "fund category"],
}

# Substring fallbacks when no exact alias matched: (field, must contain, must not contain)
_CONTAINS: list[tuple[str, list[str], list[str]]] = [
    ("scheme", ["scheme"], ["code", "category", "type", "isin"]),
    ("folio", ["folio"], []),
    ("isin", ["isin"], []),
    ("units", ["unit"], ["nav", "price", "value", "date"]),
    ("cost", ["cost"], ["nav", "date"]),
    ("cost", ["invest"], ["nav", "date", "unit"]),
    ("value", ["market value"], ["date"]),
    ("value", ["current value"], ["date"]),
    ("nav_date", ["nav", "date"], []),
    ("nav", ["nav"], ["date", "avg", "average", "purchase"]),
]


@dataclass
class CasHolding:
    fund_name: str
    folio_number: str
    units: float
    invested: float
    current_nav: float
    market_value: float | None
    isin: str = ""
    amfi_code: str = ""
    amc: str = ""
    nav_date: str = ""
    category: str = FUND_CATEGORY_EQUITY
    category_source: str = "name"   # "statement" | "name"
    transactions: list[Txn] = field(default_factory=list)
    opening_units: float = 0.0      # units held before the statement period (no dates)


@dataclass
class ParseResult:
    holdings: list[CasHolding]
    skipped_zero: list[str] = field(default_factory=list)   # fund names with invested == 0
    sheet_name: str = ""
    warnings: list[str] = field(default_factory=list)
    # Every folio in the statement, including fully redeemed (zero) ones. A CAS belongs to
    # one investor, so only these folios are synced; other folios (e.g. a spouse's) are
    # left untouched.
    folios: set[str] = field(default_factory=set)
    # Fully redeemed funds that have transactions in the statement period. Not shown as
    # holdings, but their history is saved (as inactive funds) so portfolio XIRR sees it.
    history_only: list[CasHolding] = field(default_factory=list)
    period_from: str = ""            # YYYY-MM-DD
    period_to: str = ""
    source: str = SRC_MFC_EXCEL      # transactions source tag
    unmatched_txn_schemes: list[str] = field(default_factory=list)
    # Transactions whose scheme is held in several folios (MF Central has no folio column):
    # (scheme name, txns, candidate holdings). Resolved against saved data by
    # resolve_ambiguous() before planning.
    ambiguous: list[tuple[str, list[Txn], list[CasHolding]]] = field(default_factory=list)
    # Zero-balance holdings, kept so ambiguous transactions can be assigned to them
    zero_holdings: list[CasHolding] = field(default_factory=list)

    @property
    def txn_count(self) -> int:
        return sum(len(h.transactions) for h in self.holdings + self.history_only)


@dataclass
class PlanRow:
    holding: CasHolding
    existing_id: int | None      # None → new fund
    category: str                # final category to save
    suggested: bool = False      # True → linked by name similarity, user should confirm
    stale: bool = False          # saved figures come from a newer statement: keep them


@dataclass
class ImportPlan:
    rows: list[PlanRow]
    to_inactivate: list[dict]    # existing active funds not present in this CAS


# ── Helpers ─────────────────────────────────────────────────────────────────

def _norm(text) -> str:
    """Lower-case, collapse punctuation to single spaces."""
    s = str(text or "").strip().lower()
    s = s.replace("₹", " ").replace("(rs.)", " rs ").replace("(inr)", " inr ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return s.strip()


def _norm_name(name: str) -> str:
    """Normalise a scheme name for matching (drop plan/option noise words)."""
    s = _norm(name)
    s = re.sub(r"\b(formerly|erstwhile)\b.*$", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_folio(folio: str) -> str:
    return re.sub(r"[^0-9a-z]", "", str(folio or "").lower())


def _is_blank(val) -> bool:
    if val is None:
        return True
    try:
        if pd.isna(val):
            return True
    except (TypeError, ValueError):
        pass
    return str(val).strip() == ""


def _to_float(val) -> float | None:
    """Parse '1,23,456.78', '₹ 1,000', '(500.00)', '-' etc. Returns None if not numeric."""
    if _is_blank(val):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"(?i)rs\.?|inr|₹|,|\s|\(|\)", "", s)
    if s in ("", "-", "--", "na", "n/a", "NA"):
        return None
    try:
        num = float(s)
    except ValueError:
        return None
    return -num if neg else num


def _to_text(val) -> str:
    if _is_blank(val):
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))          # folio 12345678.0 → "12345678"
    return str(val).strip()


def _to_date_text(val) -> str:
    if _is_blank(val):
        return ""
    try:
        return pd.to_datetime(val, dayfirst=True).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return str(val).strip()


# ── Category classification ─────────────────────────────────────────────────

_GOLD_WORDS = ["gold", "silver", "precious metal"]
_EQUITY_OVERRIDES = ["equity savings", "elss", "tax saver", "taxsaver", "long term equity",
                     "aggressive hybrid", "balanced advantage", "dynamic asset allocation",
                     "multi asset"]
_DEBT_WORDS = ["liquid", "overnight", "money market", "gilt", "ultra short", "low duration",
               "short duration", "short term", "medium duration", "medium term", "long duration",
               "dynamic bond", "corporate bond", "credit risk", "banking psu", "banking and psu",
               "banking psu debt", "floater", "floating rate", "income", "treasury",
               "fixed maturity", "fmp", "arbitrage", "conservative hybrid", "savings fund",
               "bond", "debt", "target maturity", "sdl", "psu bond", "g sec", "gsec",
               "constant maturity", "cash fund", "duration fund"]


def classify(text: str) -> str | None:
    """Return a fund category from a category label or scheme name, or None if no signal."""
    s = _norm(text)
    if not s:
        return None
    if any(w in s for w in _GOLD_WORDS):
        return FUND_CATEGORY_GOLD
    if any(w in s for w in _EQUITY_OVERRIDES):
        return FUND_CATEGORY_EQUITY
    if "equity" in s:
        return FUND_CATEGORY_EQUITY
    if any(re.search(rf"\b{re.escape(w)}\b", s) for w in _DEBT_WORDS):
        return FUND_CATEGORY_DEBT
    if any(w in s for w in ["cap", "index", "nifty", "sensex", "flexi", "multi cap", "focused",
                            "value", "contra", "dividend yield", "sectoral", "thematic",
                            "hybrid", "etf", "fof", "fund of fund", "infrastructure",
                            "pharma", "technology", "banking", "consumption", "manufacturing"]):
        return FUND_CATEGORY_EQUITY
    return None


# ── File reading ────────────────────────────────────────────────────────────

def _read_sheets(filepath: str) -> dict[str, pd.DataFrame]:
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
        if lower.endswith(".xlsx") or lower.endswith(".xlsm"):
            return pd.read_excel(filepath, sheet_name=None, header=None, dtype=object,
                                 engine="openpyxl")
        if lower.endswith(".xls"):
            return _read_xls(filepath)
    except ValueError:
        raise
    except Exception as exc:
        msg = str(exc).lower()
        if "encrypt" in msg or "password" in msg or "not a zip file" in msg or "cfb" in msg:
            raise ValueError(
                "This file looks password-protected or is not a valid Excel workbook.\n\n"
                "Open it in Excel (enter the statement password if asked), then use "
                "File → Save As → 'Excel Workbook (*.xlsx)' and upload that copy."
            ) from exc
        raise ValueError(f"Could not read the file: {exc}") from exc
    raise ValueError("Unsupported file type. Upload an .xlsx, .xls or .csv file.")


def _read_xls(filepath: str) -> dict[str, pd.DataFrame]:
    # Some portals serve HTML tables with an .xls extension.
    with open(filepath, "rb") as fh:
        head = fh.read(512).lstrip().lower()
    if head.startswith(b"<"):
        try:
            tables = pd.read_html(filepath)
        except Exception as exc:
            raise ValueError(
                "Could not read this .xls file. Open it in Excel and save it as .xlsx, "
                f"then upload again.\n\nDetails: {exc}"
            ) from exc
        return {f"Table {i + 1}": _html_table_to_raw(t) for i, t in enumerate(tables)}
    try:
        import xlrd  # noqa: F401
    except ImportError:
        raise ValueError(
            "Old-format .xls files need the 'xlrd' package, which is not installed.\n\n"
            "Open the file in Excel and save it as 'Excel Workbook (*.xlsx)', then upload that copy."
        )
    return pd.read_excel(filepath, sheet_name=None, header=None, dtype=object, engine="xlrd")


def _html_table_to_raw(df: pd.DataFrame) -> pd.DataFrame:
    """Turn a parsed HTML table back into header=None form so header detection still works."""
    header = [" ".join(map(str, c)) if isinstance(c, tuple) else str(c) for c in df.columns]
    raw = pd.DataFrame([header] + df.astype(object).values.tolist())
    return raw


# ── Header detection ────────────────────────────────────────────────────────

def _map_header(cells: list) -> dict[str, int]:
    names = [_norm(c) for c in cells]
    mapping: dict[str, int] = {}
    used: set[int] = set()

    # 1) exact alias matches, in alias priority order
    for fld, aliases in _ALIASES.items():
        for alias in aliases:
            for idx, name in enumerate(names):
                if idx not in used and name == alias:
                    mapping[fld] = idx
                    used.add(idx)
                    break
            if fld in mapping:
                break

    # 2) substring fallbacks
    for fld, must, must_not in _CONTAINS:
        if fld in mapping:
            continue
        for idx, name in enumerate(names):
            if idx in used or not name:
                continue
            if all(m in name for m in must) and not any(n in name for n in must_not):
                mapping[fld] = idx
                used.add(idx)
                break
    return mapping


def _find_header(df: pd.DataFrame) -> tuple[int, dict[str, int]] | None:
    best: tuple[int, dict[str, int]] | None = None
    best_score = 0
    for r in range(min(_HEADER_SCAN_ROWS, len(df))):
        cells = df.iloc[r].tolist()
        names = {_norm(c) for c in cells}
        if any("transaction" in n for n in names):
            continue      # transaction-history table, not holdings
        mapping = _map_header(cells)
        if "scheme" not in mapping:
            continue
        score = sum(k in mapping for k in ("units", "cost", "value", "nav", "folio"))
        if score >= 2 and score > best_score:
            best, best_score = (r, mapping), score
    return best


# ── Parsing ─────────────────────────────────────────────────────────────────

def parse_cas_file(filepath: str) -> ParseResult:
    """Read a CAS Excel/CSV file and return holdings with non-zero invested value."""
    sheets = _read_sheets(filepath)

    found: list[tuple[str, pd.DataFrame, int, dict[str, int]]] = []
    for name, df in sheets.items():
        if df is None or df.empty:
            continue
        hit = _find_header(df)
        if hit:
            found.append((name, df, hit[0], hit[1]))

    if not found:
        sample = []
        for name, df in sheets.items():
            if df is not None and not df.empty:
                first = [str(c) for c in df.iloc[0].tolist() if not _is_blank(c)][:8]
                sample.append(f"{name}: {', '.join(first)}")
        raise ValueError(
            "Could not find a holdings table in this file.\n\n"
            "Expected column headers such as 'Scheme Name', 'Folio No', 'Units', "
            "'Cost Value' / 'Invested Value', 'NAV' and 'Market Value'.\n\n"
            "First row of each sheet:\n" + "\n".join(sample[:5])
        )

    warnings: list[str] = []
    holdings: dict[tuple[str, str], CasHolding] = {}
    skipped_zero: list[str] = []
    sheet_names: list[str] = []
    seen_cost_col = False

    for sheet_name, df, header_row, cols in found:
        if "cost" not in cols:
            warnings.append(f"Sheet '{sheet_name}' has no invested/cost column; skipped.")
            continue
        seen_cost_col = True
        sheet_names.append(sheet_name)

        def cell(row, fld):
            idx = cols.get(fld)
            return row[idx] if idx is not None and idx < len(row) else None

        current_amc = ""
        for r in range(header_row + 1, len(df)):
            row = df.iloc[r].tolist()
            scheme = _to_text(cell(row, "scheme"))
            units = _to_float(cell(row, "units"))
            cost = _to_float(cell(row, "cost"))
            value = _to_float(cell(row, "value"))

            if not scheme:
                continue
            if units is None and cost is None and value is None:
                # Section heading row (e.g. AMC name) — remember it, move on
                current_amc = scheme
                continue
            if re.search(r"\b(grand\s+)?total\b", scheme, re.IGNORECASE):
                continue

            nav = _to_float(cell(row, "nav"))
            units = units or 0.0
            cost = cost or 0.0
            if not nav and value and units:
                nav = value / units

            folio = _to_text(cell(row, "folio"))
            label_cat = classify(_to_text(cell(row, "category")))
            name_cat = classify(scheme)
            if name_cat == FUND_CATEGORY_GOLD:
                # Statements often label gold FoFs as "DEBT"/"OTHER" — the name is more reliable
                category, source = FUND_CATEGORY_GOLD, "name"
            elif label_cat:
                category, source = label_cat, "statement"
            else:
                category, source = name_cat or FUND_CATEGORY_EQUITY, "name"

            key = (_norm_folio(folio), _norm_name(scheme))
            if key in holdings:
                h = holdings[key]   # same scheme+folio split across rows (e.g. demat + SOA)
                h.units += units
                h.invested += cost
                if value is not None:
                    h.market_value = (h.market_value or 0.0) + value
                continue

            holdings[key] = CasHolding(
                fund_name=scheme,
                folio_number=folio,
                units=units,
                invested=cost,
                current_nav=nav or 0.0,
                market_value=value,
                isin=_to_text(cell(row, "isin")).upper(),
                amfi_code=_to_text(cell(row, "amfi")),
                amc=_to_text(cell(row, "amc")) or current_amc,
                nav_date=_to_date_text(cell(row, "nav_date")),
                category=category,
                category_source=source,
            )

    if not seen_cost_col:
        raise ValueError(
            "The holdings table has no invested / cost value column, so funds with zero "
            "investment cannot be filtered out.\n\nDownload the CAS version that includes "
            "'Cost Value' or 'Invested Value'."
        )

    period_from, period_to = _find_period(sheets)
    for h in holdings.values():
        if not h.nav_date:
            h.nav_date = period_to
    unmatched, ambiguous = _attach_transactions(sheets, holdings, warnings)

    result = ParseResult(holdings=[], sheet_name=", ".join(sheet_names), warnings=warnings,
                         folios={f for f, _name in holdings if f}, period_from=period_from,
                         period_to=period_to, unmatched_txn_schemes=unmatched,
                         ambiguous=ambiguous)
    for h in holdings.values():
        if abs(h.invested) < 0.005:
            result.zero_holdings.append(h)
        else:
            result.holdings.append(h)
    result.holdings.sort(key=lambda h: (h.category, h.fund_name.lower()))
    # Schemes only in the transaction sheet (e.g. fully redeemed, folio not listed)
    for name, txns in unmatched.items():
        result.history_only.append(CasHolding(
            fund_name=name, folio_number="", units=0.0, invested=0.0, current_nav=0.0,
            market_value=0.0, category=classify(name) or FUND_CATEGORY_EQUITY,
            transactions=txns))
    _split_zero(result)
    return result


def _split_zero(result: ParseResult) -> None:
    """Zero-balance holdings with transactions become history-only; the rest are skipped."""
    for h in result.zero_holdings:
        if h.transactions:
            if h not in result.history_only:
                result.history_only.append(h)
        elif h.fund_name not in result.skipped_zero:
            result.skipped_zero.append(h.fund_name)


def _find_period(sheets: dict[str, pd.DataFrame]) -> tuple[str, str]:
    """'From Date' / 'To Date' label cells in the investor block at the top."""
    found = {"from date": "", "to date": ""}
    for df in sheets.values():
        if df is None or df.empty:
            continue
        for r in range(min(15, len(df))):
            row = df.iloc[r].tolist()
            for c, val in enumerate(row[:-1]):
                key = _norm(val)
                if key in found and not found[key]:
                    found[key] = _to_date_text(row[c + 1])
        if all(found.values()):
            break
    return found["from date"], found["to date"]


def _find_txn_header(df: pd.DataFrame) -> tuple[int, dict[str, int]] | None:
    for r in range(min(_HEADER_SCAN_ROWS, len(df))):
        names = [_norm(c) for c in df.iloc[r].tolist()]
        cols: dict[str, int] = {}
        for idx, name in enumerate(names):
            if "scheme" in name and "scheme" not in cols:
                cols["scheme"] = idx
            elif "description" in name or name in ("transaction", "transaction type"):
                cols.setdefault("desc", idx)
            elif name in ("date", "transaction date", "txn date"):
                cols.setdefault("date", idx)
            elif name in ("units", "unit"):
                cols.setdefault("units", idx)
            elif name in ("amount", "amount inr", "amount rs"):
                cols.setdefault("amount", idx)
            elif name in ("nav", "price", "nav inr"):
                cols.setdefault("nav", idx)
            elif "folio" in name:
                cols.setdefault("folio", idx)
        if {"scheme", "desc", "date", "units", "amount"} <= cols.keys():
            return r, cols
    return None


def _attach_transactions(sheets: dict[str, pd.DataFrame],
                         holdings: dict[tuple[str, str], CasHolding],
                         warnings: list[str]):
    """Read the 'Transaction Details' table and attach rows to their holdings.

    MF Central lists transactions by scheme name only (no folio). Rows of a scheme held in
    several folios are returned as ambiguous for resolve_ambiguous(). Returns
    (unmatched: {scheme name: txns}, ambiguous: [(scheme, txns, candidates)]).
    """
    from app.models.transactions import classify_mf

    by_name: dict[str, list[CasHolding]] = {}
    for (folio, name), h in holdings.items():
        by_name.setdefault(name, []).append(h)
    unmatched: dict[str, list[Txn]] = {}
    ambiguous: dict[str, tuple[list[Txn], list[CasHolding]]] = {}

    for _sheet, df in sheets.items():
        if df is None or df.empty:
            continue
        hit = _find_txn_header(df)
        if not hit:
            continue
        header_row, cols = hit
        for r in range(header_row + 1, len(df)):
            row = df.iloc[r].tolist()
            get = lambda f: row[cols[f]] if f in cols and cols[f] < len(row) else None
            scheme = _to_text(get("scheme"))
            date = _to_date_text(get("date"))
            if not scheme or not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
                continue
            units = _to_float(get("units")) or 0.0
            amount = _to_float(get("amount")) or 0.0
            desc = _to_text(get("desc"))
            ttype = classify_mf(desc, units, amount)
            if ttype is None:
                continue
            key_name = _norm_name(scheme)
            cands = by_name.get(key_name, [])
            folio = _norm_folio(_to_text(get("folio")))
            if folio:
                cands = [h for h in cands if _norm_folio(h.folio_number) == folio] or cands
            txn = Txn(date=date, txn_type=ttype, amount=abs(amount), units=units,
                      price=_to_float(get("nav")), description=desc)
            if not cands:
                unmatched.setdefault(scheme.strip(), []).append(txn)
            elif len(cands) > 1:
                ambiguous.setdefault(scheme.strip(), ([], cands))[0].append(txn)
            else:
                cands[0].transactions.append(txn)

    if unmatched:
        warnings.append(f"{len(unmatched)} scheme(s) appear only in the transaction sheet "
                        "(no folio). Their transactions are kept for XIRR: "
                        + ", ".join(list(unmatched)[:3]))
    return unmatched, [(name, t, c) for name, (t, c) in ambiguous.items()]


def resolve_ambiguous(parsed: ParseResult) -> None:
    """Assign transactions of schemes held in several folios (MF Central Excel only).

    1. Rows already saved for one of the folios (e.g. from a CAMS PDF) are duplicates and
       are attached there, where INSERT OR IGNORE skips them.
    2. If the remaining rows net to zero units and a zero-balance folio exists, they were
       bought and sold in that folio.
    3. Otherwise they go to the folio with the most units, with a warning.
    """
    from app.models import transactions as txn_model

    existing = mf_model.get_all()
    for name, txns, cands in parsed.ambiguous:
        fund_ids = {id(h): _match_existing_id(h, existing) for h in cands}
        remaining = []
        for t in txns:
            placed = False
            for h in cands:
                fid = fund_ids[id(h)]
                if fid is None:
                    continue
                trial = h.transactions + [t]
                key = txn_model.dedup_keys(txn_model.mf_key_prefix(fid), trial)[-1]
                if txn_model.existing_keys([key]):
                    h.transactions.append(t)
                    placed = True
                    break
            if not placed:
                remaining.append(t)
        if not remaining:
            continue
        zero = [h for h in cands if abs(h.units) < 0.0005]
        if zero and abs(sum(t.units for t in remaining)) < 0.0005:
            zero[0].transactions.extend(remaining)
        else:
            max(cands, key=lambda h: h.units).transactions.extend(remaining)
            parsed.warnings.append(
                f"'{name}' is held in more than one folio; {len(remaining)} transaction(s) "
                "could not be matched to a folio and were assigned to the one with the most "
                "units. Upload a CAMS PDF for exact folio details.")
    parsed.ambiguous = []
    _split_zero(parsed)


def _match_existing_id(h: CasHolding, existing: list[dict]) -> int | None:
    folio, name = _norm_folio(h.folio_number), _norm_name(h.fund_name)
    for f in existing:
        if _norm_folio(f.get("folio_number")) == folio and _norm_name(f["fund_name"]) == name:
            return f["id"]
    return None


# ── Matching against existing funds ─────────────────────────────────────────

def build_import_plan(holdings: list[CasHolding],
                      cas_folios: set[str] | None = None,
                      period_to: str = "") -> ImportPlan:
    """Match CAS holdings to existing funds.

    Funds are matched by folio + scheme, so the same scheme under different folios (e.g.
    you and your spouse) stays separate. Only funds whose folio is in this CAS
    (`cas_folios`, normalised; defaults to the holdings' folios) can be marked inactive,
    and never from a statement older than the one their figures came from.
    """
    if cas_folios is None:
        cas_folios = {_norm_folio(h.folio_number) for h in holdings if h.folio_number}
    existing = mf_model.get_all()           # active and inactive
    by_key: dict[tuple[str, str], dict] = {}
    by_name: dict[str, list[dict]] = {}
    for f in existing:
        by_key[(_norm_folio(f.get("folio_number")), _norm_name(f["fund_name"]))] = f
        by_name.setdefault(_norm_name(f["fund_name"]), []).append(f)

    matched_ids: set[int] = set()
    rows: list[PlanRow] = []
    for h in holdings:
        key = (_norm_folio(h.folio_number), _norm_name(h.fund_name))
        match = by_key.get(key)
        if match is None:
            # Fund added manually without a folio → match on name alone if unambiguous
            candidates = [f for f in by_name.get(key[1], [])
                          if not _norm_folio(f.get("folio_number")) and f["id"] not in matched_ids]
            if len(candidates) == 1:
                match = candidates[0]
        if match is not None and match["id"] in matched_ids:
            match = None
        if match is not None:
            matched_ids.add(match["id"])
            rows.append(PlanRow(h, match["id"], match["fund_category"],
                                stale=_is_stale(match, h.nav_date)))
        else:
            rows.append(PlanRow(h, None, h.category))

    _suggest_links(rows, existing, matched_ids)

    to_inactivate = [f for f in existing if f["is_active"] and f["id"] not in matched_ids
                     and not is_demat_holding(f)
                     and _norm_folio(f.get("folio_number")) in cas_folios
                     and not _is_stale(f, period_to)]
    return ImportPlan(rows=rows, to_inactivate=to_inactivate)


def _is_stale(fund: dict, statement_date: str) -> bool:
    """True when the saved figures are from a newer statement than this one."""
    saved = fund.get("statement_date") or ""
    return bool(saved and statement_date and saved > statement_date)


_NOISE_WORDS = {"fund", "direct", "plan", "growth", "option", "regular", "the", "of", "and",
                "dir", "gr", "g", "idcw", "dividend", "payout", "reinvestment", "scheme",
                "index", "nifty", "mutual", "mf"}
_SPELLING = {"guilt": "gilt", "nxt": "next", "idx": "index", "flexicap": "flexi cap"}


def _key_tokens(name: str) -> str:
    words = []
    for w in _norm_name(name).split():
        w = _SPELLING.get(w, w)
        if w not in _NOISE_WORDS:
            words.append(w)
    return " ".join(words)


def name_similarity(a: str, b: str) -> float:
    """0..1 score between two scheme names, ignoring plan/option words."""
    from difflib import SequenceMatcher
    ta, tb = set(_key_tokens(a).split()), set(_key_tokens(b).split())
    if not ta or not tb:
        return 0.0
    # Word-level Jaccard; words count as equal when nearly identical (typos like guilt/gilt).
    # Every distinguishing word ("next", "gold" …) lowers the score.
    matched = 0
    remaining = set(tb)
    for w in ta:
        best = max(remaining, key=lambda x: SequenceMatcher(None, w, x).ratio(), default=None)
        if best is not None and (best == w or (len(w) > 3 and
                                 SequenceMatcher(None, w, best).ratio() >= 0.85)):
            matched += 1
            remaining.discard(best)
    return matched / (len(ta) + len(tb) - matched)


def _suggest_links(rows: list[PlanRow], existing: list[dict], matched_ids: set[int]) -> None:
    """Link unmatched CAS funds to hand-entered funds (no folio) with a similar name."""
    candidates = [f for f in existing
                  if f["is_active"] and f["id"] not in matched_ids
                  and not _norm_folio(f.get("folio_number")) and not is_demat_holding(f)]
    pairs = []
    for i, row in enumerate(rows):
        if row.existing_id is not None:
            continue
        for f in candidates:
            score = name_similarity(row.holding.fund_name, f["fund_name"])
            if score >= 0.7:
                pairs.append((score, row.holding.invested, i, f))
    # Best score first; on ties the larger holding wins
    pairs.sort(key=lambda p: (p[0], p[1]), reverse=True)
    used_rows: set[int] = set()
    for score, _inv, i, f in pairs:
        if i in used_rows or f["id"] in matched_ids:
            continue
        rows[i].existing_id = f["id"]
        rows[i].category = f["fund_category"]
        rows[i].suggested = True
        used_rows.add(i)
        matched_ids.add(f["id"])


def is_demat_holding(fund: dict) -> bool:
    """Funds imported from a broker holdings report (e.g. gold ETFs from Zerodha).

    These never appear in an MF CAS, so a CAS upload must not mark them inactive.
    """
    return "Imported from Zerodha holdings" in (fund.get("notes") or "")


def holding_to_record(h: CasHolding, category: str, existing: dict | None,
                      stale: bool = False) -> dict:
    """Build the mutual_funds row for a holding, preserving user-entered fields on updates.

    With `stale` (an older statement than the saved one) the saved holding figures are kept
    and only the name/category may change; the statement's transactions are still added.
    """
    if existing and stale:
        rec = {k: existing.get(k) for k in (
            "fund_name", "amfi_code", "folio_number", "units", "avg_nav", "purchase_value",
            "current_nav", "current_value", "purchase_date", "notes", "is_active",
            "statement_date")}
        rec["fund_category"] = category
        return rec
    avg_nav = h.invested / h.units if h.units else 0.0
    # Store an explicit current value only when it disagrees with units × NAV, so that
    # later manual NAV updates keep recalculating the value.
    current_value = None
    if h.market_value is not None and h.market_value > 0:
        computed = h.units * h.current_nav
        if not computed or abs(computed - h.market_value) > max(1.0, 0.005 * h.market_value):
            current_value = h.market_value

    stamp = f"Imported from CAS (NAV date {h.nav_date})" if h.nav_date else "Imported from CAS"
    if existing:
        notes = existing.get("notes") or ""
        amfi = existing.get("amfi_code") or h.amfi_code
        purchase_date = existing.get("purchase_date") or ""
    else:
        extra = f"ISIN: {h.isin}" if h.isin else ""
        notes = "\n".join(x for x in (stamp, extra) if x)
        amfi = h.amfi_code
        purchase_date = ""

    return {
        "fund_name": h.fund_name[:200],
        "amfi_code": (amfi or "")[:20],
        "folio_number": h.folio_number[:30],
        "fund_category": category,
        "units": round(h.units, 4),
        "avg_nav": round(avg_nav, 4),
        "purchase_value": round(h.invested, 2),
        "current_nav": round(h.current_nav, 4),
        "current_value": round(current_value, 2) if current_value is not None else None,
        "purchase_date": purchase_date,
        "notes": notes,
        "is_active": 1,
        "statement_date": h.nav_date or None,
    }


# ── Saving holdings + transactions ──────────────────────────────────────────

def _txn_source(parsed: ParseResult) -> str:
    return parsed.source


def count_new_transactions(parsed: ParseResult, plan: ImportPlan) -> tuple[int, int]:
    """(total, not yet saved) transactions for the preview. New funds count as all new."""
    from app.models import transactions as txn_model
    total = parsed.txn_count
    keys: list[str] = []
    unknown = 0
    for row in plan.rows:
        if row.existing_id is None:
            unknown += len(row.holding.transactions)
        else:
            keys += txn_model.dedup_keys(txn_model.mf_key_prefix(row.existing_id),
                                         row.holding.transactions)
    existing = mf_model.get_all()
    for h in parsed.history_only:
        fid = _find_history_fund(h, existing)
        if fid is None:
            unknown += len(h.transactions)
        else:
            keys += txn_model.dedup_keys(txn_model.mf_key_prefix(fid), h.transactions)
    saved = len(txn_model.existing_keys(keys))
    return total, total - saved


def _find_history_fund(h: CasHolding, existing: list[dict]) -> int | None:
    """Saved fund (active or not) for a redeemed scheme: folio + name, else name alone
    when one side has no folio."""
    fid = _match_existing_id(h, existing)
    if fid is not None:
        return fid
    name, folio = _norm_name(h.fund_name), _norm_folio(h.folio_number)
    cands = [f for f in existing if _norm_name(f["fund_name"]) == name
             and (not folio or not _norm_folio(f.get("folio_number")))]
    return cands[0]["id"] if len(cands) == 1 else None


def apply_import(parsed: ParseResult,
                 new_rows: list[tuple[dict, CasHolding]],
                 updates: list[tuple[int, dict, CasHolding]],
                 inactivate_ids: list[int],
                 include_history: bool = True) -> dict:
    """Save funds and their transactions in one database transaction.

    Fully redeemed schemes with transactions (parsed.history_only) are saved as inactive
    funds so their buys and sells count towards portfolio XIRR; they stay hidden on the
    fund screens.
    """
    from app.core.database import get_connection
    from app.models import transactions as txn_model

    source = _txn_source(parsed)
    conn = get_connection()
    try:
        with conn:
            counts = mf_model.apply_cas_import([r for r, _h in new_rows],
                                               [(fid, r) for fid, r, _h in updates],
                                               inactivate_ids, conn=conn)
            linked: list[tuple[int, CasHolding]] = list(zip(counts["new_ids"],
                                                            [h for _r, h in new_rows]))
            linked += [(fid, h) for fid, _r, h in updates]

            history_added = 0
            if include_history and parsed.history_only:
                existing = [dict(r) for r in conn.execute("SELECT * FROM mutual_funds")]
                for h in parsed.history_only:
                    fid = _find_history_fund(h, existing)
                    if fid is None:
                        rec = holding_to_record(h, h.category, None)
                        rec.update(units=0, avg_nav=0, purchase_value=0, current_value=None,
                                   is_active=0, notes=(rec["notes"] + "\nFully redeemed. Kept "
                                                       "for XIRR history.").strip())
                        fid = mf_model.apply_cas_import([rec], [], [], conn=conn)["new_ids"][0]
                        history_added += 1
                        existing.append({"id": fid, "fund_name": h.fund_name,
                                         "folio_number": h.folio_number})
                    linked.append((fid, h))

            txn_added = 0
            for fid, h in linked:
                if not h.transactions:
                    continue
                keys = txn_model.dedup_keys(txn_model.mf_key_prefix(fid), h.transactions)
                txn_added += txn_model.insert_many(
                    conn, txn_model.ASSET_MF, fid, h.transactions, keys, source,
                    folio=h.folio_number, isin=h.isin, name=h.fund_name)
        counts["transactions_added"] = txn_added
        counts["history_funds_added"] = history_added
        return counts
    finally:
        conn.close()


# ── Reference template (Settings → Import File Formats) ─────────────────────

CAS_HOLDING_HEADERS = ["Scheme Name", "AMC Name", "Category", "Folio No.", "Invested Value",
                       "Current Value", "Returns", "Units"]
CAS_TRANSACTION_HEADERS = ["Scheme Name", "Transaction Description", "Date", "NAV", "Units",
                           "Amount"]


def write_template_file(path: str) -> None:
    """Write an MF Central detailed-CAS style .xlsx with dummy data, in the layout we read.

    Mirrors the real report: an investor block (rows 1-7), a summary (rows 9-10) and the
    holdings table from row 12 on 'Portfolio Details'; transactions on a second sheet.
    Values are text, as in the real download.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font

    bold = Font(bold=True)
    holdings = [
        ["Parag Parikh Flexi Cap Fund - Direct Plan Growth", "PPFAS Mutual Fund", "EQUITY",
         "12345678", "100000", "135000.00", "35000", "1400.500"],
        ["HDFC Nifty 50 Index Fund - Direct Plan", "HDFC Mutual Fund", "EQUITY",
         "23456789", "50000", "58000.00", "8000", "230.550"],
        ["SBI Gilt Fund Direct Growth", "SBI Mutual Fund", "DEBT",
         "34567890", "40000", "43200.00", "3200", "587.300"],
        ["SBI Gold Fund - Direct Plan - Growth", "SBI Mutual Fund", "DEBT",
         "34567890", "20000", "29000.00", "9000", "765.250"],
        ["Example Liquid Fund - Direct Growth (redeemed, skipped on import)", "Example Mutual Fund",
         "DEBT", "45678901", "0", "0.00", "0", "0.000"],
    ]
    investor = [("Name", "INVESTOR NAME"), ("Mobile Number", "9XXXXXXXXX"),
                ("Email", "investor@example.com"), ("PAN", "ABCDE1234F"), (" ", " "),
                ("From Date", "01-Apr-2026"), ("To Date", "31-Dec-2026")]

    wb = Workbook()
    ws = wb.active
    ws.title = "Portfolio Details"
    tx = wb.create_sheet("Transaction Details")
    for sheet in (ws, tx):
        for r, (label, value) in enumerate(investor, start=1):
            sheet.cell(row=r, column=1, value=label).font = bold
            sheet.cell(row=r, column=2, value=value)

    inv = sum(float(h[4]) for h in holdings)
    cur = sum(float(h[5]) for h in holdings)
    for c, (label, value) in enumerate([("Total Investments", inv),
                                        ("Current Portfolio Value", cur),
                                        ("Profit/Loss", cur - inv)], start=1):
        ws.cell(row=9, column=c, value=label).font = bold
        ws.cell(row=10, column=c, value=value)
    for c, h in enumerate(CAS_HOLDING_HEADERS, start=1):
        ws.cell(row=12, column=c, value=h).font = bold
    for r, row in enumerate(holdings, start=13):
        for c, v in enumerate(row, start=1):
            ws.cell(row=r, column=c, value=v)

    for c, h in enumerate(CAS_TRANSACTION_HEADERS, start=1):
        tx.cell(row=9, column=c, value=h).font = bold
    for r, row in enumerate([
        [holdings[0][0], "Purchase-BSE - Online", "01-APR-2026", "92.1500", "108.519", "9999.50"],
        [holdings[1][0], "SIP Purchase", "05-MAY-2026", "241.3300", "41.432", "9999.50"],
    ], start=10):
        for c, v in enumerate(row, start=1):
            tx.cell(row=r, column=c, value=v)

    for sheet in (ws, tx):
        sheet.column_dimensions["A"].width = 52
        for col in "BCDEFGH":
            sheet.column_dimensions[col].width = 20
    wb.save(path)
