# Flight Price Tracker

A small local CLI that watches the price of a **specific flight on a specific
date** and records how it changes day by day. You tell it the route + date (and
optionally an airline or exact flight number); each time it runs it asks the
[Amadeus](https://developers.amadeus.com) flight-offers API for the current
cheapest matching price and stores a snapshot in a local SQLite file. Run it
once a day and you build a price-vs-day history you can print or plot.

The core uses only the Python standard library, so there's nothing to install
to get started. Plotting additionally needs `matplotlib`.

## Setup

1. Create a free **Amadeus Self-Service** account and app at
   https://developers.amadeus.com to get an API key + secret.
2. Export your credentials (see `.env.example`):

   ```bash
   export AMADEUS_CLIENT_ID=your_key
   export AMADEUS_CLIENT_SECRET=your_secret
   export AMADEUS_HOSTNAME=test     # 'test' (default) or 'production'
   ```

   > The free **test** environment uses a cached subset of fares — great for
   > trying the tool. Switch `AMADEUS_HOSTNAME=production` (and use production
   > keys) for live prices.

## Usage

```bash
# 1. Register a flight to watch (records a price right away)
python flight_tracker.py track --from JFK --to LHR --date 2026-09-14

# Round trip, nonstop, business class, a specific airline, or an exact flight:
python flight_tracker.py track --from SFO --to NRT --date 2026-10-02 \
    --return-date 2026-10-16 --nonstop --cabin BUSINESS --airline NH
python flight_tracker.py track --from LAX --to JFK --date 2026-09-01 \
    --flight-number AA100 --label "work trip"

# 2. Record today's price (run this daily — e.g. from cron)
python flight_tracker.py check 1        # one flight by id
python flight_tracker.py check --all    # every tracked flight

# 3. See how the price moved
python flight_tracker.py list
python flight_tracker.py history 1
python flight_tracker.py plot 1 --out price.png   # needs matplotlib

# Stop tracking (also deletes that flight's snapshots)
python flight_tracker.py remove 1
```

Example `history` output:

```
JFK->LHR 2026-09-14

  date             price    change   flight (stops)
  --------------------------------------------------------
  2026-06-20       520 USD             AA100 (nonstop)
  2026-06-24       480 USD       ▼40   DL55 (nonstop)
  2026-06-28       610 USD      ▲130   UA1,UA2 (1st)
  --------------------------------------------------------
  low 480 | high 610 | net +90 USD over 3 day(s)
```

## Tracking by day (cron)

The "by day" part comes from running `check` on a schedule. To snapshot every
tracked flight once a day at 8am:

```cron
0 8 * * *  AMADEUS_CLIENT_ID=... AMADEUS_CLIENT_SECRET=... \
  /usr/bin/python3 /path/to/flight-tracker/flight_tracker.py check --all >> /path/to/flight-tracker/cron.log 2>&1
```

(Or put the env vars in a file the cron job sources.) Each run adds one row per
flight for that day; `history`/`plot` aggregate to the cheapest price per day.

## Options reference (`track`)

| Flag | Meaning |
| --- | --- |
| `--from` / `--to` | Origin / destination IATA code (e.g. `JFK`, `LHR`) — required |
| `--date` | Departure date `YYYY-MM-DD` — required |
| `--return-date` | Return date for a round trip |
| `--adults` | Number of adult passengers (default 1) |
| `--cabin` | `ECONOMY` / `PREMIUM_ECONOMY` / `BUSINESS` / `FIRST` |
| `--nonstop` | Only nonstop offers |
| `--airline` | Restrict to a carrier code (e.g. `AA`) |
| `--flight-number` | Track one exact flight, e.g. `AA100` (matches the outbound first leg) |
| `--currency` | Currency code (default `USD`) |
| `--label` | Friendly name shown in `list` |
| `--no-check` | Register without fetching a price immediately |

## Where data lives

A SQLite file `flights.db` next to the script (override with `--db` or the
`FLIGHT_TRACKER_DB` env var). Two tables: `flights` (what you're tracking) and
`snapshots` (one row per price observation).

## Notes & limits

- Amadeus returns *offers* for a route/date; "track a flight" picks the cheapest
  offer matching your filters (and `--flight-number` if given). Fares change
  intraday, so daily snapshots capture a point-in-time price, not a low/high band.
- The free test environment's prices are illustrative; use production keys for
  decisions.
