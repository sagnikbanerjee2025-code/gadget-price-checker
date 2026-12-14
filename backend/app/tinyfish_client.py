"""Thin async client for the TinyFish Web Agent REST API, plus one check per retailer.

Flow (docs.tinyfish.ai/tinyagent/api/agent):
  POST /v1/automation/run-async  -> {"run_id": ...}
  GET  /v1/runs/{run_id}          -> poll until COMPLETED / FAILED / CANCELLED
  POST /v1/runs/{run_id}/cancel   -> if we give up waiting

Each retailer check is TWO runs, one after the other:
  FIND    - search the site and identify the exact listing (+ up to 3 candidates)
  EXTRACT - start on that product URL; read price, seller, stock, delivery, offers
If FIND's best candidate is below MIN_FIND_CONFIDENCE, EXTRACT is skipped.

We use raw HTTP (httpx) instead of the `tinyfish` SDK because the SDK needs
Python 3.11+, and the REST calls are small.
"""
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx
from pydantic import ValidationError

from .catalog import search_text
from .config import Settings, get_settings
from .schemas import (
    EXTRACT_OUTPUT_SCHEMA, FIND_OUTPUT_SCHEMA, Candidate, ProductSpec, RetailerResult, RunInfo, Status,
)

log = logging.getLogger(__name__)

TERMINAL = {"COMPLETED", "FAILED", "CANCELLED"}
MIN_FIND_CONFIDENCE = 0.7   # below this, skip EXTRACT and report "failed" with candidates
SUSPECT_MIN_STEPS = 8       # a "failed" run with fewer steps probably gave up too early

StatusCallback = Callable[[dict], None]
StartedCallback = Callable[[str, str], None]   # (run_id, phase)

NO_STEP_LIMIT = "There is no step limit. Do not stop early. Completeness matters more than speed."


# ---- Retailer definitions -----------------------------------------------------

@dataclass(frozen=True)
class Retailer:
    key: str                 # our id: "amazon", "flipkart", ...
    name: str                # shown to the agent
    domain: str              # product URLs must be on this domain
    search_url: Optional[str]  # format string with {q}; None = start on home_url and use the search box
    home_url: str
    seller_hint: str         # how to tell if the seller is the retailer itself / retailer-fulfilled
    pincode_hint: str        # where the delivery pincode box is
    offers_hint: str         # where the offers are and how to expand them

    def start_url(self, query: str) -> str:
        return self.search_url.format(q=quote(query)) if self.search_url else self.home_url

    def owns(self, url: Optional[str]) -> bool:
        if not url:
            return False
        host = (urlparse(url).hostname or "").lower()
        return host == self.domain or host.endswith("." + self.domain)


