"""Pricing engine: pure, deterministic functions (no I/O, no clock).

effective_price = listed_price - the SINGLE largest eligible instant bank discount.
An offer is eligible when it is:
  - benefit_type "instant" (cashback, EMI and "other" are never subtracted),
  - not EMI-only,
  - for a bank (and card type, if stated) the user holds - or, if the user gave no
    cards, for any named bank ("potentially eligible", stated in basis),
  - met by the price (listed_price >= min_order_value, when known),
  - for a stated amount (flat ₹ or %, capped by `cap` when stated).
"""
import re
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, List, Optional, Sequence, Set, Tuple

from .catalog import match_rules
from .schemas import (
    BenefitType, DealPick, ExcludedOffer, Job, Offer, ProductSpec, Recommendation, RetailerResult, Status,
    UserCard,
)

MIN_MATCH_CONFIDENCE = 0.7
AMBIGUOUS_MATCH_CAP = 0.5  # every listing found for a vague query is capped here
VAGUE_QUERY = "Query too vague to compare fairly — specify model, storage and colour."
IST = timezone(timedelta(hours=5, minutes=30))

RETAILER_NAMES = {
    "amazon": "Amazon", "flipkart": "Flipkart", "croma": "Croma", "reliance_digital": "Reliance Digital",
}

# Warnings this module adds (removed and re-added on every pricing pass, so pricing is idempotent).
_PRICING_WARNINGS = ("cap_unverified", "low_match_confidence: match score", "ambiguous_query")


def name_of(retailer: str) -> str:
    return RETAILER_NAMES.get(retailer, retailer.replace("_", " ").title())


def inr(v: float) -> str:
    """₹ with Indian digit grouping: 125000 -> ₹1,25,000."""
    n = int(round(v))
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", head)
        s = f"{head},{tail}"
    return f"{'-' if n < 0 else ''}₹{s}"


# ---- Banks & card types --------------------------------------------------------

BANK_ALIASES = {
    "sbi": ["sbi", "state bank of india", "state bank"],
    "hdfc": ["hdfc"],
    "icici": ["icici"],
    "axis": ["axis"],
    "kotak": ["kotak"],
    "idfc": ["idfc"],
    "bob": ["bobcard", "bob card", "bank of baroda", "bob"],
    "amex": ["american express", "amex"],
    "au": ["au small finance", "au bank", "au sfb"],
    "indusind": ["indusind"],
    "yes": ["yes bank"],
    "rbl": ["rbl"],
    "hsbc": ["hsbc"],
    "sc": ["standard chartered"],
    "federal": ["federal bank", "federal"],
    "onecard": ["onecard", "one card"],
    "citi": ["citibank", "citi"],
    "pnb": ["punjab national", "pnb"],
    "canara": ["canara"],
    "bandhan": ["bandhan"],
    "idbi": ["idbi"],
    "union": ["union bank"],
    "dbs": ["dbs"],
    "equitas": ["equitas"],
}
BANK_LABELS = {
    "sbi": "SBI", "hdfc": "HDFC Bank", "icici": "ICICI Bank", "axis": "Axis Bank", "kotak": "Kotak Bank",
    "idfc": "IDFC FIRST Bank", "bob": "Bank of Baroda", "amex": "American Express", "au": "AU Bank",
    "indusind": "IndusInd Bank", "yes": "Yes Bank", "rbl": "RBL Bank", "hsbc": "HSBC",
    "sc": "Standard Chartered", "federal": "Federal Bank", "onecard": "OneCard", "citi": "Citi",
    "pnb": "PNB", "canara": "Canara Bank", "bandhan": "Bandhan Bank", "idbi": "IDBI Bank",
    "union": "Union Bank", "dbs": "DBS", "equitas": "Equitas Bank",
}


def banks_in(text: Optional[str]) -> Set[str]:
    t = (text or "").lower()
    found = set()
    for key, aliases in BANK_ALIASES.items():
        if any(re.search(rf"(?<![a-z]){re.escape(a)}(?![a-z])", t) for a in aliases):
            found.add(key)
    return found


def user_bank_key(bank: str) -> str:
    """'HDFC' / 'hdfc bank' / 'State Bank of India' / 'Yes' -> canonical key."""
    found = banks_in(bank) or banks_in(f"{bank} bank")
    if found:
        return sorted(found)[0]
    return re.sub(r"\b(bank|ltd|limited|card|credit|debit)\b|[^a-z0-9 ]", "", bank.lower()).strip()


def offer_banks(o: Offer) -> Set[str]:
    return banks_in(o.provider) or banks_in(o.raw_text)


