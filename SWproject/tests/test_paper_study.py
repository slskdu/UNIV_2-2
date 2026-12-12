import random
import unittest

from app.managed import Book
from app.paper_study import (KR_SELL_TAX, CostModel, breakeven, cost_book, cost_models, index_points, quantile, window_metrics)
from app.validation import block_bootstrap, block_bootstrap_p, holm


def portfolio():
    return {"id": "t", "market": "KR", "source": "ai", "created_date": "2024-01-01", "capital": 1_000_000,
            "picks": [{"symbol": "A", "name": "A", "weight": 1.0}]}


class CostModelTest(unittest.TestCase):
    def test_kr_rates_use_sell_year_tax_and_etf_exemption(self):
        zero, flat, base, double = cost_models("KR")
        self.assertAlmostEqual(base.buy_rate("2024-05-02"), 0.000186 + 0.0005)
        self.assertAlmostEqual(base.sell_rate("2024-05-02"), 0.000186 + 0.0005 + 0.0018)
        self.assertAlmostEqual(base.sell_rate("2021-12-30"), 0.000186 + 0.0005 + 0.0023)
        self.assertAlmostEqual(base.sell_rate("2026-03-03"), 0.000186 + 0.0005 + 0.0020)
        self.assertAlmostEqual(base.sell_rate("2026-03-03", etf=True), 0.000186 + 0.0005)
        self.assertAlmostEqual(double.sell_rate("2025-01-02"), 2 * (0.000186 + 0.0005 + 0.0015))
        self.assertEqual(zero.round_trip("2024-01-02"), 0.0)
        self.assertAlmostEqual(flat.round_trip("2024-01-02"), 0.003)
        self.assertEqual(set(KR_SELL_TAX), {2021, 2022, 2023, 2024, 2025, 2026})

    def test_us_fx_once_or_per_trade(self):
        base = cost_models("US")[2]
        self.assertAlmostEqual(base.buy_rate("2024-01-02"), 0.0015)
        self.assertAlmostEqual(base.sell_rate("2024-01-02"), 0.0015 + 0.0000206)
        self.assertAlmostEqual(base.once_fx(), 0.0005)
        per_trade = cost_models("US", {"fx_per_trade": True})[2]
        self.assertAlmostEqual(per_trade.buy_rate("2024-01-02"), 0.002)
        self.assertEqual(per_trade.once_fx(), 0.0)

    def test_settings_override(self):
        base = cost_models("KR", {"slippage": 0.001, "kr_commission": 0.0})[2]
        self.assertAlmostEqual(base.buy_rate("2024-01-02"), 0.001)


class CostBookTest(unittest.TestCase):
    def test_flat_model_matches_existing_book(self):
        plain = Book(portfolio(), 0.003, 0.1, 0.0, False)
        costed = cost_book(CostModel("flat03", "x", flat=0.003))(portfolio(), 0.0, 0.1, 0.0, False)
        for book in (plain, costed):
            book.buy("A", "A", 1_000_000, 1000.0, "2024-01-02", "r")
            book.held["A"]["last_price"] = 1100.0
            book.mark("2024-01-03")
            book.sell("A", 1200.0, "2024-01-04", "x")
            book.mark("2024-01-04")
        self.assertEqual(plain.series, costed.series)
        self.assertAlmostEqual(plain.cash, costed.cash)
        self.assertAlmostEqual(costed.bought, 998 * 1000.0)

    def test_tax_only_on_sell_in_that_year(self):
        model = cost_models("KR")[2]
        book = cost_book(model)(portfolio(), 0.0, 0.1, 0.0, False)
        book.buy("A", "A", 1_000_000, 1000.0, "2024-12-30", "r")
        shares = book.held["A"]["shares"]
        self.assertAlmostEqual(book.held["A"]["cost"], shares * 1000.0 * (1 + model.buy_rate("2024-12-30")))
        received = book.sell("A", 1000.0, "2025-01-02", "x")
        self.assertAlmostEqual(received, shares * 1000.0 * (1 - model.sell_rate("2025-01-02")))


