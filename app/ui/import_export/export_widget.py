"""Tools → Export to Excel: password-protected workbook of the whole portfolio."""

import os
from datetime import date

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit, QPushButton,
    QFileDialog, QFrame,
)

from app.core.session import session
from app.ui.widgets import title_label, separator, error_dialog, info_dialog

MIN_PASSWORD = 6

_SHEETS = [
    ("Summary", "Net worth, allocation by asset class, breakdown by asset, liabilities, goals "
                "and an allocation pie chart (like the dashboard)"),
    ("Debt / Equity / Gold / Real Estate", "One sheet per asset class: a summary, then one "
                                           "table per page (PF, PPF, NPS, FDs, Bonds, MFs, "
                                           "Stocks, SGB, Properties) with totals"),
    ("Liabilities", "Summary by loan type, then each loan with outstanding, EMI and % repaid"),
    ("Goals", "Progress of every goal, its asset allocation and the assets tagged to it"),
    ("Net Worth History", "All monthly snapshots with month-on-month change"),
    ("Insurance & Protection, Investment Records, Contacts", "Everything in the Records section"),
]


class ExportWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)
        layout.addWidget(title_label("Export to Excel"))
        layout.addWidget(separator())

        intro = QLabel("Creates one Excel workbook with your complete portfolio. Values are the "
                       "same as shown in the app today.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        sheets = QLabel("<b>Sheets included</b><br>" + "<br>".join(
            f"• <b>{name}</b>: {desc}" for name, desc in _SHEETS))
        sheets.setTextFormat(Qt.TextFormat.RichText)
        sheets.setWordWrap(True)
        layout.addWidget(sheets)

        card = QFrame()
        card.setObjectName("settingsCard")
        form_box = QVBoxLayout(card)
        warn = QLabel("⚠ The file contains <b>full account numbers</b> (bank, FD, PF/PPF, loan, "
                      "demat) and personal records, so it is encrypted with a password. Excel "
                      "asks for this password when opening the file. It cannot be recovered "
                      "if you forget it.")
        warn.setTextFormat(Qt.TextFormat.RichText)
        warn.setWordWrap(True)
        form_box.addWidget(warn)

        form = QFormLayout()
        self.pwd = QLineEdit()
        self.pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd.setPlaceholderText(f"At least {MIN_PASSWORD} characters")
        self.pwd.setMaxLength(128)
        form.addRow("File password:", self.pwd)
        self.pwd2 = QLineEdit()
        self.pwd2.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd2.setMaxLength(128)
        self.pwd2.returnPressed.connect(self._export)
        form.addRow("Confirm password:", self.pwd2)
        form_box.addLayout(form)

        row = QHBoxLayout()
        row.addStretch()
        self.btn = QPushButton("Export to Excel…")
        self.btn.setObjectName("primaryButton")
        self.btn.clicked.connect(self._export)
        row.addWidget(self.btn)
        form_box.addLayout(row)
        layout.addWidget(card)

        self.status = QLabel("")
        self.status.setObjectName("hintLabel")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        layout.addStretch()

    def refresh(self):
        self.pwd.clear()
        self.pwd2.clear()

    def _export(self):
        pwd = self.pwd.text()
        if len(pwd) < MIN_PASSWORD:
            error_dialog(self, "Export", f"Use a password of at least {MIN_PASSWORD} characters.")
            return
        if pwd != self.pwd2.text():
            error_dialog(self, "Export", "The two passwords do not match.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Excel Export", f"Financial_Portfolio_{date.today():%Y-%m-%d}.xlsx",
            "Excel Files (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"

        from app.services import excel_export_service as xs
        QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            data = xs.export_to_excel(path, pwd, session.aes_key)
        except Exception as exc:
            QGuiApplication.restoreOverrideCursor()
            error_dialog(self, "Export Failed", f"The workbook could not be created.\n\n{exc}")
            return
        QGuiApplication.restoreOverrideCursor()
        self.pwd.clear()
        self.pwd2.clear()
        holdings = sum(len(s.rows) for s in data.sections)
        self.status.setText(f"Last export: {path}")
        info_dialog(self, "Export Complete",
                    f"Exported {holdings} holding(s), {len(data.goals)} goal(s) and "
                    f"{len(data.snapshots)} snapshot(s) to:\n{path}\n\n"
                    "Open it in Excel with the password you just set.")
