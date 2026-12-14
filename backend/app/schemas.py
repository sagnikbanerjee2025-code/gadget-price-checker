"""Per-retailer result models, plus the matching TinyFish `output_schema`.

TinyFish only accepts a subset of JSON Schema (no $ref, no additionalProperties,
nullable via `nullable: true`), so AGENT_OUTPUT_SCHEMA is written by hand and
must be kept in step with the Pydantic models below.

Each retailer check is two TinyFish runs: FIND (FIND_OUTPUT_SCHEMA) locates the
exact listing, then EXTRACT (EXTRACT_OUTPUT_SCHEMA) reads that product page.
The agents only find and extract. Fields our code computes or sets are not asked
of them: `retailer`, `retrieved_at`, `run_id`, `runs`, `warnings`,
`effective_price`, `basis` and `match_confidence` (Step 3). The FIND run's
confidence in its best candidate is kept as `agent_match_confidence`.
"""
import re
from datetime import datetime
from enum import Enum
from typing import Any, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class BenefitType(str, Enum):
    instant = "instant"
    cashback = "cashback"
    emi = "emi"
    exchange = "exchange"  # kept for the data model; the agent is told to tag exchange as "other"
    other = "other"


class Status(str, Enum):
    ok = "ok"
    out_of_stock = "out_of_stock"
    blocked = "blocked"
    failed = "failed"


def _to_number(v: Any) -> Any:
    """Accept '₹79,900', '79900.00', '12%' etc. if the agent returns strings."""
    if v is None or isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        cleaned = re.sub(r"[^\d.]", "", v)
        return float(cleaned) if cleaned else None
    return v


def _positive_or_none(v: Any) -> Any:
    """Unknown amounts must be null, never 0: a 0 price/cap/MOV is treated as unknown."""
    v = _to_number(v)
    if isinstance(v, (int, float)) and v <= 0:
        return None
    return v


# Offers that are not consumer payment offers. Step 3 excludes benefit_type "other".
_NON_PAYMENT_OFFER = re.compile(
    r"\bGST\b|business purchase|amazon business|exchange|trade[- ]?in|applecare|"
    r"protection|extended warranty|insurance|damage|screen protect",
    re.IGNORECASE,
)
# Exclusion clauses ("Not applicable on EMI orders and Amazon business transactions") mention the
# same words but don't make the offer a business/exchange offer: strip them before tagging.
_NEGATED_CLAUSE = re.compile(
    r"\b(not (applicable|valid|available)|excluding|except|exclud\w*|cannot be (combined|clubbed)|"
    r"can ?not be (combined|clubbed))\b[^.;]*",
    re.IGNORECASE,
)
# Interest-bearing EMI plans are not a benefit; only No Cost EMI is benefit_type "emi".
_NO_COST_EMI = re.compile(r"no[- ]?cost|zero[- ]?(cost|interest)|interest[- ]?free|0% interest", re.IGNORECASE)
_STANDARD_EMI = re.compile(
    r"standard emi|regular emi|emi (plans? )?(starting|starts) (from|at)|interest[- ]bearing|"
    r"emi from ₹|emi @|emi at \d",
    re.IGNORECASE,
)