class MetricsTest(unittest.TestCase):
    def test_index_points_and_window_metrics(self):
        rows = [{"date": "2024-01-01", "close": 100.0}, {"date": "2024-01-02", "close": 110.0}, {"date": "2024-01-03", "close": 99.0}]
        model = cost_models("KR")[2]
        points = index_points(rows, "2024-01-02", "2024-01-03", 1000.0, model)
        self.assertEqual(len(points), 2)
        self.assertAlmostEqual(points[0]["value"], 1000 * 1.1 / (1 + model.buy_rate("x")) * (1 - model.sell_rate("2024-01-02", etf=True)))
        result = window_metrics(points, 1000.0)
        self.assertLess(result["max_drawdown"], -0.09)
        self.assertAlmostEqual(result["total"], points[-1]["value"] / 1000 - 1)
        with_fx = window_metrics(points, 1000.0, 0.0005)
        self.assertAlmostEqual(with_fx["total"], points[-1]["value"] / 1000 * 0.9995 ** 2 - 1)

    def test_quantile_linear(self):
        self.assertEqual(quantile([1, 2, 3, 4], 0.5), 2.5)
        self.assertEqual(quantile([4, 1, 3, 2], 0.25), 1.75)
        self.assertEqual(quantile([5], 0.75), 5)

    def test_breakeven(self):
        def rows(value):
            return [{"key": "m", "label": "m", "median_excess": value}, {"key": "index", "label": "i", "median_excess": None}]
        out = breakeven({"zero": rows(0.04), "base": rows(0.01), "double": rows(-0.02)}, 0.004)
        self.assertAlmostEqual(out[0]["breakeven_scale"], 1 + 1 / 3)
        self.assertAlmostEqual(out[0]["breakeven_round_trip"], 0.004 * (1 + 1 / 3))
        out = breakeven({"zero": rows(-0.01), "base": rows(-0.02), "double": rows(-0.03)}, 0.004)
        self.assertIsNone(out[0]["breakeven_scale"])
        self.assertIn("못 이김", out[0]["note"])
        out = breakeven({"zero": rows(0.05), "base": rows(0.04), "double": rows(0.03)}, 0.004)
        self.assertAlmostEqual(out[0]["breakeven_scale"], 5.0)


class Table1Test(unittest.TestCase):
    def test_table1_includes_quarterly_rotation_for_kr(self):
        from app.paper_study import table1_rows

        def rows(scale):
            keys = ("decision", "simple", "quarterly10", "index", "decision_thesis")
            return [{"key": key, "label": key, "median": 0.1 * scale, "beat_index": None if key == "index" else 0.5,
                     "median_drawdown": -0.1, "p_value": None if key == "index" else 0.3} for key in keys]
        out = table1_rows([{"market": "KR", "rows_by_cost": {"zero": rows(2), "base": rows(1)}}])
        self.assertEqual([row["key"] for row in out], ["decision", "simple", "quarterly10", "index"])
        self.assertAlmostEqual(out[2]["median_zero"], 0.2)
        self.assertAlmostEqual(out[2]["median_base"], 0.1)
        self.assertIsNone(out[3]["p_value"])


class BootstrapTest(unittest.TestCase):
    def test_p_value(self):
        rng = random.Random(1)
        positive = [0.05 + rng.gauss(0, 0.02) for _ in range(48)]
        noise = [rng.gauss(0, 0.05) for _ in range(48)]
        self.assertLess(block_bootstrap_p(positive, 12, 2000), 0.01)
        self.assertGreater(block_bootstrap_p([value - sum(noise) / 48 for value in noise], 12, 2000), 0.2)
        self.assertIsNone(block_bootstrap_p([0.1, 0.2], 12))

    def test_ci_unchanged_by_refactor(self):
        diffs = [((i * 37) % 11 - 5) / 100 for i in range(30)]
        result = block_bootstrap(diffs, 12, reps=200)
        self.assertEqual(set(result), {"rate", "median"})
        self.assertLessEqual(result["median"][0], result["median"][1])

    def test_holm(self):
        self.assertEqual(holm([0.01, 0.04, 0.03, None]), [0.03, 0.06, 0.06, None])
        self.assertEqual(holm([0.5, 0.9]), [1.0, 1.0])


if __name__ == "__main__":
    unittest.main()