RETAILERS: Dict[str, Retailer] = {
    "amazon": Retailer(
        key="amazon",
        name="Amazon India (amazon.in)",
        domain="amazon.in",
        search_url="https://www.amazon.in/s?k={q}",
        home_url="https://www.amazon.in/",
        seller_hint=(
            'Read "Ships from" and "Sold by" in the buy box. seller = the "Sold by" name. '
            'seller_is_retailer = true if Sold by Amazon, or Ships from Amazon / "Fulfilled" by Amazon; '
            "false if both selling and shipping are by a third party; null if not shown."
        ),
        pincode_hint=(
            'Click "Deliver to" / the location link near the price or at the top, then type the pincode in the '
            '"or enter an Indian pincode" box and click Apply. Do NOT click "Sign in to see your addresses".'
        ),
        offers_hint=(
            'The "Offers" cards below the price: "Bank Offer", "Cashback", "No Cost EMI", "Partner Offers". Each card '
            'has an "N offers" / "See all" link that opens a side panel: open EVERY card\'s panel, scroll each panel '
            "to the end, and record every offer in it. The card itself only shows a summary such as \"Upto ₹3,000 "
            'discount on select Credit Cards" - that summary is NOT an offer; the individual offers are in the panel.'
        ),
    ),
    "flipkart": Retailer(
        key="flipkart",
        name="Flipkart (flipkart.com)",
        domain="flipkart.com",
        search_url="https://www.flipkart.com/search?q={q}",
        home_url="https://www.flipkart.com/",
        seller_hint=(
            'The "Seller" section shows the seller name (e.g. "RetailNet", "Vision Star"). '
            'seller_is_retailer = true only if the listing shows the "Flipkart Assured" / "F-Assured" badge or says it '
            "is sold or fulfilled by Flipkart; false if the seller is a third party without that badge; null if unclear."
        ),
        pincode_hint=(
            'In the "Delivery" section of the product page, type the pincode in the "Enter Delivery Pincode" box and '
            'click "Check". If a login popup appears, close it with the X; never log in.'
        ),
        offers_hint=(
            'The "Available offers" list. Flipkart shows only 2-4 offers at first: click "View N more offers" (and any '
            '"+N offers" / "View more") until every offer is visible, and click each offer\'s "T&C" to read its full '
            "terms (cap, minimum order, EMI-only, card type, validity). Also check the EMI / \"No Cost EMI\" section."
        ),
    ),
    "croma": Retailer(
        key="croma",
        name="Croma (croma.com)",
        domain="croma.com",
        search_url=None,  # croma search URLs don't decode reliably; use the search box
        home_url="https://www.croma.com/",
        seller_hint=(
            'Croma usually sells its own stock. seller = the seller name if a "Sold by" line is shown, else "Croma". '
            "seller_is_retailer = true if sold by Croma (or no other seller shown); false if a third-party seller "
            "is named."
        ),
        pincode_hint=(
            'Use the "Add Pincode" / "Enter Pincode" / "Check delivery" box on the product page (or the pincode '
            "prompt in the header). Type the pincode and apply it."
        ),
        offers_hint=(
            'Croma shows offers in more than one place: the "Offers" / "Bank Offers" / "Available Offers" block near the '
            'price, offer banners or chips under the price, and the EMI / "No Cost EMI" option. Scroll the whole product '
            'page, and click "View all", "View more", "+N more", "Offers" tabs and each offer\'s "T&C" / "Know more" so '
            "every offer's full terms are visible."
        ),
    ),
    "reliance_digital": Retailer(
        key="reliance_digital",
        name="Reliance Digital (reliancedigital.in)",
        domain="reliancedigital.in",
        search_url="https://www.reliancedigital.in/products?q={q}",
        home_url="https://www.reliancedigital.in/",
        seller_hint=(
            "Reliance Digital usually sells its own stock. seller = the seller name if a \"Sold by\" line is shown, "
            'else "Reliance Digital". seller_is_retailer = true if sold by Reliance Digital / Reliance Retail (or no '
            "other seller shown); false if a third-party seller is named."
        ),
        pincode_hint=(
            'Use the "Enter pincode" / "Check" delivery box on the product page. Type the pincode and click Check.'
        ),
        offers_hint=(
            'The "Offers" / "Bank Offers" section on the product page. Click "View all offers", "View more", "+N '
            'offers" and each offer\'s "T&C" / "Know more" so every offer\'s full terms are visible.'
        ),
    ),
}


def alternative_queries(query: str) -> List[str]:
    """Two rewordings for the FIND run, e.g. 'iphone 16 128gb black', 'apple iphone 16 black 128 gb'."""
    q = " ".join(query.split())
    toks = q.split()
    alts = []
    # 1) drop the brand word (when there's enough left to be specific), lowercase
    alts.append((" ".join(toks[1:]) if len(toks) > 3 else q).lower())
    # 2) move storage to the end and space it out: "Apple iPhone 16 Black 128 GB"
    m = re.search(r"\b(\d+)\s*(GB|TB)\b", q, re.IGNORECASE)
    if m:
        rest = " ".join((q[: m.start()] + q[m.end():]).split())
        alts.append(f"{rest} {m.group(1)} {m.group(2).upper()}".lower())
    else:
        alts.append(q.lower() + " smartphone")
    out = []
    for a in alts:
        if a and a != q.lower() and a not in out:
            out.append(a)
    return out


