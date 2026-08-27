"""HTTP layer: a small FastAPI app that drives compressor.py from the browser."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import compressor as C

INPUT_DIR = Path(os.environ.get("INPUT_DIR", "/data/input")).resolve()
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data/output")).resolve()
STATIC_DIR = Path(__file__).parent / "static"

INPUT_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="MediaShrink", docs_url="/api/docs", redoc_url=None)


# --------------------------------------------------------------------------
# Job bookkeeping
# --------------------------------------------------------------------------


class Job:
    def __init__(self, files: list, settings: C.Settings):
        self.id = uuid.uuid4().hex[:12]
        self.settings = settings
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.status = "queued"          # queued | running | done | cancelled
        self.started = time.time()
        self.finished: Optional[float] = None
        self.current = ""
        self.current_progress = 0.0
        self.done_count = 0
        self.total = len(files)
        self.queue = list(files)
        self.results: list = []

    def snapshot(self) -> dict:
        with self.lock:
            written = [r for r in self.results
                       if r.action in ("compressed", "copied")]
            in_b = sum(r.in_bytes for r in written)
            out_b = sum(r.out_bytes for r in written)
            return {
                "id": self.id,
                "status": self.status,
                "total": self.total,
                "done": self.done_count,
                "current": self.current,
                "current_progress": round(self.current_progress, 3),
                "elapsed": round((self.finished or time.time()) - self.started, 1),
                "bytes_in": in_b,
                "bytes_out": out_b,
                "results": [asdict(r) for r in self.results],
            }


JOBS: dict = {}


def run_job(job: Job) -> None:
    job.status = "running"

    def worker(rel: str):
        def progress(p: float):
            job.current_progress = p
        return C.process_file(INPUT_DIR, OUTPUT_DIR, rel, job.settings,
                              progress, job.cancel)

    if job.settings.workers <= 1:
        for rel in job.queue:
            if job.cancel.is_set():
                break
            job.current, job.current_progress = rel, 0.0
            r = worker(rel)
            with job.lock:
                job.results.append(r)
                job.done_count += 1
            job.current_progress = 1.0
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=job.settings.workers) as pool:
            futures = {pool.submit(worker, rel): rel for rel in job.queue}
            for fut in as_completed(futures):
                r = fut.result()
                with job.lock:
                    job.results.append(r)
                    job.done_count += 1
                    job.current = futures[fut]
                    job.current_progress = job.done_count / max(1, job.total)

    job.current = ""
    job.finished = time.time()
    job.status = "cancelled" if job.cancel.is_set() else "done"


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def safe_join(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if root not in p.parents and p != root:
        raise HTTPException(400, "path escapes the mounted folder")
    return p


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/env")
def env():
    return {
        "ffmpeg": C.ffmpeg_version(),
        "codecs": C.supported_video_codecs(),
        "encoders": {k: C.resolve_encoder(k) for k in C.ENCODER_CHOICES},
        "input_dir": str(INPUT_DIR),
        "output_dir": str(OUTPUT_DIR),
        "cpus": os.cpu_count() or 1,
        "defaults": asdict(C.Settings()),
    }


@app.get("/api/files")
def files(probe: bool = False):
    items = []
    for f in C.scan(INPUT_DIR):
        d = asdict(f)
        if probe and f.kind in ("video", "audio"):
            full = INPUT_DIR / f.rel
            info = C.classify(full)
            d.update(duration=info.duration, width=info.width,
                     height=info.height, codec=info.codec, mpeg4=info.mpeg4)
        items.append(d)
    return {"root": str(INPUT_DIR), "files": items}


@app.get("/api/inspect")
def inspect(path: str):
    src = safe_join(INPUT_DIR, path)
    if not src.is_file():
        raise HTTPException(404, "no such file in the input folder")
    info = C.classify(src)
    info.rel = path
    return asdict(info)


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...)):
    saved = []
    for uf in files:
        name = Path(uf.filename or "upload.bin").name
        dst = INPUT_DIR / name
        stem, suffix, n = dst.stem, dst.suffix, 1
        while dst.exists():
            dst = INPUT_DIR / f"{stem}-{n}{suffix}"
            n += 1
        with dst.open("wb") as out:
            while chunk := await uf.read(1 << 20):
                out.write(chunk)
        saved.append(dst.name)
    return {"saved": saved}


class JobRequest(BaseModel):
    settings: dict = {}
    files: Optional[list] = None


@app.post("/api/jobs")
def create_job(req: JobRequest):
    s = C.Settings.from_dict(req.settings)
    if req.files:
        rels = [r for r in req.files if (INPUT_DIR / r).is_file()]
    else:
        rels = [f.rel for f in C.scan(INPUT_DIR)]
    if not rels:
        raise HTTPException(400, "nothing to work on — the input folder is empty")
    job = Job(rels, s)
    JOBS[job.id] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return {"id": job.id, "total": job.total}


@app.get("/api/jobs/{job_id}")
def job_state(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "unknown job")
    return job.snapshot()


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "unknown job")
    job.cancel.set()
    return {"ok": True}


@app.get("/api/jobs/{job_id}/stream")
async def stream(job_id: str, request: Request):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "unknown job")

    async def gen():
        last = None
        while True:
            if await request.is_disconnected():
                break
            snap = job.snapshot()
            payload = json.dumps(snap)
            if payload != last:
                yield f"data: {payload}\n\n"
                last = payload
            if snap["status"] in ("done", "cancelled"):
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/api/output")
def output_files():
    items = []
    for p in sorted(OUTPUT_DIR.rglob("*")):
        if p.is_file() and not p.name.startswith("."):
            items.append({"rel": str(p.relative_to(OUTPUT_DIR)),
                          "size": p.stat().st_size})
    return {"root": str(OUTPUT_DIR), "files": items,
            "bytes": sum(i["size"] for i in items)}


@app.get("/api/download")
def download(path: str):
    p = safe_join(OUTPUT_DIR, path)
    if not p.is_file():
        raise HTTPException(404, "no such file in the output folder")
    return FileResponse(p, filename=p.name)


@app.delete("/api/output")
def clear_output():
    removed = 0
    for p in sorted(OUTPUT_DIR.rglob("*"), reverse=True):
        try:
            if p.is_file():
                p.unlink()
                removed += 1
            elif p.is_dir():
                p.rmdir()
        except OSError:
            pass
    return {"removed": removed}


@app.get("/healthz")
def healthz():
    return JSONResponse({"ok": True, "ffmpeg": bool(C.available_encoders())})
