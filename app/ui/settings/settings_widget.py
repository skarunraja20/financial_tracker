"""Settings widget: exchange rate, gold price, security, backup, theme."""

import os
import shutil
from datetime import datetime
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout,
    QPushButton, QLabel, QLineEdit, QComboBox,
    QFrame, QScrollArea, QDialog,
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont

from app.models import settings as settings_model
from app.models import auth as auth_model
from app.core.constants import (
    DB_PATH, BACKUP_DIR, SECURITY_QUESTIONS, MAX_PASSWORD_LENGTH,
    CURRENCIES, TEMPLATES_DIR,
)
from app.core import security as sec
from app.ui.widgets import (
    make_amount_spin, make_rate_spin, title_label, separator,
    field_label, section_label, info_dialog, error_dialog,
)
from app.services import import_service


class SettingsWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()

    # ── Section card helper ────────────────────────────────────────────────────
    def _make_section_card(self, title: str):
        """Returns (outer_wrapper_widget, card_inner_layout).

        Uses a plain QLabel for the title instead of QGroupBox::title subcontrol,
        which is unreliable in PyQt6 and clips at the margin-top boundary.
        """
        outer = QWidget()
        vbox = QVBoxLayout(outer)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(8)

        # Fully visible title label — no floating subcontrol tricks needed
        lbl = QLabel(title)
        lbl.setObjectName("settingsCardTitle")
        vbox.addWidget(lbl)

        # Bordered card frame
        card = QFrame()
        card.setObjectName("settingsCard")
        inner = QVBoxLayout(card)
        inner.setContentsMargins(18, 16, 18, 16)
        inner.setSpacing(10)
        vbox.addWidget(card)

        return outer, inner

    # ── Build UI ───────────────────────────────────────────────────────────────
    def _build_ui(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(20)

        layout.addWidget(title_label("Settings"))
        layout.addWidget(separator())

        layout.addWidget(self._build_rates_section())
        layout.addWidget(self._build_security_section())
        layout.addWidget(self._build_backup_section())
        layout.addWidget(self._build_formats_section())
        layout.addWidget(self._build_templates_section())
        layout.addStretch()

        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

    # ── Section builders ───────────────────────────────────────────────────────
    def _build_rates_section(self) -> QWidget:
        outer, inner = self._make_section_card("Rates & Prices")

        form = QFormLayout()
        form.setSpacing(10)

        # ── Currency selector ─────────────────────────────────────────────────
        self.currency_combo = QComboBox()
        self.currency_combo.setMinimumHeight(36)
        saved_code = settings_model.get_currency()
        saved_idx  = 0
        for i, (code, meta) in enumerate(CURRENCIES.items()):
            self.currency_combo.addItem(
                f"{code}  —  {meta['name']}  ({meta['symbol']})", userData=code
            )
            if code == saved_code:
                saved_idx = i
        self.currency_combo.setCurrentIndex(saved_idx)
        form.addRow("Display Currency:", self.currency_combo)

        # Rate field — label and value update when currency changes
        self._rate_lbl = QLabel(f"1 {saved_code} = ₹")
        self.currency_rate_spin = make_amount_spin(min_val=0.001, max_val=1e6, prefix="₹ ")
        self.currency_rate_spin.setDecimals(4)
        self.currency_rate_spin.setValue(settings_model.get_currency_rate(saved_code))
        form.addRow(self._rate_lbl, self.currency_rate_spin)

        hint = QLabel("Enter the current market rate manually (no internet used).")
        hint.setObjectName("hintLabel")
        form.addRow("", hint)

        btn_save_rate = QPushButton("Save Currency & Rate")
        btn_save_rate.setObjectName("secondaryButton")
        btn_save_rate.clicked.connect(self._save_currency_rate)
        form.addRow("", btn_save_rate)

        # Wire up combo → rate field update
        self.currency_combo.currentIndexChanged.connect(self._on_currency_changed)

        form.addRow("", separator())

        # ── Gold price ────────────────────────────────────────────────────────
        self.gold_spin = make_amount_spin(min_val=1, max_val=1e7)
        self.gold_spin.setValue(settings_model.get_gold_price())
        self.gold_spin.setSuffix(" / gram")
        form.addRow("Gold Price (INR per gram):", self.gold_spin)

        last_upd = settings_model.get_gold_last_updated()
        if last_upd:
            try:
                dt = datetime.fromisoformat(last_upd)
                self.gold_last_lbl = QLabel(f"Last updated: {dt.strftime('%d-%b-%Y %H:%M')}")
            except Exception:
                self.gold_last_lbl = QLabel("")
        else:
            self.gold_last_lbl = QLabel("Not yet set")
        self.gold_last_lbl.setObjectName("hintLabel")
        form.addRow("", self.gold_last_lbl)

        btn_save_gold = QPushButton("Save Gold Price")
        btn_save_gold.setObjectName("secondaryButton")
        btn_save_gold.clicked.connect(self._save_gold_price)
        form.addRow("", btn_save_gold)

        inner.addLayout(form)
        return outer

    def _build_security_section(self) -> QWidget:
        outer, inner = self._make_section_card("Security")

        btn_pwd = QPushButton("Change Password")
        btn_pwd.setObjectName("secondaryButton")
        btn_pwd.clicked.connect(self._change_password)
        inner.addWidget(btn_pwd)

        btn_qs = QPushButton("Update Security Questions")
        btn_qs.setObjectName("secondaryButton")
        btn_qs.clicked.connect(self._update_questions)
        inner.addWidget(btn_qs)

        return outer

    def _build_backup_section(self) -> QWidget:
        outer, inner = self._make_section_card("Backup")

        lbl = QLabel(f"Database location: {DB_PATH}")
        lbl.setObjectName("hintLabel")
        lbl.setWordWrap(True)
        inner.addWidget(lbl)

        btn_backup = QPushButton("Backup Database Now")
        btn_backup.setObjectName("primaryButton")
        btn_backup.clicked.connect(self._backup)
        inner.addWidget(btn_backup)

        return outer

    def _build_formats_section(self) -> QWidget:
        outer, inner = self._make_section_card("Import File Formats")

        zerodha = QLabel(
            "<b>Stocks — Zerodha holdings report</b> (Stocks → <i>Import Holdings</i>, or "
            "Tools → Import Data)<br>"
            "Download from Zerodha Console → Portfolio → Holdings → Download → <b>XLSX</b> "
            "(file name like <code>holdings-AB1234.xlsx</code>). Upload the file as it is.<br><br>"
            "• Sheet read: <b>Equity</b> (the Combined and Mutual Funds sheets are ignored; "
            "Coin mutual funds come in through the CAS upload).<br>"
            "• The header row is found automatically below the Client ID and Summary blocks.<br>"
            "• Columns used:<br>"
            "&nbsp;&nbsp;&nbsp;<b>Symbol</b> → Ticker (also Company name for new stocks; exchange "
            "NSE)<br>"
            "&nbsp;&nbsp;&nbsp;<b>Quantity Available + Discrepant + Pledged (Margin) + Pledged "
            "(Loan)</b> → Quantity<br>"
            "&nbsp;&nbsp;&nbsp;<b>Average Price</b> → Avg buy price; Invested = Quantity × "
            "Average Price<br>"
            "&nbsp;&nbsp;&nbsp;<b>Previous Closing Price</b> → Current price<br>"
            "&nbsp;&nbsp;&nbsp;<b>ISIN</b>, <b>Sector</b> → saved in Notes; <b>Client ID</b> → "
            "Demat account (encrypted)<br>"
            "• Rows with zero quantity are skipped. Gold/silver ETFs (e.g. GOLDBEES) go to "
            "<b>Gold Mutual Funds</b>.<br>"
            "• Re-importing updates stocks by ticker. Stocks no longer in the report can be "
            "marked inactive on the review screen."
        )
        zerodha.setTextFormat(Qt.TextFormat.RichText)
        zerodha.setWordWrap(True)
        inner.addWidget(zerodha)

        btn = QPushButton("Save Zerodha Sample (.xlsx)")
        btn.setObjectName("secondaryButton")
        btn.setToolTip("A sample holdings report with dummy data, in the exact layout read")
        btn.clicked.connect(self._save_zerodha_sample)
        inner.addWidget(btn)

        inner.addWidget(separator())
        tradebook = QLabel(
            "<b>Stocks — Zerodha tradebook</b> (Stocks → <i>Import Tradebook</i>, or "
            "Tools → Import Data). Used for XIRR.<br>"
            "Download from Zerodha Console → Reports → Tradebook, segment <b>Equity</b>, as "
            "XLSX or CSV. Console limits the date range per download, so upload one file per "
            "year from your first trade; overlapping files are safe (trades are keyed on the "
            "exchange Trade ID).<br>"
            "Columns used: <b>Symbol, ISIN, Trade Date, Exchange, Segment, Trade Type, "
            "Quantity, Price, Trade ID, Order ID</b>. Only segment EQ is read.<br>"
            "• Trades link to your stocks by ticker or ISIN, and gold ETFs to Gold MF. Trades "
            "of shares no longer held still count towards portfolio XIRR.<br>"
            "• The tradebook has no brokerage / taxes, and no bonus, split or IPO allotment "
            "entries."
        )
        tradebook.setTextFormat(Qt.TextFormat.RichText)
        tradebook.setWordWrap(True)
        inner.addWidget(tradebook)

        btn_tb = QPushButton("Save Tradebook Sample (.xlsx)")
        btn_tb.setObjectName("secondaryButton")
        btn_tb.setToolTip("A sample tradebook with dummy trades, in the exact layout read")
        btn_tb.clicked.connect(self._save_tradebook_sample)
        inner.addWidget(btn_tb)

        inner.addWidget(separator())
        cas = QLabel(
            "<b>Mutual funds — CAS statement</b> (any MF screen → <i>Upload CAS</i>, or "
            "Tools → Import Data). Two formats are accepted:<br><br>"
            "<b>1. CAMS / KFintech CAS (PDF)</b> — camsonline.com → Statements → CAS - "
            "CAMS+KFintech → <b>Detailed</b> (with transactions), any period (e.g. from your "
            "first investment), <b>with zero balance folios</b>. Upload the PDF as emailed; the "
            "app asks for the password you set. Folio, scheme, ISIN, every purchase / "
            "redemption / switch with stamp duty and STT, and the closing units, cost and "
            "market value are read.<br><br>"
            "<b>2. MF Central detailed CAS (Excel)</b> — up to 3 years. Sheet "
            "<b>Portfolio Details</b>: <b>Scheme Name, AMC Name, Category, Folio No., Invested "
            "Value, Current Value, Units</b> (NAV = Current Value ÷ Units). Sheet "
            "<b>Transaction Details</b>: <b>Scheme Name, Transaction Description, Date, NAV, "
            "Units, Amount</b>.<br><br>"
            "• Transactions are saved for XIRR. Uploads add on top of saved data: transactions "
            "already saved are skipped, so upload a long CAMS PDF once, then recent MF Central "
            "or CAMS statements later.<br>"
            "• A statement older than the saved figures adds its transactions but does not "
            "overwrite units and values.<br>"
            "• Funds are matched by folio + scheme. Holdings with zero invested value are "
            "skipped; fully redeemed funds with transactions are kept (inactive) for XIRR."
        )
        cas.setTextFormat(Qt.TextFormat.RichText)
        cas.setWordWrap(True)
        inner.addWidget(cas)

        btn_cas = QPushButton("Save CAS Statement Template (.xlsx)")
        btn_cas.setObjectName("secondaryButton")
        btn_cas.setToolTip("A CAS detailed report with dummy data, in the exact layout read")
        btn_cas.clicked.connect(self._save_cas_template)
        inner.addWidget(btn_cas)
        return outer

    def _save_cas_template(self):
        from PyQt6.QtWidgets import QFileDialog
        from app.services import cas_import_service as cas
        path, _ = QFileDialog.getSaveFileName(
            self, "Save CAS Statement Template", "cas_statement_template.xlsx",
            "Excel Files (*.xlsx)")
        if not path:
            return
        try:
            cas.write_template_file(path)
        except Exception as exc:
            error_dialog(self, "Save Failed", str(exc))
            return
        info_dialog(self, "Template Saved", f"CAS statement template saved to:\n{path}")

    def _save_tradebook_sample(self):
        from PyQt6.QtWidgets import QFileDialog
        from app.services import zerodha_tradebook_service as tb
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Tradebook Sample", "zerodha_tradebook_sample.xlsx", "Excel Files (*.xlsx)")
        if not path:
            return
        try:
            tb.write_sample_file(path)
        except Exception as exc:
            error_dialog(self, "Save Failed", str(exc))
            return
        info_dialog(self, "Sample Saved", f"Tradebook sample saved to:\n{path}")

    def _save_zerodha_sample(self):
        from PyQt6.QtWidgets import QFileDialog
        from app.services import zerodha_import_service as zs
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Zerodha Sample", "zerodha_holdings_sample.xlsx", "Excel Files (*.xlsx)")
        if not path:
            return
        try:
            zs.write_sample_file(path)
        except Exception as exc:
            error_dialog(self, "Save Failed", str(exc))
            return
        info_dialog(self, "Sample Saved", f"Zerodha sample format saved to:\n{path}")

    def _build_templates_section(self) -> QWidget:
        outer, inner = self._make_section_card("Download Import Templates")

        lbl = QLabel("Download CSV templates to fill in and then import (Tools → Import Data). "
                     "Mutual funds and stocks use the statement formats above.")
        lbl.setObjectName("hintLabel")
        inner.addWidget(lbl)

        for label, filename in [
            ("Fixed Deposits Template", "fd_template.csv"),
            ("Bonds Template", "bonds_template.csv"),
            ("SGB Template", "sgb_template.csv"),
        ]:
            btn = QPushButton(f"Save {label}")
            btn.setObjectName("secondaryButton")
            btn.clicked.connect(lambda _, fn=filename: self._save_template(fn))
            inner.addWidget(btn)

        return outer

    # ── Refresh ────────────────────────────────────────────────────────────────
    def refresh(self):
        code = settings_model.get_currency()
        # Sync combo to saved currency
        for i in range(self.currency_combo.count()):
            if self.currency_combo.itemData(i) == code:
                self.currency_combo.setCurrentIndex(i)
                break
        self.currency_rate_spin.setValue(settings_model.get_currency_rate(code))
        self.gold_spin.setValue(settings_model.get_gold_price())

    # ── Handlers ───────────────────────────────────────────────────────────────
    def _on_currency_changed(self, _index: int):
        """When user picks a different currency, load its saved rate."""
        code = self.currency_combo.currentData()
        if not code:
            return
        self._rate_lbl.setText(f"1 {code} = ₹")
        self.currency_rate_spin.setValue(settings_model.get_currency_rate(code))

    def _save_currency_rate(self):
        code = self.currency_combo.currentData()
        rate = self.currency_rate_spin.value()
        settings_model.set_currency(code)
        settings_model.set_currency_rate(code, rate)
        meta = CURRENCIES.get(code, {})
        info_dialog(
            self, "Saved",
            f"Display currency set to {code} — {meta.get('name','')}.\n"
            f"Rate: 1 {code} = ₹{rate:,.4f}"
        )

    def _save_gold_price(self):
        settings_model.set_gold_price(self.gold_spin.value())
        self.gold_last_lbl.setText(f"Last updated: {datetime.now().strftime('%d-%b-%Y %H:%M')}")
        info_dialog(self, "Saved", "Gold price updated.")

    def _backup(self):
        os.makedirs(BACKUP_DIR, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = os.path.join(BACKUP_DIR, f"financial_app_{ts}.db")
        shutil.copy2(DB_PATH, dest)
        info_dialog(self, "Backup Complete", f"Database backed up to:\n{dest}")

    def _change_password(self):
        dlg = ChangePasswordDialog(self)
        dlg.exec()

    def _update_questions(self):
        dlg = UpdateQuestionsDialog(self)
        dlg.exec()

    def _save_template(self, filename: str):
        from PyQt6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getSaveFileName(self, "Save Template", filename, "CSV Files (*.csv)")
        if not path:
            return
        templates = {
            "fd_template.csv": "bank_name,fd_number,principal,interest_rate,compounding,start_date,maturity_date,maturity_amount,notes\nHDFC Bank,FD-001,100000,7.5,quarterly,2024-01-01,2026-01-01,,\n",
            "bonds_template.csv": "bond_name,issuer,bond_type,face_value,units,purchase_price,coupon_rate,purchase_date,maturity_date,current_price,notes\n7.1% Govt Bond,RBI,government,1000,10,1000,7.1,2023-06-01,2033-06-01,,\n",
            "sgb_template.csv": "series_name,units,issue_price,purchase_date,maturity_date,coupon_rate,notes\nSGB 2021-22 Series VIII,5,4791,2021-11-12,2029-11-12,2.5,\n",
        }
        content = templates.get(filename, "")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        info_dialog(self, "Template Saved", f"Template saved to:\n{path}")


# ── Change Password Dialog ─────────────────────────────────────────────────────
class ChangePasswordDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Change Password")
        self.setMinimumWidth(360)
        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.current = QLineEdit()
        self.current.setEchoMode(QLineEdit.EchoMode.Password)
        self.current.setMaxLength(MAX_PASSWORD_LENGTH)
        form.addRow("Current Password:", self.current)

        self.new_pwd = QLineEdit()
        self.new_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self.new_pwd.setMaxLength(MAX_PASSWORD_LENGTH)
        form.addRow("New Password:", self.new_pwd)

        self.confirm = QLineEdit()
        self.confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm.setMaxLength(MAX_PASSWORD_LENGTH)
        form.addRow("Confirm New Password:", self.confirm)

        layout.addLayout(form)

        self.status = QLabel("")
        self.status.setObjectName("errorLabel")
        layout.addWidget(self.status)

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("Change Password")
        btn_save.setObjectName("primaryButton")
        btn_save.clicked.connect(self._on_save)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_save)
        layout.addLayout(btns)

    def _on_save(self):
        if not auth_model.verify_password(self.current.text()):
            self.status.setText("Current password is incorrect.")
            self.status.setStyleSheet("color: #E74C3C;")
            return
        if len(self.new_pwd.text()) < 8:
            self.status.setText("New password must be at least 8 characters.")
            self.status.setStyleSheet("color: #E74C3C;")
            return
        if self.new_pwd.text() != self.confirm.text():
            self.status.setText("Passwords do not match.")
            self.status.setStyleSheet("color: #E74C3C;")
            return
        auth_model.change_password(self.new_pwd.text())
        info_dialog(self, "Password Changed", "Your password has been updated. Please log in again.")
        self.accept()


# ── Update Security Questions Dialog ──────────────────────────────────────────
class UpdateQuestionsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Update Security Questions")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)

        lbl = QLabel("Enter your current password to update security questions.")
        lbl.setObjectName("hintLabel")
        layout.addWidget(lbl)

        form = QFormLayout()
        self.current_pwd = QLineEdit()
        self.current_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self.current_pwd.setMaxLength(MAX_PASSWORD_LENGTH)
        form.addRow("Current Password:", self.current_pwd)
        layout.addLayout(form)
        layout.addWidget(separator())

        self.q_combos = []
        self.a_edits = []
        for i in range(3):
            lbl2 = QLabel(f"Question {i + 1}:")
            layout.addWidget(lbl2)
            cb = QComboBox()
            for q in SECURITY_QUESTIONS:
                cb.addItem(q)
            cb.setCurrentIndex(i)
            self.q_combos.append(cb)
            layout.addWidget(cb)

            ae = QLineEdit()
            ae.setPlaceholderText("Answer")
            self.a_edits.append(ae)
            layout.addWidget(ae)

        self.status = QLabel("")
        self.status.setObjectName("errorLabel")
        layout.addWidget(self.status)

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("Update Questions")
        btn_save.setObjectName("primaryButton")
        btn_save.clicked.connect(self._on_save)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_save)
        layout.addLayout(btns)

    def _on_save(self):
        if not auth_model.verify_password(self.current_pwd.text()):
            self.status.setText("Incorrect password.")
            self.status.setStyleSheet("color: #E74C3C;")
            return
        questions = []
        seen = set()
        for i in range(3):
            qtext = self.q_combos[i].currentText()
            ans = self.a_edits[i].text().strip()
            if not ans:
                self.status.setText(f"Answer {i + 1} is required.")
                self.status.setStyleSheet("color: #E74C3C;")
                return
            if qtext in seen:
                self.status.setText("Choose different questions.")
                self.status.setStyleSheet("color: #E74C3C;")
                return
            seen.add(qtext)
            questions.append({"question_text": qtext, "answer": ans})
        auth_model.update_security_questions(questions)
        info_dialog(self, "Updated", "Security questions have been updated.")
        self.accept()


def separator():
    from app.ui.widgets import separator as _sep
    return _sep()
