"""Product catalog for the structured picker (app/catalog.json; no prices).

A spec from the picker is checked against the catalog, then turned into
  - a canonical product name (shown to the user and stored as the job query),
  - a search text for the retailer search box,
  - the extra match rules (match_model / key_tokens / reject_tokens) the pricing
    engine uses to score each listing field by field.
"""
import json
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from .schemas import ProductSpec

CATALOG_PATH = Path(__file__).resolve().parent / "catalog.json"


@lru_cache(maxsize=1)
def load_catalog() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _norm(s: Optional[str]) -> str:
    return " ".join((s or "").lower().replace(" ", "").split()) if s else ""


def find_entry(brand: str, model: str) -> Optional[dict]:
    for p in load_catalog()["products"]:
        if p["brand"].lower() == brand.strip().lower() and _norm(p["model"]) == _norm(model):
            return p
    return None


def validate_spec(spec: ProductSpec) -> List[str]:
    """Problems with a spec, checked against the catalog. Empty list = valid."""
    e = find_entry(spec.brand, spec.model)
    if e is None:
        return [f"{spec.brand} {spec.model} is not in the catalog; use the free-text box (q) instead"]
    errs = []
    if e["category"] != spec.category.value:
        errs.append(f"{e['model']} is a {e['category']}, not a {spec.category.value}")
    variants = e["variants"]
    if not any(v["storage"] == spec.storage for v in variants):
        errs.append(f"storage {spec.storage} is not offered for {e['model']} "
                    f"(options: {', '.join(sorted({v['storage'] for v in variants}))})")
    rams = {v.get("ram") for v in variants if v["storage"] == spec.storage} - {None}
    if rams and spec.ram not in rams:
        errs.append(f"RAM {spec.ram or '(none)'} is not offered with {spec.storage} "
                    f"(options: {', '.join(sorted(rams))})")
    if not rams and spec.ram:
        errs.append(f"{e['model']} has no RAM option in the catalog")
    if spec.colour.lower() not in [c.lower() for c in e["colours"]]:
        errs.append(f"colour {spec.colour} is not offered for {e['model']} (options: {', '.join(e['colours'])})")
    return errs


def canonical_spec(spec: ProductSpec) -> ProductSpec:
    """Same spec, with brand/model/colour spelt exactly as in the catalog."""
    e = find_entry(spec.brand, spec.model)
    if e is None:
        return spec
    colour = next((c for c in e["colours"] if c.lower() == spec.colour.lower()), spec.colour)
    return spec.model_copy(update={"brand": e["brand"], "model": e["model"], "colour": colour})


def _with_brand(brand: str, model: str) -> str:
    return model if model.lower().startswith(brand.lower()) else f"{brand} {model}"


def canonical_name(spec: ProductSpec) -> str:
    """'Apple iPhone 17 256GB Mist Blue' / 'Lenovo IdeaPad Slim 3 (Ryzen 5 7520U) 16GB RAM 512GB Grey'."""
    ram = f"{spec.ram} RAM " if spec.ram else ""
    return f"{_with_brand(spec.brand, spec.model)} {ram}{spec.storage} {spec.colour}"


def search_text(spec: ProductSpec) -> str:
    """What to type into a retailer search box: 'Samsung Galaxy S25 Ultra 5G 12GB 256GB Titanium Black'."""
    e = find_entry(spec.brand, spec.model)
    base = e["search_name"] if e else _with_brand(spec.brand, spec.model).replace("(", "").replace(")", "")
    ram = f"{spec.ram} " if spec.ram else ""
    return f"{base} {ram}{spec.storage} {spec.colour}"


def match_rules(spec: ProductSpec) -> dict:
    """Model names to look for, required tokens, rejecting tokens and the model's colour list."""
    e = find_entry(spec.brand, spec.model)
    if e is None:
        bare = spec.model.split("(")[0].strip()
        return {"match_model": [bare], "key_tokens": [], "reject_tokens": [], "colours": [spec.colour]}
    return {
        "match_model": e.get("match_model") or [e["model"]],
        "key_tokens": e.get("key_tokens", []),
        "reject_tokens": e.get("reject_tokens", []),
        "colours": e["colours"],
    }
