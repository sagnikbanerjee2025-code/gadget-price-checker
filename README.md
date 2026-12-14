# Gadget Price Checker

Compares live prices for a phone or laptop across Amazon, Flipkart, Croma and Reliance Digital, bank offers included. It uses TinyFish web agents. Built for the TinyFish x GDG Build Day bounty.

**Status: Step 1.** The project is set up and runs one live Amazon.in extraction.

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

- `POST /api/check` with body `{"q": "Apple iPhone 16 128GB Black", "pincode": "560001"}` (pincode optional) returns a job with its `job_id`.
- `GET /api/check/{job_id}` returns each retailer's `state` (`queued` / `running` / `done` / `failed`), its live `streaming_url` while running, and its `result` once finished.

## Agent guardrails

The agent never logs in, never adds to cart and never buys. If it hits a captcha or bot check, it stops and reports `status: "blocked"`. Prices are never hardcoded: every number comes from the live page.
