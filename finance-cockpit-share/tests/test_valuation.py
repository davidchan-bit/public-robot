"""Boundary tests for valuation (Grok P0/P1 + Saber conditions)."""
import json
import math
import unittest
from decimal import Decimal

from valuation import assess, assess_batch

PROV = {"source": "TradingView", "as_of": "2026-12-28",
        "delay": "收市後", "stale": False}
GEN = "2026-12-29T07:00:00+08:00"


def ok(**kw):
    kw.setdefault("provenance", {f: PROV for f in
                                 ("price", "fwd_eps", "ev_ebitda", "ps")})
    kw.setdefault("basis_verified", True)
    kw.setdefault("generated_at", GEN)
    return kw


class TestP0(unittest.TestCase):
    def test_missing_is_not_loss(self):
        r = assess(100, None, None, **ok())
        self.assertFalse(r["screen_trigger"])
        self.assertIn("缺數", r["status"])
        self.assertIn("唔係虧損", r["status"])
        self.assertNotIn("負EBITDA，睇", r["status"])

    def test_zero_eps_missing_ev_not_loss(self):
        r = assess(100, 0, None, **ok())
        self.assertFalse(r["screen_trigger"])
        self.assertIn("唔斷言負EBITDA", r["status"])

    def test_price_non_positive_no_trigger(self):
        for p in (0, -100):
            r = assess(p, 1, 10, **ok())
            self.assertFalse(r["screen_trigger"], p)
            self.assertIsNone(r["price"])
            self.assertIn("數據無效", r["status"])

    def test_non_finite_no_green(self):
        for args in [(100, math.inf, None), (math.nan, 2, 10),
                     (math.inf, 2, 10), (100, 2, math.nan),
                     (100, math.nan, 10)]:
            r = assess(*args, **ok())
            self.assertFalse(r["screen_trigger"], args)
            json.dumps(r)  # must stay JSON-serialisable

    def test_string_none_bool_no_crash(self):
        for args in [(180, "4.5"), (None, 2.0), ("100", 1),
                     (100, True, 10), (100, 2, True), (True, 1, 1)]:
            r = assess(*args, **ok())
            self.assertFalse(r["screen_trigger"], args)
            self.assertTrue(r["errors"], args)

    def test_or_status_names_leg_not_buy(self):
        r = assess(180, 4.5, 28, 9, **ok())  # PE=40, EV=28
        self.assertTrue(r["screen_trigger"])
        self.assertEqual(r["trigger_legs"], ["EV"])
        self.assertIn("EV腳", r["status"])
        self.assertIn("唔係投資建議", r["status"])
        self.assertNotIn("買入", r["status"])
        self.assertTrue(any("PE腳未觸發" in n for n in r["notes"]))

    def test_loss_with_ev_trigger_named(self):
        r = assess(80, -1, 22, **ok())
        self.assertTrue(r["screen_trigger"])
        self.assertEqual(r["trigger_legs"], ["EV"])
        self.assertTrue(any("EPS非正" in n for n in r["notes"]))
        self.assertIsNone(r["target_30x"])


