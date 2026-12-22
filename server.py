import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictInt
from starlette.background import BackgroundTask

from ocr_pipeline import PADDLE_SERVICE_URL, PipelineError, recognize, save_markdown
from task_queue import TaskRunner, TaskStore


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
OCR_IMAGES_DIR = STATIC_DIR / "ocr_images"
OCR_IMAGES_DIR.mkdir(exist_ok=True)
store = TaskStore(os.getenv("OCR_DATA_DIR", str(BASE_DIR / "ocr_data")))
runner = TaskRunner(store)


@asynccontextmanager
async def lifespan(app):
    await runner.start()
    try:
        yield
    finally:
        await runner.stop()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
vendor = Path(os.getenv("VENDOR_DIR", "/opt/vendor"))
if vendor.is_dir():
    app.mount("/vendor", StaticFiles(directory=vendor), name="vendor")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def read_root():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/models")
async def get_models():
    return {"data": [{"id": "PaddleOCR-VL-Pipeline"}]}


class OCRRequest(BaseModel):
    image: str
    useLayoutDetection: bool = True
    useDocUnwarping: bool = False
    useDocOrientationClassify: bool = False
    useChartRecognition: bool = False


class SourceSelection(BaseModel):
    source_id: UUID
    page_range: str | None = None


class StartJobRequest(BaseModel):
    sources: list[SourceSelection]
    useChartRecognition: bool = False
    useDocUnwarping: bool = False
    useDocOrientationClassify: bool = False


class ConcurrencyRequest(BaseModel):
    concurrency: StrictInt


@app.get("/api/settings/concurrency")
def concurrency_status():
    return store.concurrency_status()


@app.put("/api/settings/concurrency")
async def update_concurrency(request: ConcurrencyRequest):
    try:
        return await runner.set_concurrency(request.concurrency)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/ocr")
async def proxy_ocr(request: OCRRequest):
    """Retain the synchronous image API for existing clients."""
    options = {
        "useLayoutDetection": request.useLayoutDetection,
        "useDocUnwarping": request.useDocUnwarping,
        "useDocOrientationClassify": request.useDocOrientationClassify,
        "useChartRecognition": request.useChartRecognition,
    }
    try:
        async with httpx.AsyncClient() as client:
            results = await recognize(client, request.image, options)
        markdown = await asyncio.to_thread(save_markdown, results, OCR_IMAGES_DIR, "static/ocr_images")
        return {"markdown": markdown}
    except PipelineError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error


def require_job(job_id):
    job = store.summary(job_id.hex)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


def require_page(job_id, number):
    page = store.page(job_id.hex, number)
    if page is None:
        raise HTTPException(status_code=404, detail="页面不存在")
    return page


@app.put("/api/jobs/{job_id}")
def create_job(
    job_id: UUID,
    files: list[UploadFile] = File(...),
    useChartRecognition: bool = Form(False),
    useDocUnwarping: bool = Form(False),
    useDocOrientationClassify: bool = Form(False),
):
    options = {
        "useLayoutDetection": True,
        "useChartRecognition": useChartRecognition,
        "useDocUnwarping": useDocUnwarping,
        "useDocOrientationClassify": useDocOrientationClassify,
    }
    try:
        return store.create(job_id.hex, files, options)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/jobs/{job_id}")
def job_status(job_id: UUID):
    return require_job(job_id)


@app.put("/api/jobs/{job_id}/sources/{source_id}")
def upload_source(job_id: UUID, source_id: UUID, file: UploadFile = File(...)):
    try:
        return store.stage_source(job_id.hex, source_id.hex, file)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/jobs/{job_id}/sources")
def job_sources(job_id: UUID):
    job = require_job(job_id)
    return {"job": job, "sources": store.sources(job_id.hex)}


@app.delete("/api/jobs/{job_id}/sources")
def remove_sources(job_id: UUID, source_id: UUID | None = None):
    try:
        store.remove_sources(job_id.hex, source_id.hex if source_id is not None else None)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"removed": True}


@app.post("/api/jobs/{job_id}/start")
def start_job(job_id: UUID, request: StartJobRequest):
    selections = [(source.source_id.hex, source.page_range) for source in request.sources]
    options = {
        "useLayoutDetection": True,
        "useChartRecognition": request.useChartRecognition,
        "useDocUnwarping": request.useDocUnwarping,
        "useDocOrientationClassify": request.useDocOrientationClassify,
    }
    try:
        job = store.start(job_id.hex, selections, options)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if job is None:
        raise HTTPException(status_code=404, detail="请先上传文件")
    return job


@app.get("/api/jobs/{job_id}/pages")
def list_pages(
    job_id: UUID,
    status: Literal["all", "unfinished", "succeeded", "failed"] = "all",
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=50),
    include_markdown: bool = False,
):
    require_job(job_id)
    total, rows = store.list_pages(job_id.hex, status, offset, limit)
    pages = []
    for row in rows:
        page = {key: row[key] for key in (
            "number", "source_name", "source_page", "state", "attempts", "error",
            "started_at", "finished_at", "next_attempt_at", "duration",
        )}
        if include_markdown and row["state"] == "succeeded":
            prefix = f"api/jobs/{job_id.hex}/pages/{row['number']}/images/"
            text = store.markdown(row)
            image_dir = store.page_directory(row) / row["result_dir"] / "ocr_images"
            if image_dir.is_dir():
                for image in image_dir.iterdir():
                    text = text.replace(f"ocr_images/{image.name}", prefix + image.name)
            page["markdown"] = text
            page["preview_url"] = f"api/jobs/{job_id.hex}/pages/{row['number']}/preview"
        pages.append(page)
    return {"total": total, "pages": pages}


@app.get("/api/jobs/{job_id}/pages/{number}/preview")
def page_preview(job_id: UUID, number: int):
    path = store.preview(require_page(job_id, number))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="页面尚未渲染")
    return FileResponse(path)


@app.get("/api/jobs/{job_id}/pages/{number}/images/{filename}")
def page_image(job_id: UUID, number: int, filename: str):
    path = store.image(require_page(job_id, number), filename)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(path)


@app.post("/api/jobs/{job_id}/retry")
def retry_failed(job_id: UUID, number: int | None = Query(None, ge=1)):
    require_job(job_id)
    if number is not None:
        require_page(job_id, number)
    return {"retried": store.retry_failed(job_id.hex, number)}


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: UUID):
    require_job(job_id)
    store.resume(job_id.hex)
    return require_job(job_id)


@app.get("/api/jobs/{job_id}/download")
def download_job(job_id: UUID):
    require_job(job_id)
    exported = store.export(job_id.hex)
    if exported is None:
        raise HTTPException(status_code=409, detail="没有可下载的结果")
    path, filename, media_type = exported
    return FileResponse(
        path, filename=filename, media_type=media_type,
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


if __name__ == "__main__":
    import uvicorn

    print(f"Starting server... Target Pipeline: {PADDLE_SERVICE_URL}")
    uvicorn.run(app, host="0.0.0.0", port=8000)

