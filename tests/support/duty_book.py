"""The running example's rate book, illustrative and dated (see scripts/make_usitc_fixtures.py).

Section 301 on goods of China: list 3 at 25% (9903.88.03) over furniture and lamps, list 4A at
7.5% (9903.88.15) over textiles. Section 122's temporary 10% surcharge ran from 2026-02-24 to
2026-07-24. These are the example's configuration, not a ruling; the broker's classification and
CBP's schedule on the day of entry govern.
"""
from datetime import date

from truemargin.duty.rates import HtsRate, RateBook, TariffAction

FROM = date(2026, 1, 1)
RATES = [
    HtsRate("9403.60.8081", "Free", FROM, description="Other wooden furniture"),
    HtsRate("9405.21.6000", "3.9%", FROM, description="Electric table lamps"),
    HtsRate("6301.90.0030", "7.5%", FROM, description="Blankets, of flax"),
]
S301_LIST3 = TariffAction("9903.88.03", "Section 301, list 3", "25%", ("CN",), ("9403.60", "9405.21"),
                          date(2018, 9, 24))
S301_LIST4A = TariffAction("9903.88.15", "Section 301, list 4A", "7.5%", ("CN",), ("6301",), date(2020, 2, 14))
S122 = TariffAction("9903.03.01", "Section 122 surcharge", "10%", ("CN", "VN"), ("0", "1", "2", "3", "4", "5", "6",
                    "7", "8", "9"), date(2026, 2, 24), date(2026, 7, 24))
ACTIONS = [S301_LIST3, S301_LIST4A, S122]


def book() -> RateBook:
    return RateBook(list(RATES), list(ACTIONS))