class TestP1(unittest.TestCase):
    def test_unrounded_threshold(self):
        eps = 100 / 29.995  # raw PE 29.995, rounds to 30.0
        r = assess(100, eps, None, **ok())
        self.assertEqual(r["fwd_pe"], 30.0)
        self.assertTrue(r["screen_trigger"])
        self.assertEqual(r["trigger_legs"], ["PE"])

    def test_exactly_30(self):
        r = assess(90, 3, 30, **ok())
        self.assertFalse(r["screen_trigger"])
        self.assertIn("剛好30x門檻", r["status"])
        self.assertNotIn("等待回調", r["status"])

    def test_provenance_fields_present(self):
        r = assess(140, 4.8, 22, 4, **ok())
        self.assertEqual(r["source"], "TradingView")
        self.assertEqual(r["as_of"], "2026-12-28")
        self.assertEqual(r["delay"], "收市後")
        self.assertEqual(r["generated_at"], GEN)
        self.assertTrue(r["version"])
        self.assertTrue(r["verified"])

    def test_missing_provenance_no_green(self):
        r = assess(140, 4.8, 22, 4)  # no provenance/basis/generated
        self.assertFalse(r["screen_trigger"])
        self.assertEqual(r["candidate_legs"], ["PE", "EV"])
        self.assertIn("未核實", r["status"])
        self.assertIsNone(r["target_30x"])

    def test_stale_no_green_no_red(self):
        stale = dict(PROV, stale=True)
        r = assess(140, 4.8, 22, 4, **ok(
            provenance={f: stale for f in
                        ("price", "fwd_eps", "ev_ebitda", "ps")}))
        self.assertFalse(r["screen_trigger"])
        self.assertIn("未核實", r["status"])
        r2 = assess(200, 3.4, 55, **ok(
            provenance={f: stale for f in
                        ("price", "fwd_eps", "ev_ebitda", "ps")}))
        self.assertIn("未核實", r2["status"])  # grey, not red either

    def test_unrounded_drop_and_growth(self):
        r = assess(200, 3.4, 55, **ok())
        self.assertEqual(r["target_30x"], 102.0)
        self.assertEqual(r["drop_pct_to_30x"], 49.0)
        self.assertEqual(r["eps_growth_needed_pct"], 96.1)


class TestSaber(unittest.TestCase):
    def test_target_suppressed_without_basis(self):
        r = assess(200, 3.4, 55, **ok(basis_verified=False))
        self.assertIsNone(r["target_30x"])
        self.assertIsNone(r["drop_pct_to_30x"])
        self.assertIn("抑制目標價", r["target_suppressed_reason"])
        self.assertIn("30 × Forward EPS", r["target_30x_formula"])

    def test_ev_leg_label_only(self):
        r = assess(180, 4.5, 28, **ok())
        self.assertIn("只做篩選標籤", r["ev_note"])
        self.assertIn("唔推目標價", r["ev_note"])

    def test_percentile_needs_sample_days(self):
        r = assess(140, 4.8, 22, **ok(pe_percentile=20))
        self.assertIsNone(r["pe_percentile"])
        r = assess(140, 4.8, 22, **ok(pe_percentile=20,
                                      pe_percentile_sample_days=120))
        self.assertEqual(r["pe_percentile"], 20.0)
        self.assertEqual(r["pe_percentile_sample_days"], 120)

    def test_per_field_provenance(self):
        prov = {f: PROV for f in ("price", "fwd_eps", "ev_ebitda", "ps")}
        prov["ev_ebitda"] = {"source": "Yahoo", "as_of": "2026-12-28",
                             "delay": "延遲", "stale": True}
        r = assess(140, 4.8, 22, 4, **ok(provenance=prov))
        # Row-level grey: any present field stale -> no green at all.
        self.assertFalse(r["screen_trigger"])
        self.assertEqual(r["candidate_legs"], ["PE", "EV"])
        self.assertIn("未核實", r["status"])


class TestBatchAndEdges(unittest.TestCase):
    def test_batch_degrades_per_row(self):
        rows = [{"ticker": "MTSI", "price": 180, "fwd_eps": 4.5,
                 "ev_ebitda": 28},
                {"ticker": "BAD", "price": "x", "fwd_eps": None},
                "not-a-dict",
                {"ticker": "ILMN", "price": 140, "fwd_eps": 4.8,
                 "ev_ebitda": 22}]
        out = assess_batch(rows, **ok())
        self.assertEqual(len(out), 4)
        self.assertTrue(out[0]["screen_trigger"])
        self.assertFalse(out[1]["screen_trigger"])
        self.assertFalse(out[2]["screen_trigger"])
        self.assertTrue(out[3]["screen_trigger"])
        json.dumps(out)

    def test_batch_bad_rows_arg(self):
        self.assertFalse(assess_batch(None)[0]["screen_trigger"])
        self.assertFalse(assess_batch("x")[0]["screen_trigger"])

    def test_demo_cases(self):
        self.assertEqual(assess(180, 4.5, 28, 9, **ok())["trigger_legs"],
                         ["EV"])
        self.assertFalse(assess(200, 3.4, 55, 14, **ok())["screen_trigger"])
        self.assertIn("不適用",
                      assess(80, -0.5, -40, 12, **ok())["status"])
        self.assertEqual(assess(140, 4.8, 22, 4, **ok())["trigger_legs"],
                         ["PE", "EV"])

    def test_decimal_and_tiny_eps(self):
        r = assess(Decimal("90"), Decimal("3"), Decimal("30"), **ok())
        self.assertIn("剛好30x", r["status"])
        r = assess(100, 1e-12, None, **ok())
        self.assertFalse(r["screen_trigger"])
        json.dumps(r)

    def test_ps_invalid(self):
        r = assess(100, 2, 10, -3, **ok())
        self.assertIsNone(r["ps"])
        self.assertIn("ps", r["invalid_fields"])