def offer_card_types(o: Offer) -> Set[str]:
    """Card types the offer is limited to; empty set = not stated (any)."""
    if o.card_type:
        ct = o.card_type.lower()
        types = {t for t in ("credit", "debit") if t in ct}
        if types:
            return types
    text = f"{o.instrument or ''} {o.raw_text or ''}".lower()
    return {t for t in ("credit", "debit") if re.search(rf"\b{t}\b", text)}


def _bank_label(keys: Iterable[str]) -> str:
    return " / ".join(BANK_LABELS.get(k, k.upper()) for k in sorted(keys))


def _a(phrase: str) -> str:
    """'a Kotak Bank card' / 'an ICICI Bank card' / 'an SBI card' / 'an HDFC Bank card'."""
    word = phrase.split()[0] if phrase.split() else ""
    if word.isupper() and len(word) > 1:  # acronym: read letter by letter
        vowel_sound = word[0] in "AEFHILMNORSX"
    else:
        vowel_sound = word[:1].lower() in "aeiou"
    return f"{'an' if vowel_sound else 'a'} {phrase}"


# ---- Amounts ---------------------------------------------------------------------

_UPTO = re.compile(r"\bup\s*to\b|\bupto\b", re.IGNORECASE)


def parse_amount(o: Offer) -> Tuple[Optional[str], Optional[float]]:
    """-> ("pct" | "inr", value) or (None, None)."""
    s = (o.amount_or_pct or "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
    if m:
        return "pct", float(m.group(1))
    m = re.search(r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)", s, re.IGNORECASE) or re.search(r"([\d,]*\d(?:\.\d+)?)", s)
    if m:
        v = float(m.group(1).replace(",", ""))
        if v > 0:
            return "inr", v
    raw = o.raw_text or ""
    m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:instant\s+)?(?:discount|off)", raw, re.IGNORECASE)
    if m:
        return "pct", float(m.group(1))
    m = re.search(r"(?:₹|inr|rs\.?)\s*([\d,]+(?:\.\d+)?)\s*(?:instant\s+)?(?:discount|off)", raw, re.IGNORECASE)
    if m:
        return "inr", float(m.group(1).replace(",", ""))
    return None, None


def discount_for(o: Offer, price: float) -> Tuple[Optional[float], List[str], bool]:
    """-> (discount in INR or None, notes, cap_unverified)."""
    kind, value = parse_amount(o)
    if kind is None:
        return None, [], False
    notes: List[str] = []
    cap_unverified = o.cap is None
    if kind == "pct":
        amount = price * value / 100
        if o.cap is not None and amount > o.cap:
            notes.append(f"{value:g}% of {inr(price)} = {inr(amount)}, capped at {inr(o.cap)}")
            amount = o.cap
        else:
            notes.append(f"{value:g}% of {inr(price)} = {inr(amount)}"
                         + ("" if o.cap is not None else "; no cap stated, so the full percentage is assumed"))
    else:
        amount = value
        if o.cap is not None and amount > o.cap:
            notes.append(f"stated {inr(value)}, capped at {inr(o.cap)}")
            amount = o.cap
        elif o.cap is None:
            notes.append(f"no cap stated; the stated {inr(value)} is assumed")
    if _UPTO.search(f"{o.amount_or_pct or ''} {o.raw_text or ''}"):
        notes.append('advertised as "up to", so the actual discount may be lower')
    return min(amount, price), notes, cap_unverified


# ---- Offer classification & effective price ----------------------------------------

def _offer_label(o: Offer) -> str:
    banks = offer_banks(o)
    who = _bank_label(banks) if banks else (o.provider or "unnamed bank")
    types = offer_card_types(o)
    card = f" {'/'.join(sorted(types))} card" if types else " card"
    return f"{who}{card}"


