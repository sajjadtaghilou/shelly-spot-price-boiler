# shelly-spot-price-boiler

![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue)
![Shelly Gen2+](https://img.shields.io/badge/Shelly-Gen2%2B%20mJS-orange)
![Python 3 stdlib only](https://img.shields.io/badge/simulator-Python%203%20stdlib%20only-green)
![No cloud, no account](https://img.shields.io/badge/cloud-none-lightgrey)

**Heat your water during the cheapest hours of the day — ranked by the
all-in price you actually pay, not by the spot price alone.**

A single [Shelly](https://www.shelly.com/) Gen2+ script (tested against the
mJS dialect used by e.g. the Shelly Pro 2) that fetches Finnish spot
electricity prices from [api.spot-hinta.fi](https://api.spot-hinta.fi/Today),
adds your contract margin, the day/night distribution (transfer) fee and
the electricity tax, and switches a relay ON during the cheapest N hours
of the day (default 6).

And the one rule it never breaks:

> **The boiler must never stay cold because an API died.**
> If the price fetch fails, the last good schedule is kept. If there is no
> good schedule for today, fixed fallback hours (default 03:00, 04:00,
> 05:00) heat the tank while the fetch retries with backoff.

> **Note:** not yet tested on real Shelly hardware; verified with the included simulator and tests.

By [Sajjad Taghilou](https://sajjadtaghilou.com), Espoo, Finland. The
longer story of running a house on spot prices — boiler, solar surplus and
all — is on the blog:
[Smart home spot-price electricity](https://sajjadtaghilou.com/blog/smart-home-spot-price-electricity.html).

## Why

A hot-water tank is a battery you already own. Heating 300 litres by 40 °C
stores roughly 14 kWh of energy — more than many home batteries — and hot
water mostly doesn't care *when* it was heated, as long as it's hot by
morning. That makes the boiler the easiest big load in the house to move
to the cheapest hours.

### The all-in price trap

Most spot-price controllers rank hours by the spot price. In Finland that
is often the wrong ranking, because the distribution fee (*siirto*) is
cheaper at night (*yösiirto*), and margin + electricity tax sit on top of
every kWh:

```
all-in c/kWh = spot (incl. VAT) + margin + transfer (day or night) + electricity tax
```

With the defaults in this repo (margin 0.50, transfer 4.00 day / 2.50
night, tax 2.79 c/kWh):

| slot  | spot c/kWh | transfer | **all-in c/kWh** |
|-------|-----------:|---------:|-----------------:|
| 13:00 |       1.80 |     4.00 |             9.09 |
| 04:00 |       2.60 |     2.50 |         **8.39** |

The midday slot *looks* 0.80 c/kWh cheaper and is actually 0.70 c/kWh
more expensive. This script ranks by the right-hand column.

## How it works

```
                ┌────────────────────────────────────────────┐
                │  api.spot-hinta.fi/Today                   │
                │  [{"DateTime":"...T04:00:00+02:00",        │
                │    "PriceWithTax":0.026}, ...]  EUR/kWh    │
                └──────────────────┬─────────────────────────┘
                                   │ HTTP.GET (Shelly.call)
                                   ▼
   ┌───────────────────────────────────────────────────────────────┐
   │ Shelly script (this repo)                                     │
   │                                                               │
   │  1. parse slots (hourly or 15-minute, auto-detected)          │
   │  2. all-in price = spot + margin + transfer + tax             │
   │  3. pick cheapest N hours (scattered or one contiguous block) │
   │  4. every minute: relay ON inside a selected slot, else OFF   │
   │                                                               │
   │  fetch fails ──► keep last good schedule                      │
   │  no schedule ──► fallback hours 03:00, 04:00, 05:00           │
   │                  + retry in 60s → 300s → 900s → 1800s         │
   └──────────────────┬────────────────────────────────────────────┘
                      │ Switch.Set
                      ▼
              ┌───────────────┐      ┌──────────────────────────────┐
              │ relay channel │─────►│ boiler / contactor           │
              └───────────────┘      │ (its own thermostat and      │
                                     │  safety cut-out still rule)  │
                                     └──────────────────────────────┘
```

Details worth knowing:

- **Fallback first.** At startup the fallback hours are installed before
  the first fetch returns, so the tank heats even if the network is down.
- **Last good schedule wins.** A failed refetch never clears a schedule
  that is valid for today.
- **Daily rollover.** The script checks hourly whether the day has rolled
  over (or it is still on fallback) and refetches then.
- **No relay chatter.** `Switch.Set` is only called when the desired
  state changes; a failed call is retried on the next minute tick.
- **Decision log.** Every schedule and relay change is printed, so the
  Shelly script console shows exactly what was chosen and why.
- **15-minute ready.** Hourly and quarter-hourly price resolutions are
  both handled; slot length is inferred from the payload.

## Quickstart: try the logic offline first

`simulator.py` mirrors the Shelly script's ranking logic function for
function (same defaults, same tie-breaking, same fallback), using only
the Python 3 standard library. See what would be picked before wiring
anything:

```console
$ python3 simulator.py
Schedule [prices] — 6h/day, cheapest slots, night window 22:00-07:00

  slot          spot c/kWh  all-in c/kWh
  02:00-03:00         3.10          8.89
  03:00-04:00         2.80          8.59
  04:00-05:00         2.60          8.39
  05:00-06:00         2.90          8.69
  13:00-14:00         1.80          9.09
  23:00-00:00         3.30          9.09

  Average all-in price : 8.79 c/kWh over 6h
  Heating cost         : 1.58 EUR (3 kW element, 18 kWh)
  Same energy at the day's average all-in price (11.86 c/kWh): 2.13 EUR
  Saved vs average     : 0.55 EUR/day
```

Note 13:00 in the list: the midday solar dip is cheap enough to earn a
slot, but the night hours still beat it on all-in price. More options:

```console
$ python3 simulator.py fixtures/quarter-hour-day.json   # 15-minute slots
$ python3 simulator.py --hours 4 --contiguous           # one unbroken block
$ python3 simulator.py --simulate-failure               # API down → fallback
$ python3 simulator.py --help                           # all knobs
```

Run the tests (all-in day/night math, cheapest-N, contiguous vs
scattered, fallback, 15-minute slots, negative prices):

```console
$ python3 -m unittest discover -s tests -v
```

## Install on the Shelly

1. **Read the safety section below first.** Seriously.
2. In the Shelly web UI, set the device timezone to `Europe/Helsinki`
   (Settings → Location / time). Slots are matched against the device's
   local clock.
3. Open **Scripts → Add script**, name it e.g. `spot-price-boiler`, and
   paste the whole contents of
   [`shelly-spot-price-boiler.js`](shelly-spot-price-boiler.js).
4. Edit the `CONFIG` block at the top (next section) — at minimum
   `relayId` and your real margin / transfer / tax figures from your
   electricity bill.
5. Save, then **Start** the script and watch the console. You should see
   the fallback schedule first, then the fetched schedule with all-in
   prices per slot, e.g.:

   ```
   [spot-boiler] schedule for 2026-01-15 [prices]: 02:00-03:00 (8.89 c/kWh), ...
   [spot-boiler] relay 0 -> OFF (outside selected slots at 21:47)
   ```

6. Enable **Run on startup** for the script so it survives power cuts.
   On boot it installs the fallback hours immediately and refetches.

## Configuration

All prices are **c/kWh including VAT**, exactly as printed on your bill
(the API's `PriceWithTax` already includes VAT, so every adder must too).

| CONFIG key | Default | Meaning |
|---|---|---|
| `relayId` | `0` | Relay channel driving the boiler/contactor |
| `hoursPerDay` | `6` | Heating hours per day, chosen as the cheapest slots |
| `contiguousBlock` | `false` | `true` = one unbroken block instead of cheapest individual slots (gentler on the relay) |
| `marginCPerKwh` | `0.50` | Spot contract margin (*marginaali*), c/kWh incl. VAT |
| `transferDayCPerKwh` | `4.00` | Day distribution fee (*siirto*), excl. electricity tax |
| `transferNightCPerKwh` | `2.50` | Night distribution fee (*yösiirto*); set equal to day if your fee is flat |
| `electricityTaxCPerKwh` | `2.79` | Electricity tax (*sähkövero*) incl. VAT — check your bill |
| `nightStartHour` / `nightEndHour` | `22` / `7` | Night-transfer window, local time, may wrap midnight |
| `fallbackHours` | `[3, 4, 5]` | Fixed hours used when no price data is available |
| `priceUrl` | `https://api.spot-hinta.fi/Today` | Price source |
| `fetchCheckMinutes` | `60` | How often to check if a refetch is due |
| `httpTimeoutSeconds` | `15` | Price fetch timeout |
| `solarHookEnabled` | `false` | Optional solar-surplus HTTP endpoint (below) |
| `solarForceInputId` | `-1` | Optional wired input that forces ON while active (`-1` = disabled) |

How many hours do you need? Rough guide: energy to heat a tank ≈
`litres × ΔT × 0.00116` kWh. A 300 L tank raised 40 °C needs ≈ 14 kWh —
about 4.7 h with a 3 kW element, before losses and daytime use. Start
with 6, watch the tank temperature for a week, then trim.

## Optional: solar-surplus hook

If you have solar panels, surplus power is free heat. Two optional ways
to force the relay ON regardless of price (both off by default):

- **HTTP endpoint** — set `solarHookEnabled: true`, then from your home
  automation call
  `GET http://<shelly-ip>/script/<script-id>/solar?minutes=60`
  to force ON for 60 minutes (`?off=1` cancels). The script id is shown
  in the Shelly Scripts UI.
- **Wired input** — set `solarForceInputId` to an input channel (e.g.
  driven by an inverter surplus relay); while that input is active, the
  boiler relay is held ON.

This is deliberately a hook, not a solar controller: deciding *when*
there is surplus belongs to your inverter/home automation, which knows
your export meter. The boiler's own thermostat still stops heating at
temperature either way.

## Safety

- **Mains voltage can kill.** Fixed wiring must be installed by a
  qualified electrician. If you are not sure what you are doing, stop
  and hire one — the savings here do not pay for a fire.
- **Relay rating vs boiler load.** Check the Shelly's rated current
  against your boiler element (e.g. 3 kW ≈ 13 A at 230 V) *with margin*,
  including inrush and continuous-duty derating. For larger or
  three-phase boilers, drive a properly rated contactor and let the
  Shelly switch only the contactor coil.
- **The thermostat still rules.** This script only enables power during
  cheap hours. The boiler's thermostat and independent safety cut-out
  must remain in circuit and functional — never bypass them.
- **Manual override.** The script reasserts its decision every minute,
  so flipping the relay by hand in the app will be undone within a
  minute. For manual control, stop the script first (Scripts UI), or
  keep a physical bypass switch installed by your electrician.
- **Fail-safe direction.** If the Shelly loses power or the script is
  stopped, the relay keeps its last state. Consider your relay's
  power-on default setting: for a boiler, most people want "restore last
  state" or OFF plus the fallback logic on boot — decide deliberately,
  not by accident.
- **Legionella.** Don't run a tank permanently lukewarm to save money.
  Follow your boiler manufacturer's temperature guidance.

## Limitations & assumptions

- Prices come from the free [spot-hinta.fi](https://spot-hinta.fi/) API
  (not affiliated with this project). If it changes shape, the script
  falls back to fixed hours rather than guessing — and the simulator
  fixtures show the expected payload format.
- Slots are matched to the device's local clock; the timezone offset in
  the API timestamps is ignored. Set the Shelly timezone correctly.
- DST transition days simply have 23/25 hourly (or 92/100 quarter-hour)
  slots; selection works on whatever the API returns.
- One relay, one boiler, one day at a time. It does not look at
  tomorrow's prices to shift heating across midnight, and it does not
  model tank temperature — the thermostat handles that.

## Repository layout

```
shelly-spot-price-boiler.js   the Shelly mJS script (paste into Scripts UI)
simulator.py                  offline mirror of the ranking logic (stdlib only)
fixtures/sample-day.json      hourly sample day in /Today format
fixtures/quarter-hour-day.json  same day at 15-minute resolution
tests/test_simulator.py       unittest suite
```

## Licence

MIT — see [LICENSE](LICENSE). Copyright © 2026 Sajjad Taghilou.