class TestGrokRound2(unittest.TestCase):
    def _prov(self, **over):
        prov = {f: dict(PROV) for f in
                ("price", "fwd_eps", "ev_ebitda", "ps")}
        for field, entry in over.items():
            prov[field].update(entry)
        return prov

    def test_price_stale_no_ev_green(self):
        r = assess(200, 4, 22, **ok(provenance=self._prov(
            price={"stale": True})))
        self.assertFalse(r["screen_trigger"])
        self.assertTrue(r["verification_reasons"])
        self.assertFalse(r["verified"])

    def test_eps_source_missing_no_ev_green(self):
        r = assess(140, 4.8, 22, **ok(provenance=self._prov(
            fwd_eps={"source": ""})))
        self.assertFalse(r["screen_trigger"])

    def test_verified_false_when_both_legs_missing(self):
        r = assess(100, None, None, source="TV", as_of="2026-12-28",
                   delay="收市後", basis_verified=True, generated_at=GEN)
        self.assertFalse(r["verified"])
        self.assertIn("缺數", r["status"])

    def test_stale_truthy_variants(self):
        for stale in (1, "true"):
            r = assess(140, 4.8, 22, **ok(provenance=self._prov(
                price={"stale": stale})))
            self.assertFalse(r["screen_trigger"], stale)
            self.assertTrue(r["stale"], stale)

    def test_float_threshold_epsilon(self):
        # 0.9/0.03 = 30.000000000000004 in float; mathematically 30.
        r = assess(0.9, 0.03, None, **ok())
        self.assertFalse(r["screen_trigger"])
        self.assertIn("剛好30x", r["status"])
        r = assess(100, 10 / 3, None, **ok())
        self.assertFalse(r["screen_trigger"])

    def test_invalid_price_no_target(self):
        for p in (0, -10, None):
            r = assess(p, 5, None, **ok())
            self.assertIsNone(r["target_30x"], p)

    def test_basis_unverified_no_ev_green(self):
        r = assess(180, 4.5, 28, **ok(basis_verified=False))
        self.assertFalse(r["screen_trigger"])
        self.assertFalse(r["verified"])

    def test_blank_generated_and_old_as_of(self):
        r = assess(140, 4.8, 22, **ok(generated_at=" "))
        self.assertFalse(r["screen_trigger"])
        old = {f: dict(PROV, as_of="1999-01-01") for f in
               ("price", "fwd_eps", "ev_ebitda", "ps")}
        r = assess(140, 4.8, 22, **ok(provenance=old))
        self.assertFalse(r["screen_trigger"])
        self.assertIn("未核實", r["status"])

    def test_batch_error_rows_have_version(self):
        self.assertTrue(assess_batch(None)[0]["version"])
        self.assertTrue(assess_batch(["x"])[0]["version"])


