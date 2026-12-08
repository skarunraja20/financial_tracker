"""Upload a CAS statement (MF Central Excel or CAMS/KFintech PDF) and preview the mutual
fund changes and transactions before saving."""

import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QComboBox,
    QFileDialog, QTableWidget, QTableWidgetItem, QHeaderView, QInputDialog, QLineEdit,
    QApplication,
)

from app.core.constants import FUND_CATEGORY_DEBT, FUND_CATEGORY_EQUITY, FUND_CATEGORY_GOLD
from app.models import mutual_fund as mf_model
from app.services import cas_import_service as cas
from app.services import cams_pdf_service as cams_pdf
from app.services import import_service
from app.services.formatters import format_inr
from app.ui.widgets import title_label, separator, error_dialog, info_dialog

_CATEGORIES = [
    (FUND_CATEGORY_EQUITY, "Equity"),
    (FUND_CATEGORY_DEBT, "Debt"),
    (FUND_CATEGORY_GOLD, "Gold"),
]
_CAT_LABEL = dict(_CATEGORIES)


def run_cas_upload(parent, path: str | None = None) -> bool:
    """Pick a file (unless given), parse it, show the preview. Returns True if data was saved."""
    if not path:
        path, _ = QFileDialog.getOpenFileName(
            parent, "Select CAS statement", "",
            "CAS statement (*.pdf *.xlsx *.xls *.csv);;CAMS / KFintech PDF (*.pdf);;"
            "MF Central Excel (*.xlsx *.xls *.csv);;All files (*)",
        )
    if not path:
        return False
    try:
        parsed = _parse(parent, path)
        if parsed is None:
            return False
        cas.resolve_ambiguous(parsed)
    except ValueError as exc:
        error_dialog(parent, "CAS Upload", str(exc))
        return False
    except Exception as exc:  # unexpected layout problems
        error_dialog(parent, "CAS Upload", f"Could not read this statement:\n\n{exc}")
        return False

    if not parsed.holdings and not parsed.history_only:
        msg = "No mutual funds with an invested value were found in this statement."
        if parsed.skipped_zero:
            msg += f"\n\n{len(parsed.skipped_zero)} fund(s) with zero invested value were ignored."
        info_dialog(parent, "CAS Upload", msg)
        return False

    plan = cas.build_import_plan(parsed.holdings, parsed.folios, parsed.period_to)
    dlg = CasPreviewDialog(path, parsed, plan, parent)
    return bool(dlg.exec())


def _parse(parent, path: str):
    """Parse an Excel CAS directly, or a CAMS PDF after asking for its password."""
    if not cams_pdf.is_pdf(path):
        return cas.parse_cas_file(path)
    password = ""
    prompt = ("This CAS PDF is password-protected.\n"
              "Enter the password you set when requesting the statement from CAMS:")
    while True:
        try:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                return cams_pdf.parse_cams_pdf(path, password)
            finally:
                QApplication.restoreOverrideCursor()
        except cams_pdf.PdfPasswordError as exc:
            if password:
                prompt = f"{exc}\nTry again:"
            password, ok = QInputDialog.getText(parent, "CAS PDF password", prompt,
                                                QLineEdit.EchoMode.Password)
            if not ok:
                return None


def _dmy(iso: str) -> str:
    from datetime import datetime
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%d-%b-%Y")
    except (ValueError, TypeError):
        return iso or "?"


def _check_item(checked: bool = True) -> QTableWidgetItem:
    item = QTableWidgetItem()
    item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
    item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
    return item


def _ro(text: str, right: bool = False) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
    align = Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft
    item.setTextAlignment(align | Qt.AlignmentFlag.AlignVCenter)
    return item


