import unittest
from collections import Counter
from datetime import date

from service import HERE, load_shops, moscow_day, quote, schedule


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.shops = load_shops(HERE / "shops")

    def test_minimum_and_exact_remainder(self):
        quiet = self.shops["quiet"]
        self.assertFalse(quote(quiet, "first", 19999)["allowed"])
        self.assertFalse(quote(quiet, "first", 20000.0)["allowed"])
        offer = quote(quiet, "first")
        self.assertEqual((offer["now"], offer["total"], offer["remaining"]), (20000, 340000, 320000))
        parts = schedule(quiet, offer, date(2027, 3, 10), 0)
        self.assertEqual([(moscow_day(p["due"]).isoformat(), p["amount"]) for p in parts],
                         [("2027-03-07", 100000), ("2027-06-07", 220000)])

    def test_orthodontics_schedule_and_unavailable_stage(self):
        orthodontics = self.shops["warm"]
        offer = quote(orthodontics, "long")
        self.assertEqual((offer["now"], offer["total"]), (30_000, 280_000))
        self.assertEqual([part["amount"] for part in schedule(orthodontics, offer, date(2027, 7, 10), 0)],
                         [125_000, 125_000])
        self.assertEqual(quote(self.shops["showcase"], "lesson", 1_500)["remaining"], 0)
        self.assertFalse(quote(self.shops["quiet"], "crowns")["allowed"])

    def test_schedule_respects_daily_and_monthly_limits(self):
        shop = self.shops["quiet"]
        stage = shop.stages[0]
        stage.price = 1_020_000
        offer = quote(shop, "first")
        parts = schedule(shop, offer, date(2027, 3, 10), 0)
        months = Counter()
        dates = set()
        for part in parts:
            day = moscow_day(part["due"])
            self.assertNotIn(day, dates)
            dates.add(day)
            months[(day.year, day.month)] += part["amount"]
            self.assertLessEqual(part["amount"], 350_000)
        self.assertEqual(sum(p["amount"] for p in parts), 1_220_000)
        self.assertTrue(all(amount <= 700_000 for amount in months.values()))
        self.assertTrue(all(p["split"] for p in parts if p["stage_index"] == 0))
