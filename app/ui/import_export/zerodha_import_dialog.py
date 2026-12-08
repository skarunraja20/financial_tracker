"""Stocks import: Zerodha holdings report (with review screen), or the generic CSV template."""

import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QComboBox,
    QFileDialog, QTableWidget, QTableWidgetItem, QHeaderView,
)

from app.core.security import encrypt_field
from app.core.session import session
from app.models import equity as equity_model
from app.models import mutual_fund as mf_model
from app.services import import_service
from app.services import zerodha_import_service as zs
from app.services.formatters import format_inr
from app.ui.widgets import title_label, separator, error_dialog, info_dialog

_SECTIONS = [(zs.SECTION_STOCKS, "Stocks"), (zs.SECTION_GOLD_MF, "Gold MF")]


def run_stock_import(parent, path: str | None = None) -> bool:
    """Pick a Zerodha holdings report (unless given) and show the review dialog.

    Returns True if data was saved.
    """
    if not path:
        path, _ = QFileDialog.getOpenFileName(
            parent, "Select Zerodha holdings report", "",
            "Zerodha holdings (*.xlsx);;All files (*)",
        )
    if not path:
        return False
    try:
        parsed = zs.parse_zerodha_holdings(path)
    except ValueError as exc:
        error_dialog(parent, "Zerodha Import",
                     f"{exc}\n\nSee Settings → Import File Formats for the expected layout.")
        return False
    if not parsed.holdings:
        info_dialog(parent, "Zerodha Import", "No holdings with a quantity were found.")
        return False
    dlg = ZerodhaPreviewDialog(path, parsed, zs.build_plan(parsed.holdings), parent)
    return bool(dlg.exec())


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


