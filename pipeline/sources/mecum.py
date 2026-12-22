"""Mecum.

Verified 2026-10-31 in a real browser. Mecum's lot search runs on Algolia:
  index:   wp_posts_lot
  filter:  facetFilters [["taxonomies.make.name:Ferrari"]]   (~1,850 Ferrari lots)
  fields:  post_title, permalink, sold (0/1), highest_bid_or_price, bid_goes_on,
           auction_end_date_meta (unix seconds), lot_number_meta,
           taxonomies.auction_tax[0].name ("Kissimmee 2027|<start>|<end>"),
           taxonomies.lot_status[].name (includes "No reserve")

The application id and the search-only API key are public (every visitor's browser
uses them), but they are issued at runtime, so the adapter opens mecum.com once in
headless Chromium, reads them from the page's own Algolia request, then queries
Algolia directly. Set MECUM_ALGOLIA_APP and MECUM_ALGOLIA_KEY to skip the browser.
Prices are hammer plus buyer's premium.

Since December 2026 Mecum leaves auction_end_date_meta empty on lots of auctions that have not happened yet,
so the date filter that finds results drops them. Upcoming lots are fetched by auction instead: every auction
whose end (in the auction's own facet name, "Kissimmee 2027|<start>|<end>") is still ahead, and each lot's
date is its run_date (the day it crosses the block), else the auction's end.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Iterator
from urllib.parse import urlparse, parse_qs

from .base import Source
from .. import db
from ..fetch import Blocked
from ..records import RawRecord, AUCTION
from ..images import find_image


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()) else None


def lot_end(h: dict) -> float | None:
    """When the lot is sold: the auction end Mecum records once it is over, else the day the lot runs, else the
    auction's last day."""
    tax = h.get("taxonomies") or {}
    end = _num(h.get("auction_end_date_meta"))
    if end:
        return end
    run = (tax.get("run_date") or [{}])[0] or {}
    if _num(run.get("timestamp")):
        return _num(run.get("timestamp"))
    term = (tax.get("auction_tax") or [{}])[0] or {}
    if _num(term.get("end_timestamp")):
        return _num(term.get("end_timestamp"))
    parts = (term.get("name") or "").split("|")
    return _num(parts[2]) if len(parts) == 3 else None


def map_hit(h: dict, source: str, now: float) -> RawRecord | None:
    title = (h.get("post_title") or "").strip()
    if not title or str(h.get("canceled") or "0") not in ("0", "", "False", "false"):
        return None
    tax = h.get("taxonomies") or {}
    end = lot_end(h)
    price = h.get("highest_bid_or_price") or None
    bgo_number = None
    if h.get("sold"):
        if not price:
            return None            # sold, price not published
        status = "sold"
    elif end and end > now:
        status = "upcoming"
    elif h.get("bid_goes_on") or price:
        # "The Bid Goes On": not sold on the block. The number Mecum shows for these lots is
        # not a high bid (live check 2026-10-31: a 2015 458 Spider showed $600,000, over twice
        # its value), so it is kept for reference and never used as a price.
        status = "unsold"
    else:
        return None
    if status == "unsold":
        bgo_number, price = price, None
    term = (tax.get("auction_tax") or [{}])[0] or {}
    auction = (term.get("name") or "").split("|")[0] or None
    link = h.get("permalink") or ""
    if link.startswith("/"):
        link = "https://www.mecum.com" + link          # the index stores lot links without the domain
    labels = [s.get("name", "") for s in tax.get("lot_status") or [] if isinstance(s, dict)]
    year = (tax.get("lot_year") or [{}])[0].get("name")
    return RawRecord(
        source=source, kind=AUCTION, source_id=str(h.get("objectID") or h.get("post_id")),
        url=link, title=title, price=float(price) if price else None, currency="USD",
        year=int(year) if str(year or "").isdigit() else None, make="Ferrari",
        status=status, ends_at=datetime.fromtimestamp(end, tz=timezone.utc).isoformat() if end else None,
        no_reserve="No reserve" in labels, lot_number=h.get("lot_number_meta"),
        location=auction, auction_house="Mecum", seller_type="auction", image_url=find_image(h),
        extra={"auction": auction, "auction_slug": term.get("slug"), "price_basis": "with premium",
               **({"bid_goes_on_figure": bgo_number} if status == "unsold" else {})},
    )


