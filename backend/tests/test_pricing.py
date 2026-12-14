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
    VAGUE_QUERY, analyse_query, delivery_date, inr, match_confidence, price_job, price_offers, price_result,
    recommend, spec_match_confidence, user_bank_key,
)
from app.schemas import (  # noqa: E402
    BenefitType, Job, Offer, ProductSpec, RetailerProgress, RetailerResult, Status, UserCard,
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
                if job.query_ambiguous:  # e.g. the live "Apple iphone" run: nothing may be ranked
                    self.assertIsNone(job.recommendation.best_deal)
                    self.assertTrue(job.recommendation.summary.startswith(VAGUE_QUERY))
                    self.assertTrue(all(p.result.match_confidence is None or p.result.match_confidence <= 0.5
                                        for p in job.retailers))

    def test_latest_live_run_amazon(self):
        """The FIND+EXTRACT run: Amazon full-payment ₹2,000 applies, the ₹3,000 EMI-only ones don't."""
        f = next((x for x in reversed(self.files)
                  if not analyse_query(json.loads(x.read_text(encoding="utf-8"))["query"])[0]
                  and any(p["result"] and len(p["result"]["offers"]) >= 6 and p["retailer"] == "amazon"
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

    def _client_with_fake_store(self):
        """TestClient whose job store never starts TinyFish runs (records the call instead)."""
        from fastapi.testclient import TestClient
        from app import main
        from app.jobs import new_job

        calls = []

        class FakeStore:
            def start(self, query, pincode=None, cards=None, budget=None, spec=None, **kw):
                calls.append(dict(query=query, spec=spec))
                return new_job(query, pincode, cards=cards, budget=budget, spec=spec)

            def get(self, job_id):
                return None

        old = main.store
        main.store = FakeStore()
        self.addCleanup(setattr, main, "store", old)
        return TestClient(main.app), calls

    def test_catalog_endpoint(self):
        client, _ = self._client_with_fake_store()
        res = client.get("/api/catalog")
        self.assertEqual(res.status_code, 200)
        cats = {p["category"] for p in res.json()["products"]}
        self.assertEqual(cats, {"phone", "laptop"})

    def test_check_with_spec_uses_canonical_name(self):
        client, calls = self._client_with_fake_store()
        res = client.post("/api/check", json={"spec": {"category": "phone", "brand": "apple", "model": "iphone 17",
                                                       "storage": "256 gb", "colour": "mist blue"}})
        self.assertEqual(res.status_code, 202, res.text)
        data = res.json()
        self.assertEqual(data["query"], "Apple iPhone 17 256GB Mist Blue")
        self.assertEqual(data["spec"]["model"], "iPhone 17")
        self.assertFalse(data["query_ambiguous"])
        self.assertEqual(calls[0]["spec"].colour, "mist blue")  # store gets the request spec; new_job canonicalises

    def test_check_rejects_bad_spec_and_empty_body(self):
        client, calls = self._client_with_fake_store()
        bad = client.post("/api/check", json={"spec": {"category": "phone", "brand": "Apple", "model": "iPhone 17",
                                                       "storage": "128GB", "colour": "Pink"}})
        self.assertEqual(bad.status_code, 422)
        self.assertIn("128GB is not offered", bad.text)
        self.assertEqual(client.post("/api/check", json={"pincode": "632014"}).status_code, 422)
        self.assertEqual(calls, [])

    def test_vague_free_text_is_flagged_on_the_job(self):
        client, _ = self._client_with_fake_store()
        data = client.post("/api/check", json={"q": "Apple iphone"}).json()
        self.assertTrue(data["query_ambiguous"])
        self.assertEqual(data["missing_fields"], ["model", "storage", "colour"])


# ---- A) Ambiguous queries ------------------------------------------------------------------

def listing(retailer, title, variant, price, agent=0.9, **kw):
    return RetailerResult(retailer=retailer, retrieved_at=NOW, status="ok", listed_price=price, listed_title=title,
                          matched_variant=variant, agent_match_confidence=agent, offers=[offer()], **kw)


def job_of(query, results, spec=None):
    return Job(job_id="j", query=query, spec=spec, created_at=NOW, state="finished",
               retailers=[RetailerProgress(retailer=r.retailer, state="done", result=r) for r in results])


class AmbiguityTests(unittest.TestCase):
    def test_analyse_query(self):
        self.assertEqual(analyse_query("Apple iphone"), (True, ["model", "storage", "colour"]))
        self.assertEqual(analyse_query("Samsung Galaxy S25 Ultra"), (True, ["storage", "colour"]))
        self.assertEqual(analyse_query("Apple iPhone 16 128GB Black"), (False, []))
        self.assertEqual(analyse_query("iphone 17 256gb"), (False, ["colour"]))  # colour alone: not ambiguous
        self.assertEqual(analyse_query("MacBook Air M4 16GB 256GB Midnight"), (False, []))

    def test_apple_iphone_is_never_ranked(self):
        """The real case: 'Apple iphone' matched three different phones and Amazon was called 'Best deal'."""
        job = price_job(job_of("Apple iphone", [
            listing("amazon", "Apple iPhone 16 (128 GB) - Black", "128 GB, Black", 69900, agent=0.85),
            listing("flipkart", "Apple iPhone 17 (Black, 256 GB)", "256 GB, Black", 82900),
            listing("croma", "Apple iPhone 17 Pro 256GB Cosmic Orange", "256 GB, Cosmic Orange", 134900),
        ]))
        self.assertTrue(job.query_ambiguous)
        self.assertEqual(job.missing_fields, ["model", "storage", "colour"])
        for p in job.retailers:
            r = p.result
            self.assertLessEqual(r.match_confidence, 0.5)
            w = [x for x in r.warnings if x.startswith("ambiguous_query")]
            self.assertEqual(len(w), 1)
            self.assertIn("picked Apple iPhone", w[0])
            self.assertIn("didn't specify model, storage and colour", w[0])
            self.assertIsNotNone(r.effective_price)  # still priced, just not ranked
        rec = job.recommendation
        self.assertIsNone(rec.best_deal)
        self.assertIsNone(rec.lowest_listed)
        self.assertTrue(rec.summary.startswith(VAGUE_QUERY))
        for name, pick in (("Amazon", "iPhone 16"), ("Flipkart", "iPhone 17 (Black"), ("Croma", "iPhone 17 Pro")):
            self.assertIn(f"{name} picked Apple {pick}", rec.summary)
        self.assertEqual(len(rec.not_considered), 3)
        # idempotent: re-pricing doesn't duplicate warnings
        again = price_job(job)
        self.assertEqual(sum(w.startswith("ambiguous_query") for w in again.retailers[0].result.warnings), 1)

    def test_different_variants_are_not_ranked(self):
        """Query without colour: Amazon picked Black, Flipkart White -> different variants, no ranking."""
        job = price_job(job_of("Apple iPhone 17 256GB", [
            listing("amazon", "Apple iPhone 17 256 GB: 6.3 inch Display; Black", "256 GB, Black", 82900),
            listing("flipkart", "Apple iPhone 17 (White, 256 GB)", "256 GB, White", 79900),
        ]))
        self.assertFalse(job.query_ambiguous)
        rec = job.recommendation
        self.assertIsNone(rec.best_deal)
        self.assertIn("different variants (colour differ)", rec.summary)
        self.assertTrue(any(t.startswith("Not ranked") for t in rec.trade_offs))

    def test_same_variant_without_colour_in_query_is_ranked(self):
        job = price_job(job_of("Apple iPhone 17 256GB", [
            listing("amazon", "Apple iPhone 17 256 GB; Black", "256 GB, Black", 82900),
            listing("flipkart", "Apple iPhone 17 (Black, 256 GB)", "256 GB, Black", 79900),
        ]))
        self.assertEqual(job.recommendation.best_deal.retailer, "flipkart")

    def test_different_ram_is_not_ranked(self):
        job = price_job(job_of("OnePlus 15 256GB Infinite Black", [
            listing("amazon", "OnePlus 15 | 12GB+256GB | Infinite Black", None, 72999),
            listing("flipkart", "OnePlus 15 (Infinite Black, 256 GB) (16 GB RAM)", None, 76999),
        ]))
        self.assertIsNone(job.recommendation.best_deal)
        self.assertIn("RAM differ", job.recommendation.summary)


# ---- B) Structured spec: field-by-field matching -------------------------------------------

def spec(**kw):
    base = dict(category="phone", brand="Apple", model="iPhone 17", storage="256GB", colour="Mist Blue")
    return ProductSpec(**{**base, **kw})


class SpecMatchTests(unittest.TestCase):
    def conf(self, s, title, variant=None):
        return spec_match_confidence(s, title, variant, None)[0]

    def test_exact(self):
        self.assertEqual(self.conf(spec(), "Apple iPhone 17 (Mist Blue, 256 GB)"), 1.0)
        self.assertGreaterEqual(self.conf(spec(), "Apple iPhone 17 256 GB: 6.3 inch display", "256 GB, Mist Blue"), 0.9)

    def test_model_suffixes_are_different_models(self):
        for t in ("Apple iPhone 17 Pro (Silver, 256 GB)", "Apple iPhone 17 Pro Max (Silver, 256 GB)",
                  "Apple iPhone 17e 256 GB; Soft Pink", "Apple iPhone Air (256 GB) - Sky Blue"):
            self.assertLessEqual(self.conf(spec(), t), 0.2, t)
        pro = spec(model="iPhone 17 Pro", colour="Silver")
        self.assertEqual(self.conf(pro, "Apple iPhone 17 Pro (Silver, 256 GB)"), 1.0)
        self.assertLessEqual(self.conf(pro, "Apple iPhone 17 Pro Max (Silver, 256 GB)"), 0.2)

    def test_wrong_storage_colour_ram(self):
        self.assertLessEqual(self.conf(spec(), "Apple iPhone 17 (Mist Blue, 512 GB)"), 0.3)
        self.assertLessEqual(self.conf(spec(), "Apple iPhone 17 (Black, 256 GB)"), 0.4)
        op = spec(brand="OnePlus", model="OnePlus 15", ram="12GB", colour="Infinite Black")
        self.assertEqual(self.conf(op, "OnePlus 15 | 12GB+256GB | Infinite Black"), 1.0)
        self.assertLessEqual(self.conf(op, "OnePlus 15 (Infinite Black, 256 GB) (16 GB RAM)"), 0.4)
        self.assertLessEqual(self.conf(op, "OnePlus 15R | 12GB+256GB | Charcoal Black"), 0.2)

    def test_multiword_colours(self):
        s = spec(brand="Samsung", model="Galaxy S26 Ultra", ram="12GB", colour="Silver Shadow")
        self.assertEqual(self.conf(s, "Samsung Galaxy S26 Ultra 5G (Silver Shadow, 256 GB) (12 GB RAM)"), 1.0)
        self.assertLessEqual(self.conf(s, "Samsung Galaxy S26 Ultra 5G (Black, 12GB RAM, 256GB Storage)"), 0.4)

    def test_family_word_may_be_missing(self):
        """Flipkart writes 'Samsung S25 Ultra 5G' without 'Galaxy'; S25 vs S25 Ultra still differ."""
        s = spec(brand="Samsung", model="Galaxy S25 Ultra", ram="12GB", colour="Titanium Gray")
        self.assertEqual(self.conf(s, "Samsung S25 Ultra 5G (Titanium Gray, 256 GB) (12 GB RAM)"), 1.0)
        self.assertLessEqual(self.conf(s, "Samsung S25 Ultra 5G (Titanium Silverblue, 256 GB) (12 GB RAM)"), 0.4)

    def test_laptops_processor_and_size(self):
        tuf = spec(category="laptop", brand="ASUS", model="TUF Gaming A15 (Ryzen 7 7445HS, RTX 3050)", ram="16GB",
                   storage="512GB", colour="Graphite Black")
        self.assertEqual(self.conf(tuf, 'ASUS TUF A15, AMD Ryzen 7 7445HS, Gaming Laptop(RTX 3050-4GB/16GB RAM/'
                                        '512GB SSD/FHD/15.6"/144Hz/Graphite Black'), 1.0)
        self.assertLessEqual(self.conf(tuf, "ASUS TUF A15 (2026), AMD Ryzen 7 170,RTX 3050-4GB,16GB RAM,512GB SSD, "
                                            "Graphite Black"), 0.5)
        air = spec(category="laptop", model="MacBook Air 13-inch (M4)", ram="16GB", colour="Midnight")
        ok = ("Apple 2025 MacBook Air (13-inch, Apple M4 chip with 10-core CPU and 8-core GPU, 16GB Unified Memory, "
              "256GB) - Midnight")
        self.assertEqual(self.conf(air, ok), 1.0)
        self.assertLessEqual(self.conf(air, ok.replace("13-inch", "15-inch")), 0.3)
        self.assertLessEqual(self.conf(air, ok.replace("16GB Unified", "24GB Unified")), 0.4)

    def test_gpu_memory_is_not_ram(self):
        victus = spec(category="laptop", brand="HP", model="Victus 15 (Core i5-13420H, RTX 4050)", ram="16GB",
                      storage="512GB", colour="Mica Silver")
        self.assertEqual(self.conf(victus, "HP Victus, 13th Gen Intel Core i5-13420H, RTX 4050-6GB, 16GB DDR4, "
                                           "512GB SSD, FHD IPS, Mica Silver, fa1279TX"), 1.0)

    def test_spec_job_is_unambiguous_and_ranked(self):
        s = spec()
        job = price_job(job_of("Apple iPhone 17 256GB Mist Blue", [
            listing("amazon", "Apple iPhone 17 256 GB; Mist Blue", "256 GB, Mist Blue", 82900),
            listing("flipkart", "Apple iPhone 17 (Mist Blue, 256 GB)", "256 GB, Mist Blue", 79900),
            listing("croma", "Apple iPhone 17 (Black, 256GB)", "256 GB, Black", 78900),
        ], spec=s))
        self.assertFalse(job.query_ambiguous)
        croma = next(p.result for p in job.retailers if p.retailer == "croma")
        self.assertLessEqual(croma.match_confidence, 0.4)
        self.assertEqual(job.recommendation.best_deal.retailer, "flipkart")
        self.assertTrue(any(s.startswith("Croma: match confidence") for s in job.recommendation.not_considered))


class CatalogTests(unittest.TestCase):
    def test_catalog_shape_and_no_prices(self):
        from app.catalog import load_catalog, validate_spec
        products = load_catalog()["products"]
        phones = [p for p in products if p["category"] == "phone"]
        laptops = [p for p in products if p["category"] == "laptop"]
        self.assertTrue(6 <= len(phones) <= 8 and 6 <= len(laptops) <= 8, (len(phones), len(laptops)))
        text = json.dumps(load_catalog(), ensure_ascii=False).lower()
        for banned in ("price", "mrp", "₹", "rs.", "inr"):
            self.assertNotIn(banned, text.replace("prices always come from live retailer pages", "")
                             .replace("no prices", ""))
        for p in products:
            for v in p["variants"]:
                for c in p["colours"]:
                    s = ProductSpec(category=p["category"], brand=p["brand"], model=p["model"], ram=v.get("ram"),
                                    storage=v["storage"], colour=c)
                    self.assertEqual(validate_spec(s), [], s)
            if p["category"] == "laptop":
                self.assertTrue(all(v.get("ram") for v in p["variants"]), p["model"])

    def test_canonical_name_and_search_text(self):
        from app.catalog import canonical_name, canonical_spec, search_text
        s = canonical_spec(ProductSpec(category="laptop", brand="lenovo", model="ideapad slim 3 (ryzen 5 7520u)",
                                       ram="16 gb", storage="512gb", colour="grey"))
        self.assertEqual(canonical_name(s), "Lenovo IdeaPad Slim 3 (Ryzen 5 7520U) 16GB RAM 512GB Grey")
        self.assertEqual(search_text(s), "Lenovo IdeaPad Slim 3 Ryzen 5 7520U 16GB 512GB Grey")
        op = canonical_spec(ProductSpec(category="phone", brand="OnePlus", model="OnePlus 15", ram="12GB",
                                        storage="256GB", colour="Sand Storm"))
        self.assertEqual(canonical_name(op), "OnePlus 15 12GB RAM 256GB Sand Storm")  # brand not repeated


class GoalTests(unittest.TestCase):
    def test_find_goal_lists_exact_fields(self):
        from app.tinyfish_client import RETAILERS, build_extract_goal, build_find_goal
        s = spec(brand="Samsung", model="Galaxy S25 Ultra", ram="12GB", colour="Titanium Gray")
        g = build_find_goal(RETAILERS["croma"], "Samsung Galaxy S25 Ultra 12GB RAM 256GB Titanium Gray", s)
        for line in ("- Brand: Samsung", "- Model: Galaxy S25 Ultra", "- RAM: 12GB", "- Storage: 256GB",
                     "- Colour: Titanium Gray", "is a DIFFERENT model"):
            self.assertIn(line, g)
        self.assertIn('search for: "Samsung Galaxy S25 Ultra 5G 12GB 256GB Titanium Gray"', g)
        e = build_extract_goal(RETAILERS["amazon"], "x", "https://www.amazon.in/dp/X", None, s)
        self.assertIn("make sure exactly this variant is selected", e)
        self.assertIn("- Colour: Titanium Gray", e)
        self.assertNotIn("- Brand:", build_find_goal(RETAILERS["amazon"], Q))  # free text unchanged

    def test_job_passes_spec_to_check(self):
        import asyncio
        from app.jobs import new_job, run_job
        seen = []

        async def fake(retailer, query, pincode, on_started=None, on_status=None, spec=None):
            seen.append((query, spec))
            return RetailerResult(retailer=retailer, retrieved_at=NOW, status="failed", status_reason="fake")

        s = spec()
        job = new_job("", retailers=["amazon"], spec=s)
        asyncio.run(run_job(job, fake, max_concurrent=1))
        self.assertEqual(seen, [("Apple iPhone 17 256GB Mist Blue", job.spec)])


if __name__ == "__main__":
    unittest.main()
