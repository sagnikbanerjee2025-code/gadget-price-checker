"""Pricing engine tests. Run from backend/:  python -m unittest discover -s tests -v"""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.pricing import (  # noqa: E402
    delivery_date, inr, match_confidence, price_job, price_offers, price_result, recommend, user_bank_key,
)
from app.schemas import (  # noqa: E402
    BenefitType, Job, Offer, RetailerProgress, RetailerResult, Status, UserCard,
)

Q = "Apple iPhone 16 128GB Black"
TITLE = "Apple iPhone 16 128 GB: 5G Mobile Phone with Camera Control, A18 Chip; Black"
NOW = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)


def offer(benefit="instant", bank="ICICI Bank", amount="₹2,000", cap=2000, mov=None, emi_only=False,
          card_type=None, raw=None):
    return Offer(provider=bank, benefit_type=benefit, amount_or_pct=amount, cap=cap, min_order_value=mov,
                 is_emi_only=emi_only, card_type=card_type,
                 raw_text=raw or f"Flat {amount} Instant Discount on {bank} Credit Card Non-EMI Txn")


def result(offers, price=75900.0, retailer="amazon", status="ok", title=TITLE, **kw):
    return RetailerResult(retailer=retailer, retrieved_at=NOW, status=status, listed_price=price,
                          listed_title=title, matched_variant="128 GB, Black", offers=offers,
                          agent_match_confidence=0.95, **kw)


CARDS_ICICI = [UserCard(bank="ICICI", type="credit")]


class EmiOnlyTests(unittest.TestCase):
    def test_emi_only_instant_offer_is_excluded(self):
        r = price_result(result([offer(amount="₹3,000", cap=3000, emi_only=True)]), CARDS_ICICI, Q)
        self.assertEqual(r.effective_price, 75900)
        self.assertIsNone(r.applied_offer)
        self.assertIn("EMI-only", r.excluded_offers[0].reason)

    def test_bigger_emi_only_offer_loses_to_full_payment_offer(self):
        # The Step-1 bug: agent used the ₹3,000 EMI-only offer. Must use the ₹2,000 full-payment one.
        offers = [offer(amount="₹3,000", cap=3000, emi_only=True), offer(amount="₹2,000", cap=2000)]
        r = price_result(result(offers), CARDS_ICICI, Q)
        self.assertEqual(r.effective_price, 73900)
        self.assertEqual(r.discount_applied, 2000)
        self.assertFalse(r.applied_offer.is_emi_only)

    def test_no_cost_emi_never_subtracted(self):
        r = price_result(result([offer(benefit="emi", amount="₹3,626", cap=3626,
                                       raw="No Cost EMI: ₹12,650 x 6m, Discount ₹3,626 on ICICI Bank Credit Card")]),
                         CARDS_ICICI, Q)
        self.assertEqual(r.effective_price, 75900)
        self.assertEqual(len(r.emi_offers), 1)


class CapTests(unittest.TestCase):
    def test_percentage_capped(self):
        o = offer(amount="10%", cap=1500, raw="10% Instant Discount on ICICI Bank Credit Card, up to ₹1,500")
        r = price_result(result([o], price=20000), CARDS_ICICI, Q)
        self.assertEqual(r.discount_applied, 1500)          # 10% of 20,000 = 2,000 -> capped 1,500
        self.assertEqual(r.effective_price, 18500)
        self.assertIn("capped at ₹1,500", r.basis)
        self.assertFalse(any(w.startswith("cap_unverified") for w in r.warnings))

    def test_percentage_below_cap(self):
        o = offer(amount="10%", cap=5000, raw="10% Instant Discount on ICICI Bank Credit Card")
        self.assertEqual(price_result(result([o], price=20000), CARDS_ICICI, Q).discount_applied, 2000)

    def test_flat_amount_capped_by_lower_cap(self):
        o = offer(amount="₹5,000", cap=3000)
        self.assertEqual(price_result(result([o]), CARDS_ICICI, Q).discount_applied, 3000)

    def test_null_cap_uses_stated_amount_and_warns(self):
        r = price_result(result([offer(amount="₹2,500", cap=None)]), CARDS_ICICI, Q)
        self.assertEqual(r.discount_applied, 2500)
        self.assertTrue(any(w.startswith("cap_unverified") for w in r.warnings), r.warnings)
        self.assertIn("no cap stated", r.basis.lower())

    def test_null_cap_percentage_warns(self):
        o = offer(amount="5%", cap=None, raw="5% Instant Discount on ICICI Bank Credit Card")
        r = price_result(result([o], price=40000), CARDS_ICICI, Q)
        self.assertEqual(r.discount_applied, 2000)
        self.assertTrue(any(w.startswith("cap_unverified") for w in r.warnings))

    def test_largest_eligible_discount_wins(self):
        offers = [offer(amount="₹1,000", cap=1000), offer(amount="₹2,500", cap=2500), offer(amount="₹2,000", cap=2000)]
        r = price_result(result(offers), CARDS_ICICI, Q)
        self.assertEqual(r.discount_applied, 2500)
        self.assertEqual(sum("smaller" in e.reason for e in r.excluded_offers), 2)


