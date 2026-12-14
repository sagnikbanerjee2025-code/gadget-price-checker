# Gadget Price Checker

Compares live prices for a phone or laptop across Amazon, Flipkart, Croma and Reliance Digital, bank offers included. It uses TinyFish web agents. Built for the TinyFish x GDG Build Day bounty.

**Status:** all four retailers, a pricing engine (bank offers, effective price, recommendation), a structured product picker, and vague-query protection.

## How it talks to TinyFish

| Call | Purpose |
| --- | --- |
| `POST https://agent.tinyfish.ai/v1/automation/run-async` | Start a web-agent run (`url`, `goal`, `output_schema`, `browser_profile`, `proxy_config`, `agent_config`). Returns `run_id` right away. |
| `GET /v1/runs/{run_id}` | Poll the run. Status goes `PENDING` → `RUNNING` → `COMPLETED` / `FAILED` / `CANCELLED`, and `result` holds the JSON. |
| `POST /v1/runs/{run_id}/cancel` | Cancel a run if polling times out. |

Auth is the `X-API-Key` header. We send raw HTTP with `httpx` because the official `tinyfish` Python SDK needs Python 3.11 or newer.

## Setup (Windows PowerShell)

```powershell
cd gadget-price-checker
Copy-Item .env.example .env        # then put your key in .env: TINYFISH_API_KEY=...
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt
```

Get an API key at https://agent.tinyfish.ai/api-keys. The key is read **only** from `.env` in the project root.

## Run the Step-1 test

```powershell
cd backend
python test_amazon.py                                  # default: "Apple iPhone 16 128GB Black"
python test_amazon.py "Samsung Galaxy S24 256GB Onyx Black"
```

A run takes a few minutes. The test prints the run status while it waits, then the `RetailerResult` JSON with `retrieved_at`.

## Run all four retailers (Step 2)

```powershell
cd backend
python test_all.py                                     # Amazon, Flipkart, Croma, Reliance Digital
python test_all.py "Apple iPhone 16 128GB Black" --pincode 560001
```

Each retailer is two TinyFish runs:

- **FIND:** searches the site, tries alternative queries, opens the likely listings, and returns the product URL plus up to 3 candidates with confidence scores.
- **EXTRACT:** starts on that URL and reads price, MRP, seller, stock, delivery and every offer.

If FIND's best match is below 0.7 confidence, EXTRACT is skipped and the result is `failed`, with the candidates listed.

At most 2 retailers run at once (the account limit) and the rest queue. To check only some retailers, use `--retailers amazon,flipkart,croma`. The test prints a summary table and saves the full JSON to `backend/runs/`.

## Run the API

```powershell
cd backend
uvicorn app.main:app --reload
```

Then open http://127.0.0.1:8000/ for the web UI.

| Endpoint | What it does |
| --- | --- |
| `GET /api/catalog` | Phones and laptops for the picker: brand, model, storage (+RAM) options and colours. No prices. |
| `POST /api/check` | Starts a job and returns it with its `job_id`. See the bodies below. |
| `GET /api/check/{job_id}` | Each retailer's `state` (`queued` / `running` / `done` / `failed`), its live `streaming_url` while running, and its priced `result` once finished, plus the job's `recommendation`. |
| `GET /api/runs/latest` | The newest saved job from `backend/runs/`, re-priced. Read-only; no TinyFish call. |

`POST /api/check` takes one of two bodies. **Exact product (preferred)**, from the catalog:

```json
{"spec": {"category": "phone", "brand": "Apple", "model": "iPhone 17", "storage": "256GB", "colour": "Mist Blue"},
 "pincode": "560001", "cards": [{"bank": "HDFC", "type": "credit"}], "budget": 85000}
```

Laptops, and phones listed with RAM, also need `"ram": "16GB"`. A spec that isn't in the catalog is rejected with a 422 that lists the valid options. The job's `query` becomes the canonical name, e.g. `Apple iPhone 17 256GB Mist Blue`. The FIND/EXTRACT goals list each field, and every listing is scored field by field:

- Model, including suffixes: iPhone 17 ≠ 17 Pro ≠ 17e.
- Processor/chip, for laptops.
- Storage and RAM.
- Colour.

**Free text (fallback):** `{"q": "Apple iPhone 16 128GB Black"}`. `pincode`, `cards` and `budget` are optional in both forms.

## Pricing and recommendation

- **Effective price** = listed price − the single largest instant bank discount you're eligible for, with the offer's cap applied. EMI-only, cashback, No Cost EMI, exchange and GST offers are never subtracted; they're listed separately. With no cards given, the best named-bank offer counts as "potentially eligible" and the `basis` text says so.
- **`match_confidence`** is our own score that the listing is the requested product. It is capped by the agent's own confidence. Below 0.7, the listing is not compared.
- **Best deal** = the lowest effective price among in-stock listings that match. Ties go to the retailer's own seller, then to the earlier delivery. Trade-offs list third-party sellers, slower delivery, an unverified cap and budget overruns.

### Vague queries are never ranked

A free-text query is checked first. A model only counts if one of its words has a digit (`16`, `s25`, `m4`); "Apple iPhone" names a whole family. If the query has no model or no storage:

- the job gets `query_ambiguous: true` and `missing_fields`, e.g. `["model", "storage", "colour"]`;
- every listing's `match_confidence` is capped at 0.5, with a warning `ambiguous_query: picked <listing>, but the query didn't specify <missing>`;
- there is no best deal and no lowest price. The summary says *"Query too vague to compare fairly — specify model, storage and colour"* and lists what each retailer picked.

Listings can also differ in something the query left open (e.g. one retailer picked Black and another White, or 12GB vs 16GB RAM). Those are different variants, so they are never ranked against each other either.

In the UI, the product picker is the default:

1. Choose Phone or Laptop, then Brand, Model, Storage, RAM (shown when the model has RAM options) and Colour.
2. Before you submit, the UI shows the exact product name it will check.
3. To search for anything else, choose **Other — type your own**. If your text has no storage or colour, a "Vague queries can match the wrong variant" warning appears, and you must click **Check anyway** to continue.

### Catalog

The catalog lives in `backend/app/catalog.json` (7 phones, 8 laptops). It holds models, storage/RAM options and colours as Amazon.in and Flipkart listed them on 2026-12-14. It has no prices. Each laptop entry also has:

- `match_model`: the name forms retailers use, e.g. "TUF A15" for "TUF Gaming A15";
- `key_tokens`: the processor or chip that must appear in the listing title;
- `reject_tokens`: words that mark a different product, e.g. "15 inch" for the 13-inch MacBook Air.

To add a product, add an entry and run the tests. They check that every combination is valid and that the catalog contains no prices.

## Tests

```powershell
cd backend
python -m unittest discover -s tests -v
```

The tests are offline: they make no TinyFish calls. They cover:

- the pricing rules and match scoring;
- the "Apple iphone" ambiguity case and mixed-variant handling;
- spec matching on real retailer titles;
- the catalog;
- the API, run with a stub job store;
- invariants on every saved run in `backend/runs/`.

## Agent guardrails

The agent never logs in, never adds to cart and never buys. If it hits a captcha or bot check, it stops and reports `status: "blocked"`. Prices are never hardcoded: every number comes from the live page.
