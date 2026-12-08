"""Public Provident Fund (PPF) widget — single-record edit form."""

import json

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QPushButton,
    QLabel, QLineEdit, QTextEdit, QHBoxLayout,
    QScrollArea, QComboBox, QDialog, QTableWidget, QHeaderView,
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont

from app.models import debt as debt_model
from app.core.security import encrypt_field, safe_decrypt_field
from app.core.session import session
from app.ui.widgets import (
    title_label, section_label, separator,
    make_amount_spin, make_date_edit, info_dialog, error_dialog,
)
from app.services.formatters import format_inr, format_date, format_rate

_INPUT_H = 34   # minimum height for all input controls


class PPFWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()

    def _build_ui(self):
        # ── Scroll area wraps all content ────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)

        # ── Title + hint ──────────────────────────────────────────────────────
        layout.addWidget(title_label("Public Provident Fund (PPF)"))

        hint = QLabel(
            "PPF is a government-backed, 15-year savings scheme. "
            "Update your balance periodically from your bank passbook or statement.<br>"
            "<b>XIRR</b> is calculated from the opening date, your deposits (amount and "
            "frequency, or year by year) and the balance on the 'as of' date. The interest rate "
            "is not needed for XIRR: the balance already includes all interest credited."
        )
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addWidget(separator())

        # ── Summary display ───────────────────────────────────────────────────
        self.balance_display = QLabel("Current Balance: ₹0")
        self.balance_display.setFont(QFont("Segoe UI", 16, QFont.Weight.Bold))
        self.balance_display.setObjectName("bigValue")
        layout.addWidget(self.balance_display)

        info_row = QHBoxLayout()
        self.date_display = QLabel("As of: —")
        self.date_display.setObjectName("subValue")
        self.rate_display = QLabel("Interest Rate: —")
        self.rate_display.setObjectName("subValue")
        self.maturity_display = QLabel("Maturity: —")
        self.maturity_display.setObjectName("subValue")
        info_row.addWidget(self.date_display)
        info_row.addWidget(QLabel("  |  "))
        info_row.addWidget(self.rate_display)
        info_row.addWidget(QLabel("  |  "))
        info_row.addWidget(self.maturity_display)
        info_row.addWidget(QLabel("  |  "))
        self.xirr_display = QLabel("XIRR: —")
        self.xirr_display.setObjectName("subValue")
        info_row.addWidget(self.xirr_display)
        info_row.addStretch()
        layout.addLayout(info_row)

        layout.addWidget(separator())
        layout.addWidget(section_label("Update Details"))

        # ── Form ──────────────────────────────────────────────────────────────
        form = QFormLayout()
        form.setSpacing(10)

        self.balance_spin = make_amount_spin()
        self.balance_spin.setMinimumHeight(_INPUT_H)
        form.addRow("Current Balance (₹):", self.balance_spin)

        self.as_of_date_edit = make_date_edit()
        self.as_of_date_edit.setMinimumHeight(_INPUT_H)
        form.addRow("As of Date:", self.as_of_date_edit)

        self.freq_combo = QComboBox()
        self.freq_combo.addItem("Yearly (one deposit a year)", "yearly")
        self.freq_combo.addItem("Monthly", "monthly")
        self.freq_combo.setMinimumHeight(_INPUT_H)
        self.freq_combo.setToolTip("Deposits are assumed on the opening date's day: every year "
                                   "on its anniversary, or every month.")
        form.addRow("Deposit Frequency:", self.freq_combo)

        self.annual_spin = make_amount_spin(max_val=150000)
        self.annual_spin.setMinimumHeight(_INPUT_H)
        self.annual_spin.setToolTip("Amount of each deposit (per year or per month)")
        form.addRow("Deposit Amount (₹):", self.annual_spin)

        sched_row = QHBoxLayout()
        self.btn_schedule = QPushButton("Deposits by financial year…")
        self.btn_schedule.setObjectName("secondaryButton")
        self.btn_schedule.setToolTip("Optional: enter what you actually deposited each year, "
                                     "from your passbook, if it was not the same every year.")
        self.btn_schedule.clicked.connect(self._edit_schedule)
        self.schedule_lbl = QLabel("")
        self.schedule_lbl.setObjectName("hintLabel")
        sched_row.addWidget(self.btn_schedule)
        sched_row.addWidget(self.schedule_lbl)
        sched_row.addStretch()
        form.addRow("", sched_row)
        self._schedule: dict[str, float] = {}

        self.rate_spin = make_amount_spin(min_val=0.0, max_val=20.0, prefix="")
        self.rate_spin.setDecimals(2)
        self.rate_spin.setSuffix(" %")
        self.rate_spin.setValue(7.1)
        self.rate_spin.setMinimumHeight(_INPUT_H)
        self.rate_spin.setToolTip("Current PPF rate, for reference. Not used for XIRR.")
        form.addRow("Interest Rate (%):", self.rate_spin)

        self.acct_edit = QLineEdit()
        self.acct_edit.setPlaceholderText("e.g. 0012345678 (optional)")
        self.acct_edit.setMinimumHeight(_INPUT_H)
        self.acct_edit.setMaxLength(50)
        form.addRow("Account Number:", self.acct_edit)

        self.bank_edit = QLineEdit()
        self.bank_edit.setPlaceholderText("e.g. SBI, Post Office, HDFC")
        self.bank_edit.setMinimumHeight(_INPUT_H)
        self.bank_edit.setMaxLength(100)
        form.addRow("Bank / Post Office:", self.bank_edit)

        self.opening_date_edit = make_date_edit()
        self.opening_date_edit.setMinimumHeight(_INPUT_H)
        form.addRow("Opening Date:", self.opening_date_edit)

        self.maturity_date_edit = make_date_edit()
        self.maturity_date_edit.setMinimumHeight(_INPUT_H)
        form.addRow("Maturity Date:", self.maturity_date_edit)

        self.notes_edit = QTextEdit()
        self.notes_edit.setMaximumHeight(70)
        self.notes_edit.setPlaceholderText("Optional notes")
        form.addRow("Notes:", self.notes_edit)

        layout.addLayout(form)

        btn_save = QPushButton("Save")
        btn_save.setObjectName("primaryButton")
        btn_save.setMaximumWidth(120)
        btn_save.clicked.connect(self._save)
        layout.addWidget(btn_save)

        layout.addStretch()

        # ── Wire scroll area ──────────────────────────────────────────────────
        scroll.setWidget(content)
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.addWidget(scroll)

    def refresh(self):
        ppf = debt_model.get_ppf()
        if ppf:
            self.balance_display.setText(
                f"Current Balance: {format_inr(ppf['current_balance'])}"
            )
            self.date_display.setText(f"As of: {format_date(ppf['as_of_date'])}")
            self.rate_display.setText(f"Interest Rate: {format_rate(ppf['interest_rate'])}")
            self.maturity_display.setText(
                f"Maturity: {format_date(ppf['maturity_date']) if ppf.get('maturity_date') else '—'}"
            )
            self.balance_spin.setValue(ppf["current_balance"])
            freq = ppf.get("contribution_frequency") or "yearly"
            self.freq_combo.setCurrentIndex(max(0, self.freq_combo.findData(freq)))
            amount = ppf.get("contribution_amount")
            if amount is None:
                amount = (ppf.get("annual_contribution") or 0.0) / (12 if freq == "monthly" else 1)
            self.annual_spin.setValue(amount)
            try:
                self._schedule = json.loads(ppf.get("deposit_schedule") or "{}")
            except ValueError:
                self._schedule = {}
            self._update_schedule_label()
            self._update_xirr()
            self.rate_spin.setValue(ppf.get("interest_rate", 7.1))
            self.acct_edit.setText(safe_decrypt_field(ppf.get("account_number", ""), session.aes_key))
            self.bank_edit.setText(ppf.get("bank_name", ""))
            self.notes_edit.setPlainText(ppf.get("notes", ""))

            from PyQt6.QtCore import QDate
            for date_str, widget in [
                (ppf["as_of_date"], self.as_of_date_edit),
                (ppf.get("opening_date", ""), self.opening_date_edit),
                (ppf.get("maturity_date", ""), self.maturity_date_edit),
            ]:
                if date_str:
                    d = QDate.fromString(date_str, "yyyy-MM-dd")
                    if d.isValid():
                        widget.setDate(d)

    def _update_schedule_label(self):
        n = len(self._schedule)
        self.schedule_lbl.setText(f"{n} year(s) entered separately" if n else
                                  "Same amount every year")

    def _update_xirr(self):
        from app.services import xirr_service as xs
        try:
            af = xs.collect_asset_flows().get(("ppf", 1))
        except Exception:
            af = None
        if af is None or not af.ok:
            self.xirr_display.setText("XIRR: — (enter opening date and deposits)")
            return
        from datetime import date
        rate = xs.xirr(af.all_flows(date.today()))
        self.xirr_display.setText(f"XIRR: {xs.format_rate(rate)} on "
                                  f"{format_inr(af.invested)} deposited")

    def _edit_schedule(self):
        start = self.opening_date_edit.date().toPyDate()
        end = self.as_of_date_edit.date().toPyDate()
        if end <= start:
            error_dialog(self, "PPF", "Set the opening date and an 'as of' date after it first.")
            return
        dlg = PPFScheduleDialog(start, end, self.freq_combo.currentData(),
                                self.annual_spin.value(), self._schedule, self)
        if dlg.exec():
            self._schedule = dlg.schedule()
            self._update_schedule_label()

    def _save(self):
        balance = self.balance_spin.value()
        as_of = self.as_of_date_edit.date().toString("yyyy-MM-dd")
        debt_model.save_ppf(
            current_balance=balance,
            as_of_date=as_of,
            account_number=encrypt_field(self.acct_edit.text().strip(), session.aes_key) if session.aes_key else self.acct_edit.text().strip(),
            bank_name=self.bank_edit.text().strip(),
            opening_date=self.opening_date_edit.date().toString("yyyy-MM-dd"),
            maturity_date=self.maturity_date_edit.date().toString("yyyy-MM-dd"),
            annual_contribution=self.annual_spin.value() * (
                12 if self.freq_combo.currentData() == "monthly" else 1),
            interest_rate=self.rate_spin.value(),
            notes=self.notes_edit.toPlainText().strip(),
            contribution_frequency=self.freq_combo.currentData(),
            contribution_amount=self.annual_spin.value(),
            deposit_schedule=json.dumps(self._schedule) if self._schedule else None,
        )
        self.refresh()
        info_dialog(self, "Saved", "PPF account updated.")


