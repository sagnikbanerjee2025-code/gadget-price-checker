from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .catalog import load_catalog, validate_spec
from .jobs import load_latest_job, store
from .schemas import CheckRequest, Job

app = FastAPI(title="Gadget Price Checker")


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/catalog")
async def catalog():
    """Phones and laptops for the product picker: brand, model, storage/RAM options, colours. No prices."""
    return load_catalog()


@app.post("/api/check", response_model=Job, status_code=202)
async def start_check(req: CheckRequest):
    """Start a check across all retailers. Poll GET /api/check/{job_id} for progress.

    Body: {"spec": {category, brand, model, ram?, storage, colour}} (exact, from /api/catalog), or {"q": "..."}
    free text. If both are given, spec wins. A vague q (no model or storage) still runs but is never ranked."""
    if req.spec is not None:
        errors = validate_spec(req.spec)
        if errors:
            raise HTTPException(status_code=422, detail="; ".join(errors))
        return store.start("", req.pincode, cards=req.cards, budget=req.budget, spec=req.spec)
    return store.start(req.q.strip(), req.pincode, cards=req.cards, budget=req.budget)


@app.get("/api/check/{job_id}", response_model=Job)
async def get_check(job_id: str):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


# ---- Frontend support --------------------------------------------------------

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_RUNS_DIR = _BACKEND_DIR / "runs"
_FRONTEND_DIR = _BACKEND_DIR.parent / "frontend"


@app.get("/api/runs/latest")
async def latest_run():
    """The most recently saved job in backend/runs/ (read-only, no TinyFish call), for a demo fallback.

    Body: the Job JSON, re-priced with the current pricing engine, plus `saved_file` and
    `saved_at` (ISO timestamp the file was saved). The file name is also in X-Saved-File.
    """
    try:
        found = load_latest_job(_RUNS_DIR)
    except (OSError, ValueError) as e:  # unreadable / invalid JSON
        raise HTTPException(status_code=500, detail=f"could not read the latest saved run: {e}")
    if found is None:
        raise HTTPException(status_code=404, detail="no saved runs in backend/runs/")
    path, job = found
    saved_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    data = {**job.model_dump(mode="json"), "saved_file": path.name, "saved_at": saved_at}
    return JSONResponse(data, headers={"X-Saved-File": path.name, "X-Saved-At": saved_at})


# Keep this LAST: a mount at "/" matches every path, so routes declared after it are unreachable.
if _FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=_FRONTEND_DIR, html=True), name="frontend")