class MinOrderValueTests(unittest.TestCase):
    def test_price_below_mov_is_excluded(self):
        r = price_result(result([offer(mov=80000)], price=75900), CARDS_ICICI, Q)
        self.assertEqual(r.effective_price, 75900)
        self.assertIn("minimum order ₹80,000", r.excluded_offers[0].reason)

    def test_price_equal_to_mov_is_eligible(self):
        r = price_result(result([offer(mov=75900)], price=75900), CARDS_ICICI, Q)
        self.assertEqual(r.effective_price, 73900)
        self.assertIn("Minimum order ₹75,900 is met", r.basis)

    def test_unknown_mov_is_not_a_blocker(self):
        self.assertEqual(price_result(result([offer(mov=None)]), CARDS_ICICI, Q).effective_price, 73900)


class CardTests(unittest.TestCase):
    def test_no_cards_means_potentially_eligible(self):
        r = price_result(result([offer(bank="SBI", amount="₹2,000")]), None, Q)
        self.assertEqual(r.effective_price, 73900)
        self.assertIn("Potentially eligible", r.basis)
        self.assertIn("no cards were provided", r.basis)
        self.assertIn("an SBI", r.basis)

    def test_no_cards_lists_equal_alternatives(self):
        r = price_result(result([offer(bank="ICICI Bank"), offer(bank="SBI")]), None, Q)
        self.assertIn("also offered on: SBI", r.basis)

    def test_wrong_bank_excluded(self):
        r = price_result(result([offer(bank="SBI")]), [UserCard(bank="HDFC", type="credit")], Q)
        self.assertEqual(r.effective_price, 75900)
        self.assertIn("which you did not list", r.excluded_offers[0].reason)

    def test_card_type_must_match(self):
        o = offer(bank="ICICI Bank", card_type="credit")
        r = price_result(result([o]), [UserCard(bank="ICICI", type="debit")], Q)
        self.assertEqual(r.effective_price, 75900)

    def test_card_type_inferred_from_text(self):
        o = offer(bank="HDFC Bank", raw="₹1,500 Instant Discount on HDFC Bank Debit Cards")
        self.assertEqual(price_result(result([o]), [UserCard(bank="hdfc bank", type="debit")], Q).discount_applied, 2000)
        self.assertEqual(price_result(result([o]), [UserCard(bank="HDFC", type="credit")], Q).effective_price, 75900)

    def test_bank_aliases(self):
        self.assertEqual(user_bank_key("State Bank of India"), "sbi")
        self.assertEqual(user_bank_key("Yes"), "yes")
        self.assertEqual(user_bank_key("American Express"), "amex")

    def test_offer_without_named_bank_excluded(self):
        o = offer(bank="select Credit Cards", raw="Upto ₹3,000.00 discount on select Credit Cards")
        r = price_result(result([o]), None, Q)
        self.assertEqual(r.effective_price, 75900)
        self.assertIn("does not name a specific bank", r.excluded_offers[0].reason)


class CashbackAndOtherTests(unittest.TestCase):
    def test_cashback_never_subtracted(self):
        cb = offer(benefit="cashback", bank="Amazon Pay ICICI Bank", amount="₹5,000", cap=5000,
                   raw="Upto ₹5,000 cashback as Amazon Pay Balance with Amazon Pay ICICI Bank Credit Card")
        r = price_result(result([cb]), CARDS_ICICI, Q)
        self.assertEqual(r.effective_price, 75900)
        self.assertEqual(len(r.cashback_offers), 1)
        self.assertIsNone(r.applied_offer)

    def test_cashback_with_exclusion_clause_stays_cashback(self):
        o = Offer(benefit_type="cashback", provider="Amazon Pay ICICI Bank Credit Card", is_emi_only=False,
                  raw_text="Get 5% back with Amazon Pay ICICI Bank credit card for Prime members. 3% back for "
                           "others. Not applicable on EMI orders and Amazon business transactions.")
        self.assertEqual(o.benefit_type, BenefitType.cashback)

    def test_other_offers_never_subtracted(self):
        gst = Offer(benefit_type="instant", amount_or_pct="18%", is_emi_only=False,
                    raw_text="Get GST invoice and save up to 18% on business purchases.")
        exch = Offer(benefit_type="instant", amount_or_pct="₹5,000", provider="HDFC Bank", is_emi_only=False,
                     raw_text="Up to ₹5,000 off on exchange of your old phone")
        std = Offer(benefit_type="emi", provider="AU Bank", is_emi_only=True,
                    raw_text="AU SMALL FINANCE BANK LTD CREDIT CARD Standard EMI starting from ₹3,356/month")
        r = price_result(result([gst, exch, std]), None, Q)
        self.assertEqual(r.effective_price, 75900)
        self.assertEqual(len(r.excluded_offers), 3)
        self.assertTrue(all("not a consumer payment discount" in e.reason for e in r.excluded_offers))


