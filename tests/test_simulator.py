"""Tests for simulator.py — which mirror the Shelly script's logic.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from simulator import (  # noqa: E402
    Config,
    Slot,
    all_in_c_per_kwh,
    build_schedule,
    fallback_slots,
    heating_cost_eur,
    is_night_hour,
    parse_prices,
    select_slots,
    weighted_average_c,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
CONFIG = Config()  # defaults: 6h, margin 0.50, transfer 4.00/2.50, tax 2.79


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_day(spot_c_by_hour, date="2026-01-15"):
    """Build a /Today-style hourly payload from spot prices in c/kWh."""
    return [
        {
            "Rank": 0,
            "DateTime": f"{date}T{hour:02d}:00:00+02:00",
            "PriceNoTax": round(c / 100 / 1.255, 5),
            "PriceWithTax": round(c / 100, 5),
        }
        for hour, c in enumerate(spot_c_by_hour)
    ]


class TestAllInPrice(unittest.TestCase):
    def test_day_all_in(self):
        # spot 5.00 + margin 0.50 + day transfer 4.00 + tax 2.79
        self.assertAlmostEqual(all_in_c_per_kwh(5.0, 12, CONFIG), 12.29)

    def test_night_all_in(self):
        # spot 5.00 + margin 0.50 + night transfer 2.50 + tax 2.79
        self.assertAlmostEqual(all_in_c_per_kwh(5.0, 3, CONFIG), 10.79)

    def test_night_window_wraps_midnight(self):
        for hour in (22, 23, 0, 3, 6):
            self.assertTrue(is_night_hour(hour, CONFIG), hour)
        for hour in (7, 12, 21):
            self.assertFalse(is_night_hour(hour, CONFIG), hour)

    def test_plain_night_window(self):
        config = Config(night_start_hour=0, night_end_hour=6)
        self.assertTrue(is_night_hour(0, config))
        self.assertTrue(is_night_hour(5, config))
        self.assertFalse(is_night_hour(6, config))
        self.assertFalse(is_night_hour(23, config))

    def test_the_all_in_trap(self):
        """A lower spot price at noon can lose to a higher one at night.

        13:00 spot 1.8 c -> all-in 9.09 c; 04:00 spot 2.6 c -> all-in
        8.39 c. Ranking by spot alone would pick the wrong hour.
        """
        noon = all_in_c_per_kwh(1.8, 13, CONFIG)
        night = all_in_c_per_kwh(2.6, 4, CONFIG)
        self.assertLess(night, noon)


class TestParsing(unittest.TestCase):
    def test_parses_hourly_fixture(self):
        slots = parse_prices(load_fixture("sample-day.json"), CONFIG)
        self.assertIsNotNone(slots)
        self.assertEqual(len(slots), 24)
        self.assertTrue(all(s.duration_min == 60 for s in slots))
        self.assertEqual(slots[0].start_min, 0)
        self.assertEqual(slots[-1].start_min, 23 * 60)

    def test_parses_quarter_hour_fixture(self):
        slots = parse_prices(load_fixture("quarter-hour-day.json"), CONFIG)
        self.assertIsNotNone(slots)
        self.assertEqual(len(slots), 96)
        self.assertTrue(all(s.duration_min == 15 for s in slots))

    def test_rejects_garbage(self):
        for bad in (None, {}, [], [{"DateTime": "x"}], "nope", 42):
            self.assertIsNone(parse_prices(bad, CONFIG), repr(bad))

    def test_keeps_only_first_day(self):
        day = make_day([5.0] * 24)
        tomorrow = make_day([1.0] * 24, date="2026-01-16")
        slots = parse_prices(day + tomorrow, CONFIG)
        self.assertEqual(len(slots), 24)

    def test_price_no_tax_fallback_applies_vat(self):
        day = make_day([12.55] * 24)
        for entry in day:
            del entry["PriceWithTax"]
            entry["PriceNoTax"] = 0.10  # 10 c excl. VAT -> 12.55 c incl.
        slots = parse_prices(day, CONFIG)
        self.assertAlmostEqual(slots[3].spot_c, 12.55, places=2)


class TestSelection(unittest.TestCase):
    def test_cheapest_six_on_sample_day(self):
        selected, source, _ = build_schedule(
            load_fixture("sample-day.json"), CONFIG
        )
        self.assertEqual(source, "prices")
        # Night wins on all-in price; the 13:00 solar dip sneaks in too.
        self.assertEqual(
            [s.label for s in selected],
            ["02:00-03:00", "03:00-04:00", "04:00-05:00",
             "05:00-06:00", "13:00-14:00", "23:00-00:00"],
        )

    def test_selection_is_by_all_in_not_spot(self):
        # Flat spot price all day: night hours must win purely on the
        # cheaper transfer fee.
        selected, _, _ = build_schedule(make_day([5.0] * 24), CONFIG)
        self.assertTrue(
            all(is_night_hour(s.start_min // 60, CONFIG) for s in selected)
        )

    def test_hours_per_day_respected(self):
        config = Config(hours_per_day=3)
        selected, _, _ = build_schedule(load_fixture("sample-day.json"), config)
        self.assertEqual(
            [s.label for s in selected],
            ["03:00-04:00", "04:00-05:00", "05:00-06:00"],
        )

    def test_contiguous_block(self):
        config = Config(contiguous_block=True)
        selected, _, _ = build_schedule(load_fixture("sample-day.json"), config)
        self.assertEqual(
            [s.label for s in selected],
            ["01:00-02:00", "02:00-03:00", "03:00-04:00",
             "04:00-05:00", "05:00-06:00", "06:00-07:00"],
        )
        # And it really is unbroken.
        for prev, nxt in zip(selected, selected[1:]):
            self.assertEqual(prev.end_min, nxt.start_min)

    def test_contiguous_costs_at_least_scattered(self):
        data = load_fixture("sample-day.json")
        scattered, _, _ = build_schedule(data, CONFIG)
        contiguous, _, _ = build_schedule(
            data, Config(contiguous_block=True)
        )
        self.assertGreaterEqual(
            weighted_average_c(contiguous), weighted_average_c(scattered)
        )

    def test_quarter_hour_selection_covers_six_hours(self):
        selected, source, _ = build_schedule(
            load_fixture("quarter-hour-day.json"), CONFIG
        )
        self.assertEqual(source, "prices")
        self.assertEqual(len(selected), 24)  # 24 x 15 min = 6h
        self.assertEqual(sum(s.duration_min for s in selected), 360)

    def test_negative_spot_prices_rank_first(self):
        prices = [5.0] * 24
        prices[14] = -2.0  # sunny, windy afternoon: paid to consume
        selected, _, _ = build_schedule(make_day(prices), CONFIG)
        self.assertIn("14:00-15:00", [s.label for s in selected])

    def test_more_hours_than_slots_caps_at_day(self):
        slots = parse_prices(load_fixture("sample-day.json"), CONFIG)
        selected = select_slots(slots, Config(hours_per_day=48))
        self.assertEqual(len(selected), 24)


class TestFallback(unittest.TestCase):
    def test_fetch_failure_uses_fallback_hours(self):
        selected, source, all_slots = build_schedule(None, CONFIG)
        self.assertEqual(source, "fallback")
        self.assertIsNone(all_slots)
        self.assertEqual(
            [s.label for s in selected],
            ["03:00-04:00", "04:00-05:00", "05:00-06:00"],
        )

    def test_unusable_payload_uses_fallback(self):
        for bad in ([], {"error": "down"}, [{"nope": 1}] * 30):
            selected, source, _ = build_schedule(bad, CONFIG)
            self.assertEqual(source, "fallback")
            self.assertEqual(len(selected), 3)

    def test_fallback_hours_configurable(self):
        config = Config(fallback_hours=(1, 2))
        self.assertEqual(
            [s.label for s in fallback_slots(config)],
            ["01:00-02:00", "02:00-03:00"],
        )

    def test_fallback_cost_is_unknown_not_zero(self):
        # Never report a fake 0.00 EUR: the price is genuinely unknown.
        self.assertIsNone(heating_cost_eur(fallback_slots(CONFIG), 3.0))
        self.assertIsNone(weighted_average_c(fallback_slots(CONFIG)))


class TestCost(unittest.TestCase):
    def test_heating_cost(self):
        slots = [Slot(0, 60, 5.0, 10.0), Slot(60, 120, 5.0, 20.0)]
        # 3 kW x 1h x 10 c + 3 kW x 1h x 20 c = 90 c = 0.90 EUR
        self.assertAlmostEqual(heating_cost_eur(slots, 3.0), 0.90)

    def test_weighted_average(self):
        slots = [Slot(0, 15, 5.0, 10.0), Slot(15, 60, 5.0, 20.0)]
        self.assertAlmostEqual(weighted_average_c(slots), 17.5)


if __name__ == "__main__":
    unittest.main()
