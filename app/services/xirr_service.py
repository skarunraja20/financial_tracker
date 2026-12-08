"""
XIRR (annualised return with dated cash flows) for the whole portfolio and for each goal.

Cash flows per asset:
    Mutual funds, stocks, gold ETFs  saved transactions (CAS statements, Zerodha tradebook):
                                     buys / stamp duty / STT out, redemptions / dividends in
    Fixed deposits                   principal out on the start date
    Bonds                            units × purchase price out on the purchase date
    Sovereign Gold Bonds             units × issue price out on the purchase date
Every asset still held adds its current value as an inflow today.

    PPF                              deposits generated from the opening date, deposit
                                     amount and frequency (or the per-year deposits table),
                                     with the balance on its "as of" date
    NPS, stocks (optional)           XIRR entered from the NPS app / Zerodha Console, turned
                                     into one equivalent dated investment (see manual_flows)

    PF                               XIRR entered on the PF screen, same conversion

Not included (listed as excluded): PF / NPS without an entered XIRR, and real estate. A fund or stock whose transactions do not add up to the units held has
incomplete history (bought before the uploaded statements, or not yet uploaded), so it is
left out rather than distorting the result. Assets tagged to the emergency-fund goal are
left out of portfolio XIRR, and that goal gets no XIRR.

Known approximations: FD interest and bond / SGB coupons paid out are not tracked (cumulative
FDs are exact); the tradebook has no brokerage or taxes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from app.core.constants import (
    ASSET_TYPE_PF, ASSET_TYPE_PPF, ASSET_TYPE_NPS, ASSET_TYPE_FD, ASSET_TYPE_BONDS,
    ASSET_TYPE_DEBT_MF, ASSET_TYPE_EQUITY_MF, ASSET_TYPE_GOLD_MF, ASSET_TYPE_STOCKS,
    ASSET_TYPE_SGB, ASSET_TYPE_REAL_ESTATE,
)
from app.core.database import get_connection
from app.models import goals as goals_model
from app.models import transactions as txn_model

_MF_TYPE = {"debt": ASSET_TYPE_DEBT_MF, "equity": ASSET_TYPE_EQUITY_MF, "gold": ASSET_TYPE_GOLD_MF}
_UNSUPPORTED_NAME = {ASSET_TYPE_PF: "Provident Fund (PF)", ASSET_TYPE_PPF: "PPF",
                     ASSET_TYPE_NPS: "NPS", ASSET_TYPE_REAL_ESTATE: "Real estate"}
_NOT_SUPPORTED = {
    ASSET_TYPE_PF: "PF: enter its XIRR on the PF screen",
    ASSET_TYPE_PPF: "PPF: enter the opening date and deposits on the PPF screen",
    ASSET_TYPE_NPS: "NPS: enter the XIRR from the NPS app on the NPS screen",
    ASSET_TYPE_REAL_ESTATE: "Real estate is not part of investment XIRR",
}


# ── XIRR maths ──────────────────────────────────────────────────────────────

def xirr(flows: list[tuple[date, float]]) -> float | None:
    """Annual rate r with sum(cf / (1+r)^(days/365)) = 0. None if it cannot be solved."""
    flows = [(d, a) for d, a in flows if abs(a) > 1e-9]
    if len(flows) < 2 or not (any(a < 0 for _, a in flows) and any(a > 0 for _, a in flows)):
        return None
    d0 = min(d for d, _ in flows)
    ts = [((d - d0).days / 365.0, a) for d, a in flows]
    if max(t for t, _ in ts) <= 0:
        return None

    def npv(r: float) -> float:
        return sum(a / (1.0 + r) ** t for t, a in ts)

    def dnpv(r: float) -> float:
        return sum(-t * a / (1.0 + r) ** (t + 1) for t, a in ts)

    r = 0.1
    for _ in range(100):                      # Newton
        try:
            f, df = npv(r), dnpv(r)
        except (OverflowError, ZeroDivisionError):
            break
        if df == 0:
            break
        nr = r - f / df
        if nr <= -0.9999:
            nr = (r - 0.9999) / 2
        if abs(nr - r) < 1e-10:
            return nr
        r = nr
    lo, hi = -0.9999, 100.0                   # bisection fallback
    try:
        flo, fhi = npv(lo), npv(hi)
    except OverflowError:
        return None
    if flo * fhi > 0:
        return None
    for _ in range(300):
        mid = (lo + hi) / 2
        fm = npv(mid)
        if abs(fm) < 1e-7:
            return mid
        if flo * fm < 0:
            hi = mid
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


# ── Per-asset cash flows ────────────────────────────────────────────────────

@dataclass
class AssetFlows:
    key: tuple[str, object]          # (goal asset type, id) or ("stock_sold", symbol)
    name: str
    flows: list[tuple[date, float]]  # excluding the current value
    value: float                     # current value (inflow today), 0 if sold
    ok: bool = True
    reason: str = ""
    value_date: date | None = None   # date the value is as of (default: today)
    source: str = ""                 # how the cash flows were obtained (shown in details)
    manual_rate: float | None = None # XIRR entered from another app (fraction), shown as is

    def own_rate(self, today: date) -> float | None:
        return self.manual_rate if self.manual_rate is not None else xirr(self.all_flows(today))

    def all_flows(self, today: date) -> list[tuple[date, float]]:
        return self.flows + ([(self.value_date or today, self.value)] if self.value else [])

    @property
    def invested(self) -> float:
        return -sum(a for _, a in self.flows if a < 0)

    @property
    def received(self) -> float:
        return sum(a for _, a in self.flows if a > 0)


@dataclass
class XirrResult:
    rate: float | None
    invested: float = 0.0           # total cash put in (included assets)
    received: float = 0.0           # cash already taken out (redemptions, dividends)
    current_value: float = 0.0      # current value of included assets
    excluded_value: float = 0.0     # current value of held assets left out
    included: list[AssetFlows] = field(default_factory=list)
    excluded: list[AssetFlows] = field(default_factory=list)
    since: date | None = None
    note: str = ""
    emergency_value: float = 0.0    # portfolio only: value of emergency-fund assets left out

    @property
    def coverage(self) -> float:
        total = self.current_value + self.excluded_value
        return self.current_value / total if total else 0.0

    @property
    def gain(self) -> float:
        return self.current_value + self.received - self.invested


def _d(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return datetime.strptime(str(text)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _units_match(txn_units: float, held: float) -> bool:
    return abs(txn_units - held) <= max(0.01, abs(held) * 0.001)


def _add_years(d: date, years: float) -> date:
    from datetime import timedelta
    return d + timedelta(days=round(years * 365))


def manual_flows(invested: float, value: float, rate_pct: float, since: date | None,
                 today: date) -> list[tuple[date, float]]:
    """One dated investment equivalent to an XIRR read from another app.

    Preferred: invest `invested` at the date that grows it to `value` at `rate` (keeps both
    the invested amount and the rate). If that date is impossible (value and rate disagree,
    or it falls before the start year), invest value / (1+rate)^years at the start date,
    which keeps the rate.
    """
    import math
    r = rate_pct / 100.0
    if value <= 0 or r <= -0.9999:
        return []
    span = (today - since).days / 365.0 if since and since < today else None
    if invested > 0 and abs(r) > 1e-9 and value / invested > 0:
        t = math.log(value / invested) / math.log(1 + r)
        if t > 0.01 and (span is None or t <= span + 0.01):
            return [(_add_years(today, -t), -invested)]
    if span and span > 0.01:
        return [(since, -value / (1 + r) ** span)]
    if invested > 0:
        return [(_add_years(today, -1), -value / (1 + r))]
    return []


def fy_label(d: date) -> str:
    """Indian financial year of a date, e.g. 2019-04-01 → "2019-20"."""
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start}-{str(start + 1)[2:]}"


def ppf_deposits(ppf: dict) -> list[tuple[date, float]]:
    """Deposit dates and amounts from the PPF screen's fields.

    Yearly: one deposit on each anniversary of the opening date. Monthly: one each month on
    the opening day. A financial year in the deposits table overrides the regular amount
    (monthly: spread equally over that year's deposits).
    """
    import calendar
    import json
    start, end = _d(ppf.get("opening_date")), _d(ppf.get("as_of_date"))
    if not start or not end or end <= start:
        return []
    monthly = (ppf.get("contribution_frequency") or "yearly") == "monthly"
    regular = ppf.get("contribution_amount")
    if regular is None:      # older data: only the annual figure was stored
        regular = (ppf.get("annual_contribution") or 0.0) / (12 if monthly else 1)
    try:
        schedule = json.loads(ppf.get("deposit_schedule") or "{}")
    except ValueError:
        schedule = {}
    dates = []
    k = 0
    while True:
        if monthly:
            y, m = divmod(start.month - 1 + k, 12)
            y, m = start.year + y, m + 1
            d = date(y, m, min(start.day, calendar.monthrange(y, m)[1]))
        else:
            y = start.year + k
            d = date(y, start.month, min(start.day, calendar.monthrange(y, start.month)[1]))
        if d > end:
            break
        dates.append(d)
        k += 1
    per_fy: dict[str, int] = {}
    for d in dates:
        per_fy[fy_label(d)] = per_fy.get(fy_label(d), 0) + 1
    out = []
    for d in dates:
        fy = fy_label(d)
        if fy in schedule and schedule[fy] not in (None, ""):
            amount = float(schedule[fy]) / per_fy[fy]
        else:
            amount = float(regular or 0.0)
        if amount > 0:
            out.append((d, -amount))
    return out


def collect_asset_flows(today: date | None = None) -> dict[tuple, AssetFlows]:
    """Cash flows and current value of every asset that can carry an XIRR."""
    today = today or date.today()
    try:
        from app.services.zerodha_tradebook_service import relink
        relink()
    except Exception:
        pass

    conn = get_connection()
    try:
        txns: dict[tuple[str, int], list[dict]] = {}
        sold_stock: dict[str, list[dict]] = {}
        for r in conn.execute("SELECT * FROM asset_transactions ORDER BY txn_date, id"):
            r = dict(r)
            if r["asset_id"] is None:
                sold_stock.setdefault((r["name"] or r["isin"] or "?").upper(), []).append(r)
            else:
                txns.setdefault((r["asset_type"], r["asset_id"]), []).append(r)
        funds = [dict(r) for r in conn.execute("SELECT * FROM mutual_funds")]
        stocks = [dict(r) for r in conn.execute("SELECT * FROM stocks")]
        fds = [dict(r) for r in conn.execute("SELECT * FROM fixed_deposits WHERE is_active = 1")]
        bonds = [dict(r) for r in conn.execute("SELECT * FROM bonds WHERE is_active = 1")]
        sgbs = [dict(r) for r in conn.execute("SELECT * FROM sgb WHERE is_active = 1")]
        ppf = conn.execute("SELECT * FROM ppf_account WHERE id = 1").fetchone()
        nps = conn.execute("SELECT * FROM nps_account WHERE id = 1").fetchone()
        pf = conn.execute("SELECT * FROM pf_account WHERE id = 1").fetchone()
    finally:
        conn.close()
    from app.models import settings as settings_model
    stocks_manual = settings_model.get_stocks_xirr()

    out: dict[tuple, AssetFlows] = {}

    def from_txns(key, name, rows, held_units, value, active):
        flows = []
        units = 0.0
        has_buy = False
        for t in rows:
            units += t["units"] or 0.0
            cf = txn_model.cash_flow(t["txn_type"], t["amount"])
            d = _d(t["txn_date"])
            if cf and d:
                flows.append((d, cf))
            has_buy |= t["txn_type"] == txn_model.BUY
        af = AssetFlows(key, name, flows, value if active else 0.0)
        if not rows:
            af.ok, af.reason = False, "No transactions uploaded"
        elif not has_buy:
            af.ok, af.reason = False, "Purchases not in the uploaded statements"
        elif not _units_match(units, held_units if active else 0.0):
            af.ok = False
            af.reason = (f"Transactions add up to {units:,.3f} units but {held_units if active else 0:,.3f} "
                         "are held: earlier history missing")
        return af

    def manual(key, name, invested, value, rate_pct, since_year, label):
        since = date(since_year, 1, 1) if since_year else None
        flows = manual_flows(invested, value, rate_pct, since, today)
        af = AssetFlows(key, name, flows, value, source=label, manual_rate=rate_pct / 100.0)
        if not flows:
            af.ok, af.reason = False, f"{label}: not enough data (value or start year missing)"
        return af

    from app.services.cas_import_service import is_demat_holding
    for f in funds:
        gtype = _MF_TYPE.get(f["fund_category"], ASSET_TYPE_DEBT_MF)
        if stocks_manual and is_demat_holding(f):      # Zerodha gold ETF: Console XIRR
            if f["is_active"]:
                value = goals_model.get_asset_current_value(gtype, f["id"])
                out[(gtype, f["id"])] = manual(
                    (gtype, f["id"]), f["fund_name"] + " [Zerodha]", f["purchase_value"] or 0.0,
                    value, stocks_manual["xirr"], stocks_manual["since_year"],
                    "XIRR entered from Zerodha Console")
            continue
        rows = txns.get((txn_model.ASSET_MF, f["id"]), [])
        if not f["is_active"] and not rows:
            continue
        value = goals_model.get_asset_current_value(gtype, f["id"]) if f["is_active"] else 0.0
        name = f["fund_name"] + (f" ({f['folio_number']})" if f.get("folio_number") else "")
        if not f["is_active"]:
            name += " [redeemed]"
        out[(gtype, f["id"])] = from_txns((gtype, f["id"]), name, rows, f["units"] or 0.0,
                                          value, bool(f["is_active"]))

    for s in stocks:
        if stocks_manual:          # XIRR entered from Zerodha Console replaces tradebook rows
            if s["is_active"]:
                value = goals_model.get_asset_current_value(ASSET_TYPE_STOCKS, s["id"])
                out[(ASSET_TYPE_STOCKS, s["id"])] = manual(
                    (ASSET_TYPE_STOCKS, s["id"]), f"{s['company_name']} ({s['ticker_symbol']})",
                    s["purchase_value"] or 0.0, value, stocks_manual["xirr"],
                    stocks_manual["since_year"], "XIRR entered from Zerodha Console")
            continue
        rows = txns.get((txn_model.ASSET_STOCK, s["id"]), [])
        if not s["is_active"] and not rows:
            continue
        value = goals_model.get_asset_current_value(ASSET_TYPE_STOCKS, s["id"]) if s["is_active"] else 0.0
        name = f"{s['company_name']} ({s['ticker_symbol']})"
        out[(ASSET_TYPE_STOCKS, s["id"])] = from_txns(
            (ASSET_TYPE_STOCKS, s["id"]), name, rows, s["quantity"] or 0.0, value,
            bool(s["is_active"]))

    for sym, rows in ({} if stocks_manual else sold_stock).items():   # shares not held
        out[("stock_sold", sym)] = from_txns(("stock_sold", sym), f"{sym} [not held]", rows,
                                             0.0, 0.0, False)

    from app.models.debt import fd_current_value
    for fd in fds:
        d = _d(fd["start_date"])
        af = AssetFlows((ASSET_TYPE_FD, fd["id"]), f"FD — {fd['bank_name']}",
                        [(d, -float(fd["principal"]))] if d else [], float(fd_current_value(fd)))
        if not d:
            af.ok, af.reason = False, "No start date"
        out[af.key] = af
    for b in bonds:
        d = _d(b["purchase_date"])
        cost = float(b["units"]) * float(b["purchase_price"])
        af = AssetFlows((ASSET_TYPE_BONDS, b["id"]), f"Bond — {b['bond_name']}",
                        [(d, -cost)] if d else [],
                        goals_model.get_asset_current_value(ASSET_TYPE_BONDS, b["id"]))
        if not d:
            af.ok, af.reason = False, "No purchase date"
        out[af.key] = af
    for g in sgbs:
        d = _d(g["purchase_date"])
        cost = float(g["units"]) * float(g["issue_price"])
        af = AssetFlows((ASSET_TYPE_SGB, g["id"]), f"SGB — {g['series_name']}",
                        [(d, -cost)] if d else [],
                        goals_model.get_asset_current_value(ASSET_TYPE_SGB, g["id"]))
        if not d:
            af.ok, af.reason = False, "No purchase date"
        out[af.key] = af

    if ppf and (ppf["current_balance"] or 0) > 0:
        ppf = dict(ppf)
        deposits = ppf_deposits(ppf)
        af = AssetFlows((ASSET_TYPE_PPF, 1), "PPF", deposits, float(ppf["current_balance"]),
                        value_date=_d(ppf.get("as_of_date")),
                        source="Deposits from the PPF screen")
        if not deposits:
            af.ok, af.reason = False, _NOT_SUPPORTED[ASSET_TYPE_PPF]
        out[af.key] = af

    if pf and (pf["total_balance"] or 0) > 0:
        pf = dict(pf)
        if pf.get("xirr") is None:
            out[(ASSET_TYPE_PF, 1)] = AssetFlows(
                (ASSET_TYPE_PF, 1), "Provident Fund (PF)", [], float(pf["total_balance"]),
                ok=False, reason=_NOT_SUPPORTED[ASSET_TYPE_PF])
        else:
            out[(ASSET_TYPE_PF, 1)] = manual(
                (ASSET_TYPE_PF, 1), "Provident Fund (PF)", float(pf.get("total_contributions") or 0.0),
                float(pf["total_balance"]), float(pf["xirr"]), pf.get("xirr_since_year"),
                "XIRR entered on the PF screen")

    if nps:
        nps = dict(nps)
        for tier, corpus, contrib, rate in (
                ("Tier I", nps["tier1_corpus"], nps["tier1_contributions"], nps.get("xirr_tier1")),
                ("Tier II", nps["tier2_corpus"], nps["tier2_contributions"],
                 nps.get("xirr_tier2") if nps.get("xirr_tier2") is not None
                 else nps.get("xirr_tier1"))):
            if not corpus:
                continue
            key = (ASSET_TYPE_NPS, 1) if tier == "Tier I" else (ASSET_TYPE_NPS + "_t2", 1)
            if rate is None:
                af = AssetFlows(key, f"NPS {tier}", [], float(corpus), ok=False,
                                reason=_NOT_SUPPORTED[ASSET_TYPE_NPS])
            else:
                af = manual(key, f"NPS {tier}", float(contrib or 0.0), float(corpus),
                            float(rate), nps.get("xirr_since_year"), "XIRR entered from NPS app")
            out[key] = af

    for af in out.values():                        # future-dated rows would break XIRR
        af.flows = [(d, a) for d, a in af.flows if d <= today]
    return out


def _unsupported(asset_type: str, asset_id: int) -> AssetFlows:
    value = goals_model.get_asset_current_value(asset_type, asset_id)
    name = _UNSUPPORTED_NAME.get(asset_type, asset_type)
    if asset_type == ASSET_TYPE_REAL_ESTATE:
        conn = get_connection()
        try:
            row = conn.execute("SELECT property_name FROM real_estate WHERE id = ?",
                               (asset_id,)).fetchone()
            if row:
                name = f"Real estate — {row['property_name']}"
        finally:
            conn.close()
    return AssetFlows((asset_type, asset_id), name, [], value, ok=False,
                      reason=_NOT_SUPPORTED.get(asset_type, "Not supported"))


def _combine(assets: list[AssetFlows], today: date) -> XirrResult:
    res = XirrResult(rate=None)
    flows: list[tuple[date, float]] = []
    for af in assets:
        if af.ok:
            res.included.append(af)
            flows += af.all_flows(today)
            res.invested += af.invested
            res.received += af.received
            res.current_value += af.value
        else:
            res.excluded.append(af)
            res.excluded_value += af.value
    if flows:
        res.since = min(d for d, _ in flows)
        res.rate = xirr(flows)
        if res.rate is None:
            res.note = "Could not calculate from these cash flows"
        elif (today - res.since).days < 365:
            res.note = "Less than a year of history: the annualised figure can swing a lot"
    else:
        res.note = "No assets with dated cash flows"
    return res


def _other_held_assets(seen: set[tuple]) -> list[AssetFlows]:
    """PF / PPF / NPS / real estate currently held: excluded but counted for coverage."""
    out = []
    conn = get_connection()
    try:
        for atype, table in ((ASSET_TYPE_PF, "pf_account"), (ASSET_TYPE_PPF, "ppf_account"),
                             (ASSET_TYPE_NPS, "nps_account"),
                             (ASSET_TYPE_REAL_ESTATE, "real_estate")):
            for r in conn.execute(f"SELECT id FROM {table}"):
                if (atype, r["id"]) not in seen:
                    out.append((atype, r["id"]))
    finally:
        conn.close()
    return [af for af in (_unsupported(t, i) for t, i in out) if af.value]


def calculate(today: date | None = None) -> dict:
    """{"portfolio": XirrResult, "goals": {goal_id: XirrResult | None}}.

    Emergency-fund assets are left out of the portfolio figure; emergency goals map to None.
    """
    today = today or date.today()
    flows = collect_asset_flows(today)
    goals = goals_model.get_all_goals()
    tag_map = goals_model.get_goal_to_assets_map()

    emergency: set[tuple] = set()
    for g in goals:
        if goals_model.is_emergency_goal(g):
            emergency.update(tag_map.get(g["id"], []))

    port_assets = [af for k, af in flows.items() if k not in emergency
                   and not (k[0] == ASSET_TYPE_NPS + "_t2" and (ASSET_TYPE_NPS, 1) in emergency)]
    port_assets += [af for af in _other_held_assets(emergency | set(flows))]
    portfolio = _combine(port_assets, today)
    if emergency:
        ef_value = sum(goals_model.get_asset_current_value(t, i) for t, i in emergency)
        portfolio.note = (portfolio.note + "; " if portfolio.note else "") + \
            f"Emergency fund ({len(emergency)} asset(s)) is not included"
        portfolio.emergency_value = ef_value

    goal_results: dict[int, XirrResult | None] = {}
    for g in goals:
        if goals_model.is_emergency_goal(g):
            goal_results[g["id"]] = None
            continue
        assets = []
        keys = [tuple(k) for k in tag_map.get(g["id"], [])]
        if (ASSET_TYPE_NPS, 1) in keys and (ASSET_TYPE_NPS + "_t2", 1) in flows:
            keys.append((ASSET_TYPE_NPS + "_t2", 1))      # NPS is tagged as one asset
        for key in keys:
            af = flows.get(tuple(key))
            if af is None:
                af = _unsupported(key[0], key[1]) if key[0] in _NOT_SUPPORTED else \
                    AssetFlows(tuple(key), str(key), [], 0.0, ok=False, reason="Asset not found or inactive")
            assets.append(af)
        goal_results[g["id"]] = _combine(assets, today) if assets else XirrResult(
            rate=None, note="No assets tagged")
    return {"portfolio": portfolio, "goals": goal_results}


def format_rate(rate: float | None) -> str:
    return "—" if rate is None else f"{rate * 100:.2f}%"
