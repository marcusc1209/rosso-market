"""Market pulse: which models moved over the last 30 days, 90 days and 12 months, and how far each model moved
over the market panel's periods.

Every change is the change between two medians, and those two medians are shown with it:
  asking prices   the median ask of every car listed today against the median ask on the day the period began
  sale prices     the median auction sale price in the latest window against the median in an earlier window
Sales are the ones the model's chart shows: sold with a published price, dated, race cars, specials and
implausible results left out (clean.left_out).

The market as a whole is the typical model's move: the median of the models' changes, each weighted by its sales.
The index drawn behind the overview still uses the fair value fit, month by month, and carries no figures.
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from statistics import median

from . import analytics as A
from . import taxonomy

PERIODS = {"90d": 90, "12m": 365}
MIN_SALES = {"90d": 4, "12m": 5}       # sales of the model in each of the two periods
HEADLINE_MIN_SALES = 8                 # under this on either side a model is a small sample: listed, never the headline card


def _adjusted(fit) -> list[tuple]:
    """(days ago, model, adjusted log price, price) for every sale the fit kept: for the index only."""
    out = []
    for p in fit.rows:
        if p["sold"]:
            r = math.log(p["price"]) - fit._predict_log(fit.beta, dict(p, months=0.0))
            out.append((p["months"] * 30.44, p["model"], r, p["price"]))
    return out


def sales(con, day: date, skip, gear_of_lot=None) -> dict:
    """{model id: [(days ago, price)]} and {"model id|gear": [...]}: every sale the model charts show."""
    out: dict = {}
    for r in con.execute("""SELECT uid, vehicle_key, model_id, price_usd, substr(ends_at,1,10) d, raw, title FROM lots
                            WHERE status='sold' AND price_usd > 0 AND ends_at IS NOT NULL AND substr(ends_at,1,10) <= ?""",
                         (day.isoformat(),)):
        if r["uid"] in skip or not r["model_id"]:
            continue
        try:
            ago = (day - date.fromisoformat(r["d"])).days
        except ValueError:
            continue
        x = (ago, r["price_usd"])
        out.setdefault(r["model_id"], []).append(x)
        g = gear_of_lot(r) if gear_of_lot else None
        if g:
            out.setdefault(f"{r['model_id']}|{g}", []).append(x)
    return out


def move(xs, now_days: int, then_from: int, then_to: int, min_n: int) -> dict | None:
    """Median sale price over the latest `now_days` days (0 to now_days - 1 days ago) against the median over
    then_from to then_to - 1 days ago: "the last 12 months" is (365, 365, 730), as auction_stats counts it."""
    now = [p for a, p in xs if a < now_days]
    then = [p for a, p in xs if then_from <= a < then_to]
    if len(now) < min_n or len(then) < min_n:
        return None
    a, b = median(now), median(then)
    return {"change": round((a / b - 1) * 100, 1), "median": round(a), "median_last": round(b),
            "sales": len(now), "sales_last": len(then)}


def market_change(rows: list) -> float | None:
    """The typical model's move: the median of the models' changes, each counted once per sale in its latest window."""
    w = sorted((x["change"], x["sales"]) for x in rows)
    total = sum(n for _, n in w)
    if total < 20:
        return None
    acc = 0
    for c, n in w:
        acc += n
        if acc * 2 >= total:
            return round(c, 1)
    return None


def sales_change(sold: dict, day: date, key: str, stats: dict, covers: dict) -> dict:
    days = PERIODS[key]
    out = []
    # a model sold with both gearboxes is two markets (its 6-Speed and F1 pages): a period with more manual cars
    # in it would otherwise pass for a price rise
    for k, xs in sold.items():
        mid, _, gear = k.partition("|")
        m = taxonomy.BY_ID.get(mid)
        if not m or taxonomy.is_catch_all(mid) or bool(gear) != (mid in taxonomy.DUAL_GEARBOX):
            continue
        mv = move(xs, days, days, 2 * days, MIN_SALES[key])
        if not mv:
            continue
        out.append({"id": k, "name": A.gear_name(m.name, gear), "family": m.family, **mv, "image": covers.get(mid),
                    "thin": min(mv["sales"], mv["sales_last"]) < HEADLINE_MIN_SALES,
                    "listings": (stats.get(mid) or {}).get("listings", 0), **({"model": mid, "gear": gear} if gear else {})})
    out.sort(key=lambda x: x["change"], reverse=True)
    counts = {mid: [p for a, p in xs if a < days] for mid, xs in sold.items() if "|" not in mid and taxonomy.BY_ID.get(mid)}
    act = sorted(((mid, ps) for mid, ps in counts.items() if ps), key=lambda x: (-len(x[1]), -sum(x[1])))
    active = None
    if act:
        mid, ps = act[0]
        m = taxonomy.BY_ID[mid]
        active = {"id": mid, "name": m.name, "family": m.family, "total": len(ps), "sold": len(ps), "dollar": round(sum(ps)),
                  "median": round(median(ps)), "image": covers.get(mid), "listings": (stats.get(mid) or {}).get("listings", 0)}
    n_now = sum(len(ps) for ps in counts.values())
    n_then = sum(1 for mid, xs in sold.items() if mid in counts for a, _ in xs if days <= a < 2 * days)
    return {"basis": "sold", "since": (day - timedelta(days=days)).isoformat(), "all": out,
            "gainer": next((x for x in out if not x["thin"] and x["change"] > 0), None),
            "decliner": next((x for x in reversed(out) if not x["thin"] and x["change"] < 0), None), "days": days,
            "active": active, "market": market_change(out), "sales": n_now, "sales_last": n_then}


def index(fit, day: date, months: int = 24, window: int = 90) -> list[list]:
    """The adjusted sale price of the whole market, month by month: [[day, level]], the first month = 100."""
    adj = _adjusted(fit)
    pts = []
    for k in range(months, -1, -1):
        back = k * 30.44
        win = [a[2] for a in adj if back <= a[0] < back + window]
        if len(win) >= 20:
            pts.append([(day - timedelta(days=round(back))).isoformat(), median(win)])
    if not pts:
        return []
    base = pts[0][1]
    return [[d, round(math.exp(v - base) * 100, 2)] for d, v in pts]


def build(con, day: date, sold: dict, stats: dict, covers: dict, key_of=None) -> dict:
    mm = A.market_movers(con, day, stats, covers, back=30, key_of=key_of)
    mm["basis"] = "ask"
    out = {"30d": mm}
    for key in PERIODS:
        out[key] = sales_change(sold, day, key, stats, covers)
    return out


# The market panel's periods. 30 days is asking prices. The others are sale prices: (latest window, then window
# from, to), all in days ago. 90 days and 1 year set the latest period against the one before it; 3 and 5 years
# set the latest year against the year that ended 3 or 5 years ago.
MOVE_PERIODS = {"90d": (90, 90, 180), "1y": (365, 365, 730), "3y": (365, 1095, 1460), "5y": (365, 1825, 2190)}
MOVE_MIN = 3                    # sales on each side


def model_moves(con, day: date, sold: dict, gear_of=None) -> dict:
    """{model id: {period: {"change", "median", "median_last", "since", "basis", ...}}}, and the same for
    "model id|manual" / "model id|f1"."""
    out: dict = {}
    base = A.period_base(con, day, 30)
    if base:
        for key, v in A.ask_changes(con, day, base).items():
            out.setdefault(key, {})["30d"] = dict(v, since=base, basis="ask")
        if gear_of:
            for key, v in A.ask_changes(con, day, base, key_of=gear_of).items():
                out.setdefault(key, {})["30d"] = dict(v, since=base, basis="ask")
    for key, xs in sold.items():
        for k, (w, lo, hi) in MOVE_PERIODS.items():
            mv = move(xs, w, lo, hi, MOVE_MIN)
            if mv:
                out.setdefault(key, {})[k] = dict(mv, since=(day - timedelta(days=lo)).isoformat(), basis="sold")
        # All: the latest year against the first year on record, when the record spans over two years
        oldest = max(a for a, _ in xs)
        if oldest > 730:
            mv = move(xs, 365, oldest - 365, oldest + 1, MOVE_MIN)
            if not mv:        # a thin first year: the earliest five sales, all over two years old
                early = sorted((x for x in xs if x[0] > 730), key=lambda x: -x[0])[:5]
                mv = move([x for x in xs if x[0] < 365] + early, 365, 731, oldest + 1, MOVE_MIN)
            if mv:
                out.setdefault(key, {})["all"] = dict(mv, since=(day - timedelta(days=oldest)).isoformat(), basis="sold")
    return out