class Mecum(Source):
    kind = AUCTION

    def _keys(self, fresh: bool = False) -> tuple[str, str]:
        """Mecum's public search key: from the environment, else the one that worked last run (kept in the
        database: it lasts for weeks), else read from mecum.com in a browser."""
        app, key = os.environ.get("MECUM_ALGOLIA_APP"), os.environ.get("MECUM_ALGOLIA_KEY")
        if app and key:
            return app, key
        con = self.ctx.con
        if con is not None and not fresh:
            saved = db.kv_get(con, "mecum:algolia")
            if saved and "|" in saved:
                return tuple(saved.split("|", 1))
        seed = self.cfg.get("algolia") or {}
        if not fresh and seed.get("app") and seed.get("key"):
            return seed["app"], seed["key"]
        # the page asks Algolia for lots a few seconds after it loads, sometimes later: try twice, waiting longer
        for wait in (8000, 20000):
            for u in self.ctx.browser.capture_requests("https://www.mecum.com/lots/", "algolia.net", wait_ms=wait):
                q = parse_qs(urlparse(u).query)
                app, key = (q.get("x-algolia-application-id") or [None])[0], (q.get("x-algolia-api-key") or [None])[0]
                if app and key:
                    if con is not None:
                        db.kv_set(con, "mecum:algolia", f"{app}|{key}")
                    return app, key
            self.log.info("no Algolia request seen in %d s, trying again", wait // 1000)
        raise Blocked("could not read Mecum's Algolia key from the page")

    def _post(self, app: str, key: str, body: dict) -> dict:
        url = f"https://{app}-dsn.algolia.net/1/indexes/wp_posts_lot/query"
        return self.ctx.fetcher.request("POST", url, json=body,
                                        headers={"X-Algolia-Application-Id": app, "X-Algolia-API-Key": key}).json()

    def fetch(self) -> Iterator[RawRecord]:
        app, key = self._keys()
        try:
            self._post(app, key, {"query": "", "hitsPerPage": 0})
        except Exception as e:                  # a saved key Mecum has since replaced: read a fresh one
            self.log.info("saved Algolia key refused (%s), reading a new one", e)
            app, key = self._keys(fresh=True)
        post = lambda body: self._post(app, key, body)
        now = time.time()
        since = now - 86400 * int(self.cfg.get("lookback_days", 400))
        seen: set = set()

        def run(filters: dict):
            page, pages = 0, 1
            while page < pages:
                body = {"query": "", "hitsPerPage": 200, "page": page, **filters}
                data = post(body)
                pages = int(data.get("nbPages") or 0)
                for h in data.get("hits") or []:
                    oid = h.get("objectID") or h.get("post_id")
                    if oid in seen:
                        continue
                    seen.add(oid)
                    rec = map_hit(h, self.name, now)
                    if rec:
                        yield rec
                page += 1

        ferrari = [["taxonomies.make.name:Ferrari"]]
        # finished auctions: Mecum records their end date on every lot
        yield from run({"facetFilters": ferrari, "numericFilters": [f"auction_end_date_meta>={int(since)}"]})
        # auctions still to come: their lots carry no end date yet, so ask for them auction by auction
        data = post({"query": "", "hitsPerPage": 0, "facetFilters": ferrari, "facets": ["taxonomies.auction_tax.name"],
                     "maxValuesPerFacet": 1000})
        names = (data.get("facets") or {}).get("taxonomies.auction_tax.name") or {}
        ahead = [n for n in names if len(n.split("|")) == 3 and (_num(n.split("|")[2]) or 0) > now - 86400]
        self.log.info("upcoming Mecum auctions with Ferraris: %s", ", ".join(f"{n.split('|')[0]} ({names[n]})" for n in ahead) or "none")
        for n in ahead:
            yield from run({"facetFilters": ferrari + [[f"taxonomies.auction_tax.name:{n}"]]})