def price_offers(
    offers: Sequence[Offer], price: Optional[float], cards: Optional[Sequence[UserCard]],
) -> dict:
    """Classify offers and pick the single best eligible instant discount.

    Returns dict(applied, discount, notes, cap_unverified, assumed_card,
                 cashback, emi, excluded, checked).
    """
    user = [(user_bank_key(c.bank), c.type.value) for c in (cards or [])]
    cashback, emi, excluded, eligible = [], [], [], []

    for o in offers:
        if o.benefit_type == BenefitType.cashback:
            cashback.append(o)
            continue
        if o.benefit_type == BenefitType.emi:
            emi.append(o)
            continue
        if o.benefit_type != BenefitType.instant:
            excluded.append(ExcludedOffer(offer=o, reason="not a consumer payment discount "
                                          "(exchange, GST/business, add-on or standard EMI); never subtracted"))
            continue
        if o.is_emi_only:
            excluded.append(ExcludedOffer(offer=o, reason="EMI-only: applies only when paying in EMIs, "
                                          "not to a full payment"))
            continue
        banks = offer_banks(o)
        if not banks:
            excluded.append(ExcludedOffer(offer=o, reason="does not name a specific bank, so eligibility "
                                          "cannot be checked"))
            continue
        types = offer_card_types(o)
        if user:
            ok = any(b in banks and (not types or t in types) for b, t in user)
            if not ok:
                need = _bank_label(banks) + (f" {'/'.join(sorted(types))}" if types else "")
                excluded.append(ExcludedOffer(offer=o, reason=f"needs {_a(need)} card, which you did not list"))
                continue
        if price is not None and o.min_order_value is not None and price < o.min_order_value:
            excluded.append(ExcludedOffer(offer=o, reason=f"minimum order {inr(o.min_order_value)} is above "
                                          f"the price {inr(price)}"))
            continue
        if price is None:
            excluded.append(ExcludedOffer(offer=o, reason="no listed price to apply it to"))
            continue
        amount, notes, cap_unverified = discount_for(o, price)
        if amount is None:
            excluded.append(ExcludedOffer(offer=o, reason="discount amount not stated"))
            continue
        eligible.append((amount, not cap_unverified, o, notes, cap_unverified))

    out = dict(applied=None, discount=None, notes=[], cap_unverified=False, assumed_card=None,
               alternatives=[], cashback=cashback, emi=emi, excluded=excluded, checked=len(offers))
    if eligible:
        # Largest discount wins; on a tie prefer a verified cap, then keep page order (sort is stable).
        eligible.sort(key=lambda e: (e[0], e[1]), reverse=True)
        amount, _, applied, notes, cap_unverified = eligible[0]
        alternatives = []
        for amt, _, o, _, _ in eligible[1:]:
            if amt >= amount:
                label = _offer_label(o)
                if label != _offer_label(applied) and label not in alternatives:
                    alternatives.append(label)
                reason = (f"eligible, same {inr(amt)} as the applied offer; only one instant bank discount "
                          "applies per order")
            else:
                reason = (f"eligible, but smaller ({inr(amt)}) than the applied {inr(amount)} offer; only one "
                          "instant bank discount applies per order")
            excluded.append(ExcludedOffer(offer=o, reason=reason))
        out.update(applied=applied, discount=amount, notes=notes, cap_unverified=cap_unverified,
                   assumed_card=None if user else _offer_label(applied), alternatives=alternatives)
    return out


# ---- Match confidence ----------------------------------------------------------------

COLOURS = {
    "black", "white", "blue", "green", "pink", "red", "yellow", "purple", "violet", "gold", "silver", "grey",
    "gray", "titanium", "natural", "desert", "teal", "ultramarine", "midnight", "starlight", "graphite",
    "orange", "cream", "lavender", "mint", "bronze", "beige", "brown", "navy", "aqua", "coral", "sage",
    "obsidian", "frost", "indigo", "porcelain", "hazel", "silverblue", "whitesilver", "sand", "charcoal",
}
# Sizes up to this many GB are RAM; storage options start at 64GB.
RAM_MAX_GB = 48
_RAM_WORDS = {"ram", "unified", "memory", "ddr4", "ddr5", "lpddr4x", "lpddr5", "lpddr5x"}
# A model token followed by one of these is a DIFFERENT model ("iPhone 16" vs "iPhone 16 Plus").
SUFFIXES = {
    "plus", "pro", "max", "ultra", "mini", "e", "fe", "lite", "neo", "air", "prime", "edge", "fold", "flip",
    "xl", "xr", "xs", "s", "t", "go", "turbo", "power", "note",
}


def _tokens(text: str) -> List[str]:
    t = re.sub(r"(\d+)\s*(gb|tb)\b", r"\1\2", (text or "").lower())
    return re.findall(r"[a-z0-9]+", t)


def _gb(tok: str) -> Optional[int]:
    m = re.fullmatch(r"(\d+)(gb|tb)", tok)
    return int(m.group(1)) * (1024 if m.group(2) == "tb" else 1) if m else None


def _storage_sizes(toks: List[str]) -> Set[str]:
    return {t for t in toks if (_gb(t) or 0) > RAM_MAX_GB}


