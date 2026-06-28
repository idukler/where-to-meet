#!/usr/bin/env python3
"""Flight price tracker.

Track the price of a specific flight (route + date, optionally a specific
airline / flight number) over time. Each time you run `check`, the tool
queries the Amadeus flight-offers API, finds the cheapest matching offer, and
records a snapshot in a local SQLite database. Over days, `history` and `plot`
show you how that price moved.

Core uses only the Python standard library, so it runs with no pip installs.
Plotting additionally needs matplotlib (optional).

Setup
-----
Get free Amadeus Self-Service credentials at https://developers.amadeus.com
then export them:

    export AMADEUS_CLIENT_ID=xxxx
    export AMADEUS_CLIENT_SECRET=xxxx
    # optional: 'test' (default) or 'production'
    export AMADEUS_HOSTNAME=test

Typical use
-----------
    # register a flight to watch
    python flight_tracker.py track --from JFK --to LHR --date 2026-09-14

    # run this daily (e.g. via cron) to record today's price
    python flight_tracker.py check --all

    # see how the price moved
    python flight_tracker.py history 1
    python flight_tracker.py plot 1 --out price.png
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DEFAULT_DB = os.environ.get(
    "FLIGHT_TRACKER_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "flights.db"),
)

HOSTS = {
    "test": "https://test.api.amadeus.com",
    "production": "https://api.amadeus.com",
}

CABINS = {"ECONOMY", "PREMIUM_ECONOMY", "BUSINESS", "FIRST"}


# --------------------------------------------------------------------------- #
# Amadeus API client
# --------------------------------------------------------------------------- #
class AmadeusError(RuntimeError):
    pass


class AmadeusClient:
    def __init__(self, client_id=None, client_secret=None, hostname=None):
        self.client_id = client_id or os.environ.get("AMADEUS_CLIENT_ID")
        self.client_secret = client_secret or os.environ.get("AMADEUS_CLIENT_SECRET")
        host_key = (hostname or os.environ.get("AMADEUS_HOSTNAME") or "test").lower()
        if host_key not in HOSTS:
            raise AmadeusError(
                f"Unknown AMADEUS_HOSTNAME {host_key!r}; use 'test' or 'production'."
            )
        self.base = HOSTS[host_key]
        self._token = None

        if not self.client_id or not self.client_secret:
            raise AmadeusError(
                "Missing Amadeus credentials. Set AMADEUS_CLIENT_ID and "
                "AMADEUS_CLIENT_SECRET (free at https://developers.amadeus.com)."
            )

    def _authenticate(self):
        data = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
        ).encode()
        req = urllib.request.Request(
            f"{self.base}/v1/security/oauth2/token",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as e:
            raise AmadeusError(f"Auth failed ({e.code}): {e.read().decode(errors='replace')}")
        except urllib.error.URLError as e:
            raise AmadeusError(f"Auth network error: {e.reason}")
        self._token = payload["access_token"]
        return self._token

    def _get(self, path, params):
        if self._token is None:
            self._authenticate()
        url = f"{self.base}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            raise AmadeusError(f"API error ({e.code}) for {path}: {body}")
        except urllib.error.URLError as e:
            raise AmadeusError(f"Network error for {path}: {e.reason}")

    def search_offers(self, flight):
        """Return the list of raw offers for a tracked flight row."""
        params = {
            "originLocationCode": flight["origin"],
            "destinationLocationCode": flight["destination"],
            "departureDate": flight["depart_date"],
            "adults": flight["adults"],
            "currencyCode": flight["currency"],
            "max": 50,
        }
        if flight["return_date"]:
            params["returnDate"] = flight["return_date"]
        if flight["nonstop"]:
            params["nonStop"] = "true"
        if flight["cabin"]:
            params["travelClass"] = flight["cabin"]
        if flight["airline"]:
            params["includedAirlineCodes"] = flight["airline"]
        resp = self._get("/v2/shopping/flight-offers", params)
        return resp.get("data", [])


# --------------------------------------------------------------------------- #
# Offer parsing
# --------------------------------------------------------------------------- #
def _summarize_offer(offer):
    """Pull price + a human flight summary out of one Amadeus offer."""
    price = float(offer["price"]["grandTotal"])
    currency = offer["price"].get("currency", "")
    itineraries = offer.get("itineraries", [])
    out_segments = itineraries[0]["segments"] if itineraries else []
    carriers, numbers = [], []
    for seg in out_segments:
        carriers.append(seg.get("carrierCode", "??"))
        numbers.append(f"{seg.get('carrierCode', '')}{seg.get('number', '')}")
    stops = max(len(out_segments) - 1, 0)
    return {
        "price": price,
        "currency": currency,
        "carriers": ",".join(carriers),
        "flight_numbers": ",".join(numbers),
        "stops": stops,
    }


def _matches_flight_number(offer, flight_number):
    """True if the outbound's first segment matches a 'AA123'-style code."""
    if not flight_number:
        return True
    target = flight_number.replace(" ", "").upper()
    itineraries = offer.get("itineraries", [])
    if not itineraries:
        return False
    segs = itineraries[0]["segments"]
    if not segs:
        return False
    first = segs[0]
    code = f"{first.get('carrierCode', '')}{first.get('number', '')}".upper()
    return code == target


