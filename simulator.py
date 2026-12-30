#!/usr/bin/env python3
"""Offline simulator for shelly-spot-price-boiler.

This mirrors, function for function, the ranking logic in
``shelly-spot-price-boiler.js`` so you can see exactly which hours the
Shelly script would pick — and what they cost — before you wire anything
to a boiler:

    JS ``allInCPerKwh``   <->  :func:`all_in_c_per_kwh`
    JS ``parsePrices``     <->  :func:`parse_prices`
    JS ``selectSlots``     <->  :func:`select_slots`
    JS ``installFallback`` <->  :func:`fallback_slots`

The one rule both implementations share: the boiler must never stay cold
because an API died. If price data is missing or unusable, fixed fallback
hours (default 03:00, 04:00, 05:00) are used instead.

Standard library only. Examples::

    python3 simulator.py                          # bundled sample day
    python3 simulator.py fixtures/sample-day.json --hours 4
    python3 simulator.py fixtures/sample-day.json --contiguous
    python3 simulator.py --simulate-failure       # API down -> fallback

Author: Sajjad Taghilou (Espoo, Finland) — https://sajjadtaghilou.com
Licence: MIT
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path

# Finnish VAT rate, used only when a payload lacks PriceWithTax.
FINNISH_VAT = 1.255


@dataclass(frozen=True)
class Config:
    """Mirror of the CONFIG block at the top of the Shelly script.

    All prices are euro cents per kWh (c/kWh) including VAT, exactly as
    they appear on an electricity bill.
    """

    hours_per_day: float = 6
    contiguous_block: bool = False
    margin_c_per_kwh: float = 0.50
    transfer_day_c_per_kwh: float = 4.00
    transfer_night_c_per_kwh: float = 2.50
    electricity_tax_c_per_kwh: float = 2.79
    night_start_hour: int = 22
    night_end_hour: int = 7
    fallback_hours: tuple[int, ...] = (3, 4, 5)


@dataclass(frozen=True)
class Slot:
    """One price slot. ``all_in_c`` is None for fallback slots."""

    start_min: int
    end_min: int
    spot_c: float | None
    all_in_c: float | None

    @property
    def duration_min(self) -> int:
        return self.end_min - self.start_min

    @property
    def label(self) -> str:
        return f"{minute_label(self.start_min)}-{minute_label(self.end_min % 1440)}"


def minute_label(min_of_day: int) -> str:
    return f"{min_of_day // 60:02d}:{min_of_day % 60:02d}"


def is_night_hour(hour: int, config: Config) -> bool:
    """Is this local hour inside the night-transfer window?

    Handles wrap-around windows (22 -> 7) and plain ones (0 -> 6).
    Mirror of JS ``isNightHour``.
    """
    start, end = config.night_start_hour, config.night_end_hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def all_in_c_per_kwh(spot_c_per_kwh: float, hour: int, config: Config) -> float:
    """THE all-in price in c/kWh: spot + margin + transfer + tax.

    This is the whole point of the project: a slot with a slightly higher
    spot price at night can be cheaper overall than a low-spot slot during
    the day once the transfer fee is added. Mirror of JS ``allInCPerKwh``.
    """
    transfer = (
        config.transfer_night_c_per_kwh
        if is_night_hour(hour, config)
        else config.transfer_day_c_per_kwh
    )
    return (
        spot_c_per_kwh
        + config.margin_c_per_kwh
        + transfer
        + config.electricity_tax_c_per_kwh
    )


def parse_prices(data: object, config: Config) -> list[Slot] | None:
    """Parse an api.spot-hinta.fi ``/Today`` payload into slots.

    Returns None if the payload is unusable, so the caller can fall back —
    exactly like JS ``parsePrices``. Only the first calendar day present is
    kept, and the slot duration (60 or 15 minutes) is inferred from the gap
    between the first two slots.
    """
    if not isinstance(data, list) or len(data) < 20:
        return None

    first_date: str | None = None
    raw: list[tuple[int, float, int]] = []  # (start_min, spot_c, hour)
    for entry in data:
        if not isinstance(entry, dict):
            continue
        dt = entry.get("DateTime")
        if not isinstance(dt, str) or len(dt) < 16:
            continue
        if first_date is None:
            first_date = dt[:10]
        if dt[:10] != first_date:
            continue
        if isinstance(entry.get("PriceWithTax"), (int, float)):
            spot_eur = float(entry["PriceWithTax"])
        elif isinstance(entry.get("PriceNoTax"), (int, float)):
            spot_eur = float(entry["PriceNoTax"]) * FINNISH_VAT
        else:
            continue
        try:
            hour = int(dt[11:13])
            minute = int(dt[14:16])
        except ValueError:
            continue
        raw.append((hour * 60 + minute, spot_eur * 100, hour))

    if len(raw) < 20:
        return None

    raw.sort(key=lambda item: item[0])
    duration = 60
    if len(raw) > 1:
        gap = raw[1][0] - raw[0][0]
        if 0 < gap <= 60:
            duration = gap

    return [
        Slot(
            start_min=start_min,
            end_min=start_min + duration,
            spot_c=spot_c,
            all_in_c=all_in_c_per_kwh(spot_c, hour, config),
        )
        for start_min, spot_c, hour in raw
    ]


def select_slots(slots: list[Slot], config: Config) -> list[Slot]:
    """Choose the ON slots. Mirror of JS ``selectSlots``.

    Scattered mode picks the cheapest individual slots (ties go to the
    earlier slot). Contiguous mode picks one unbroken block with the
    lowest total all-in price (earliest block breaks ties).
    """
    if not slots:
        return []
    duration = slots[0].duration_min
    needed = math.ceil(config.hours_per_day * 60 / duration)
    needed = max(1, min(needed, len(slots)))

    by_time = sorted(slots, key=lambda s: s.start_min)
    if config.contiguous_block:
        best_start, best_sum = 0, None
        for i in range(len(by_time) - needed + 1):
            total = sum(s.all_in_c or 0.0 for s in by_time[i : i + needed])
            if best_sum is None or total < best_sum:
                best_start, best_sum = i, total
        return by_time[best_start : best_start + needed]

    by_price = sorted(by_time, key=lambda s: s.all_in_c or 0.0)
    return sorted(by_price[:needed], key=lambda s: s.start_min)


def fallback_slots(config: Config) -> list[Slot]:
    """Fixed fallback hours. Mirror of JS ``installFallback``."""
    return [
        Slot(start_min=h * 60, end_min=h * 60 + 60, spot_c=None, all_in_c=None)
        for h in config.fallback_hours
    ]


def build_schedule(
    data: object | None, config: Config
) -> tuple[list[Slot], str, list[Slot] | None]:
    """Full decision: price data in, (selected slots, source, all slots) out.

    ``data=None`` simulates a failed fetch. Any unusable payload also
    lands on the fallback hours — the boiler never stays cold.
    """
    slots = parse_prices(data, config) if data is not None else None
    if slots is None:
        return fallback_slots(config), "fallback", None
    return select_slots(slots, config), "prices", slots


def weighted_average_c(slots: list[Slot]) -> float | None:
    """Duration-weighted average all-in price, or None if unknown."""
    total_min = sum(s.duration_min for s in slots if s.all_in_c is not None)
    if total_min == 0:
        return None
    return (
        sum((s.all_in_c or 0.0) * s.duration_min for s in slots) / total_min
    )


def heating_cost_eur(slots: list[Slot], power_kw: float) -> float | None:
    """Cost of running a ``power_kw`` element through these slots."""
    if any(s.all_in_c is None for s in slots):
        return None
    return sum(
        (s.all_in_c or 0.0) * power_kw * s.duration_min / 60 for s in slots
    ) / 100


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def render(
    selected: list[Slot],
    source: str,
    all_slots: list[Slot] | None,
    config: Config,
    power_kw: float,
) -> str:
    lines: list[str] = []
    mode = "contiguous block" if config.contiguous_block else "cheapest slots"
    lines.append(
        f"Schedule [{source}] — {config.hours_per_day:g}h/day, {mode}, "
        f"night window {config.night_start_hour:02d}:00-"
        f"{config.night_end_hour:02d}:00"
    )
    lines.append("")
    lines.append(f"  {'slot':<13}{'spot c/kWh':>11}{'all-in c/kWh':>14}")
    for slot in selected:
        spot = f"{slot.spot_c:.2f}" if slot.spot_c is not None else "—"
        all_in = f"{slot.all_in_c:.2f}" if slot.all_in_c is not None else "—"
        lines.append(f"  {slot.label:<13}{spot:>11}{all_in:>14}")
    lines.append("")

    avg = weighted_average_c(selected)
    cost = heating_cost_eur(selected, power_kw)
    if avg is not None and cost is not None:
        hours = sum(s.duration_min for s in selected) / 60
        lines.append(
            f"  Average all-in price : {avg:.2f} c/kWh over {hours:g}h"
        )
        lines.append(
            f"  Heating cost         : {cost:.2f} EUR "
            f"({power_kw:g} kW element, {power_kw * hours:g} kWh)"
        )
        if all_slots:
            day_avg = weighted_average_c(all_slots)
            if day_avg is not None:
                naive = day_avg * power_kw * hours / 100
                lines.append(
                    f"  Same energy at the day's average all-in price "
                    f"({day_avg:.2f} c/kWh): {naive:.2f} EUR"
                )
                if naive > cost:
                    lines.append(
                        f"  Saved vs average     : {naive - cost:.2f} EUR/day"
                    )
    else:
        lines.append(
            "  No price data — fallback hours keep the tank hot "
            "until the API answers again."
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Simulate the Shelly spot-price boiler schedule offline."
    )
    parser.add_argument(
        "fixture",
        nargs="?",
        default=str(Path(__file__).parent / "fixtures" / "sample-day.json"),
        help="price JSON in api.spot-hinta.fi /Today format "
        "(default: fixtures/sample-day.json)",
    )
    parser.add_argument("--hours", type=float, default=6,
                        help="heating hours per day (default: 6)")
    parser.add_argument("--contiguous", action="store_true",
                        help="one unbroken block instead of cheapest slots")
    parser.add_argument("--margin", type=float, default=0.50,
                        help="contract margin, c/kWh incl. VAT")
    parser.add_argument("--transfer-day", type=float, default=4.00,
                        help="day transfer fee, c/kWh incl. VAT")
    parser.add_argument("--transfer-night", type=float, default=2.50,
                        help="night transfer fee, c/kWh incl. VAT")
    parser.add_argument("--tax", type=float, default=2.79,
                        help="electricity tax, c/kWh incl. VAT")
    parser.add_argument("--night-start", type=int, default=22,
                        help="night window start hour (default: 22)")
    parser.add_argument("--night-end", type=int, default=7,
                        help="night window end hour (default: 7)")
    parser.add_argument("--power-kw", type=float, default=3.0,
                        help="boiler element power for cost estimate (default: 3)")
    parser.add_argument("--simulate-failure", action="store_true",
                        help="pretend the price fetch failed -> fallback hours")
    args = parser.parse_args(argv)

    config = Config(
        hours_per_day=args.hours,
        contiguous_block=args.contiguous,
        margin_c_per_kwh=args.margin,
        transfer_day_c_per_kwh=args.transfer_day,
        transfer_night_c_per_kwh=args.transfer_night,
        electricity_tax_c_per_kwh=args.tax,
        night_start_hour=args.night_start,
        night_end_hour=args.night_end,
    )

    data: object | None = None
    if not args.simulate_failure:
        try:
            data = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Could not read fixture {args.fixture}: {exc}", file=sys.stderr)
            print("Falling back to fixed hours, as the Shelly script would.")
            data = None

    selected, source, all_slots = build_schedule(data, config)
    print(render(selected, source, all_slots, config, args.power_kw))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
