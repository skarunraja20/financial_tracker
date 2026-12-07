"""Gold Mutual Funds widget."""
from app.ui.mf_base_widget import MFBaseWidget
from app.core.constants import FUND_CATEGORY_GOLD


class GoldMFWidget(MFBaseWidget):
    def page_title(self): return "Gold Mutual Funds"
    def fund_category(self): return FUND_CATEGORY_GOLD
    def supports_import(self): return False  # replaced by "Upload CAS"