def cheapest_match(offers, flight_number=None):
    """Return the summary of the cheapest offer (optionally a specific flight)."""
    summaries = [
        _summarize_offer(o) for o in offers if _matches_flight_number(o, flight_number)
    ]
    if not summaries:
        return None, len(offers)
    best = min(summaries, key=lambda s: s["price"])
    return best, len(offers)


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def connect(db_path=DEFAULT_DB):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS flights (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            label         TEXT,
            origin        TEXT NOT NULL,
            destination   TEXT NOT NULL,
            depart_date   TEXT NOT NULL,
            return_date   TEXT,
            adults        INTEGER NOT NULL DEFAULT 1,
            cabin         TEXT,
            nonstop       INTEGER NOT NULL DEFAULT 0,
            airline       TEXT,
            flight_number TEXT,
            currency      TEXT NOT NULL DEFAULT 'USD',
            created_at    TEXT NOT NULL,
            UNIQUE(origin, destination, depart_date, return_date, adults,
                   cabin, nonstop, airline, flight_number, currency)
        );

        CREATE TABLE IF NOT EXISTS snapshots (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            flight_id      INTEGER NOT NULL REFERENCES flights(id) ON DELETE CASCADE,
            checked_at     TEXT NOT NULL,
            check_date     TEXT NOT NULL,
            price          REAL,
            currency       TEXT,
            carriers       TEXT,
            flight_numbers TEXT,
            stops          INTEGER,
            offers_count   INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_snap_flight ON snapshots(flight_id, check_date);
        """
    )
    conn.commit()
    return conn


def get_flight(conn, flight_id):
    row = conn.execute("SELECT * FROM flights WHERE id = ?", (flight_id,)).fetchone()
    if row is None:
        raise SystemExit(f"No tracked flight with id {flight_id}. Try `list`.")
    return row


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def _route_str(f):
    leg = f"{f['origin']}->{f['destination']} {f['depart_date']}"
    if f["return_date"]:
        leg += f" / return {f['return_date']}"
    extras = []
    if f["airline"]:
        extras.append(f["airline"])
    if f["flight_number"]:
        extras.append(f["flight_number"])
    if f["cabin"]:
        extras.append(f["cabin"])
    if f["nonstop"]:
        extras.append("nonstop")
    if f["adults"] != 1:
        extras.append(f"{f['adults']}pax")
    if extras:
        leg += f" [{', '.join(extras)}]"
    return leg


def cmd_track(args, conn):
    cabin = args.cabin.upper() if args.cabin else None
    if cabin and cabin not in CABINS:
        raise SystemExit(f"--cabin must be one of {sorted(CABINS)}")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    origin = args.origin.upper()
    dest = args.to.upper()
    airline = args.airline.upper() if args.airline else None
    flight_number = args.flight_number.upper() if args.flight_number else None
    currency = args.currency.upper()
    nonstop = 1 if args.nonstop else 0

    # SQLite treats NULLs as distinct in UNIQUE constraints, so dedupe by hand
    # (NULL-safe comparison) before inserting.
    existing = conn.execute(
        """SELECT id FROM flights WHERE origin=? AND destination=? AND
           depart_date=? AND IFNULL(return_date,'')=IFNULL(?, '') AND
           adults=? AND IFNULL(cabin,'')=IFNULL(?, '') AND nonstop=? AND
           IFNULL(airline,'')=IFNULL(?, '') AND
           IFNULL(flight_number,'')=IFNULL(?, '') AND currency=?""",
        (origin, dest, args.date, args.return_date, args.adults, cabin,
         nonstop, airline, flight_number, currency),
    ).fetchone()
    if existing:
        raise SystemExit(f"That flight is already tracked (id {existing['id']}).")
    cur = conn.execute(
        """INSERT INTO flights
           (label, origin, destination, depart_date, return_date, adults,
            cabin, nonstop, airline, flight_number, currency, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (args.label, origin, dest, args.date, args.return_date, args.adults,
         cabin, nonstop, airline, flight_number, currency, now),
    )
    conn.commit()
    flight = get_flight(conn, cur.lastrowid)
    print(f"Tracking #{flight['id']}: {_route_str(flight)}")
    if not args.no_check:
        _check_one(conn, flight)


def cmd_list(args, conn):
    rows = conn.execute("SELECT * FROM flights ORDER BY id").fetchall()
    if not rows:
        print("No flights tracked yet. Add one with `track`.")
        return
    for f in rows:
        agg = conn.execute(
            """SELECT COUNT(*) n, MIN(price) lo, MAX(price) hi,
                      (SELECT price FROM snapshots WHERE flight_id=? AND price IS NOT NULL
                       ORDER BY checked_at DESC LIMIT 1) latest
               FROM snapshots WHERE flight_id=? AND price IS NOT NULL""",
            (f["id"], f["id"]),
        ).fetchone()
        line = f"#{f['id']}  {_route_str(f)}"
        if f["label"]:
            line = f"#{f['id']}  {f['label']}: {_route_str(f)}"
        print(line)
        if agg["n"]:
            cur = f["currency"]
            print(
                f"     {agg['n']} snapshot(s) | latest {agg['latest']:.0f} {cur} | "
                f"low {agg['lo']:.0f} | high {agg['hi']:.0f}"
            )
        else:
            print("     no snapshots yet")


def _check_one(conn, flight):
    client = AmadeusClient()
    offers = client.search_offers(flight)
    best, count = cheapest_match(offers, flight["flight_number"])
    now = datetime.now(timezone.utc)
    check_date = now.date().isoformat()
    if best is None:
        conn.execute(
            """INSERT INTO snapshots
               (flight_id, checked_at, check_date, price, currency, carriers,
                flight_numbers, stops, offers_count)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (flight["id"], now.isoformat(timespec="seconds"), check_date,
             None, flight["currency"], None, None, None, count),
        )
        conn.commit()
        print(f"#{flight['id']}: no matching offers found ({count} returned).")
        return
    conn.execute(
        """INSERT INTO snapshots
           (flight_id, checked_at, check_date, price, currency, carriers,
            flight_numbers, stops, offers_count)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (flight["id"], now.isoformat(timespec="seconds"), check_date,
         best["price"], best["currency"], best["carriers"],
         best["flight_numbers"], best["stops"], count),
    )
    conn.commit()
    stops = "nonstop" if best["stops"] == 0 else f"{best['stops']} stop(s)"
    print(
        f"#{flight['id']}: {best['price']:.0f} {best['currency']} "
        f"({best['flight_numbers']}, {stops}) recorded for {check_date}."
    )


def cmd_check(args, conn):
    if args.all:
        flights = conn.execute("SELECT * FROM flights ORDER BY id").fetchall()
        if not flights:
            print("Nothing to check. Add a flight with `track`.")
            return
    else:
        if args.id is None:
            raise SystemExit("Specify a flight id or use --all.")
        flights = [get_flight(conn, args.id)]
    for f in flights:
        try:
            _check_one(conn, f)
        except AmadeusError as e:
            print(f"#{f['id']}: ERROR {e}", file=sys.stderr)


def cmd_history(args, conn):
    flight = get_flight(conn, args.id)
    print(_route_str(flight))
    rows = conn.execute(
        """SELECT check_date,
                  MIN(price) lo,
                  (SELECT carriers FROM snapshots s2
                   WHERE s2.flight_id=s.flight_id AND s2.check_date=s.check_date
                     AND s2.price IS NOT NULL
                   ORDER BY s2.price LIMIT 1) carriers,
                  (SELECT flight_numbers FROM snapshots s3
                   WHERE s3.flight_id=s.flight_id AND s3.check_date=s.check_date
                     AND s3.price IS NOT NULL
                   ORDER BY s3.price LIMIT 1) fnums,
                  (SELECT stops FROM snapshots s4
                   WHERE s4.flight_id=s.flight_id AND s4.check_date=s.check_date
                     AND s4.price IS NOT NULL
                   ORDER BY s4.price LIMIT 1) stops
           FROM snapshots s
           WHERE flight_id=? AND price IS NOT NULL
           GROUP BY check_date ORDER BY check_date""",
        (args.id,),
    ).fetchall()
    if not rows:
        print("  (no priced snapshots yet — run `check`)")
        return
    cur = flight["currency"]
    prev = None
    print(f"\n  {'date':<12}{'price':>10}{'change':>10}   flight (stops)")
    print("  " + "-" * 56)
    for r in rows:
        change = ""
        if prev is not None:
            diff = r["lo"] - prev
            arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "·")
            change = f"{arrow}{abs(diff):.0f}"
        stops = "nonstop" if r["stops"] == 0 else f"{r['stops']}st"
        print(
            f"  {r['check_date']:<12}{r['lo']:>8.0f} {cur}{change:>10}   "
            f"{r['fnums']} ({stops})"
        )
        prev = r["lo"]
    lo = min(r["lo"] for r in rows)
    hi = max(r["lo"] for r in rows)
    first, last = rows[0]["lo"], rows[-1]["lo"]
    net = last - first
    print("  " + "-" * 56)
    print(f"  low {lo:.0f} | high {hi:.0f} | net {net:+.0f} {cur} over {len(rows)} day(s)")