class TestGrokRound3(unittest.TestCase):
    def test_top_stale_overrides_provenance(self):
        prov = {f: dict(PROV) for f in
                ("price", "fwd_eps", "ev_ebitda", "ps")}
        r = assess(140, 4.8, 22, stale=True, provenance=prov,
                   basis_verified=True, generated_at=GEN)
        self.assertFalse(r["screen_trigger"])
        self.assertTrue(r["stale"])
        self.assertFalse(r["verified"])

    def test_verified_status_consistent_single_leg(self):
        r = assess(100, -1, None, source="TV", as_of="2026-12-28",
                   delay="收市後", basis_verified=True, generated_at=GEN)
        self.assertTrue(r["verified"])
        self.assertNotIn("未核實", r["status"])

    def test_date_objects_json_safe(self):
        import datetime as dt
        prov = {f: {"source": "TV", "as_of": dt.date(2026, 12, 28),
                    "delay": "收市後"} for f in
                ("price", "fwd_eps", "ev_ebitda", "ps")}
        r = assess(140, 4.8, 22, provenance=prov, basis_verified=True,
                   generated_at=dt.datetime(2026, 12, 29, 7, 0))
        self.assertTrue(r["screen_trigger"])
        json.dumps(r)

    def test_fake_source_delay_types(self):
        for kw in ({"source": False}, {"delay": 0}, {"source": 123}):
            prov = {f: dict(PROV, **kw) for f in
                    ("price", "fwd_eps", "ev_ebitda", "ps")}
            r = assess(140, 4.8, 22, **ok(provenance=prov))
            self.assertFalse(r["screen_trigger"], kw)


class TestGrokRound4(unittest.TestCase):
    def test_top_as_of_date_json_safe(self):
        import datetime as dt
        r = assess(140, 4.8, 22, source="TV", as_of=dt.date(2026, 12, 28),
                   delay="收市後", basis_verified=True,
                   generated_at=dt.datetime(2026, 12, 29, 7, 0))
        self.assertTrue(r["screen_trigger"])
        self.assertEqual(r["as_of"], "2026-12-28")
        json.dumps(r)

    def test_top_source_int_not_echoed(self):
        prov = {f: dict(PROV) for f in
                ("price", "fwd_eps", "ev_ebitda", "ps")}
        r = assess(140, 4.8, 22, source=123, provenance=prov,
                   basis_verified=True, generated_at=GEN)
        self.assertEqual(r["source"], "TradingView")
        json.dumps(r)


class TestGrokRound5(unittest.TestCase):
    def test_provenance_nan_stripped_json_safe(self):
        prov = {f: dict(PROV, x=float("nan")) for f in
                ("price", "fwd_eps", "ev_ebitda", "ps")}
        r = assess(140, 4.8, 22, provenance=prov, basis_verified=True,
                   generated_at=GEN)
        self.assertTrue(r["screen_trigger"])
        json.dumps(r, allow_nan=False)

    def test_generated_decimal_json_safe(self):
        r = assess(140, 4.8, 22, **ok(generated_at=Decimal("1")))
        self.assertFalse(r["screen_trigger"])
        self.assertIsNone(r["generated_at"])
        json.dumps(r, allow_nan=False)

    def test_junk_date_suffix_rejected(self):
        prov = {f: dict(PROV, as_of="2026-12-28junk") for f in
                ("price", "fwd_eps", "ev_ebitda", "ps")}
        r = assess(140, 4.8, 22, **ok(provenance=prov))
        self.assertFalse(r["screen_trigger"])
        r = assess(140, 4.8, 22, **ok(generated_at="2026-12-29junk"))
        self.assertFalse(r["screen_trigger"])

    def test_missing_field_provenance_not_pollute_top(self):
        prov = {f: dict(PROV) for f in
                ("price", "fwd_eps", "ev_ebitda", "ps")}
        prov["ps"] = dict(PROV, source="Other", stale=True)
        r = assess(140, 4.8, 22, provenance=prov, basis_verified=True,
                   generated_at=GEN)
        self.assertTrue(r["screen_trigger"])
        self.assertEqual(r["source"], "TradingView")
        self.assertFalse(r["stale"])

    def test_nested_provenance_no_raw_int(self):
        r = assess(140, 4.8, 22, source=123, as_of="2026-12-28",
                   delay="收市後", basis_verified=True, generated_at=GEN)
        self.assertFalse(r["screen_trigger"])
        self.assertIsNone(r["provenance"]["price"]["source"])
        json.dumps(r, allow_nan=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