def _ram_sizes(toks: List[str]) -> Set[str]:
    """Small sizes in a RAM context ('12gb ram', '16gb unified memory', '12gb+256gb', '16 gb/512 gb').
    A bare '6gb' (e.g. GPU memory in 'RTX 4050-6GB') is not counted."""
    out = set()
    for i, t in enumerate(toks):
        g = _gb(t)
        if g is None or g > RAM_MAX_GB:
            continue
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        prv = toks[i - 1] if i else ""
        if nxt in _RAM_WORDS or prv == "ram" or (_gb(nxt) or 0) > RAM_MAX_GB:
            out.add(t)
    return out


def _phrase_in(phrase: List[str], toks: List[str]) -> bool:
    n = len(phrase)
    return n > 0 and any(toks[i:i + n] == phrase for i in range(len(toks) - n + 1))


def parse_query(query: str) -> dict:
    toks = _tokens(query)
    sizes = [t for t in toks if _gb(t) is not None]
    storage = [t for t in sizes if _gb(t) > RAM_MAX_GB]
    ram = [t for t in sizes if _gb(t) <= RAM_MAX_GB]
    colours = [t for t in toks if t in COLOURS]
    brand = toks[0] if toks else ""
    # The model is the words before the first size or colour word: in "Apple iPhone 17 256GB Mist Blue"
    # the model is "iphone 17" ("mist" is part of the colour name, not the model).
    model = []
    for t in toks[1:]:
        if t in sizes or t in colours:
            break
        if t not in ("ram", "5g", "4g", "ssd", "storage", "rom"):
            model.append(t)
    return {"brand": brand, "model": model, "storage": storage, "ram": ram, "colours": colours}


def analyse_query(query: str) -> Tuple[bool, List[str]]:
    """Free text -> (ambiguous, missing fields).

    The model counts as given only if some model word has a digit ('16', 's25', 'm4', '7520u'):
    'Apple iPhone' or 'Samsung Galaxy' name a whole family. Ambiguous = model or storage missing;
    a missing colour is reported but alone does not make the query ambiguous."""
    q = parse_query(query)
    missing = []
    if not any(re.search(r"\d", t) for t in q["model"]):
        missing.append("model")
    if not q["storage"]:
        missing.append("storage")
    if not q["colours"]:
        missing.append("colour")
    return ("model" in missing or "storage" in missing), missing


def _join(words: Sequence[str]) -> str:
    words = list(words)
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1] if words else ""


def _model_matches(model: List[str], title: List[str]) -> Tuple[bool, str]:
    if not model:
        return True, ""
    n = len(model)
    seen_suffix = None
    for i in range(len(title) - n + 1):
        if title[i:i + n] == model:
            nxt = title[i + n] if i + n < len(title) else None
            if nxt in SUFFIXES:
                seen_suffix = nxt
                continue
            return True, ""
    if seen_suffix:
        return False, f"title has '{' '.join(model)} {seen_suffix}', a different model"
    return False, f"model '{' '.join(model)}' not found in title"


def match_confidence(query: str, title: Optional[str], variant: Optional[str],
                     agent_conf: Optional[float]) -> Tuple[Optional[float], List[str]]:
    """Our own confidence that the listing is the requested product. -> (score, notes)."""
    if not title:
        return None, ["no listed title to check"]
    q = parse_query(query)
    tt = _tokens(title)
    all_toks = tt + _tokens(variant or "")
    score, cap, notes = 1.0, 1.0, []

    if q["brand"] and q["brand"] not in tt:
        score -= 0.1
        notes.append(f"brand '{q['brand']}' not in title")
    ok, why = _model_matches(q["model"], tt)
    if not ok:
        cap = min(cap, 0.2)
        notes.append(why)
    for s in q["storage"]:
        if s not in all_toks:
            others = sorted(_storage_sizes(all_toks) - {s})  # RAM sizes (<= 48GB) are not storage
            if others:
                cap = min(cap, 0.3)
                notes.append(f"storage {s} not found; listing shows {', '.join(others)}")
            else:
                score -= 0.15
                notes.append(f"storage {s} not confirmed in title/variant")
    for c in q["colours"]:
        if c not in all_toks:
            others = sorted({t for t in all_toks if t in COLOURS} - set(q["colours"]))
            if others:
                cap = min(cap, 0.4)
                notes.append(f"colour {c} not found; listing shows {', '.join(others)}")
            else:
                score -= 0.1
                notes.append(f"colour {c} not confirmed in title/variant")

    rule = round(min(max(score, 0.0), cap), 2)
    final = min(rule, agent_conf) if agent_conf is not None else rule
    if agent_conf is not None and agent_conf < rule:
        notes.append(f"agent confidence {agent_conf:.2f} is lower than the title check")
    return round(final, 2), notes