def cmd_plot(args, conn):
    flight = get_flight(conn, args.id)
    rows = conn.execute(
        """SELECT check_date, MIN(price) lo FROM snapshots
           WHERE flight_id=? AND price IS NOT NULL
           GROUP BY check_date ORDER BY check_date""",
        (args.id,),
    ).fetchall()
    if not rows:
        raise SystemExit("No priced snapshots to plot yet — run `check`.")
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        raise SystemExit("Plotting needs matplotlib: pip install matplotlib")
    dates = [datetime.fromisoformat(r["check_date"]) for r in rows]
    prices = [r["lo"] for r in rows]
    fig, ax = plt.subplots(figsize=(9, 5))
    ax.plot(dates, prices, marker="o")
    ax.set_title(_route_str(flight))
    ax.set_xlabel("date checked")
    ax.set_ylabel(f"cheapest price ({flight['currency']})")
    ax.grid(True, alpha=0.3)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
    fig.autofmt_xdate()
    out = args.out or f"flight_{args.id}_prices.png"
    fig.savefig(out, dpi=120, bbox_inches="tight")
    print(f"Wrote {out}")


def cmd_remove(args, conn):
    get_flight(conn, args.id)
    conn.execute("DELETE FROM flights WHERE id=?", (args.id,))
    conn.commit()
    print(f"Removed flight #{args.id} and its snapshots.")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(
        prog="flight_tracker.py",
        description="Track how a flight's price changes day by day (Amadeus API).",
    )
    p.add_argument("--db", default=DEFAULT_DB, help=f"SQLite path (default {DEFAULT_DB})")
    sub = p.add_subparsers(dest="command", required=True)

    t = sub.add_parser("track", help="register a flight to watch")
    t.add_argument("--from", dest="origin", required=True, help="origin IATA code, e.g. JFK")
    t.add_argument("--to", required=True, help="destination IATA code, e.g. LHR")
    t.add_argument("--date", required=True, help="departure date YYYY-MM-DD")
    t.add_argument("--return-date", dest="return_date", help="return date YYYY-MM-DD (round trip)")
    t.add_argument("--adults", type=int, default=1)
    t.add_argument("--cabin", help="ECONOMY|PREMIUM_ECONOMY|BUSINESS|FIRST")
    t.add_argument("--nonstop", action="store_true", help="only nonstop offers")
    t.add_argument("--airline", help="restrict to a carrier code, e.g. AA")
    t.add_argument("--flight-number", dest="flight_number",
                   help="track a specific flight, e.g. AA100 (matches outbound 1st leg)")
    t.add_argument("--currency", default="USD")
    t.add_argument("--label", help="optional friendly name")
    t.add_argument("--no-check", action="store_true", help="don't fetch a price right away")
    t.set_defaults(func=cmd_track)

    l = sub.add_parser("list", help="list tracked flights")
    l.set_defaults(func=cmd_list)

    c = sub.add_parser("check", help="fetch current price and record a snapshot")
    c.add_argument("id", type=int, nargs="?", help="flight id (omit and use --all)")
    c.add_argument("--all", action="store_true", help="check every tracked flight")
    c.set_defaults(func=cmd_check)

    h = sub.add_parser("history", help="show price by day for a flight")
    h.add_argument("id", type=int)
    h.set_defaults(func=cmd_history)

    pl = sub.add_parser("plot", help="save a price-over-time chart (needs matplotlib)")
    pl.add_argument("id", type=int)
    pl.add_argument("--out", help="output PNG path")
    pl.set_defaults(func=cmd_plot)

    rm = sub.add_parser("remove", help="stop tracking a flight (deletes its snapshots)")
    rm.add_argument("id", type=int)
    rm.set_defaults(func=cmd_remove)

    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    conn = connect(args.db)
    try:
        args.func(args, conn)
    except AmadeusError as e:
        raise SystemExit(f"Amadeus error: {e}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
