"""Provident Fund widget — single record edit form."""

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QPushButton,
    QLabel, QLineEdit, QTextEdit, QFrame, QHBoxLayout,
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont

from app.models import debt as debt_model
from app.core.security import encrypt_field, safe_decrypt_field
from app.core.session import session
from app.ui.widgets import (
    title_label, field_label, section_label, separator,
    make_amount_spin, make_date_edit, info_dialog, error_dialog,
)
from app.services.formatters import format_inr, format_date


class PFWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        layout.addWidget(title_label("Provident Fund (PF)"))

        hint = QLabel("PF balance is tracked as a single total figure. Update it periodically from your EPFO passbook.")
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addWidget(separator())

        # Current balance display
        self.balance_display = QLabel("Current Balance: ₹0")
        self.balance_display.setFont(QFont("Segoe UI", 16, QFont.Weight.Bold))
        self.balance_display.setObjectName("bigValue")
        layout.addWidget(self.balance_display)

        self.date_display = QLabel("As of: —")
        self.date_display.setObjectName("subValue")
        layout.addWidget(self.date_display)
        self.xirr_display = QLabel("XIRR: not entered")
        self.xirr_display.setObjectName("subValue")
        layout.addWidget(self.xirr_display)

        layout.addWidget(separator())
        layout.addWidget(section_label("Update Balance"))

        form = QFormLayout()
        form.setSpacing(10)

        self.balance_spin = make_amount_spin()
        form.addRow("Total PF Balance:", self.balance_spin)

        self.date_edit = make_date_edit()
        form.addRow("As of Date:", self.date_edit)

        from PyQt6.QtGui import QDoubleValidator
        from PyQt6.QtWidgets import QSpinBox
        from datetime import date as _date
        self.xirr_edit = QLineEdit()
        self.xirr_edit.setPlaceholderText("e.g. 8.25 (leave blank if not known)")
        v = QDoubleValidator(-99.99, 999.99, 2)
        v.setNotation(QDoubleValidator.Notation.StandardNotation)
        self.xirr_edit.setValidator(v)
        self.xirr_edit.setToolTip("Used for PF in portfolio and goal XIRR. Roughly the EPF "
                                  "interest rate over the years you have contributed.")
        form.addRow("XIRR (%):", self.xirr_edit)

        self.since_spin = QSpinBox()
        self.since_spin.setRange(1979, _date.today().year)
        self.since_spin.setSpecialValueText("Not set")
        self.since_spin.setValue(1979)
        form.addRow("Investing since (year):", self.since_spin)

        self.contrib_spin = make_amount_spin()
        self.contrib_spin.setToolTip("Optional: total of employee + employer contributions from "
                                     "the passbook. Shows the right 'Invested' amount in the XIRR "
                                     "breakdown; the rate is used either way.")
        form.addRow("Total Contributions (optional):", self.contrib_spin)

        self.acct_edit = QLineEdit()
        self.acct_edit.setPlaceholderText("Optional — account number (masked)")
        self.acct_edit.setMaxLength(50)
        form.addRow("Account Number:", self.acct_edit)

        self.notes_edit = QTextEdit()
        self.notes_edit.setMaximumHeight(60)
        self.notes_edit.setPlaceholderText("Optional notes")
        form.addRow("Notes:", self.notes_edit)

        layout.addLayout(form)

        btn_save = QPushButton("Save")
        btn_save.setObjectName("primaryButton")
        btn_save.setMaximumWidth(120)
        btn_save.clicked.connect(self._save)
        layout.addWidget(btn_save)

        layout.addStretch()

    def refresh(self):
        pf = debt_model.get_pf()
        if pf:
            self.balance_display.setText(f"Current Balance: {format_inr(pf['total_balance'])}")
            self.date_display.setText(f"As of: {format_date(pf['as_of_date'])}")
            self.balance_spin.setValue(pf["total_balance"])
            self.acct_edit.setText(safe_decrypt_field(pf.get("account_number", ""), session.aes_key))
            self.notes_edit.setPlainText(pf.get("notes", ""))
            x = pf.get("xirr")
            self.xirr_edit.setText("" if x is None else f"{x:g}")
            self.since_spin.setValue(pf.get("xirr_since_year") or self.since_spin.minimum())
            self.contrib_spin.setValue(pf.get("total_contributions") or 0.0)
            if x is None:
                self.xirr_display.setText("XIRR: not entered (PF is left out of portfolio XIRR)")
            else:
                since = f" since {pf['xirr_since_year']}" if pf.get("xirr_since_year") else ""
                self.xirr_display.setText(f"XIRR: {x:.2f}%{since}")
            from PyQt6.QtCore import QDate
            d = QDate.fromString(pf["as_of_date"], "yyyy-MM-dd")
            if d.isValid():
                self.date_edit.setDate(d)

    def _save(self):
        balance = self.balance_spin.value()
        as_of = self.date_edit.date().toString("yyyy-MM-dd")
        acct = encrypt_field(self.acct_edit.text().strip(), session.aes_key) if session.aes_key else self.acct_edit.text().strip()
        notes = self.notes_edit.toPlainText().strip()
        try:
            xirr = float(self.xirr_edit.text().strip()) if self.xirr_edit.text().strip() else None
        except ValueError:
            xirr = None
        since = None if self.since_spin.value() == self.since_spin.minimum() else self.since_spin.value()
        if xirr is not None and since is None and not self.contrib_spin.value():
            error_dialog(self, "PF XIRR", "Enter the year you started contributing (or the total "
                         "contributions) so the XIRR can be placed in time.")
            return
        debt_model.save_pf(balance, as_of, acct, notes, xirr=xirr, xirr_since_year=since,
                           total_contributions=self.contrib_spin.value() or None)
        self.refresh()
        info_dialog(self, "Saved", "PF balance updated.")