# ---- Goals ----------------------------------------------------------------------

_SAFETY = """SAFETY RULES (always apply):
- Do NOT log in, sign in, create an account, add to cart, click Buy Now, or start any checkout.
- Do NOT enter a phone number, email, address or any personal data.
{pincode_rule}
- If you see a CAPTCHA, "enter the characters you see", robot check, "access denied", or any bot/human-verification
  page: STOP immediately. Do not try to solve or bypass it. Return status "blocked" and describe it in status_reason.
- Dismiss harmless popups (login prompts, location, cookie, app banners) only by closing them with their X / close."""


def spec_target(spec: ProductSpec) -> str:
    """The exact fields of a catalog product, as a block for the agent goals."""
    lines = [
        f"- Category: {spec.category.value}",
        f"- Brand: {spec.brand}",
        f"- Model: {spec.model} (exactly this model: a listing with an extra suffix such as Plus, Pro, Max, Ultra, "
        "mini, e, FE, Lite or Air, or another generation, is a DIFFERENT model"
        + ("; the processor/chip in brackets must match too" if "(" in spec.model else "") + ")",
    ]
    if spec.ram:
        lines.append(f"- RAM: {spec.ram}")
    lines += [f"- Storage: {spec.storage}", f"- Colour: {spec.colour}"]
    return "\n".join(lines)


def build_find_goal(retailer: Retailer, query: str, spec: Optional[ProductSpec] = None) -> str:
    search = search_text(spec) if spec else query
    alts = alternative_queries(search)
    alt_text = ", ".join(f'"{a}"' for a in alts)
    start = (
        "You start on the search results page for the target."
        if retailer.search_url
        else f'Use the {retailer.name} search box to search for: "{search}"'
    )
    target = (f'Target product: "{query}". Every one of these fields must match:\n{spec_target(spec)}'
              if spec else f'Target product: "{query}"')
    safety = _SAFETY.format(pincode_rule="- Do not enter any pincode or address in this task.")
    return f"""You are FINDING one exact product on {retailer.name} for a price-comparison tool.
Your only job is to identify the exact product listing and return its URL. Do not extract prices or offers.
{target}

{NO_STEP_LIMIT}

{safety}

WHAT COUNTS AS EXACT: same brand, same model (including generation and any suffix such as Plus, Pro, Max, Ultra,
mini, e, FE, Lite), same storage (and RAM if the target states it), same colour. Reject: accessories (cases, covers,
screen guards, chargers, cables, skins), "Renewed"/"Refurbished"/used/open-box units, bundles with other products,
and other models, generations, storage sizes or colours. Note: some sites list one product page per model where
colour and storage are chosen with a variant selector; such a page counts if the target variant can be selected.

STEPS:
1. {start} If the page is not a results page, use the site's search box.
2. Look through the results (scroll down at least two screens). Ignore sponsored/ad results that do not match.
3. If the exact product is not clearly visible, you MUST try at least 2 alternative searches, for example
   {alt_text}, and scroll those results too.
4. Open the top 2-3 plausible listings (from any of the searches) and check the product page title and the selected
   variant. If the page is the right model but a different colour/storage is selected, select the target variant
   with the variant selector and use the resulting URL.
5. Never conclude the product is unavailable from the first search alone. Only return "not_found" after steps 2-4.

RETURN:
- product_url: full URL of the best EXACT match on {retailer.domain}, with the target variant selected; null if none.
- candidates: up to 3 listings you considered, best first, each with title (as shown), url (full product page URL
  on {retailer.domain}), match_confidence (0 to 1: 0.9+ exact brand/model/storage/colour; 0.5-0.8 right model but
  storage/colour not confirmed; below 0.5 a different product) and note (why it does or does not match).
- queries_tried: every search query you used.
- status: "found" (exact match found), "not_found" (searched as above, no exact match), "blocked" (captcha/bot
  check), or "failed" (site error). Explain in status_reason.

Return JSON only, matching the output schema."""


