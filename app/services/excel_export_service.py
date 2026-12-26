"""
Export the whole portfolio to an Excel workbook (Tools → Export to Excel).

Sheets
    Summary              dashboard: net worth, allocation, breakdown, liabilities, goals, charts
    Goals                overview, then per goal: progress, XIRR, asset allocation, tagged assets
    Insurance, Records, Contacts   (Records section)
    Debt / Equity / Gold / Real Estate
                         one sheet per asset class; a summary block, then one section per
                         app page (PF, PPF, NPS, FDs, …) with its own subtotal
    Liabilities          one section per loan type
    XIRR                 portfolio and goal XIRR, with every asset included or left out
    Net Worth History    monthly snapshots

Values are written as numbers (not formulas) so they match the app exactly and show up in
every viewer. Account numbers are decrypted with the session key. The workbook is
encrypted with a password (Excel "Encrypt with Password", via msoffcrypto-tool).
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass, field
from datetime import date, datetime

from openpyxl import Workbook
from openpyxl.chart import PieChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.core.constants import (
    ASSET_TYPE_LABELS, BOND_TYPE_LABELS, COMPOUNDING_LABELS, FUND_CATEGORY_DEBT,
    FUND_CATEGORY_EQUITY, FUND_CATEGORY_GOLD, LOAN_TYPE_LABELS, LOAN_TYPES,
    PROPERTY_TYPE_LABELS,
)
from app.core.security import safe_decrypt_field
from app.models import debt as debt_model
from app.models import equity as equity_model
from app.models import goals as goals_model
from app.models import gold as gold_model
from app.models import liabilities as liab_model
from app.models import mutual_fund as mf_model
from app.models import networth as nw_model
from app.models import real_estate as re_model
from app.models import records as rec_model
from app.services import networth_service
from app.services.formatters import format_inr

# ── Styles ──────────────────────────────────────────────────────────────────

NAVY = "1E3A5F"
F_TITLE = Font(bold=True, size=16, color=NAVY)
F_SUB = Font(italic=True, size=9, color="64748B")
F_SECTION = Font(bold=True, size=12, color=NAVY)
F_HDR = Font(bold=True, color="FFFFFF", size=10)
F_BOLD = Font(bold=True)
F_KPI = Font(bold=True, size=14, color=NAVY)
F_NOTE = Font(italic=True, size=9, color="64748B")
FILL_HDR = PatternFill("solid", fgColor=NAVY)
FILL_ALT = PatternFill("solid", fgColor="EAF2FB")
FILL_TOTAL = PatternFill("solid", fgColor="D6EAF8")
FILL_KPI = PatternFill("solid", fgColor="F1F5F9")
THIN = Side(style="thin", color="94A3B8")
B_TOTAL = Border(top=THIN, bottom=THIN)

FMT = {
    "money": '"₹"#,##0.00;[Red]-"₹"#,##0.00',
    "num": "#,##0.00",
    "num4": "#,##0.0000",
    "int": "#,##0",
    "pct": "0.00%;[Red]-0.00%",
    "rate": '0.00"%"',
    "date": "dd-mmm-yyyy",
    "text": "@",
}

CLASS_DEBT, CLASS_EQUITY, CLASS_GOLD, CLASS_RE = "Debt", "Equity", "Gold", "Real Estate"


def _f(v) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _d(s):
    """ISO date string → date (or None)."""
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _gain_pct(value: float, invested: float | None):
    if not invested:
        return None
    return (value - invested) / invested


# ── Data gathering ──────────────────────────────────────────────────────────

@dataclass
class Section:
    """One app page inside an asset-class sheet."""
    key: str                 # asset-type key, e.g. "fd"
    title: str
    asset_class: str
    headers: list[str]
    types: list[str]         # column formats (keys of FMT)
    rows: list[list]
    total_cols: list[int]    # 0-based columns to total
    invested: float | None   # None → no cost basis in the app (PF, PPF)
    value: float
    note: str = ""

    @property
    def gain(self) -> float | None:
        return None if self.invested is None else self.value - self.invested


@dataclass
class ExportData:
    values: dict
    sections: list[Section]
    loans: dict[str, list[dict]]
    goals: list[dict]
    goal_assets: dict[int, list[dict]]
    snapshots: list[dict]
    protection: list[dict]
    inv_records: list[dict]
    contacts: list[dict]
    generated: datetime = field(default_factory=datetime.now)
    xirr: dict | None = None        # xirr_service.calculate() result


def _mf_section(key: str, title: str, cls: str, category: str) -> Section:
    rows, inv, val = [], 0.0, 0.0
    for f in mf_model.get_by_category(category):
        units, nav = _f(f["units"]), _f(f["current_nav"])
        cv = _f(f.get("current_value")) or units * nav
        pv = _f(f["purchase_value"])
        inv += pv
        val += cv
        rows.append([f["fund_name"], f.get("folio_number") or "", f.get("amfi_code") or "",
                     units, _f(f["avg_nav"]), pv, nav, cv, cv - pv, _gain_pct(cv, pv),
                     f.get("notes") or ""])
    return Section(key, title, cls,
                   ["Fund Name", "Folio", "AMFI Code", "Units", "Avg NAV", "Invested",
                    "Current NAV", "Current Value", "Gain/Loss", "Gain %", "Notes"],
                   ["text", "text", "text", "num4", "num4", "money", "num4", "money", "money",
                    "pct", "text"],
                   rows, [5, 7, 8], inv, val)


def collect(aes_key: bytes | None) -> ExportData:
    """Read everything the export needs, computing values the same way the app does."""
    dec = (lambda v: safe_decrypt_field(v or "", aes_key)) if aes_key else (lambda v: v or "")
    values = networth_service.calculate_current_values()
    gold_price = values["gold_price_per_gram"]
    sections: list[Section] = []

    # PF
    pf = debt_model.get_pf()
    pf_rows = ([[dec(pf.get("account_number")), _f(pf["total_balance"]), _d(pf.get("as_of_date")),
                 pf.get("notes") or ""]] if pf else [])
    sections.append(Section("pf", "Provident Fund (PF)", CLASS_DEBT,
                            ["Account Number", "Total Balance", "As of", "Notes"],
                            ["text", "money", "date", "text"], pf_rows, [1], None,
                            _f(pf["total_balance"]) if pf else 0.0,
                            "PF has no cost basis in the app, so it is not counted in Invested "
                            "or Gain."))

    # PPF
    ppf = debt_model.get_ppf()
    ppf_rows = ([[dec(ppf.get("account_number")), ppf.get("bank_name") or "",
                  _d(ppf.get("opening_date")), _d(ppf.get("maturity_date")),
                  _f(ppf.get("annual_contribution")), _f(ppf.get("interest_rate")),
                  _f(ppf["current_balance"]), _d(ppf.get("as_of_date")), ppf.get("notes") or ""]]
                if ppf else [])
    sections.append(Section("ppf", "Public Provident Fund (PPF)", CLASS_DEBT,
                            ["Account Number", "Bank / Post Office", "Opening Date",
                             "Maturity Date", "Annual Contribution", "Interest Rate",
                             "Current Balance", "As of", "Notes"],
                            ["text", "text", "date", "date", "money", "rate", "money", "date",
                             "text"],
                            ppf_rows, [6], None, _f(ppf["current_balance"]) if ppf else 0.0,
                            "PPF has no total-contributed figure in the app, so it is not counted "
                            "in Invested or Gain."))

    # NPS
    nps = debt_model.get_nps()
    if nps:
        t1, t2 = _f(nps.get("tier1_corpus")), _f(nps.get("tier2_corpus"))
        c1, c2 = _f(nps.get("tier1_contributions")), _f(nps.get("tier2_contributions"))
        nps_rows = [[nps.get("pran_number") or "", nps.get("pfm_name") or "", t1, c1, t2, c2,
                     t1 + t2, c1 + c2, (t1 + t2) - (c1 + c2),
                     f"E {_f(nps.get('equity_pct')):.0f}% / G {_f(nps.get('govt_pct')):.0f}% / "
                     f"C {_f(nps.get('corp_pct')):.0f}%",
                     _d(nps.get("as_of_date")), nps.get("notes") or ""]]
        nps_inv, nps_val = c1 + c2, t1 + t2
    else:
        nps_rows, nps_inv, nps_val = [], 0.0, 0.0
    sections.append(Section("nps", "National Pension System (NPS)", CLASS_DEBT,
                            ["PRAN", "Fund Manager", "Tier I Corpus", "Tier I Contributions",
                             "Tier II Corpus", "Tier II Contributions", "Total Corpus",
                             "Total Contributions", "Gain/Loss", "Allocation", "As of", "Notes"],
                            ["text", "text", "money", "money", "money", "money", "money", "money",
                             "money", "text", "date", "text"],
                            nps_rows, [2, 3, 4, 5, 6, 7, 8], nps_inv, nps_val))

    # Fixed deposits — same valuation as the dashboard
    fd_rows, fd_inv, fd_val = [], 0.0, 0.0
    today = date.today()
    for fd in debt_model.get_all_fds():
        cv = debt_model.fd_current_value(fd)
        cv, p = _f(cv), _f(fd["principal"])
        fd_inv += p
        fd_val += cv
        mat = _d(fd["maturity_date"])
        fd_rows.append([fd["bank_name"], dec(fd.get("fd_number")), p, _f(fd["interest_rate"]),
                        COMPOUNDING_LABELS.get(fd["compounding"], fd["compounding"]),
                        _d(fd["start_date"]), mat, _f(fd.get("maturity_amount")) or None, cv,
                        cv - p, "Matured" if mat and today >= mat else "Active",
                        fd.get("notes") or ""])
    sections.append(Section("fd", "Fixed Deposits", CLASS_DEBT,
                            ["Bank", "FD Number", "Principal", "Rate", "Compounding",
                             "Start Date", "Maturity Date", "Maturity Amount", "Current Value",
                             "Gain", "Status", "Notes"],
                            ["text", "text", "money", "rate", "text", "date", "date", "money",
                             "money", "money", "text", "text"],
                            fd_rows, [2, 8, 9], fd_inv, fd_val))

    # Bonds
    b_rows, b_inv, b_val = [], 0.0, 0.0
    for b in debt_model.get_all_bonds():
        units = _f(b["units"])
        pp = _f(b["purchase_price"])
        cp = _f(b["current_price"]) or pp
        inv, cv = units * pp, units * cp
        b_inv += inv
        b_val += cv
        b_rows.append([b["bond_name"], b["issuer"],
                       BOND_TYPE_LABELS.get(b["bond_type"], b["bond_type"]), _f(b["face_value"]),
                       units, pp, inv, cp, cv, cv - inv, _f(b.get("coupon_rate")) or None,
                       _d(b["purchase_date"]), _d(b.get("maturity_date")), b.get("notes") or ""])
    sections.append(Section("bonds", "Bonds", CLASS_DEBT,
                            ["Bond Name", "Issuer", "Type", "Face Value", "Units",
                             "Purchase Price", "Invested", "Current Price", "Current Value",
                             "Gain/Loss", "Coupon", "Purchase Date", "Maturity Date", "Notes"],
                            ["text", "text", "text", "money", "num", "money", "money", "money",
                             "money", "money", "rate", "date", "date", "text"],
                            b_rows, [6, 8, 9], b_inv, b_val))

    sections.append(_mf_section("debt_mf", "Debt Mutual Funds", CLASS_DEBT, FUND_CATEGORY_DEBT))
    sections.append(_mf_section("equity_mf", "Equity Mutual Funds", CLASS_EQUITY,
                                FUND_CATEGORY_EQUITY))

    # Stocks
    s_rows, s_inv, s_val = [], 0.0, 0.0
    for s in equity_model.get_all_stocks():
        q, price, pv = _f(s["quantity"]), _f(s["current_price"]), _f(s["purchase_value"])
        cv = q * price
        s_inv += pv
        s_val += cv
        s_rows.append([s["company_name"], s["ticker_symbol"], s["exchange"], q,
                       _f(s["avg_buy_price"]), pv, price, cv, cv - pv, _gain_pct(cv, pv),
                       dec(s.get("demat_account")), _d(s.get("purchase_date")),
                       s.get("notes") or ""])
    sections.append(Section("stocks", "Stocks", CLASS_EQUITY,
                            ["Company", "Ticker", "Exchange", "Quantity", "Avg Buy Price",
                             "Invested", "Current Price", "Current Value", "Gain/Loss", "Gain %",
                             "Demat Account", "Purchase Date", "Notes"],
                            ["text", "text", "text", "num", "money", "money", "money", "money",
                             "money", "pct", "text", "date", "text"],
                            s_rows, [5, 7, 8], s_inv, s_val))

    sections.append(_mf_section("gold_mf", "Gold Mutual Funds", CLASS_GOLD, FUND_CATEGORY_GOLD))

    # SGB
    g_rows, g_inv, g_val = [], 0.0, 0.0
    for g in gold_model.get_all_sgb():
        units, ip = _f(g["units"]), _f(g["issue_price"])
        inv, cv = units * ip, units * _f(gold_price)
        g_inv += inv
        g_val += cv
        g_rows.append([g["series_name"], units, ip, inv, _f(gold_price), cv, cv - inv,
                       _f(g.get("coupon_rate")) or None, _d(g["purchase_date"]),
                       _d(g["maturity_date"]), g.get("notes") or ""])
    sections.append(Section("sgb", "Sovereign Gold Bonds (SGB)", CLASS_GOLD,
                            ["Series", "Units (grams)", "Issue Price / gm", "Invested",
                             "Gold Price / gm", "Current Value", "Gain/Loss", "Coupon",
                             "Purchase Date", "Maturity Date", "Notes"],
                            ["text", "num", "money", "money", "money", "money", "money", "rate",
                             "date", "date", "text"],
                            g_rows, [3, 5, 6], g_inv, g_val))

    # Real estate
    r_rows, r_inv, r_val = [], 0.0, 0.0
    for p in re_model.get_all_properties():
        pp, cv = _f(p["purchase_price"]), _f(p["current_value"])
        r_inv += pp
        r_val += cv
        r_rows.append([p["property_name"],
                       PROPERTY_TYPE_LABELS.get(p["property_type"], p["property_type"]),
                       p.get("location") or "", _f(p.get("area_sqft")) or None, pp,
                       _d(p["purchase_date"]), cv, cv - pp, _gain_pct(cv, pp),
                       "Yes" if p.get("is_primary") else "No", p.get("notes") or ""])
    sections.append(Section("real_estate", "Properties", CLASS_RE,
                            ["Property", "Type", "Location", "Area (sq ft)", "Purchase Price",
                             "Purchase Date", "Current Value", "Gain", "Gain %", "Primary?",
                             "Notes"],
                            ["text", "text", "text", "num", "money", "date", "money", "money",
                             "pct", "text", "text"],
                            r_rows, [4, 6, 7], r_inv, r_val))

    # Liabilities
    loans = {}
    for lt in LOAN_TYPES:
        items = liab_model.get_all(active_only=True, loan_type=lt)
        for it in items:
            it["loan_account_plain"] = dec(it.get("loan_account"))
        loans[lt] = items

    # Goals
    goals = goals_model.get_all_goals_with_progress()
    goal_assets = {}
    for g in goals:
        tagged = []
        for at, items in goals_model.get_all_assets_for_tagging(g["id"]).items():
            for a in items:
                if a["is_tagged"]:
                    tagged.append({"asset_type": at, "name": a["name"],
                                   "current_value": _f(a["current_value"])})
        tagged.sort(key=lambda a: -a["current_value"])
        goal_assets[g["id"]] = tagged

    inv_records = rec_model.get_all_investment_records()
    for r in inv_records:
        r["account_plain"] = dec(r.get("account_folio_number"))

    try:
        from app.services import xirr_service
        xirr = xirr_service.calculate()
    except Exception:
        xirr = None                 # export must not fail over XIRR

    return ExportData(
        xirr=xirr,
        values=values, sections=sections, loans=loans, goals=goals, goal_assets=goal_assets,
        snapshots=sorted(nw_model.get_all_snapshots(), key=lambda s: s["snapshot_date"]),
        protection=rec_model.get_all_protection_records(),
        inv_records=inv_records, contacts=rec_model.get_all_contact_records(),
    )


# ── Sheet writing helpers ───────────────────────────────────────────────────

class _Sheet:
    def __init__(self, ws, widths: dict[int, float] | None = None):
        self.ws = ws
        self.row = 1
        self.max_col = 1
        self._widths = widths or {}

    def title(self, text: str, subtitle: str = ""):
        self.ws.cell(row=self.row, column=1, value=text).font = F_TITLE
        self.row += 1
        if subtitle:
            self.ws.cell(row=self.row, column=1, value=subtitle).font = F_SUB
            self.row += 1
        self.row += 1

    def section(self, text: str):
        self.ws.cell(row=self.row, column=1, value=text).font = F_SECTION
        self.row += 1

    def note(self, text: str):
        self.ws.cell(row=self.row, column=1, value=text).font = F_NOTE
        self.row += 1

    def gap(self, n: int = 1):
        self.row += n

    def kpis(self, items: list[tuple[str, float | str, str]]):
        """Label / value / short-form rows, e.g. ("Net Worth", 1.2e7, "₹1.20 Cr")."""
        for label, value, short in items:
            a = self.ws.cell(row=self.row, column=1, value=label)
            a.font = F_BOLD
            a.fill = FILL_KPI
            b = self.ws.cell(row=self.row, column=2, value=value)
            b.font = F_KPI
            b.fill = FILL_KPI
            if isinstance(value, (int, float)):
                b.number_format = FMT["money"]
            if short:
                self.ws.cell(row=self.row, column=3, value=short).font = F_SUB
            self.row += 1
        self.row += 1

    def table(self, headers: list[str], types: list[str], rows: list[list],
              total_cols: list[int] | None = None, total_label: str = "Total",
              empty_text: str = "No entries.",
              total_extra: dict[int, float | None] | None = None) -> tuple[int, int, int]:
        """Write a table. Returns (header_row, first_data_row, last_data_row)."""
        ws = self.ws
        hdr = self.row
        for c, h in enumerate(headers, start=1):
            cell = ws.cell(row=hdr, column=c, value=h)
            cell.font = F_HDR
            cell.fill = FILL_HDR
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        self.max_col = max(self.max_col, len(headers))
        self.row += 1
        first = self.row
        if not rows:
            ws.cell(row=self.row, column=1, value=empty_text).font = F_NOTE
            self.row += 2
            return hdr, first, first - 1
        for i, r in enumerate(rows):
            for c, v in enumerate(r, start=1):
                cell = ws.cell(row=self.row, column=c, value=v)
                t = types[c - 1] if c - 1 < len(types) else "text"
                if t != "text" and v is not None and not isinstance(v, str):
                    cell.number_format = FMT[t]
                if t == "text":
                    cell.alignment = Alignment(vertical="top", wrap_text=False)
                if i % 2:
                    cell.fill = FILL_ALT
            self.row += 1
        last = self.row - 1
        if total_cols:
            ws.cell(row=self.row, column=1, value=total_label).font = F_BOLD
            for c in range(1, len(headers) + 1):
                cell = ws.cell(row=self.row, column=c)
                cell.fill = FILL_TOTAL
                cell.border = B_TOTAL
            for c0 in total_cols:
                total = sum(_f(r[c0]) for r in rows if c0 < len(r) and r[c0] is not None)
                cell = ws.cell(row=self.row, column=c0 + 1, value=total)
                cell.font = F_BOLD
                cell.number_format = FMT[types[c0]]
            for c0, val in (total_extra or {}).items():
                if val is None:
                    continue
                cell = ws.cell(row=self.row, column=c0 + 1, value=val)
                cell.font = F_BOLD
                cell.number_format = FMT[types[c0]]
            self.row += 1
        self.row += 1
        return hdr, first, last

    def finish(self, first_col_width: float = 34):
        ws = self.ws
        for c in range(1, self.max_col + 1):
            ws.column_dimensions[get_column_letter(c)].width = self._widths.get(
                c, first_col_width if c == 1 else 17)
        ws.sheet_view.showGridLines = False


def emergency_fund_note(v: dict) -> str:
    """Explains the emergency-fund exclusion next to the net worth figure."""
    ef = _f(v.get("emergency_fund"))
    if ef > 0:
        goals = ", ".join(v.get("emergency_fund_goals") or []) or "Emergency Fund"
        return (f"Net worth excludes the emergency fund: {format_inr(ef)} of assets tagged to "
                f"goal '{goals}'. Those assets are still counted in Gross Assets and the "
                f"allocation tables. Gross assets − liabilities = "
                f"{format_inr(v.get('net_worth_before_emergency', 0.0))}.")
    return ("Assets tagged to a goal whose name contains \"emergency\" are not counted in net "
            "worth. No such assets right now.")


def _class_totals(sections: list[Section]) -> dict[str, dict]:
    out = {}
    for cls in (CLASS_DEBT, CLASS_EQUITY, CLASS_GOLD, CLASS_RE):
        secs = [s for s in sections if s.asset_class == cls]
        inv = sum(s.invested for s in secs if s.invested is not None)
        val = sum(s.value for s in secs)
        gain = sum(s.gain for s in secs if s.gain is not None)
        basis = sum(s.value for s in secs if s.invested is not None)
        out[cls] = {"invested": inv, "value": val, "gain": gain,
                    "gain_pct": (gain / inv) if inv else None, "basis_value": basis,
                    "count": sum(len(s.rows) for s in secs)}
    return out


# ── Sheets ──────────────────────────────────────────────────────────────────

def _summary_sheet(wb: Workbook, data: ExportData, with_charts: bool = True):
    ws = wb.active
    ws.title = "Summary"
    sh = _Sheet(ws, {1: 30, 2: 20, 3: 20, 4: 18, 5: 18, 6: 12, 7: 16})
    v = data.values
    sh.title("Financial Portfolio Summary",
             f"Generated on {data.generated:%d-%b-%Y %H:%M} · values as entered in the app")

    gross = _f(v["gross_assets"])
    code, rate = v.get("currency_code", "USD"), _f(v.get("currency_rate"))
    sh.section("Net Worth")
    ef = _f(v.get("emergency_fund"))
    kpis = [
        ("Net Worth", _f(v["net_worth"]), format_inr(v["net_worth"])),
        ("Gross Assets", gross, format_inr(gross)),
        ("Total Liabilities", _f(v["total_liabilities"]), format_inr(v["total_liabilities"])),
    ]
    if ef > 0:
        kpis.append(("Emergency Fund (excluded)", ef, format_inr(ef)))
    sh.kpis(kpis)
    if rate > 0:
        ws.cell(row=sh.row - 1, column=1, value=f"Net Worth in {code}").font = F_BOLD
        c = ws.cell(row=sh.row - 1, column=2, value=_f(v["net_worth"]) / rate)
        c.number_format = f'"{v.get("currency_symbol", "$")}"#,##0.00'
        ws.cell(row=sh.row - 1, column=3, value=f"at 1 {code} = ₹{rate:,.2f}").font = F_SUB
        sh.gap()
    sh.note(emergency_fund_note(v))
    sh.note(f"Gold price used for SGB: ₹{_f(v['gold_price_per_gram']):,.2f} per gram "
            "(Settings).")
    sh.gap()

    port = (data.xirr or {}).get("portfolio")
    if port is not None:
        sh.section("Returns (XIRR)")
        sh.table(["Portfolio XIRR", "Invested", "Withdrawn", "Current Value", "Gain",
                  "Coverage", "Since"],
                 ["pct", "money", "money", "money", "money", "pct", "date"],
                 [[port.rate if port.rate is not None else "—", port.invested, port.received,
                   port.current_value, port.gain, port.coverage, port.since]])
        sh.note("XIRR = annualised return from dated investments and withdrawals plus today's "
                "value (mutual funds, stocks, FDs, bonds, SGB). Coverage = share of current "
                "value whose full history is available; see the XIRR sheet.")
        if port.emergency_value > 0.5:
            sh.note(f"Emergency fund ({format_inr(port.emergency_value)}) is not included.")
        sh.gap()

    # Allocation by asset class
    ct = _class_totals(data.sections)
    sh.section("Asset Allocation by Class")
    alloc_rows = [[cls, t["count"], t["invested"], t["value"], t["gain"], t["gain_pct"],
                   (t["value"] / gross) if gross else 0.0]
                  for cls, t in ct.items()]
    a_hdr, a_first, a_last = sh.table(
        ["Asset Class", "Holdings", "Invested*", "Current Value", "Gain/Loss*", "Gain %*",
         "% of Assets"],
        ["text", "int", "money", "money", "money", "pct", "pct"], alloc_rows, [1, 2, 3, 4, 6],
        total_extra={5: _gain_pct(sum(t["invested"] + t["gain"] for t in ct.values()),
                                  sum(t["invested"] for t in ct.values()))})
    sh.note("* PF and PPF have no cost basis in the app, so they are left out of Invested and "
            "Gain.")
    sh.gap()

    # Breakdown by app page
    sh.section("Breakdown by Asset")
    br_rows = [[ASSET_TYPE_LABELS.get(s.key, s.title), s.asset_class, len(s.rows), s.invested,
                s.value, s.gain, _gain_pct(s.value, s.invested) if s.invested else None,
                (s.value / gross) if gross else 0.0] for s in data.sections]
    sh.table(
        ["Asset", "Class", "Holdings", "Invested", "Current Value", "Gain/Loss", "Gain %",
         "% of Assets"],
        ["text", "text", "int", "money", "money", "money", "pct", "pct"], br_rows,
        [2, 3, 4, 5, 7],
        total_extra={6: _gain_pct(sum((s.invested or 0) + (s.gain or 0) for s in data.sections),
                                  sum(s.invested or 0 for s in data.sections))})
    sh.gap()

    # Liabilities
    sh.section("Liabilities")
    l_rows = []
    for lt in LOAN_TYPES:
        items = data.loans.get(lt, [])
        l_rows.append([LOAN_TYPE_LABELS[lt], len(items),
                       sum(_f(i["original_amount"]) for i in items),
                       sum(_f(i["outstanding_amount"]) for i in items),
                       sum(_f(i.get("emi_amount")) for i in items)])
    sh.table(["Loan Type", "Loans", "Original Amount", "Outstanding", "Monthly EMI"],
             ["text", "int", "money", "money", "money"], l_rows, [1, 2, 3, 4])

    # Goals overview
    sh.section("Goals")
    g_rows = [[g["name"], _f(g["target_amount"]), _f(g["current_amount"]),
               max(0.0, _f(g["target_amount"]) - _f(g["current_amount"])),
               (_f(g["current_amount"]) / _f(g["target_amount"])) if _f(g["target_amount"]) else 0.0,
               _d(g.get("deadline"))] for g in data.goals]
    t_all = sum(r[1] for r in g_rows)
    sh.table(["Goal", "Target", "Current", "Remaining", "Progress", "Deadline"],
             ["text", "money", "money", "money", "pct", "date"], g_rows, [1, 2, 3],
             total_extra={4: (sum(r[2] for r in g_rows) / t_all) if t_all else None})
    sh.finish()

    if with_charts and a_last >= a_first:
        pie = PieChart()
        pie.title = "Asset Allocation"
        pie.add_data(Reference(ws, min_col=4, min_row=a_hdr, max_row=a_last),
                     titles_from_data=True)
        pie.set_categories(Reference(ws, min_col=1, min_row=a_first, max_row=a_last))
        pie.dataLabels = DataLabelList()
        pie.dataLabels.showPercent = True
        pie.height, pie.width = 8, 12
        ws.add_chart(pie, "I4")


def _class_sheet(wb: Workbook, cls: str, sections: list[Section], gross: float):
    secs = [s for s in sections if s.asset_class == cls]
    ws = wb.create_sheet(cls)
    sh = _Sheet(ws)
    inv = sum(s.invested for s in secs if s.invested is not None)
    val = sum(s.value for s in secs)
    gain = sum(s.gain for s in secs if s.gain is not None)
    sh.title(f"{cls} Assets", f"{sum(len(s.rows) for s in secs)} holding(s) · "
                              f"{(val / gross * 100) if gross else 0:.1f}% of gross assets")
    sh.section("Summary")
    sh.table(["Asset", "Holdings", "Invested", "Current Value", "Gain/Loss", "Gain %",
              "% of Class"],
             ["text", "int", "money", "money", "money", "pct", "pct"],
             [[s.title, len(s.rows), s.invested, s.value, s.gain,
               _gain_pct(s.value, s.invested) if s.invested else None,
               (s.value / val) if val else 0.0] for s in secs],
             [1, 2, 3, 4, 6], total_label=f"Total {cls}",
             total_extra={5: _gain_pct(inv + gain, inv) if inv else None})
    if any(s.invested is None for s in secs):
        sh.note("Invested and Gain leave out assets with no cost basis (PF, PPF).")
    if inv:
        sh.note(f"Overall gain on invested amount: {gain / inv:.2%}")
    sh.gap()
    for s in secs:
        sh.section(s.title)
        extra = {}
        if "Gain %" in s.headers and s.invested:
            extra[s.headers.index("Gain %")] = _gain_pct(s.value, s.invested)
        sh.table(s.headers, s.types, s.rows, s.total_cols, total_label=f"Total {s.title}",
                 total_extra=extra)
        if s.note:
            sh.note(s.note)
            sh.gap()
    sh.finish()


def _liabilities_sheet(wb: Workbook, data: ExportData):
    ws = wb.create_sheet("Liabilities")
    sh = _Sheet(ws)
    all_items = [i for items in data.loans.values() for i in items]
    sh.title("Liabilities", f"{len(all_items)} active loan(s)")
    sh.section("Summary")
    sh.table(["Loan Type", "Loans", "Original Amount", "Outstanding", "Monthly EMI",
              "% of Outstanding"],
             ["text", "int", "money", "money", "money", "pct"],
             [[LOAN_TYPE_LABELS[lt], len(items), sum(_f(i["original_amount"]) for i in items),
               sum(_f(i["outstanding_amount"]) for i in items),
               sum(_f(i.get("emi_amount")) for i in items),
               (sum(_f(i["outstanding_amount"]) for i in items) /
                sum(_f(i["outstanding_amount"]) for i in all_items))
               if sum(_f(i["outstanding_amount"]) for i in all_items) else 0.0]
              for lt, items in data.loans.items()],
             [1, 2, 3, 4, 5], total_label="Total Liabilities")
    sh.gap()
    for lt, items in data.loans.items():
        sh.section(LOAN_TYPE_LABELS[lt])
        rows = []
        for i in items:
            linked = i.get("property_name") or i.get("fund_name") or (
                f"{_f(i['gold_weight_grams']):.2f} g gold pledged"
                if i.get("gold_weight_grams") else i.get("purpose") or "")
            orig, out = _f(i["original_amount"]), _f(i["outstanding_amount"])
            rows.append([i["lender_name"], i.get("loan_account_plain") or "", orig, out,
                         orig - out, (orig - out) / orig if orig else None,
                         _f(i["interest_rate"]), _f(i.get("emi_amount")) or None,
                         _d(i["sanction_date"]), _d(i.get("loan_end_date")), linked,
                         i.get("notes") or ""])
        sh.table(["Lender", "Loan Account", "Original Amount", "Outstanding", "Repaid",
                  "% Repaid", "Rate", "EMI", "Sanction Date", "End Date", "Linked Asset",
                  "Notes"],
                 ["text", "text", "money", "money", "money", "pct", "rate", "money", "date",
                  "date", "text", "text"], rows, [2, 3, 4, 7],
                 total_label=f"Total {LOAN_TYPE_LABELS[lt]}")
    sh.finish()


_GOAL_CLASS = {
    **{k: CLASS_DEBT for k in ("pf", "ppf", "nps", "fd", "bonds", "debt_mf")},
    "equity_mf": CLASS_EQUITY, "stocks": CLASS_EQUITY,
    "gold_mf": CLASS_GOLD, "sgb": CLASS_GOLD, "real_estate": CLASS_RE,
}


def _goals_sheet(wb: Workbook, data: ExportData):
    ws = wb.create_sheet("Goals")
    sh = _Sheet(ws, {1: 34, 2: 30})
    sh.title("Goals", f"{len(data.goals)} goal(s) · asset values as of today")
    sh.section("Overview")
    rows = []
    for g in data.goals:
        t, c = _f(g["target_amount"]), _f(g["current_amount"])
        al = g.get("allocation", {})
        tot = _f(al.get("total"))
        rows.append([g["name"], t, c, max(0.0, t - c), (c / t) if t else 0.0,
                     _d(g.get("deadline")), g.get("tagged_count", 0)] +
                    [(_f(al.get(k)) / tot) if tot else 0.0
                     for k in ("debt", "equity", "gold", "real_estate")] +
                    [_goal_xirr_cell(data, g)])
    sh.table(["Goal", "Target", "Current", "Remaining", "Progress", "Deadline",
              "Tagged Assets", "Debt %", "Equity %", "Gold %", "Real Estate %", "XIRR"],
             ["text", "money", "money", "money", "pct", "date", "int", "pct", "pct", "pct",
              "pct", "pct"], rows, [1, 2, 3], total_label="All Goals",
             total_extra={4: (sum(r[2] for r in rows) / sum(r[1] for r in rows))
                          if sum(r[1] for r in rows) else None})
    sh.note("A goal's current amount is the current value of the assets tagged to it.")
    sh.note("Goals whose name contains \"emergency\" are the emergency fund: their tagged "
            "assets are not counted in net worth (see Summary).")
    sh.gap()

    for g in data.goals:
        t, c = _f(g["target_amount"]), _f(g["current_amount"])
        sh.section(f"{g.get('icon') or ''} {g['name']}".strip())
        if goals_model.is_emergency_goal(g):
            sh.note("Emergency fund: these assets are left out of net worth.")
        if g.get("description"):
            sh.note(g["description"])
        sh.kpis([("Target", t, format_inr(t)), ("Current", c, format_inr(c)),
                 ("Remaining", max(0.0, t - c), format_inr(max(0.0, t - c)))])
        ws.cell(row=sh.row - 1, column=1, value="Progress").font = F_BOLD
        p = ws.cell(row=sh.row - 1, column=2, value=(c / t) if t else 0.0)
        p.number_format = FMT["pct"]
        p.font = F_KPI
        if g.get("deadline"):
            dl = _d(g["deadline"])
            ws.cell(row=sh.row - 1, column=3,
                    value=f"Deadline: {dl:%d-%b-%Y}" if dl else "").font = F_SUB
        res = ((data.xirr or {}).get("goals") or {}).get(g["id"])
        ws.cell(row=sh.row, column=1, value="XIRR").font = F_BOLD
        xc = ws.cell(row=sh.row, column=2, value=_goal_xirr_cell(data, g))
        if isinstance(xc.value, float):
            xc.number_format = FMT["pct"]
            xc.font = F_KPI
        if res is not None and res.rate is not None and res.excluded_value > 0.5:
            ws.cell(row=sh.row, column=3,
                    value=f"covers {res.coverage:.0%} of value").font = F_SUB
        sh.row += 1
        sh.gap()

        al = g.get("allocation", {})
        tot = _f(al.get("total"))
        sh.table(["Asset Allocation", "Amount", "% of Goal"], ["text", "money", "pct"],
                 [[lbl, _f(al.get(k)), (_f(al.get(k)) / tot) if tot else 0.0]
                  for k, lbl in (("debt", CLASS_DEBT), ("equity", CLASS_EQUITY),
                                 ("gold", CLASS_GOLD), ("real_estate", CLASS_RE))],
                 [1, 2])
        assets = data.goal_assets.get(g["id"], [])
        sh.table(["Tagged Asset", "Asset Type", "Class", "Current Value", "% of Goal"],
                 ["text", "text", "text", "money", "pct"],
                 [[a["name"], ASSET_TYPE_LABELS.get(a["asset_type"], a["asset_type"]),
                   _GOAL_CLASS.get(a["asset_type"], ""), a["current_value"],
                   (a["current_value"] / c) if c else 0.0] for a in assets],
                 [3, 4], empty_text="No assets tagged to this goal.")
        sh.gap()
    sh.finish()


def _goal_xirr_cell(data: ExportData, g: dict):
    if goals_model.is_emergency_goal(g):
        return "n/a (emergency fund)"
    res = ((data.xirr or {}).get("goals") or {}).get(g["id"])
    return res.rate if res is not None and res.rate is not None else "—"


def _xirr_sheet(wb: Workbook, data: ExportData):
    from datetime import date as _date
    from app.services import xirr_service as xs
    if not data.xirr:
        return
    ws = wb.create_sheet("XIRR")
    sh = _Sheet(ws, {1: 60, 7: 60})
    port = data.xirr["portfolio"]
    sh.title("XIRR (annualised returns)",
             "From dated investments and withdrawals plus today's value")
    today = _date.today()

    def asset_rows(res):
        rows = []
        for a in sorted(res.included, key=lambda a: -a.value):
            rate = a.own_rate(today)
            rows.append([a.name, "Included", a.invested, a.received, a.value,
                         rate if rate is not None else "—", a.source])
        for a in sorted(res.excluded, key=lambda a: -a.value):
            rows.append([a.name, "Left out", a.invested if a.flows else None,
                         a.received or None, a.value, "—", a.reason])
        return rows

    headers = ["Asset", "Status", "Invested", "Withdrawn", "Current Value", "XIRR", "Note"]
    types = ["text", "text", "money", "money", "money", "pct", "text"]
    sh.section(f"Portfolio — XIRR {xs.format_rate(port.rate)}")
    if port.emergency_value > 0.5:
        sh.note(f"Emergency fund ({format_inr(port.emergency_value)}) is not included.")
    if port.note and not port.emergency_value:
        sh.note(port.note)
    sh.table(headers, types, asset_rows(port), [2, 3, 4], total_label="Total")
    sh.note("Assets are left out when their history is incomplete (transactions don't add up "
            "to the units held: upload older CAS statements / tradebooks) or have no dated "
            "cash flows (real estate, PF / NPS without an entered XIRR, PPF without deposits). "
            "An XIRR entered for stocks (Zerodha Console), NPS or PF is used as one equivalent "
            "investment with the same rate, so 'Invested' may differ from the actual amount.")
    sh.gap()
    for g in data.goals:
        res = data.xirr["goals"].get(g["id"])
        if res is None:
            continue
        sh.section(f"Goal: {g['name']} — XIRR {xs.format_rate(res.rate)}")
        sh.table(headers, types, asset_rows(res), [2, 3, 4], total_label="Total",
                 empty_text=res.note or "No assets tagged.")
    sh.finish()


def _history_sheet(wb: Workbook, data: ExportData):
    ws = wb.create_sheet("Net Worth History")
    sh = _Sheet(ws, {1: 14})
    sh.title("Net Worth History", f"{len(data.snapshots)} monthly snapshot(s)")
    cols = [("total_pf", "PF"), ("total_ppf", "PPF"), ("total_nps", "NPS"), ("total_fd", "FD"),
            ("total_bonds", "Bonds"), ("total_debt_mf", "Debt MF"),
            ("total_equity_mf", "Equity MF"), ("total_stocks", "Stocks"),
            ("total_gold_mf", "Gold MF"), ("total_sgb", "SGB"),
            ("total_real_estate", "Real Estate"), ("gross_assets", "Gross Assets"),
            ("total_liabilities", "Liabilities"), ("net_worth", "Net Worth")]
    rows, prev = [], None
    for s in data.snapshots:
        nw = _f(s.get("net_worth"))
        rows.append([_d(s["snapshot_date"])] + [_f(s.get(k)) for k, _ in cols] +
                    [None if prev is None else nw - prev,
                     None if not prev else (nw - prev) / prev, s.get("notes") or ""])
        prev = nw
    sh.table(["Date"] + [lbl for _, lbl in cols] + ["Change", "Change %", "Notes"],
             ["date"] + ["money"] * len(cols) + ["money", "pct", "text"], rows,
             empty_text="No snapshots yet. Use 'Take Snapshot' on the dashboard.")
    if len(rows) >= 2:
        first, last = _f(data.snapshots[0].get("net_worth")), _f(data.snapshots[-1].get("net_worth"))
        sh.note(f"Change since first snapshot: {format_inr(last - first)}"
                + (f" ({(last - first) / first:.2%})" if first else ""))
    sh.finish(14)


def _records_sheets(wb: Workbook, data: ExportData):
    # Insurance & protection
    ws = wb.create_sheet("Insurance")
    sh = _Sheet(ws)
    mult = {"monthly": 12, "quarterly": 4, "half_yearly": 2, "annual": 1}
    active = [r for r in data.protection if r.get("is_active", 1)]
    sh.title("Insurance & Protection", f"{len(active)} active record(s)")
    by_type: dict[str, list] = {}
    for r in active:
        by_type.setdefault(r["record_type"], []).append(r)
    sh.section("Summary")
    sh.table(["Type", "Records", "Total Cover", "Annual Premium"],
             ["text", "int", "money", "money"],
             [[rec_model.PROTECTION_TYPES.get(t, t), len(rs),
               sum(_f(r.get("coverage_amount")) for r in rs),
               sum(_f(r.get("premium_amount")) * mult.get(r.get("premium_frequency"), 0)
                   for r in rs)] for t, rs in by_type.items()],
             [1, 2, 3])
    sh.note("Annual premium counts recurring premiums only (one-time and N/A are left out).")
    sh.gap()
    sh.section("All Records")
    sh.table(["Type", "Provider", "Policy Number", "Cover", "Premium", "Frequency",
              "Start Date", "End Date", "Nominee", "Status", "Notes"],
             ["text", "text", "text", "money", "money", "text", "date", "date", "text", "text",
              "text"],
             [[rec_model.PROTECTION_TYPES.get(r["record_type"], r["record_type"]),
               r.get("provider") or "", r.get("policy_number") or "",
               _f(r.get("coverage_amount")) or None, _f(r.get("premium_amount")) or None,
               rec_model.PREMIUM_FREQUENCIES.get(r.get("premium_frequency"), ""),
               _d(r.get("start_date")), _d(r.get("end_date")), r.get("nominee") or "",
               "Active" if r.get("is_active", 1) else "Inactive", r.get("notes") or ""]
              for r in data.protection], [3])
    sh.finish()

    # Investment records (holders / nominees)
    ws = wb.create_sheet("Records")
    sh = _Sheet(ws, {1: 14, 2: 40})
    missing = sum(1 for r in data.inv_records if not r.get("nominee_1_name"))
    sh.title("Investment Records",
             f"{len(data.inv_records)} holding(s) · {missing} without a nominee")
    sh.table(["Class", "Asset", "Account / Folio", "First Holder", "Second Holder",
              "Nominee 1", "Nominee 1 %", "Nominee 2", "Nominee 2 %", "Goals", "Notes"],
             ["text", "text", "text", "text", "text", "text", "rate", "text", "rate", "text",
              "text"],
             [[r.get("asset_class") or "", r["asset_name"], r.get("account_plain") or "",
               r.get("first_holder") or "", r.get("second_holder") or "",
               r.get("nominee_1_name") or "", _f(r.get("nominee_1_pct")) or None,
               r.get("nominee_2_name") or "", _f(r.get("nominee_2_pct")) or None,
               "" if r.get("goals") == "—" else r.get("goals") or "", r.get("notes") or ""]
              for r in data.inv_records])
    sh.finish(14)

    # Contacts
    ws = wb.create_sheet("Contacts")
    sh = _Sheet(ws, {1: 22, 2: 26})
    sh.title("Contacts", f"{len(data.contacts)} contact(s)")
    sh.table(["Type", "Name", "Relationship", "Phone", "Email", "Address", "Notes"],
             ["text"] * 7,
             [[rec_model.CONTACT_TYPES.get(c["contact_type"], c["contact_type"]), c["name"],
               c.get("relationship") or "", c.get("phone") or "", c.get("email") or "",
               c.get("address") or "", c.get("notes") or ""] for c in data.contacts])
    sh.finish(22)


# ── Public API ──────────────────────────────────────────────────────────────

def build_workbook(data: ExportData) -> Workbook:
    wb = Workbook()
    # Sheets appear in the workbook in the order they are created here.
    _summary_sheet(wb, data)
    _goals_sheet(wb, data)
    _records_sheets(wb, data)
    gross = _f(data.values["gross_assets"])
    for cls in (CLASS_DEBT, CLASS_EQUITY, CLASS_GOLD, CLASS_RE):
        _class_sheet(wb, cls, data.sections, gross)
    _liabilities_sheet(wb, data)
    _xirr_sheet(wb, data)
    _history_sheet(wb, data)
    for ws in wb.worksheets:
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth = 1
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToHeight = 0
    wb.properties.title = "Financial Portfolio Export"
    wb.properties.creator = "Financial Tracker"
    return wb


def export_to_excel(path: str, password: str, aes_key: bytes | None) -> ExportData:
    """Build the workbook and save it to `path`, encrypted with `password`."""
    import msoffcrypto
    from msoffcrypto.format.ooxml import OOXMLFile

    if not password:
        raise ValueError("A password is required.")
    data = collect(aes_key)
    wb = build_workbook(data)
    plain = io.BytesIO()
    wb.save(plain)
    plain.seek(0)
    encrypted = io.BytesIO()
    OOXMLFile(plain).encrypt(password, encrypted)
    with open(path, "wb") as fh:
        fh.write(encrypted.getvalue())
    _ = msoffcrypto  # keep the import explicit for PyInstaller
    return data