class MatchTests(unittest.TestCase):
    def test_exact_title_matches(self):
        conf, _ = match_confidence(Q, TITLE, "128 GB, Black", 0.97)
        self.assertGreaterEqual(conf, 0.9)

    def test_iphone_16_does_not_match_16_plus(self):
        conf, notes = match_confidence(Q, "Apple iPhone 16 Plus (Black, 128 GB)", None, 0.9)
        self.assertLess(conf, 0.7)
        self.assertIn("plus", " ".join(notes))

    def test_iphone_16_does_not_match_16_pro_or_16e(self):
        self.assertLess(match_confidence(Q, "Apple iPhone 16 Pro (Black Titanium, 128 GB)", None, 0.9)[0], 0.7)
        self.assertLess(match_confidence(Q, "Apple iPhone 16e (Black, 128 GB)", None, 0.9)[0], 0.7)

    def test_wrong_storage_and_colour(self):
        self.assertLess(match_confidence(Q, "Apple iPhone 16 (Black, 256 GB)", None, 0.9)[0], 0.7)
        self.assertLess(match_confidence(Q, "Apple iPhone 16 (White, 128 GB)", None, 0.9)[0], 0.7)

    def test_query_with_suffix_matches_only_that_model(self):
        q = "Apple iPhone 16 Pro 256GB Black Titanium"
        self.assertGreaterEqual(match_confidence(q, "Apple iPhone 16 Pro (Black Titanium, 256 GB)", None, None)[0], 0.9)
        self.assertLess(match_confidence(q, "Apple iPhone 16 Pro Max (Black Titanium, 256 GB)", None, None)[0], 0.7)

    def test_low_match_adds_warning_and_is_not_best_deal(self):
        bad = price_result(result([], title="Apple iPhone 16 Plus (Black, 128 GB)", price=60000, retailer="flipkart"), None, Q)
        good = price_result(result([], retailer="amazon"), None, Q)
        self.assertTrue(any(w.startswith("low_match_confidence: match score") for w in bad.warnings))
        rec = recommend([bad, good])
        self.assertEqual(rec.best_deal.retailer, "amazon")
        self.assertTrue(any(s.startswith("Flipkart: match confidence") for s in rec.not_considered))


class RecommendationTests(unittest.TestCase):
    def test_excludes_failed_blocked_out_of_stock_but_mentions_them(self):
        rs = [price_result(r, None, Q) for r in (
            result([], retailer="amazon", price=75900, delivery_estimate="FREE delivery Wednesday, 16 December"),
            result([], retailer="reliance_digital", price=69900, status="out_of_stock"),
            RetailerResult(retailer="flipkart", retrieved_at=NOW, status="failed", status_reason="not found"),
            RetailerResult(retailer="croma", retrieved_at=NOW, status="blocked", status_reason="captcha"),
        )]
        rec = recommend(rs)
        self.assertEqual(rec.best_deal.retailer, "amazon")
        self.assertEqual(len(rec.not_considered), 3)
        self.assertIn("Not compared", rec.summary)

    def test_best_effective_vs_lowest_listed_and_trade_offs(self):
        a = price_result(result([offer()], retailer="amazon", price=75900, seller="Clicktech",
                                seller_is_retailer=False, delivery_estimate="Delivery 18 December"), None, Q)
        c = price_result(result([], retailer="croma", price=74990, delivery_estimate="Delivered by 15 Dec"), None, Q)
        rec = recommend([a, c], budget=74000)
        self.assertEqual(rec.best_deal.retailer, "amazon")        # 73,900 after discount
        self.assertEqual(rec.lowest_listed.retailer, "croma")     # 74,990 listed
        text = " ".join(rec.trade_offs)
        self.assertIn("Croma has the lowest listed price", text)
        self.assertIn("third-party seller (Clicktech)", text)
        self.assertIn("Amazon delivers 3 days later than Croma", text)
        self.assertIn("Croma (₹74,990) is over your ₹74,000 budget by ₹990", text)
        self.assertIn("needs an ICICI Bank", text)

    def test_nothing_usable(self):
        rec = recommend([RetailerResult(retailer="flipkart", retrieved_at=NOW, status="failed")])
        self.assertIsNone(rec.best_deal)