def build_extract_goal(retailer: Retailer, query: str, product_url: str, pincode: Optional[str] = None,
                       spec: Optional[ProductSpec] = None) -> str:
    target = (f'Target product: "{query}". If the page offers a variant selector, make sure exactly this variant '
              f"is selected:\n{spec_target(spec)}" if spec else f'Target product: "{query}"')
    if pincode:
        pincode_rule = (
            f"- Delivery pincode: {pincode}. Enter it ONLY in the product page's delivery/pincode box. "
            f"{retailer.pincode_hint} If entering it needs a login, skip it and say so in status_reason."
        )
        pincode_step = f"   - delivery_estimate: the delivery date/text shown for pincode {pincode}"
    else:
        pincode_rule = "- No pincode was given: do not enter any pincode or address."
        pincode_step = "   - delivery_estimate: delivery date/text shown for whatever default location the page shows"
    safety = _SAFETY.format(pincode_rule=pincode_rule)

    return f"""You are reading ONE product page on {retailer.name} for a price-comparison tool.
You start on the product page: {product_url}
{target}

{NO_STEP_LIMIT}

{safety}

MISSING VALUES: if any value is not shown or you are not sure of it, return null. NEVER use 0 for an unknown
number (price, MRP, cap, minimum order value, discount). 0 is not a valid amount.

STEPS:
1. Check the page is the target product. If a different storage/colour is selected, select the target variant with
   the variant selector. If the page is a different product entirely, return status "failed" and explain.
2. Extract from the product page, exactly as shown (do not guess or estimate):
   - listed_title: full product title
   - matched_variant: the variant actually selected (e.g. "128 GB, Black")
   - listed_price: current selling price in INR as a number (no currency symbol or commas)
   - mrp: the STRUCK-THROUGH original price (labelled "M.R.P." or shown crossed out next to the selling price), as a
     number. If no struck-through MRP is shown, return null. NEVER copy the selling price into mrp.
   - discount_pct: the percentage discount shown next to the price, as a number (null if none is shown)
   - seller and seller_is_retailer: {retailer.seller_hint}
   - availability: stock text, e.g. "In stock", "Only 3 left", "Currently unavailable", "Sold out"
{pincode_step}
   - product_url: the product page URL (after selecting the variant)
3. OFFERS - this is the most important part; be thorough.
   {retailer.offers_hint}
   Expand EVERY offers section: Bank Offer, Cashback, No Cost EMI, Partner Offers, and every "+N more",
   "View more offers", "View N more offers", "See all", "View all", "Show more", "T&C", "Know more" and "Details"
   link. Close each popup after reading it. Do not follow links that leave the retailer's site.
   List EACH offer SEPARATELY with its specific bank, card type and amount (e.g. one entry for "₹2,000 instant
   discount on ICICI Bank Credit Card Non-EMI", another for "₹3,000 on ICICI Bank Credit Card EMI"). Do NOT return a
   vague summary such as "Up to ₹3,000 off on select cards" - open it and record the individual bank offers inside.
   Only if the site itself shows no breakdown, record the summary as shown and say so in offers_note.
   For each offer:
   - provider (bank/card/wallet name), instrument (e.g. "Credit Card", "Debit Card", "Credit Card EMI"),
   - card_network (e.g. "Visa", "Mastercard", "RuPay") ONLY if the offer states it, else null,
   - card_type (e.g. "credit", "debit", "prepaid") ONLY if the offer states it, else null,
   - is_emi_only: true if the offer applies only to EMI transactions (e.g. "EMI Txn", "on EMI"),
     false if it applies to full-payment / Non-EMI transactions,
   - membership_condition (e.g. "Prime members only", "Flipkart Plus") ONLY if the offer states one, else null,
   - benefit_type: one of instant, cashback, emi, other.
     instant = discount taken off the price at payment; cashback = money back later;
     emi = ONLY No Cost EMI (interest-free EMI, or EMI interest savings/discount).
     Use "other" for: Standard EMI / regular EMI / interest-bearing EMI plans (e.g. "Standard EMI starting from
     ₹3,356/month") - record these as ONE combined "other" entry, not one per bank; business / GST invoice offers;
     exchange / trade-in offers; AppleCare, protection plans, extended warranty, insurance and other add-ons.
   - amount_or_pct exactly as shown (e.g. "₹4,000" or "10%"),
   - cap (max discount in INR) and min_order_value (INR) as numbers ONLY if stated, else null (never 0),
   - validity (dates/conditions if stated), terms_url (link to terms if present),
   - raw_text: the full offer text EXACTLY as displayed, copied verbatim with all conditions. Do not paraphrase,
     summarise, reformat or translate it.
   Do not invent offers.
   offers_note (ALWAYS fill this in): list the offer sections you opened. If you found ZERO offers, explain why
   (e.g. "no offers section on the page", "offers panel did not open", "only standard EMI shown"). If some sections
   could not be opened, say which.
4. Do NOT calculate any effective or final price. Only extract what the page shows.

STATUS:
- "ok": product page read and price extracted.
- "out_of_stock": product is unavailable / out of stock (still fill the fields you can see).
- "blocked": captcha or bot check stopped you.
- "failed": anything else (wrong product, page error). Explain in status_reason.

Return JSON only, matching the output schema."""


