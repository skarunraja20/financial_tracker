"""Breakdown of an XIRR figure: which assets are included, their own XIRR, and why others are left out."""

from datetime import date

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget, QTableWidgetItem,
    QHeaderView,
)

from app.services import xirr_service as xs
from app.services.formatters import format_inr
from app.ui.widgets import title_label, separator


def rate_color(rate: float | None) -> str:
    if rate is None:
        return "#94a3b8"
    return "#10b981" if rate >= 0 else "#f43f5e"


def coverage_text(res: "xs.XirrResult") -> str:
    """Short line under an XIRR figure."""
    if res.rate is None:
        return res.note or "Not enough data"
    parts = []
    if res.since:
        parts.append(f"since {res.since.strftime('%b %Y')}")
    if res.excluded_value > 0.5:
        parts.append(f"covers {res.coverage:.0%} of value")
    return ", ".join(parts)


def _item(text: str, right: bool = False, color: str | None = None) -> QTableWidgetItem:
    it = QTableWidgetItem(text)
    it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
    it.setTextAlignment((Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft)
                        | Qt.AlignmentFlag.AlignVCenter)
    if color:
        from PyQt6.QtGui import QColor
        it.setForeground(QColor(color))
    return it


class XirrDetailsDialog(QDialog):
    def __init__(self, title: str, result: "xs.XirrResult", parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"XIRR — {title}")
        self.setMinimumSize(980, 560)
        r = result
        today = date.today()

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(title_label(f"XIRR — {title}"))
        layout.addWidget(separator())

        head = QLabel(
            f"<span style='font-size:20pt; font-weight:bold; color:{rate_color(r.rate)}'>"
            f"{xs.format_rate(r.rate)}</span>&nbsp;&nbsp; annualised"
            + (f", since {r.since.strftime('%d-%b-%Y')}" if r.since else "")
        )
        head.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(head)

        lines = [
            f"Invested: <b>{format_inr(r.invested)}</b> &nbsp;·&nbsp; "
            f"Withdrawn: <b>{format_inr(r.received)}</b> &nbsp;·&nbsp; "
            f"Current value: <b>{format_inr(r.current_value)}</b> &nbsp;·&nbsp; "
            f"Gain: <b>{format_inr(r.gain)}</b>",
        ]
        if r.excluded_value > 0.5:
            lines.append(f"Covers <b>{r.coverage:.1%}</b> of current value; "
                         f"{format_inr(r.excluded_value)} is in assets left out (see below).")
        if r.emergency_value > 0.5:
            lines.append(f"Emergency fund ({format_inr(r.emergency_value)}) is not included.")
        elif r.note:
            lines.append(r.note)
        info = QLabel("<br>".join(lines))
        info.setTextFormat(Qt.TextFormat.RichText)
        info.setWordWrap(True)
        layout.addWidget(info)

        hint = QLabel(
            "XIRR uses the date and amount of every investment and withdrawal, plus today's "
            "value. Mutual fund and stock dates come from uploaded CAS statements and Zerodha "
            "tradebooks; FDs, bonds and SGBs use their start / purchase date; PPF uses the "
            "deposits on the PPF screen. An XIRR entered for stocks (Zerodha Console), NPS or PF is "
            "used as one equivalent investment with the same rate. A fund or stock is left out "
            "when its transactions don't add up to the units held (upload older statements to "
            "include it).")
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        rows = sorted(r.included, key=lambda a: -a.value) + \
            sorted(r.excluded, key=lambda a: -a.value)
        headers = ["Asset", "Status", "Invested", "Withdrawn", "Current Value", "XIRR", "Note"]
        tbl = QTableWidget(len(rows), len(headers))
        tbl.setObjectName("dataTable")
        tbl.setHorizontalHeaderLabels(headers)
        tbl.verticalHeader().setVisible(False)
        tbl.setAlternatingRowColors(True)
        hh = tbl.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, a in enumerate(rows):
            included = a in r.included
            rate = a.own_rate(today) if included else None
            tbl.setItem(i, 0, _item(a.name))
            tbl.setItem(i, 1, _item("Included" if included else "Left out",
                                    color="#10b981" if included else "#f9e2af"))
            tbl.setItem(i, 2, _item(format_inr(a.invested) if a.flows else "—", True))
            tbl.setItem(i, 3, _item(format_inr(a.received) if a.received else "—", True))
            tbl.setItem(i, 4, _item(format_inr(a.value), True))
            tbl.setItem(i, 5, _item(xs.format_rate(rate), True, rate_color(rate)))
            tbl.setItem(i, 6, _item(a.reason if not included else a.source))
        layout.addWidget(tbl, 1)

        btns = QHBoxLayout()
        btns.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        btns.addWidget(close)
        layout.addLayout(btns)