class HelperTests(unittest.TestCase):
    def test_inr_indian_grouping(self):
        self.assertEqual(inr(125000), "₹1,25,000")
        self.assertEqual(inr(75900), "₹75,900")
        self.assertEqual(inr(999), "₹999")

    def test_delivery_dates(self):
        today = date(2026, 12, 14)
        self.assertEqual(delivery_date("FREE delivery Wednesday, 16 December. Or fastest delivery Tomorrow", today),
                         date(2026, 12, 16))
        self.assertEqual(delivery_date("Get it by Tomorrow", today), date(2026, 12, 15))
        self.assertEqual(delivery_date("Delivery by Jan 3", today), date(2027, 1, 3))
        self.assertIsNone(delivery_date("Currently unavailable", today))

    def test_pricing_is_idempotent(self):
        r1 = price_result(result([offer(cap=None)]), None, Q)
        r2 = price_result(r1, None, Q)
        self.assertEqual(r1.model_dump(), r2.model_dump())


class SavedRunTests(unittest.TestCase):
    """Invariants on every saved live run in backend/runs/."""

    def setUp(self):
        self.files = sorted((BACKEND / "runs").glob("*.json"))
        if not self.files:
            self.skipTest("no saved runs")

    def test_invariants(self):
        for f in self.files:
            for cards in (None, CARDS_ICICI, [UserCard(bank="SBI", type="credit")]):
                job = Job.model_validate_json(f.read_text(encoding="utf-8"))
                job.cards = cards
                price_job(job)
                for p in job.retailers:
                    r = p.result
                    with self.subTest(file=f.name, retailer=r.retailer, cards=bool(cards)):
                        if r.listed_price is None:
                            self.assertIsNone(r.effective_price)
                            continue
                        self.assertLessEqual(r.effective_price, r.listed_price)
                        self.assertTrue(r.basis)
                        if r.applied_offer is not None:
                            self.assertEqual(r.applied_offer.benefit_type, BenefitType.instant)
                            self.assertFalse(r.applied_offer.is_emi_only)
                            self.assertEqual(r.effective_price, r.listed_price - r.discount_applied)
                        # every offer lands in exactly one bucket
                        n = len(r.cashback_offers) + len(r.emi_offers) + len(r.excluded_offers) \
                            + (1 if r.applied_offer else 0)
                        self.assertEqual(n, len(r.offers))
                self.assertIsNotNone(job.recommendation)

    def test_latest_live_run_amazon(self):
        """The FIND+EXTRACT run: Amazon full-payment ₹2,000 applies, the ₹3,000 EMI-only ones don't."""
        f = next((x for x in reversed(self.files)
                  if any(p["result"] and len(p["result"]["offers"]) >= 6 and p["retailer"] == "amazon"
                         for p in json.loads(x.read_text(encoding="utf-8"))["retailers"])), None)
        if f is None:
            self.skipTest("no saved run with full Amazon offers")
        job = price_job(Job.model_validate_json(f.read_text(encoding="utf-8")))
        amazon = next(p.result for p in job.retailers if p.retailer == "amazon")
        self.assertEqual(amazon.effective_price, amazon.listed_price - 2000)
        self.assertEqual(job.recommendation.best_deal.retailer, "amazon")


class ApiTests(unittest.TestCase):
    def test_runs_latest_and_check_request(self):
        from fastapi.testclient import TestClient
        from app import main
        from app.schemas import CheckRequest
        tmp = Path(tempfile.mkdtemp())
        try:
            job = Job(job_id="abc", query=Q, created_at=NOW, retailers=[
                RetailerProgress(retailer="amazon", result=result([offer()]))])
            (tmp / "all_1.json").write_text(job.model_dump_json(), encoding="utf-8")
            old, main._RUNS_DIR = main._RUNS_DIR, tmp
            try:
                body = TestClient(main.app).get("/api/runs/latest")
            finally:
                main._RUNS_DIR = old
            self.assertEqual(body.status_code, 200)
            data = body.json()
            self.assertEqual(data["saved_file"], "all_1.json")
            self.assertIn("saved_at", data)
            self.assertEqual(data["retailers"][0]["result"]["effective_price"], 73900)
            self.assertEqual(data["recommendation"]["best_deal"]["retailer"], "amazon")
            self.assertEqual(body.headers["X-Saved-File"], "all_1.json")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        req = CheckRequest(q=Q, cards=[{"bank": "HDFC", "type": "credit"}], budget=70000)
        self.assertEqual(req.cards[0].type.value, "credit")
        with self.assertRaises(Exception):
            CheckRequest(q=Q, cards=[{"bank": "HDFC", "type": "amex"}])


if __name__ == "__main__":
    unittest.main()