# ---- HTTP client ------------------------------------------------------------------

class TinyFishError(RuntimeError):
    pass


class TinyFishClient:
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._http = httpx.AsyncClient(
            base_url=self.settings.tinyfish_base_url,
            headers={"X-API-Key": self.settings.tinyfish_api_key},
            timeout=httpx.Timeout(60.0),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def start_run(self, url: str, goal: str, output_schema: dict) -> str:
        body = {
            "url": url,
            "goal": goal,
            "output_schema": output_schema,
            "browser_profile": self.settings.browser_profile,
            "proxy_config": {
                "enabled": True,
                "type": "tinyfish",
                "country_code": self.settings.proxy_country,
            },
            "agent_config": {"max_duration_seconds": self.settings.max_duration_seconds},
        }
        resp = await self._http.post("/v1/automation/run-async", json=body)
        if resp.status_code >= 400:
            raise TinyFishError(f"run-async HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        if data.get("error") or not data.get("run_id"):
            raise TinyFishError(f"run-async error: {data.get('error')}")
        return data["run_id"]

    async def get_run(self, run_id: str) -> dict:
        resp = await self._http.get(
            f"/v1/runs/{run_id}", params={"screenshots": "none", "html": "none"}
        )
        resp.raise_for_status()
        return resp.json()

    async def cancel_run(self, run_id: str) -> None:
        try:
            await self._http.post(f"/v1/runs/{run_id}/cancel")
        except httpx.HTTPError as e:  # best effort
            log.warning("cancel %s failed: %s", run_id, e)

    async def wait_for_run(self, run_id: str, on_status: Optional[StatusCallback] = None) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.poll_timeout_seconds
        transient_errors = 0
        while True:
            try:
                run = await self.get_run(run_id)
                transient_errors = 0
            except httpx.HTTPError as e:
                # One flaky poll must not lose a 5-minute run.
                transient_errors += 1
                if transient_errors > 5:
                    raise
                log.warning("poll %s failed (%s), retrying", run_id, e)
                await asyncio.sleep(self.settings.poll_interval_seconds)
                continue
            if on_status:
                on_status(run)
            if run.get("status") in TERMINAL:
                return run
            if loop.time() > deadline:
                await self.cancel_run(run_id)
                raise TimeoutError(f"run {run_id} still {run.get('status')} after polling timeout")
            await asyncio.sleep(self.settings.poll_interval_seconds)

    async def run(self, url: str, goal: str, schema: dict, phase: str,
                  on_started: Optional[StartedCallback] = None,
                  on_status: Optional[StatusCallback] = None) -> Tuple[dict, RunInfo]:
        """Start a run, wait for it, and return (run, RunInfo)."""
        t0 = _now()
        run_id = await self.start_run(url, goal, schema)
        log.info("%s run started: %s", phase, run_id)
        if on_started:
            on_started(run_id, phase)
        run = await self.wait_for_run(run_id, on_status)
        info = RunInfo(
            phase=phase, run_id=run_id, status=run.get("status"),
            num_of_steps=run.get("num_of_steps"),
            duration_seconds=round((_now() - t0).total_seconds(), 1),
        )
        return run, info


# ---- Result mapping -------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _failure_from_run(run: dict) -> Tuple[Status, str]:
    """Status + reason for a run that did not end COMPLETED."""
    err = run.get("error") or {}
    msg = err.get("message") or f"run ended {run.get('status')}"
    blocked = "BLOCK" in str(err.get("code", "")).upper() or (
        (err.get("profile_hint") or {}).get("reason") == "bot_challenge"
    )
    return (Status.blocked if blocked else Status.failed), f"{err.get('category', 'UNKNOWN')}: {msg}"


def _to_result(retailer: str, run: dict, pincode: Optional[str] = None) -> RetailerResult:
    """Map a terminal EXTRACT run onto our RetailerResult."""
    run_id = run.get("run_id")
    base = {"retailer": retailer, "retrieved_at": _now(), "run_id": run_id, "pincode": pincode}
    if run.get("status") != "COMPLETED":
        status, reason = _failure_from_run(run)
        return RetailerResult(**base, status=status, status_reason=reason)

    result: Any = run.get("result")
    if not isinstance(result, dict):
        return RetailerResult(
            **base, status=Status.failed,
            status_reason=f"agent returned non-object result: {str(result)[:300]}",
        )
    # A completed run can still carry a bot-challenge hint at the top level.
    if (run.get("profile_hint") or {}).get("reason") == "bot_challenge" and result.get("status") == "ok":
        result["status"] = "blocked"

    # The agent only extracts: drop anything our code computes or sets.
    ours = ("effective_price", "basis", "warnings", "retailer", "retrieved_at", "run_id", "runs",
            "candidates", "match_confidence", "agent_match_confidence")
    result = {k: v for k, v in result.items() if k not in ours}
    try:
        return RetailerResult.model_validate({**result, **base})
    except ValidationError as e:
        return RetailerResult(
            **base, status=Status.failed,
            status_reason=f"result failed validation: {e.errors()[:3]}",
        )


def _parse_find(retailer: Retailer, run: dict) -> Tuple[str, str, Optional[str], List[Candidate]]:
    """-> (find_status, reason, product_url, candidates). Candidates are best-first; off-domain URLs are dropped."""
    result = run.get("result") if isinstance(run.get("result"), dict) else {}
    status = str(result.get("status") or "failed").lower()
    reason = result.get("status_reason") or ""
    cands: List[Candidate] = []
    for c in result.get("candidates") or []:
        try:
            cand = Candidate.model_validate(c)
        except ValidationError:
            continue
        if retailer.owns(cand.url):
            cands.append(cand)
    cands.sort(key=lambda c: c.match_confidence or 0, reverse=True)
    url = result.get("product_url")
    return status, reason, (url if retailer.owns(url) else None), cands[:3]


def _describe(cands: List[Candidate]) -> str:
    if not cands:
        return "no candidates"
    return "; ".join(
        f"{i}) {c.title or '?'} [{(c.match_confidence or 0):.2f}] {c.url}" for i, c in enumerate(cands, 1)
    )


def _flag_suspect(result: RetailerResult) -> RetailerResult:
    """A 'failed' result whose deciding run took very few steps probably gave up too early."""
    if result.status == Status.failed and result.runs:
        last = result.runs[-1]
        if last.num_of_steps is not None and last.num_of_steps < SUSPECT_MIN_STEPS:
            result._warn(
                f"suspect_failure: {last.phase} run ended '{result.status.value}' after only "
                f"{last.num_of_steps} steps (< {SUSPECT_MIN_STEPS}); it may have given up too early"
            )
    return result


# ---- Per-retailer checks ---------------------------------------------------------

async def check_retailer(
    retailer_key: str,
    query: str,
    pincode: Optional[str] = None,
    client: Optional[TinyFishClient] = None,
    on_started: Optional[StartedCallback] = None,
    on_status: Optional[StatusCallback] = None,
    spec: Optional[ProductSpec] = None,
) -> RetailerResult:
    """FIND then EXTRACT on one retailer. Never raises: errors become status 'failed'.

    spec: exact catalog product; the goals then list every field and the search uses its search text."""
    retailer = RETAILERS[retailer_key]
    own = client is None
    started = _now()
    runs: List[RunInfo] = []
    cands: List[Candidate] = []

    def finish(result: RetailerResult) -> RetailerResult:
        result.runs = runs
        if cands and not result.candidates:
            result.candidates = cands
        result.duration_seconds = round((_now() - started).total_seconds(), 1)
        return _flag_suspect(result)

    def fail(status: Status, reason: str, **extra) -> RetailerResult:
        return finish(RetailerResult(
            retailer=retailer_key, retrieved_at=_now(), pincode=pincode,
            status=status, status_reason=reason,
            run_id=runs[-1].run_id if runs else None, **extra,
        ))

    try:
        client = client or TinyFishClient()

        # ---- FIND ----
        run, info = await client.run(
            retailer.start_url(search_text(spec) if spec else query), build_find_goal(retailer, query, spec),
            FIND_OUTPUT_SCHEMA,
            "find", on_started, on_status,
        )
        runs.append(info)
        if run.get("status") != "COMPLETED":
            status, reason = _failure_from_run(run)
            return fail(status, f"FIND: {reason}")
        find_status, find_reason, product_url, cands = _parse_find(retailer, run)
        if find_status == "blocked":
            return fail(Status.blocked, f"FIND: {find_reason}")

        best = cands[0] if cands else None
        best_conf = (best.match_confidence or 0) if best else 0
        extract_url = product_url or (best.url if best else None)
        if find_status != "found" or extract_url is None or best_conf < MIN_FIND_CONFIDENCE:
            result = fail(
                Status.failed,
                f"FIND {find_status}: best match confidence {best_conf:.2f} "
                f"(< {MIN_FIND_CONFIDENCE} needed). {find_reason} Candidates: {_describe(cands)}",
                agent_match_confidence=best_conf if best else None,
            )
            if cands:
                result._warn(f"low_match_confidence: best candidate {best_conf:.2f} < {MIN_FIND_CONFIDENCE}; "
                             "EXTRACT skipped")
            return result

        # ---- EXTRACT ----
        run, info = await client.run(
            extract_url, build_extract_goal(retailer, query, extract_url, pincode, spec), EXTRACT_OUTPUT_SCHEMA,
            "extract", on_started, on_status,
        )
        runs.append(info)
        result = _to_result(retailer_key, run, pincode)
        if result.status_reason and run.get("status") != "COMPLETED":
            result.status_reason = f"EXTRACT: {result.status_reason}"
        result.agent_match_confidence = best_conf
        result.product_url = result.product_url if retailer.owns(result.product_url) else extract_url
        return finish(result)
    except Exception as e:  # noqa: BLE001 - one retailer must never take down the others
        log.exception("%s check failed", retailer_key)
        return fail(Status.failed, f"{type(e).__name__}: {e}")
    finally:
        if own and client is not None:
            await client.aclose()


async def check_amazon(query: str, pincode: Optional[str] = None, **kw) -> RetailerResult:
    return await check_retailer("amazon", query, pincode, **kw)


async def check_flipkart(query: str, pincode: Optional[str] = None, **kw) -> RetailerResult:
    return await check_retailer("flipkart", query, pincode, **kw)


async def check_croma(query: str, pincode: Optional[str] = None, **kw) -> RetailerResult:
    return await check_retailer("croma", query, pincode, **kw)


async def check_reliance_digital(query: str, pincode: Optional[str] = None, **kw) -> RetailerResult:
    return await check_retailer("reliance_digital", query, pincode, **kw)
