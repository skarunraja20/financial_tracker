"""Upload a Zerodha tradebook (dated equity trades, used for XIRR)."""

import os
from datetime import datetime

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QFileDialog, QMessageBox

from app.services import import_service
from app.services import zerodha_tradebook_service as tb
from app.ui.widgets import error_dialog, info_dialog


def _dmy(iso: str) -> str:
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%d-%b-%Y")
    except (ValueError, TypeError):
        return iso or "?"


def run_tradebook_import(parent, path: str | None = None) -> bool:
    """Pick a file (unless given), confirm the summary, save. Returns True if trades were saved."""
    if not path:
        path, _ = QFileDialog.getOpenFileName(
            parent, "Select Zerodha tradebook", "",
            "Zerodha tradebook (*.xlsx *.csv);;All files (*)")
    if not path:
        return False
    try:
        parsed = tb.parse_tradebook(path)
    except ValueError as exc:
        error_dialog(parent, "Tradebook Import", str(exc))
        return False
    except Exception as exc:
        error_dialog(parent, "Tradebook Import", f"Could not read this tradebook:\n\n{exc}")
        return False
    if not parsed.trades:
        info_dialog(parent, "Tradebook Import", "No equity trades were found in this file.")
        return False

    p = tb.preview(parsed)
    lines = [
        f"<b>{os.path.basename(path)}</b>",
        f"Trades: <b>{p['total']}</b> ({p['buys']} buy, {p['sells']} sell), "
        f"{_dmy(p['from'])} to {_dmy(p['to'])}.",
        f"New: <b>{p['new']}</b> (trades already saved are skipped, so overlapping files "
        "are safe).",
        f"Linked to your stocks / gold ETFs: {p['linked']}.",
    ]
    if p["unlinked"]:
        syms = ", ".join(p["unlinked_symbols"][:8])
        more = "…" if len(p["unlinked_symbols"]) > 8 else ""
        lines.append(f"Not currently held: {p['unlinked']} trade(s) in {syms}{more}. These "
                     "still count towards portfolio XIRR (as sold or not yet imported) and link "
                     "automatically if the stock is added later.")
    if parsed.skipped_segments:
        lines.append(f"Ignored {parsed.skipped_segments} non-equity trade(s) (F&O, currency, "
                     "commodity).")
    if p["new"] == 0:
        info_dialog(parent, "Tradebook Import",
                    "All trades in this file are already saved. Nothing to import.")
        return False
    lines.append("<br>Save the new trades?")

    box = QMessageBox(parent)
    box.setWindowTitle("Tradebook Import")
    box.setTextFormat(Qt.TextFormat.RichText)
    box.setText("<br>".join(lines))
    box.setStandardButtons(QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(QMessageBox.StandardButton.Save)
    if box.exec() != QMessageBox.StandardButton.Save:
        return False

    try:
        added = tb.apply_import(parsed)
    except Exception as exc:
        error_dialog(parent, "Tradebook Import", f"Import failed; no changes were saved.\n\n{exc}")
        return False
    try:
        import_service.log_import("zerodha_tradebook", os.path.basename(path), added,
                                  p["total"] - added, "success", f"trades_added={added}")
    except Exception:
        pass
    info_dialog(parent, "Tradebook Import",
                f"Saved {added} new trade(s). They are used to calculate XIRR.")
    return True