class ZerodhaPreviewDialog(QDialog):
    def __init__(self, path: str, parsed: "zs.ZerodhaParse", plan: "zs.ZerodhaPlan", parent=None):
        super().__init__(parent)
        self._path = path
        self._parsed = parsed
        self._plan = plan
        self._stocks = {s["id"]: s for s in equity_model.get_all_stocks(active_only=False)}
        self._mfs = {f["id"]: f for f in mf_model.get_all()}
        self._inactive = ([("Stock", s["id"], s["ticker_symbol"], s["purchase_value"])
                           for s in plan.stocks_to_inactivate] +
                          [("Gold MF", f["id"], f["fund_name"], f["purchase_value"])
                           for f in plan.etfs_to_inactivate])
        self.setWindowTitle("Import Zerodha Holdings — Review")
        self.setMinimumSize(1000, 640)
        self._build_ui()
        self._refresh_actions()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(title_label("Review Zerodha Holdings"))
        layout.addWidget(separator())

        p = self._parsed
        total_inv = sum(h.invested for h in p.holdings)
        total_pres = sum(h.present for h in p.holdings)
        head = (f"<b>{os.path.basename(self._path)}</b> (sheet: {p.sheet_name}"
                f"{', client ' + p.client_id if p.client_id else ''}) — {len(p.holdings)} "
                f"holding(s), invested <b>{format_inr(total_inv)}</b>, "
                f"present value <b>{format_inr(total_pres)}</b>.")
        if p.summary_invested is not None and abs(p.summary_invested - total_inv) > 1:
            head += (f"<br><span style='color:#f9e2af'>⚠ The report summary says invested "
                     f"{format_inr(p.summary_invested)}; the rows add up to "
                     f"{format_inr(total_inv)}.</span>")
        if p.skipped_zero:
            head += f" Ignored {len(p.skipped_zero)} row(s) with zero quantity."
        self._head = head
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        hint = QLabel("Gold and silver ETFs go to <b>Gold MF</b> so they count as Gold in your "
                      "allocation; everything else goes to <b>Stocks</b>. Change the Section to "
                      "override. Price is Zerodha's previous closing price. Existing entries keep "
                      "their name, exchange, purchase date and notes.")
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        headers = ["Import", "Symbol", "Sector", "Section", "Qty", "Avg Price", "Close Price",
                   "Invested", "Present Value", "Action"]
        self.tbl = QTableWidget(len(self._plan.rows), len(headers))
        self.tbl.setHorizontalHeaderLabels(headers)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setAlternatingRowColors(True)
        self.tbl.setObjectName("dataTable")
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)

        self._section_combos: list[QComboBox] = []
        for i, row in enumerate(self._plan.rows):
            h = row.holding
            self.tbl.setItem(i, 0, _check_item(True))
            self.tbl.setItem(i, 1, _ro(h.symbol))
            self.tbl.setItem(i, 2, _ro(h.sector))
            combo = QComboBox()
            for key, label in _SECTIONS:
                combo.addItem(label, key)
            combo.setCurrentIndex(max(0, combo.findData(h.section)))
            combo.currentIndexChanged.connect(lambda _=0: self._refresh_actions())
            self._section_combos.append(combo)
            self.tbl.setCellWidget(i, 3, combo)
            self.tbl.setItem(i, 4, _ro(f"{h.quantity:,.0f}", True))
            self.tbl.setItem(i, 5, _ro(f"₹{h.avg_price:,.2f}", True))
            self.tbl.setItem(i, 6, _ro(f"₹{h.close_price:,.2f}", True))
            self.tbl.setItem(i, 7, _ro(format_inr(h.invested, short=False), True))
            pv = _ro(format_inr(h.present, short=False), True)
            pv.setForeground(Qt.GlobalColor.green if h.present >= h.invested
                             else Qt.GlobalColor.red)
            self.tbl.setItem(i, 8, pv)
            self.tbl.setItem(i, 9, _ro(""))
        self.tbl.itemChanged.connect(lambda _item: self._refresh_actions())
        layout.addWidget(self.tbl, 3)

        self.tbl_inactive = None
        if self._inactive:
            lbl = QLabel("<b>Holdings in the app that are not in this report</b> (sold). Ticked "
                         "ones are marked inactive: hidden from screens, totals and goals, but "
                         "not deleted. Untick anything you hold with another broker.")
            lbl.setWordWrap(True)
            layout.addWidget(lbl)
            self.tbl_inactive = QTableWidget(len(self._inactive), 4)
            self.tbl_inactive.setHorizontalHeaderLabels(
                ["Mark inactive", "Section", "Name", "Invested"])
            self.tbl_inactive.verticalHeader().setVisible(False)
            self.tbl_inactive.setObjectName("dataTable")
            hh2 = self.tbl_inactive.horizontalHeader()
            hh2.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            hh2.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            for i, (sec, _id, name, inv) in enumerate(self._inactive):
                self.tbl_inactive.setItem(i, 0, _check_item(True))
                self.tbl_inactive.setItem(i, 1, _ro(sec))
                self.tbl_inactive.setItem(i, 2, _ro(name))
                self.tbl_inactive.setItem(i, 3, _ro(format_inr(inv), True))
            self.tbl_inactive.itemChanged.connect(lambda _item: self._refresh_actions())
            layout.addWidget(self.tbl_inactive, 1)

        btns = QHBoxLayout()
        for text, state in (("Select all", True), ("Select none", False)):
            b = QPushButton(text)
            b.setObjectName("secondaryButton")
            b.clicked.connect(lambda _=False, s=state: self._set_all(s))
            btns.addWidget(b)
        btns.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("Import")
        btn_ok.setObjectName("primaryButton")
        btn_ok.clicked.connect(self._on_import)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_ok)
        layout.addLayout(btns)

    # ── State ───────────────────────────────────────────────────────────────
    def _checked(self, i: int) -> bool:
        item = self.tbl.item(i, 0)
        return item is not None and item.checkState() == Qt.CheckState.Checked

    def _target(self, i: int) -> tuple[str, int | None]:
        """(section, existing id or None) for row i."""
        row = self._plan.rows[i]
        sec = self._section_combos[i].currentData()
        return sec, (row.stock_id if sec == zs.SECTION_STOCKS else row.gold_mf_id)

    def _inactive_selected(self) -> list[tuple[str, int]]:
        if self.tbl_inactive is None:
            return []
        return [(sec, _id) for i, (sec, _id, _n, _v) in enumerate(self._inactive)
                if self.tbl_inactive.item(i, 0).checkState() == Qt.CheckState.Checked]

    def _refresh_actions(self):
        if self.tbl.item(0, 9) is None:
            return
        self.tbl.blockSignals(True)
        counts = {"new": 0, "upd": 0}
        for i in range(len(self._plan.rows)):
            sec, existing = self._target(i)
            item = self.tbl.item(i, 9)
            if existing is None:
                item.setText("New")
                item.setForeground(Qt.GlobalColor.green)
            else:
                active = (self._stocks if sec == zs.SECTION_STOCKS else self._mfs)[existing]["is_active"]
                item.setText("Update" if active else "Update (reactivate)")
                item.setForeground(Qt.GlobalColor.cyan)
            if self._checked(i):
                counts["upd" if existing else "new"] += 1
        self.tbl.blockSignals(False)
        self.summary.setText(
            self._head + f"<br>Selected: <b>{counts['new']}</b> new, <b>{counts['upd']}</b> "
            f"update(s), <b>{len(self._inactive_selected())}</b> to mark inactive.")

    def _set_all(self, checked: bool):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.tbl.blockSignals(True)
        for i in range(self.tbl.rowCount()):
            self.tbl.item(i, 0).setCheckState(state)
        self.tbl.blockSignals(False)
        self._refresh_actions()

    # ── Save ────────────────────────────────────────────────────────────────
    def _on_import(self):
        cid = self._parsed.client_id
        encrypt = (lambda s: encrypt_field(s, session.aes_key)) if session.aes_key else None
        new_s, upd_s, new_m, upd_m = [], [], [], []
        for i, row in enumerate(self._plan.rows):
            if not self._checked(i):
                continue
            sec, existing = self._target(i)
            if sec == zs.SECTION_STOCKS:
                rec = zs.stock_record(row.holding, self._stocks.get(existing), cid, encrypt)
                (upd_s.append((existing, rec)) if existing else new_s.append(rec))
            else:
                rec = zs.gold_mf_record(row.holding, self._mfs.get(existing), cid)
                (upd_m.append((existing, rec)) if existing else new_m.append(rec))

        inactive = self._inactive_selected()
        inact_s = [_id for sec, _id in inactive if sec == "Stock"]
        inact_m = [_id for sec, _id in inactive if sec == "Gold MF"]
        if not (new_s or upd_s or new_m or upd_m or inact_s or inact_m):
            info_dialog(self, "Zerodha Import", "Nothing selected to import.")
            return

        try:
            res = zs.apply_import(new_s, upd_s, inact_s, new_m, upd_m, inact_m)
        except Exception as exc:
            error_dialog(self, "Zerodha Import", f"Import failed; no changes were saved.\n\n{exc}")
            return
        try:
            from app.services.zerodha_tradebook_service import relink
            relink()      # attach earlier tradebook rows to newly added stocks
        except Exception:
            pass

        s, m = res["stocks"], res["gold_mf"]
        try:
            import_service.log_import(
                "stock_zerodha", os.path.basename(self._path),
                s["added"] + s["updated"] + m["added"] + m["updated"],
                len(self._plan.rows) - len(new_s) - len(upd_s) - len(new_m) - len(upd_m),
                "success",
                f"stocks={s} gold_mf={m} zero_qty={len(self._parsed.skipped_zero)}",
            )
        except Exception:
            pass

        info_dialog(
            self, "Zerodha Import",
            f"Import complete.\n\nStocks: {s['added']} added, {s['updated']} updated, "
            f"{s['inactivated']} marked inactive\n"
            f"Gold MF (ETFs): {m['added']} added, {m['updated']} updated, "
            f"{m['inactivated']} marked inactive",
        )
        self.accept()