def _model_matches_any(names: Sequence[str], title: List[str]) -> Tuple[bool, str]:
    """Try each name form ('TUF Gaming A15', 'TUF A15'); also without the family word when the rest is a
    model code ('Galaxy S25 Ultra' -> 'S25 Ultra', as Flipkart writes it)."""
    why = ""
    for name in names:
        mt = _tokens(name)
        forms = [mt]
        if len(mt) >= 2 and re.search(r"[a-z]", mt[1]) and re.search(r"\d", mt[1]):
            forms.append(mt[1:])
        for f in forms:
            ok, w = _model_matches(f, title)
            if ok:
                return True, ""
            if not why or "different model" in w:
                why = w
    return False, why


def _colours_in(colours: Sequence[str], toks: List[str]) -> List[str]:
    """Catalog colour names present in toks; 'Silver' is dropped when 'Silver Shadow' is also present."""
    found = [c for c in colours if _phrase_in(_tokens(c), toks)]
    return [c for c in found
            if not any(d != c and len(_tokens(d)) > len(_tokens(c)) and _phrase_in(_tokens(c), _tokens(d))
                       for d in found)]


def spec_match_confidence(spec: ProductSpec, title: Optional[str], variant: Optional[str],
                          agent_conf: Optional[float]) -> Tuple[Optional[float], List[str]]:
    """Field-by-field match of a listing against an exact catalog spec. -> (score, notes)."""
    if not title:
        return None, ["no listed title to check"]
    rules = match_rules(spec)
    tt = _tokens(title)
    all_toks = tt + _tokens(variant or "")
    score, cap, notes = 1.0, 1.0, []

    if not _phrase_in(_tokens(spec.brand), tt):
        score -= 0.1
        notes.append(f"brand '{spec.brand}' not in title")
    ok, why = _model_matches_any(rules["match_model"], tt)
    if not ok:
        cap = min(cap, 0.2)
        notes.append(why)
    for k in rules["key_tokens"]:
        if not _phrase_in(_tokens(k), all_toks):
            cap = min(cap, 0.5)
            notes.append(f"'{k}' (processor/chip) not in title; may be a different configuration")
    for k in rules["reject_tokens"]:
        if _phrase_in(_tokens(k), tt):
            cap = min(cap, 0.3)
            notes.append(f"title has '{k}', a different product")

    s = spec.storage.lower()
    if s not in all_toks:
        others = sorted(_storage_sizes(all_toks) - {s})
        if others:
            cap = min(cap, 0.3)
            notes.append(f"storage {spec.storage} not found; listing shows {', '.join(others)}")
        else:
            score -= 0.15
            notes.append(f"storage {spec.storage} not confirmed in title/variant")
    if spec.ram:
        r = spec.ram.lower()
        if r not in all_toks:
            others = sorted(_ram_sizes(all_toks) - {r})
            if others:
                cap = min(cap, 0.4)
                notes.append(f"RAM {spec.ram} not found; listing shows {', '.join(others)}")
            else:
                score -= 0.1
                notes.append(f"RAM {spec.ram} not confirmed in title/variant")

    present = _colours_in(rules["colours"], all_toks)
    if spec.colour.lower() not in [c.lower() for c in present]:
        if present:
            cap = min(cap, 0.4)
            notes.append(f"colour {spec.colour} not found; listing shows {', '.join(present)}")
        else:
            score -= 0.1
            notes.append(f"colour {spec.colour} not confirmed in title/variant")

    rule = round(min(max(score, 0.0), cap), 2)
    final = min(rule, agent_conf) if agent_conf is not None else rule
    if agent_conf is not None and agent_conf < rule:
        notes.append(f"agent confidence {agent_conf:.2f} is lower than the title check")
    return round(final, 2), notes


# ---- Per-retailer pricing --------------------------------------------------------

def picked(r: RetailerResult) -> str:
    """What a retailer's listing is, in a few words: title, plus the selected variant if not in it."""
    title = _short(r.listed_title, 90) or "an unnamed listing"
    v = (r.matched_variant or "").strip()
    shown = set(_tokens(r.listed_title or ""))
    return f"{title} [{v}]" if v and not set(_tokens(v)) <= shown else title