class Offer(BaseModel):
    provider: Optional[str] = None          # bank / card network / wallet, e.g. "HDFC Bank"
    instrument: Optional[str] = None        # e.g. "Credit Card", "Debit Card EMI"
    card_network: Optional[str] = None      # e.g. "Visa", "Mastercard", "RuPay", if stated
    card_type: Optional[str] = None         # e.g. "credit", "debit", "prepaid", if stated
    is_emi_only: bool = False               # true if the offer applies only to EMI transactions
    membership_condition: Optional[str] = None  # e.g. "Prime members only", if stated
    benefit_type: BenefitType = BenefitType.other
    amount_or_pct: Optional[str] = None     # as shown, e.g. "₹4,000" or "10%"
    cap: Optional[float] = None             # max benefit in INR; null if not stated
    min_order_value: Optional[float] = None # INR; null if not stated
    validity: Optional[str] = None
    terms_url: Optional[str] = None
    raw_text: Optional[str] = None          # full offer text exactly as displayed

    @field_validator("cap", "min_order_value", mode="before")
    @classmethod
    def _num(cls, v):
        return _positive_or_none(v)

    @field_validator("benefit_type", mode="before")
    @classmethod
    def _benefit(cls, v):
        if isinstance(v, str) and v.lower() in BenefitType.__members__:
            return v.lower()
        return BenefitType.other

    @field_validator("is_emi_only", mode="before")
    @classmethod
    def _bool(cls, v):
        return bool(v) if v is not None else False

    @model_validator(mode="after")
    def _tag_non_payment(self):
        # Safety net on top of the goal text: exchange / GST / protection plans -> "other".
        text = _NEGATED_CLAUSE.sub(" ", self.raw_text or "")
        if self.benefit_type == BenefitType.exchange or _NON_PAYMENT_OFFER.search(text):
            self.benefit_type = BenefitType.other
        # Standard (interest-bearing) EMI plans -> "other"; "emi" is only for No Cost EMI.
        elif _STANDARD_EMI.search(text) and not _NO_COST_EMI.search(text):
            self.benefit_type = BenefitType.other
        return self


class Candidate(BaseModel):
    """A listing the FIND run considered."""
    title: Optional[str] = None
    url: Optional[str] = None
    match_confidence: Optional[float] = Field(default=None, ge=0, le=1)
    note: Optional[str] = None

    @field_validator("match_confidence", mode="before")
    @classmethod
    def _conf(cls, v):
        v = _to_number(v)
        if isinstance(v, (int, float)) and v > 1:
            v = v / 100
        return v


class RunInfo(BaseModel):
    """One TinyFish run behind a result (FIND, then EXTRACT)."""
    phase: str                               # "find" | "extract"
    run_id: Optional[str] = None
    status: Optional[str] = None             # TinyFish status: COMPLETED / FAILED / ...
    num_of_steps: Optional[int] = None
    duration_seconds: Optional[float] = None


class ExcludedOffer(BaseModel):
    offer: Offer
    reason: str


class RetailerResult(BaseModel):
    retailer: str
    listed_title: Optional[str] = None
    matched_variant: Optional[str] = None
    listed_price: Optional[float] = None    # INR, selling price shown on the page
    mrp: Optional[float] = None             # INR
    discount_pct: Optional[float] = None
    seller: Optional[str] = None
    # True: sold or fulfilled by the retailer itself (e.g. "Fulfilled by Amazon", "Flipkart Assured").
    # False: third-party seller with no retailer fulfilment. None: not shown.
    seller_is_retailer: Optional[bool] = None
    availability: Optional[str] = None
    delivery_estimate: Optional[str] = None
    pincode: Optional[str] = None           # delivery pincode we asked for, if any
    offers: List[Offer] = Field(default_factory=list)
    offers_note: Optional[str] = None       # agent: which offer sections it opened / why none found
    candidates: List[Candidate] = Field(default_factory=list)  # from the FIND run, best first
    # ---- Set by app/pricing.py (never by the agent) ----
    effective_price: Optional[float] = None  # listed_price minus the single best eligible instant discount
    basis: Optional[str] = None              # plain-English explanation, incl. every assumption
    applied_offer: Optional[Offer] = None    # the instant discount used for effective_price
    discount_applied: Optional[float] = None # INR subtracted
    cashback_offers: List[Offer] = Field(default_factory=list)  # shown, never subtracted
    emi_offers: List[Offer] = Field(default_factory=list)       # No Cost EMI, never subtracted
    excluded_offers: List[ExcludedOffer] = Field(default_factory=list)
    match_confidence: Optional[float] = Field(default=None, ge=0, le=1)        # ours (Step 3)
    agent_match_confidence: Optional[float] = Field(default=None, ge=0, le=1)  # agent's own view
    product_url: Optional[str] = None
    retrieved_at: datetime
    status: Status
    status_reason: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)  # data-quality flags set by our code
    run_id: Optional[str] = None            # last TinyFish run, for debugging
    runs: List[RunInfo] = Field(default_factory=list)  # every TinyFish run (find, extract)
    duration_seconds: Optional[float] = None  # total TinyFish time, excluding queue wait

    @property
    def total_steps(self) -> Optional[int]:
        steps = [r.num_of_steps for r in self.runs if r.num_of_steps is not None]
        return sum(steps) if steps else None

    @field_validator("listed_price", "mrp", "effective_price", mode="before")
    @classmethod
    def _num(cls, v):
        return _positive_or_none(v)

    @field_validator("discount_pct", mode="before")
    @classmethod
    def _pct(cls, v):
        return _to_number(v)

    @field_validator("match_confidence", "agent_match_confidence", mode="before")
    @classmethod
    def _conf(cls, v):
        v = _to_number(v)
        if isinstance(v, (int, float)) and v > 1:  # answered as a percentage
            v = v / 100
        return v

    @model_validator(mode="after")
    def _quality_flags(self):
        # Recomputed on every validation (e.g. reloading a saved run): drop stale copies first.
        self.warnings = [w for w in self.warnings
                         if not w.startswith(("mrp_equals_listed_price", "mrp_below_listed_price", "no_offers"))]
        if self.mrp is not None and self.listed_price is not None:
            if self.mrp == self.listed_price:
                self._warn("mrp_equals_listed_price: MRP may be the selling price, not the struck-through M.R.P.")
            elif self.mrp < self.listed_price:
                self._warn("mrp_below_listed_price: MRP is lower than the selling price")
        if self.status == Status.ok and not self.offers:
            note = " ".join((self.offers_note or "").split())
            if len(note) > 200:
                note = note[:197] + "..."
            self._warn("no_offers: status ok but no offers extracted"
                       + (f" (agent: {note})" if note else " and no offers_note given"))
        return self

    def _warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)