class CasPreviewDialog(QDialog):
    def __init__(self, path: str, parsed: "cas.ParseResult", plan: "cas.ImportPlan", parent=None):
        super().__init__(parent)
        self._path = path
        self._parsed = parsed
        self._plan = plan
        self._existing = {f["id"]: f for f in mf_model.get_all()}
        # "Mark inactive" candidates: funds in this CAS's folios that are gone or at zero
        # (plan.to_inactivate), plus hand-entered funds suggested as links (they return to
        # the list if the user unlinks them). Funds in other folios, e.g. a spouse's, are
        # never touched by this upload.
        cand = {f["id"]: f for f in plan.to_inactivate}
        for r in plan.rows:
            if r.suggested and r.existing_id in self._existing \
                    and self._existing[r.existing_id]["is_active"]:
                cand[r.existing_id] = self._existing[r.existing_id]
        self._inactive_candidates = list(cand.values())
        self._inactive_candidates.sort(key=lambda f: f["fund_name"].lower())
        self.setWindowTitle("Upload CAS — Review Mutual Funds")
        self.setMinimumSize(1100, 680)
        self._build_ui()
        self._refresh_inactive()

    # ── UI ──────────────────────────────────────────────────────────────────
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(title_label("Review CAS Import"))
        layout.addWidget(separator())

        total_inv = sum(r.holding.invested for r in self._plan.rows)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        period = ""
        if self._parsed.period_from or self._parsed.period_to:
            period = (f", period {_dmy(self._parsed.period_from)} to "
                      f"{_dmy(self._parsed.period_to)}")
        self._summary_head = (
            f"<b>{os.path.basename(self._path)}</b> ({self._parsed.sheet_name}{period}) — "
            f"{len(self._plan.rows)} fund(s), total invested <b>{format_inr(total_inv)}</b>."
        )
        if self._parsed.skipped_zero:
            self._summary_head += (f" Ignored {len(self._parsed.skipped_zero)} fund(s) with zero "
                                   "invested value.")
        n_txn, n_new = cas.count_new_transactions(self._parsed, self._plan)
        if n_txn:
            self._summary_head += (
                f"<br>Transactions (used for XIRR): <b>{n_txn}</b> in this statement, "
                f"<b>{n_new}</b> new. Transactions already saved are skipped, so overlapping "
                "statements can be uploaded safely.")
        if self._parsed.history_only:
            self._summary_head += (
                f" {len(self._parsed.history_only)} fully redeemed fund(s) have transactions in "
                "this period; their history is kept (as inactive funds) for portfolio XIRR.")
        n_stale = sum(1 for r in self._plan.rows if r.stale)
        if n_stale:
            self._summary_head += (
                f"<br><span style='color:#f9e2af'>⚠ This statement is older than the saved "
                f"figures for {n_stale} fund(s). Their units and values are kept; only new "
                "transactions are added.</span>")
        for w in self._parsed.warnings:
            self._summary_head += f"<br><span style='color:#f9e2af'>⚠ {w}</span>"
        layout.addWidget(self.summary)

        n_sugg = sum(1 for r in self._plan.rows if r.suggested)
        hint_text = ("<b>Action</b>: 'New fund' adds it; 'Update: …' overwrites that existing fund "
                     "and keeps its goal tags and notes. <b>Category</b> was taken from the "
                     "statement or guessed from the fund name, so check it.")
        if n_sugg:
            hint_text += (f"<br><span style='color:#f9e2af'>⚠ {n_sugg} fund(s) were linked to "
                          "funds you entered by hand, based on similar names (marked ★). "
                          "Check these links.</span>")
        hint = QLabel(hint_text)
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # Holdings table
        headers = ["Import", "Fund Name", "Folio", "Category", "Units", "Invested",
                   "Current Value", "Action"]
        self.tbl = QTableWidget(len(self._plan.rows), len(headers))
        self.tbl.setHorizontalHeaderLabels(headers)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.setObjectName("dataTable")
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)

        existing_sorted = sorted(self._existing.values(), key=lambda f: f["fund_name"].lower())
        self._cat_combos: list[QComboBox] = []
        self._link_combos: list[QComboBox] = []
        for i, row in enumerate(self._plan.rows):
            h = row.holding
            self.tbl.setItem(i, 0, _check_item(True))
            self.tbl.setItem(i, 1, _ro(("★ " if row.suggested else "") + h.fund_name))
            self.tbl.setItem(i, 2, _ro(h.folio_number))

            cat = QComboBox()
            for key, label in _CATEGORIES:
                cat.addItem(label, key)
            cat.setCurrentIndex(max(0, cat.findData(row.category)))
            if row.existing_id is None and h.category_source == "name":
                cat.setToolTip("Guessed from the fund name")
            self._cat_combos.append(cat)
            self.tbl.setCellWidget(i, 3, cat)

            self.tbl.setItem(i, 4, _ro(f"{h.units:,.3f}", True))
            self.tbl.setItem(i, 5, _ro(format_inr(h.invested, short=False), True))
            mv = h.market_value if h.market_value is not None else h.units * h.current_nav
            self.tbl.setItem(i, 6, _ro(format_inr(mv, short=False), True))

            link = QComboBox()
            link.addItem("New fund", None)
            for f in existing_sorted:
                label = f"Update: {f['fund_name']}"
                if f.get("folio_number"):
                    label += f" ({f['folio_number']})"
                if not f["is_active"]:
                    label += " [inactive]"
                link.addItem(label, f["id"])
            link.setCurrentIndex(max(0, link.findData(row.existing_id)))
            if row.suggested:
                link.setToolTip("Suggested from a similar fund name. Check it.")
            link.currentIndexChanged.connect(lambda _=0, r=i: self._on_link_changed(r))
            self._link_combos.append(link)
            self.tbl.setCellWidget(i, 7, link)
        self.tbl.itemChanged.connect(lambda _item: self._refresh_inactive())
        layout.addWidget(self.tbl, 3)

        # Existing funds not covered by this CAS
        self.tbl_inactive = None
        if self._inactive_candidates:
            lbl2 = QLabel(
                "<b>Funds in this statement's folios that are no longer held</b> (redeemed or "
                "zero invested). Ticked funds are marked inactive: hidden from screens, totals "
                "and goals, but not deleted. Funds in other folios (e.g. a family member's) "
                "are not affected by this upload."
            )
            lbl2.setWordWrap(True)
            layout.addWidget(lbl2)
            self.tbl_inactive = QTableWidget(len(self._inactive_candidates), 5)
            self.tbl_inactive.setHorizontalHeaderLabels(
                ["Mark inactive", "Fund Name", "Folio", "Category", "Invested"])
            self.tbl_inactive.verticalHeader().setVisible(False)
            self.tbl_inactive.setObjectName("dataTable")
            hh2 = self.tbl_inactive.horizontalHeader()
            hh2.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            hh2.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            for i, f in enumerate(self._inactive_candidates):
                self.tbl_inactive.setItem(i, 0, _check_item(True))
                self.tbl_inactive.setItem(i, 1, _ro(f["fund_name"]))
                self.tbl_inactive.setItem(i, 2, _ro(f.get("folio_number") or "—"))
                self.tbl_inactive.setItem(i, 3, _ro(_CAT_LABEL.get(f["fund_category"],
                                                                   f["fund_category"])))
                self.tbl_inactive.setItem(i, 4, _ro(format_inr(f["purchase_value"]), True))
            layout.addWidget(self.tbl_inactive, 1)

        # Buttons
        btns = QHBoxLayout()
        btn_all = QPushButton("Select all")
        btn_all.setObjectName("secondaryButton")
        btn_all.clicked.connect(lambda: self._set_all(True))
        btn_none = QPushButton("Select none")
        btn_none.setObjectName("secondaryButton")
        btn_none.clicked.connect(lambda: self._set_all(False))
        btns.addWidget(btn_all)
        btns.addWidget(btn_none)
        btns.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("Import")
        btn_ok.setObjectName("primaryButton")
        btn_ok.clicked.connect(self._on_import)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_ok)
        layout.addLayout(btns)

    # ── State helpers ───────────────────────────────────────────────────────
    def _row_checked(self, i: int) -> bool:
        item = self.tbl.item(i, 0)
        return item is not None and item.checkState() == Qt.CheckState.Checked

    def _linked_ids(self) -> set[int]:
        return {self._link_combos[i].currentData() for i in range(len(self._link_combos))
                if self._row_checked(i) and self._link_combos[i].currentData() is not None}

    def _on_link_changed(self, row: int):
        fund_id = self._link_combos[row].currentData()
        if fund_id is not None and fund_id in self._existing:
            cat = self._cat_combos[row]
            cat.setCurrentIndex(max(0, cat.findData(self._existing[fund_id]["fund_category"])))
        self._refresh_inactive()

    def _refresh_inactive(self):
        linked = self._linked_ids()
        if self.tbl_inactive is not None:
            self.tbl_inactive.blockSignals(True)
            for i, f in enumerate(self._inactive_candidates):
                chk = self.tbl_inactive.item(i, 0)
                if f["id"] in linked:
                    chk.setFlags(Qt.ItemFlag.NoItemFlags)
                    chk.setCheckState(Qt.CheckState.Unchecked)
                    chk.setText("Updated from CAS")
                elif chk.text():
                    # was linked before, now free again → back to default (ticked)
                    chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                    chk.setCheckState(Qt.CheckState.Checked)
                    chk.setText("")
            self.tbl_inactive.blockSignals(False)

        rows = [i for i in range(len(self._link_combos)) if self._row_checked(i)]
        n_upd = sum(1 for i in rows if self._link_combos[i].currentData() is not None)
        self.summary.setText(
            self._summary_head +
            f"<br>Selected: <b>{len(rows) - n_upd}</b> new, <b>{n_upd}</b> update(s), "
            f"<b>{len(self._inactive_ids())}</b> to mark inactive."
        )

    def _inactive_ids(self) -> list[int]:
        if self.tbl_inactive is None:
            return []
        linked = self._linked_ids()
        return [f["id"] for i, f in enumerate(self._inactive_candidates)
                if f["id"] not in linked
                and self.tbl_inactive.item(i, 0).checkState() == Qt.CheckState.Checked]

    def _set_all(self, checked: bool):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.tbl.blockSignals(True)
        for i in range(self.tbl.rowCount()):
            self.tbl.item(i, 0).setCheckState(state)
        self.tbl.blockSignals(False)
        self._refresh_inactive()

    # ── Save ────────────────────────────────────────────────────────────────
    def _on_import(self):
        new_rows, updates, seen = [], [], {}
        for i, row in enumerate(self._plan.rows):
            if not self._row_checked(i):
                continue
            fund_id = self._link_combos[i].currentData()
            if fund_id is not None:
                if fund_id in seen:
                    error_dialog(
                        self, "CAS Upload",
                        f"'{self._existing[fund_id]['fund_name']}' is chosen as the update target "
                        f"for two funds:\n\n• {seen[fund_id]}\n• {row.holding.fund_name}\n\n"
                        "Set one of them to 'New fund'.")
                    return
                seen[fund_id] = row.holding.fund_name
            category = self._cat_combos[i].currentData()
            existing = self._existing.get(fund_id) if fund_id is not None else None
            stale = existing is not None and cas._is_stale(existing, row.holding.nav_date)
            record = cas.holding_to_record(row.holding, category, existing, stale)
            if existing:
                updates.append((fund_id, record, row.holding))
            else:
                new_rows.append((record, row.holding))

        inactivate = self._inactive_ids()
        if not (new_rows or updates or inactivate or self._parsed.history_only):
            info_dialog(self, "CAS Upload", "Nothing selected to import.")
            return

        try:
            counts = cas.apply_import(self._parsed, new_rows, updates, inactivate)
        except Exception as exc:
            error_dialog(self, "CAS Upload", f"Import failed; no changes were saved.\n\n{exc}")
            return

        skipped = len(self._plan.rows) - len(new_rows) - len(updates)
        try:
            import_service.log_import(
                "mutual_fund_cas", os.path.basename(self._path),
                counts["added"] + counts["updated"],
                skipped + len(self._parsed.skipped_zero), "success",
                f"added={counts['added']} updated={counts['updated']} "
                f"inactivated={counts['inactivated']} zero_invested={len(self._parsed.skipped_zero)}",
            )
        except Exception:
            pass  # logging must never block a successful import

        info_dialog(
            self, "CAS Upload",
            f"Import complete.\n\nAdded: {counts['added']}\nUpdated: {counts['updated']}\n"
            f"Marked inactive: {counts['inactivated']}\n"
            f"Ignored (zero invested): {len(self._parsed.skipped_zero)}\n"
            f"Transactions added: {counts['transactions_added']}\n\n"
            "Funds are shown on the Equity, Debt and Gold Mutual Fund screens by category.",
        )
        self.accept()