def price_result(result: RetailerResult, cards: Optional[Sequence[UserCard]], query: str,
                 spec: Optional[ProductSpec] = None,
                 ambiguous_missing: Optional[Sequence[str]] = None) -> RetailerResult:
    """Return a copy of `result` with effective_price, basis, offer buckets and match_confidence set.

    spec: exact catalog product (match is checked field by field); else `query` free text is used.
    ambiguous_missing: set when the free-text query is too vague (e.g. ["model", "storage", "colour"]);
    the match is then capped at 0.5 and an ambiguous_query warning added."""
    r = result.model_copy(deep=True)
    r.warnings = [w for w in r.warnings if not w.startswith(_PRICING_WARNINGS)]
    r.effective_price = r.basis = r.applied_offer = r.discount_applied = None
    r.cashback_offers, r.emi_offers, r.excluded_offers = [], [], []

    if spec is not None:
        conf, conf_notes = spec_match_confidence(spec, r.listed_title, r.matched_variant, r.agent_match_confidence)
    else:
        conf, conf_notes = match_confidence(query, r.listed_title, r.matched_variant, r.agent_match_confidence)
    if ambiguous_missing:
        conf = min(conf, AMBIGUOUS_MATCH_CAP) if conf is not None else None
        if r.listed_title:
            r._warn(f"ambiguous_query: picked {picked(r)}, but the query didn't specify "
                    f"{_join(ambiguous_missing)}")
    r.match_confidence = conf
    if conf is not None and conf < MIN_MATCH_CONFIDENCE and not ambiguous_missing:
        r._warn(f"low_match_confidence: match score {conf:.2f} < {MIN_MATCH_CONFIDENCE} "
                f"({'; '.join(conf_notes) or 'low agent confidence'})")

    priced = price_offers(r.offers, r.listed_price, cards)
    r.cashback_offers, r.emi_offers, r.excluded_offers = priced["cashback"], priced["emi"], priced["excluded"]

    if r.listed_price is None:
        r.basis = "No listed price was extracted, so no effective price can be computed."
        return r

    price = r.listed_price
    tail = []
    if priced["cashback"] or priced["emi"]:
        tail.append(f"{len(priced['cashback'])} cashback and {len(priced['emi'])} No Cost EMI offer(s) are listed "
                    "separately and not subtracted")
    if r.status != Status.ok:
        tail.append(f"listing status is '{r.status.value}'")

    o = priced["applied"]
    if o is None:
        r.effective_price = price
        r.basis = (f"{inr(price)} listed price; no eligible instant bank discount among {priced['checked']} offer(s) "
                   f"checked, so effective price = listed price."
                   + (" No cards were provided." if not cards else ""))
    else:
        d = priced["discount"]
        r.effective_price = round(price - d, 2)
        r.applied_offer = o
        r.discount_applied = round(d, 2)
        quote = (o.raw_text or o.amount_or_pct or "").strip()
        if len(quote) > 140:
            quote = quote[:137] + "..."
        parts = [f"{inr(price)} listed - {inr(d)} instant discount ({_offer_label(o)}, full payment) "
                 f"= {inr(r.effective_price)}. Offer: \"{quote}\"."]
        if priced["assumed_card"]:
            parts.append(f"Potentially eligible: no cards were provided, so this assumes you pay with "
                         f"{_a(priced['assumed_card'])}.")
        else:
            parts.append("Matches a card you listed.")
        if priced["alternatives"]:
            parts.append(f"The same {inr(d)} discount is also offered on: {', '.join(priced['alternatives'])}.")
        if o.min_order_value is not None:
            parts.append(f"Minimum order {inr(o.min_order_value)} is met.")
        parts += [n[0].upper() + n[1:] + "." for n in priced["notes"]]
        r.basis = " ".join(parts)
        if priced["cap_unverified"]:
            r._warn(f"cap_unverified: no cap stated for the applied {_offer_label(o)} offer; "
                    f"assumed {inr(d)}")
    if tail:
        r.basis += " " + "; ".join(t[0].upper() + t[1:] for t in tail) + "."
    return r