# ---- Jobs (multi-retailer checks) --------------------------------------------

class ProgressState(str, Enum):
    queued = "queued"    # waiting for a free TinyFish slot
    running = "running"  # TinyFish run in progress
    done = "done"        # finished with status ok / out_of_stock
    failed = "failed"    # finished with status blocked / failed (see result.status_reason)


class RetailerProgress(BaseModel):
    retailer: str
    state: ProgressState = ProgressState.queued
    phase: Optional[str] = None             # "find" | "extract" while running
    run_id: Optional[str] = None            # current TinyFish run
    tinyfish_status: Optional[str] = None   # PENDING / RUNNING / COMPLETED / ...
    streaming_url: Optional[str] = None     # live browser view while running
    queued_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    duration_seconds: Optional[float] = None
    result: Optional["RetailerResult"] = None


class JobState(str, Enum):
    running = "running"
    finished = "finished"


class CardType(str, Enum):
    credit = "credit"
    debit = "debit"


class UserCard(BaseModel):
    bank: str = Field(..., min_length=2, max_length=60, description='e.g. "HDFC", "SBI", "ICICI Bank"')
    type: CardType


class Category(str, Enum):
    phone = "phone"
    laptop = "laptop"


_SIZE = r"^\s*\d+\s*(GB|TB|gb|tb)\s*$"


class ProductSpec(BaseModel):
    """An exact product picked from the catalog (GET /api/catalog)."""
    category: Category
    brand: str = Field(..., min_length=1, max_length=40)
    model: str = Field(..., min_length=1, max_length=80)
    ram: Optional[str] = Field(default=None, pattern=_SIZE, description='e.g. "16GB"')
    storage: str = Field(..., pattern=_SIZE, description='e.g. "256GB" or "1TB"')
    colour: str = Field(..., min_length=1, max_length=40)

    @field_validator("ram", "storage")
    @classmethod
    def _norm_size(cls, v: Optional[str]) -> Optional[str]:
        return re.sub(r"\s+", "", v).upper() if v else v

    @field_validator("brand", "model", "colour")
    @classmethod
    def _strip(cls, v: str) -> str:
        return " ".join(v.split())


