import math
import random
from datetime import date

from pipeline import fairvalue as F, pulse


def test_sales_change_is_the_change_between_its_medians():
    day = date(2026, 11, 6)
    # 30 sales in the last 90 days at 440k to 469k, 30 in the 90 before at 400k to 429k, one older outlier window ignored
    sold = {"f8-tributo": [(d, 440000 + d * 1000) for d in range(30)] + [(90 + d, 400000 + d * 1000) for d in range(30)]
                          + [(400, 9_000_000)]}
    out = pulse.sales_change(sold, day, "90d", {}, {})
    assert out["basis"] == "sold"
    x = out["all"][0]
    assert (x["median"], x["median_last"]) == (454500, 414500)
    assert x["change"] == round((454500 / 414500 - 1) * 100, 1) and x["sales"] == 30 and x["sales_last"] == 30


def test_market_panel_moves_use_the_same_windows():
    day = date(2026, 11, 6)
    xs = [(d, 200000) for d in range(0, 365, 10)] + [(d, 160000) for d in range(365, 730, 10)]
    m = pulse.move(xs, 365, 365, 730, 3)
    assert (m["median"], m["median_last"], m["change"]) == (200000, 160000, 25.0)
    assert pulse.market_change([{"change": 25.0, "sales": 15}, {"change": -5.0, "sales": 4}, {"change": 1.0, "sales": 3}]) == 25.0