# ---- Recommendation ----------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def delivery_date(text: Optional[str], today: date) -> Optional[date]:
    """First delivery date mentioned: 'Tomorrow', 'Wednesday, 16 December', 'Dec 16', '16th Dec'."""
    if not text:
        return None
    t = text.lower()
    hits = []
    for word, delta in (("today", 0), ("tomorrow", 1)):
        m = re.search(rf"\b{word}\b", t)
        if m:
            hits.append((m.start(), today + timedelta(days=delta)))
    mon = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
    for m in re.finditer(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{mon}", t):
        hits.append((m.start(), _mk_date(today, _MONTHS[m.group(2)], int(m.group(1)))))
    for m in re.finditer(rf"\b{mon}\s+(\d{{1,2}})\b", t):
        hits.append((m.start(), _mk_date(today, _MONTHS[m.group(1)], int(m.group(2)))))
    hits = [h for h in hits if h[1] is not None]
    return min(hits)[1] if hits else None


def _mk_date(today: date, month: int, day: int) -> Optional[date]:
    try:
        d = date(today.year, month, day)
    except ValueError:
        return None
    return d if d >= today - timedelta(days=7) else date(today.year + 1, month, day)


def _today(r: RetailerResult) -> date:
    ts = r.retrieved_at if r.retrieved_at.tzinfo else r.retrieved_at.replace(tzinfo=timezone.utc)
    return ts.astimezone(IST).date()


def _short(text: Optional[str], n: int = 160) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[: n - 3] + "..."


def _variant_conflicts(a: RetailerResult, b: RetailerResult, unspecified: Sequence[str],
                       colours: Optional[Sequence[str]]) -> List[str]:
    """Fields (among those the query left open) where two listings visibly differ."""
    ta = _tokens(f"{a.listed_title or ''} {a.matched_variant or ''}")
    tb = _tokens(f"{b.listed_title or ''} {b.matched_variant or ''}")
    out = []
    if "colour" in unspecified:
        if colours:
            ca, cb = {c.lower() for c in _colours_in(colours, ta)}, {c.lower() for c in _colours_in(colours, tb)}
        else:
            ca, cb = {t for t in ta if t in COLOURS}, {t for t in tb if t in COLOURS}
        if ca and cb and not ca & cb:
            out.append("colour")
    if "ram" in unspecified:
        ra, rb = _ram_sizes(ta), _ram_sizes(tb)
        if ra and rb and not ra & rb:
            out.append("RAM")
    return out


def recommend(results: Sequence[RetailerResult], budget: Optional[float] = None, *,
              ambiguous_missing: Optional[Sequence[str]] = None,
              unspecified: Sequence[str] = (), colours: Optional[Sequence[str]] = None) -> Recommendation:
    """Best deal + trade-offs.

    ambiguous_missing: the query was too vague -> nothing is ranked; each retailer's pick is listed.
    unspecified: fields the query left open ("colour", "ram"); if usable listings differ in one of them they
    are different variants and are never ranked against each other."""
    if ambiguous_missing:
        rec = Recommendation()
        picks = []
        for r in results:
            nm = name_of(r.retailer)
            if r.status in (Status.ok, Status.out_of_stock) and r.listed_title:
                price = f" at {inr(r.listed_price)}" if r.listed_price else ""
                stock = ", out of stock" if r.status == Status.out_of_stock else ""
                picks.append(f"{nm} picked {picked(r)}{price}{stock}")
                rec.not_considered.append(f"{nm}: not ranked - query too vague; picked {picked(r)}{price}")
            else:
                rec.not_considered.append(f"{nm}: {r.status.value} - {_short(r.status_reason) or 'no reason given'}")
        rec.summary = (f"{VAGUE_QUERY} The query didn't specify {_join(ambiguous_missing)}, so each retailer "
                       "picked its own product and the prices are not comparable."
                       + (" " + "; ".join(picks) + "." if picks else ""))
        return rec

    usable, not_considered = [], []
    for r in results:
        nm = name_of(r.retailer)
        if r.status in (Status.failed, Status.blocked):
            not_considered.append(f"{nm}: {r.status.value} - {_short(r.status_reason) or 'no reason given'}")
        elif r.status == Status.out_of_stock:
            price = f" (listed at {inr(r.listed_price)})" if r.listed_price else ""
            not_considered.append(f"{nm}: out of stock{price}")
        elif r.effective_price is None:
            not_considered.append(f"{nm}: no price extracted")
        elif r.match_confidence is not None and r.match_confidence < MIN_MATCH_CONFIDENCE:
            not_considered.append(f"{nm}: match confidence {r.match_confidence:.2f} - may be a different product "
                                  f"({_short(r.listed_title, 80)})")
        else:
            usable.append(r)

    rec = Recommendation(not_considered=not_considered)
    if not usable:
        rec.summary = "No usable results yet." if not results else \
            "No retailer returned a usable in-stock price for this product."
        return rec

    conflicts = sorted({f for i, a in enumerate(usable) for b in usable[i + 1:]
                        for f in _variant_conflicts(a, b, unspecified, colours)})
    if conflicts:
        rec.summary = (f"Retailers matched different variants ({_join(conflicts)} differ), so they are not ranked "
                       "against each other: "
                       + "; ".join(f"{name_of(r.retailer)} picked {picked(r)} at {inr(r.listed_price)}"
                                   for r in usable)
                       + f". Specify the {_join(conflicts).lower()} (or use the product picker) to compare.")
        rec.trade_offs.append(f"Not ranked: the listings differ in {_join(conflicts)}.")
        return rec

    dates = {r.retailer: delivery_date(r.delivery_estimate, _today(r)) for r in usable}

    def key(r):  # cheapest; ties -> retailer's own seller, then earliest delivery
        d = dates[r.retailer]
        return (r.effective_price, r.seller_is_retailer is not True, d or date.max)

    best = min(usable, key=key)
    lowest = min(usable, key=lambda r: (r.listed_price, r.effective_price))
    rec.best_deal = DealPick(retailer=best.retailer, price=best.effective_price, basis=best.basis,
                             product_url=best.product_url)
    rec.lowest_listed = DealPick(retailer=lowest.retailer, price=lowest.listed_price,
                                 product_url=lowest.product_url)

    t = rec.trade_offs
    bn = name_of(best.retailer)
    if lowest.retailer != best.retailer:
        t.append(f"{name_of(lowest.retailer)} has the lowest listed price ({inr(lowest.listed_price)}), but "
                 f"{bn} is cheaper after its bank discount ({inr(best.effective_price)}).")
    if best.applied_offer is not None and "Potentially eligible" in (best.basis or ""):
        t.append(f"{bn}'s price needs {_a(_offer_label(best.applied_offer))}; without it you pay "
                 f"{inr(best.listed_price)}.")
    if any(w.startswith("cap_unverified") for w in best.warnings):
        t.append(f"{bn}'s discount cap could not be verified on the page.")
    for r in usable:
        nm = name_of(r.retailer)
        if r.seller_is_retailer is False:
            t.append(f"{nm} is sold by a third-party seller ({r.seller or 'unknown'}), not {nm} itself.")
        if r.match_confidence is not None and r.match_confidence < 0.85:
            t.append(f"{nm}'s listing match is only {r.match_confidence:.2f}; check it is the exact variant.")
    known = {k: v for k, v in dates.items() if v}
    if known:
        earliest = min(known.values())
        fastest = [name_of(k) for k, v in known.items() if v == earliest]
        for k, v in known.items():
            gap = (v - earliest).days
            if gap > 0:
                t.append(f"{name_of(k)} delivers {gap} day{'s' if gap > 1 else ''} later than "
                         f"{' / '.join(fastest)} ({v:%d %b} vs {earliest:%d %b}).")
    for r in usable:
        if r.retailer not in known:
            t.append(f"{name_of(r.retailer)}: delivery date not shown.")
    if budget is not None:
        over = [r for r in usable if r.effective_price > budget]
        for r in over:
            t.append(f"{name_of(r.retailer)} ({inr(r.effective_price)}) is over your {inr(budget)} budget by "
                     f"{inr(r.effective_price - budget)}.")
        if len(over) == len(usable):
            t.append(f"No retailer is within your {inr(budget)} budget.")

    saving = ""
    others = [r for r in usable if r is not best]
    if others:
        nxt = min(others, key=key)
        diff = nxt.effective_price - best.effective_price
        if diff > 0:
            saving = f", {inr(diff)} less than the next best ({name_of(nxt.retailer)} at {inr(nxt.effective_price)})"
    how = (f" after {_a(inr(best.discount_applied))} {_offer_label(best.applied_offer)} discount"
           if best.applied_offer else "")
    rec.summary = (f"Best deal: {bn} at {inr(best.effective_price)}{how}{saving}. "
                   f"Lowest listed price: {name_of(lowest.retailer)} at {inr(lowest.listed_price)}."
                   + (f" Not compared: {', '.join(s.split(':')[0] for s in not_considered)}." if not_considered else ""))
    return rec


def price_job(job: Job) -> Job:
    """Price every finished retailer result and refresh the job's recommendation (in place).

    Ambiguity is re-derived from the query every time (deterministic), so older saved runs get it too."""
    if job.spec is not None:
        job.query_ambiguous, job.missing_fields = False, []
        unspecified, colours = (), match_rules(job.spec)["colours"]
    else:
        job.query_ambiguous, job.missing_fields = analyse_query(job.query)
        q = parse_query(job.query)
        unspecified = [f for f, given in (("colour", q["colours"]), ("ram", q["ram"])) if not given]
        colours = None
    missing = job.missing_fields if job.query_ambiguous else None
    results = []
    for p in job.retailers:
        if p.result is not None:
            p.result = price_result(p.result, job.cards, job.query, spec=job.spec, ambiguous_missing=missing)
            results.append(p.result)
    job.recommendation = recommend(results, job.budget, ambiguous_missing=missing,
                                   unspecified=unspecified, colours=colours)
    return job