class PPFScheduleDialog(QDialog):
    """Amount deposited in each financial year (from the passbook)."""

    def __init__(self, start, end, frequency: str, amount: float, schedule: dict, parent=None):
        super().__init__(parent)
        from app.services import xirr_service as xs
        self.setWindowTitle("PPF deposits by financial year")
        self.setMinimumSize(460, 520)
        layout = QVBoxLayout(self)
        hint = QLabel("Enter the total deposited in each financial year (April–March), from your "
                      "passbook. Years left at the regular amount follow the deposit amount and "
                      "frequency on the PPF screen.")
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # Regular total per FY, from the same deposit dates the XIRR uses
        regular = xs.ppf_deposits({"opening_date": start.isoformat(), "as_of_date": end.isoformat(),
                                   "contribution_frequency": frequency,
                                   "contribution_amount": amount})
        self._regular: dict[str, float] = {}
        for d, a in regular:
            self._regular[xs.fy_label(d)] = self._regular.get(xs.fy_label(d), 0.0) - a
        fys = []
        y = start.year if start.month >= 4 else start.year - 1
        while True:
            fy = f"{y}-{str(y + 1)[2:]}"
            fys.append(fy)
            if xs.fy_label(end) == fy:
                break
            y += 1
        self._fys = fys

        self.tbl = QTableWidget(len(fys), 2)
        self.tbl.setHorizontalHeaderLabels(["Financial year", "Deposited (₹)"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._spins = []
        from PyQt6.QtWidgets import QTableWidgetItem
        for i, fy in enumerate(fys):
            item = QTableWidgetItem(fy)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.tbl.setItem(i, 0, item)
            spin = make_amount_spin(max_val=150000)
            spin.setValue(float(schedule.get(fy, self._regular.get(fy, 0.0))))
            self.tbl.setCellWidget(i, 1, spin)
            self._spins.append(spin)
        layout.addWidget(self.tbl, 1)

        btns = QHBoxLayout()
        btn_reset = QPushButton("Reset to regular amount")
        btn_reset.setObjectName("secondaryButton")
        btn_reset.clicked.connect(self._reset)
        btns.addWidget(btn_reset)
        btns.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("OK")
        ok.setObjectName("primaryButton")
        ok.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        layout.addLayout(btns)

    def _reset(self):
        for fy, spin in zip(self._fys, self._spins):
            spin.setValue(self._regular.get(fy, 0.0))

    def schedule(self) -> dict[str, float]:
        """Only the years that differ from the regular amount."""
        out = {}
        for fy, spin in zip(self._fys, self._spins):
            if abs(spin.value() - self._regular.get(fy, 0.0)) > 0.5:
                out[fy] = spin.value()
        return out
