"""Live test: one product across Amazon, Flipkart, Croma and Reliance Digital.

Run from the backend/ folder:
    python test_all.py                                   # "Apple iPhone 16 128GB Black", all four
    python test_all.py "Some product" --pincode 560001
    python test_all.py --pincode 632014 --retailers amazon,flipkart,croma

Each retailer is two TinyFish runs (FIND, then EXTRACT). At most 2 retailers run
at a time; the rest queue. Full JSON is saved to backend/runs/.
"""
import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

from app.jobs import ALL_RETAILERS, new_job, run_job, save_job
from app.schemas import Job

QUERY = "Apple iPhone 16 128GB Black"
RUNS_DIR = Path(__file__).parent / "runs"


def _fmt_price(v):
    return f"₹{v:,.0f}" if v is not None else "-"


def _fmt(v):
    return "-" if v is None else str(v)


def summary_table(job: Job) -> str:
    headers = ["retailer", "status", "listed_price", "mrp", "seller", "seller_is_retailer",
               "offers", "find_conf", "steps", "duration"]
    rows = []
    for p in job.retailers:
        r = p.result
        dur = p.duration_seconds if p.duration_seconds is not None else (r.duration_seconds if r else None)
        steps = "-"
        if r and r.runs:
            steps = "+".join(_fmt(x.num_of_steps) for x in r.runs)
        rows.append([
            p.retailer,
            r.status.value if r else p.state.value,
            _fmt_price(r.listed_price) if r else "-",
            _fmt_price(r.mrp) if r else "-",
            (r.seller or "-")[:28] if r else "-",
            _fmt(r.seller_is_retailer) if r else "-",
            str(len(r.offers)) if r else "-",
            f"{r.agent_match_confidence:.2f}" if r and r.agent_match_confidence is not None else "-",
            steps,
            f"{dur:.0f}s" if dur is not None else "-",
        ])
    widths = [max(len(h), *(len(row[i]) for row in rows)) for i, h in enumerate(headers)]
    line = lambda cells: "  ".join(c.ljust(w) for c, w in zip(cells, widths))
    out = [line(headers), line(["-" * w for w in widths])]
    out += [line(row) for row in rows]
    return "\n".join(out)


async def _watch(job: Job) -> None:
    last = None
    while True:
        snap = " | ".join(
            f"{p.retailer}:{p.state.value}" + (f"({p.phase})" if p.phase else "") for p in job.retailers
        )
        if snap != last:
            print(f"[{datetime.now():%H:%M:%S}] {snap}", flush=True)
            last = snap
        await asyncio.sleep(2)


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # Windows console: print ₹ safely
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="?", default=QUERY)
    ap.add_argument("--pincode", default=None)
    ap.add_argument("--retailers", default=",".join(ALL_RETAILERS),
                    help=f"comma-separated subset of: {', '.join(ALL_RETAILERS)}")
    args = ap.parse_args()
    retailers = [r.strip() for r in args.retailers.split(",") if r.strip()]
    unknown = set(retailers) - set(ALL_RETAILERS)
    if unknown:
        ap.error(f"unknown retailer(s): {', '.join(sorted(unknown))}")

    job = new_job(args.query, args.pincode, retailers)
    print(f"Checking {', '.join(retailers)} for: {args.query}"
          + (f" (pincode {args.pincode})" if args.pincode else ""))
    print("Each retailer = FIND run + EXTRACT run; max 2 retailers at a time.\n")

    watcher = asyncio.create_task(_watch(job))
    await run_job(job)
    watcher.cancel()

    total = (job.finished_at - job.created_at).total_seconds()
    print(f"\nFinished in {total / 60:.1f} min\n")
    print(summary_table(job))

    print()
    for p in job.retailers:
        r = p.result
        if r is None:
            continue
        print(f"{p.retailer}:")
        if r.status_reason:
            print(f"  - status_reason: {r.status_reason}")
        if r.offers_note:
            print(f"  - offers_note: {r.offers_note}")
        for w in r.warnings:
            print(f"  - WARNING {w}")
        for run in r.runs:
            print(f"  - {run.phase}: {run.status}, {_fmt(run.num_of_steps)} steps, "
                  f"https://agent.tinyfish.ai/runs/{run.run_id}")

    all_steps = [s for p in job.retailers if p.result for s in [p.result.total_steps] if s]
    if all_steps:
        print(f"\nTotal agent steps: {sum(all_steps)}")

    if job.recommendation:
        print(f"\nRecommendation: {job.recommendation.summary}")
        for t in job.recommendation.trade_offs:
            print(f"  - {t}")

    out = save_job(job, RUNS_DIR)
    print(f"Full JSON (with retrieved_at per retailer): {out}")


if __name__ == "__main__":
    asyncio.run(main())
