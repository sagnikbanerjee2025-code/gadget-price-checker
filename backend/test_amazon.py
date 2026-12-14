"""Step-1 smoke test: one live TinyFish run against Amazon.in.

Run from the backend/ folder:  python test_amazon.py ["optional query"]
"""
import asyncio
import sys
from datetime import datetime

from app.tinyfish_client import check_amazon

QUERY = "Apple iPhone 16 128GB Black"


def _progress(run: dict) -> None:
    print(f"[{datetime.now():%H:%M:%S}] run {run.get('run_id')} -> {run.get('status')}", flush=True)


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # Windows console: print ₹ safely
    query = sys.argv[1] if len(sys.argv) > 1 else QUERY
    print(f"Checking Amazon.in for: {query}  (live browser run, usually 2-6 minutes)")
    result = await check_amazon(query, on_status=_progress)
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