class CheckRequest(BaseModel):
    """Either `spec` (exact product from the catalog, preferred) or free-text `q`."""
    q: Optional[str] = Field(default=None, min_length=3, max_length=200, description="Free-text product query")
    spec: Optional[ProductSpec] = Field(default=None, description="Exact product from the catalog")
    pincode: Optional[str] = Field(
        default=None, pattern=r"^[1-9][0-9]{5}$", description="6-digit Indian delivery pincode"
    )
    cards: Optional[List[UserCard]] = Field(default=None, max_length=20, description="Cards the user holds")
    budget: Optional[float] = Field(default=None, gt=0, description="Max spend in INR")

    @model_validator(mode="after")
    def _need_product(self) -> "CheckRequest":
        if self.spec is None and not (self.q or "").strip():
            raise ValueError("give either spec (from /api/catalog) or q (free text)")
        return self


class DealPick(BaseModel):
    retailer: str
    price: float
    basis: Optional[str] = None
    product_url: Optional[str] = None


class Recommendation(BaseModel):
    best_deal: Optional[DealPick] = None        # lowest effective_price among usable results
    lowest_listed: Optional[DealPick] = None    # lowest listed_price among usable results
    trade_offs: List[str] = Field(default_factory=list)
    not_considered: List[str] = Field(default_factory=list)  # failed / blocked / out of stock / low match
    summary: str = ""


class Job(BaseModel):
    job_id: str
    query: str                                   # free text, or the canonical name built from `spec`
    spec: Optional[ProductSpec] = None           # set when the product came from the catalog picker
    query_ambiguous: bool = False                # free text without a model or storage
    missing_fields: List[str] = Field(default_factory=list)  # e.g. ["model", "storage", "colour"]
    pincode: Optional[str] = None
    cards: Optional[List[UserCard]] = None
    budget: Optional[float] = None
    state: JobState = JobState.running
    created_at: datetime
    finished_at: Optional[datetime] = None
    retailers: List[RetailerProgress]
    recommendation: Optional[Recommendation] = None


# ---- TinyFish output_schema (structured-output subset) ----------------------

def _s(nullable: bool = True, **extra) -> dict:
    return {"type": "string", "nullable": nullable, **extra}


def _n(**extra) -> dict:
    return {"type": "number", "nullable": True, **extra}


# Amounts in INR: null when unknown, and a real amount is at least ₹1 (so 0 is not valid).
_INR = {"minimum": 1}

_OFFER_SCHEMA = {
    "type": "object",
    "properties": {
        "provider": _s(),
        "instrument": _s(),
        "card_network": _s(),
        "card_type": _s(),
        "is_emi_only": {"type": "boolean"},
        "membership_condition": _s(),
        # "exchange" is deliberately not offered: exchange offers are tagged "other".
        "benefit_type": _s(False, enum=["instant", "cashback", "emi", "other"]),
        "amount_or_pct": _s(),
        "cap": _n(**_INR),
        "min_order_value": _n(**_INR),
        "validity": _s(),
        "terms_url": _s(),
        "raw_text": _s(False),
    },
    "required": ["benefit_type", "is_emi_only", "raw_text"],
}

# FIND run: locate the exact listing; no prices or offers.
FIND_STATUSES = ["found", "not_found", "blocked", "failed"]

FIND_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": _s(False, enum=FIND_STATUSES),
        "status_reason": _s(),
        "product_url": _s(),                 # best exact match, target variant selected
        "candidates": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {
                    "title": _s(False),
                    "url": _s(False),
                    "match_confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "note": _s(),
                },
                "required": ["title", "url", "match_confidence"],
            },
        },
        "queries_tried": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "status_reason", "candidates"],
}

# EXTRACT run: starts on the product URL; price, seller, stock, delivery, offers.
# Only status/reason/offers_note are required: TinyFish docs note that required
# data fields get filled with placeholders when the agent can't reach the data.
EXTRACT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": _s(False, enum=[s.value for s in Status]),
        "status_reason": _s(),
        "listed_title": _s(),
        "matched_variant": _s(),
        "listed_price": _n(**_INR),
        "mrp": _n(**_INR),
        "discount_pct": _n(minimum=0, maximum=100),
        "seller": _s(),
        "seller_is_retailer": {"type": "boolean", "nullable": True},
        "availability": _s(),
        "delivery_estimate": _s(),
        "offers": {"type": "array", "items": _OFFER_SCHEMA},
        "offers_note": _s(False),
        "product_url": _s(),
    },
    "required": ["status", "status_reason", "offers_note"],
}
