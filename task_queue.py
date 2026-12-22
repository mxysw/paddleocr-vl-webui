import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pymupdf

from ocr_pipeline import PipelineError, recognize, save_markdown


LOGGER = logging.getLogger(__name__)
PDF_LOCK = threading.Lock()
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_CONCURRENCY = max(1, int(os.getenv("OCR_CONCURRENCY", "1")))
MAX_CONCURRENCY = max(DEFAULT_CONCURRENCY, int(os.getenv("OCR_MAX_CONCURRENCY", "16")))
MAX_ATTEMPTS = max(1, int(os.getenv("OCR_MAX_ATTEMPTS", "2")))
RETRY_DELAY = max(0, float(os.getenv("OCR_RETRY_DELAY", "10")))
SERVICE_ERROR_LIMIT = 3


def pdf_page_count(source, name):
    try:
        with PDF_LOCK, pymupdf.open(source) as document:
            if document.needs_pass:
                raise ValueError(f"PDF 需要密码：{name}")
            if not document.page_count:
                raise ValueError(f"PDF 没有页面：{name}")
            return document.page_count
    except pymupdf.FileDataError:
        # Release the library's exception and file handle before removing a failed upload.
        pass
    raise ValueError(f"无法打开 PDF：{name}")


def source_filename(upload):
    name = Path((upload.filename or "").replace("\\", "/")).name
    suffix = Path(name).suffix.lower()
    if suffix not in IMAGE_EXTENSIONS | {".pdf"}:
        raise ValueError(f"不支持的文件格式：{name}")
    return name, suffix


def copy_source(upload, target, name, suffix):
    with target.open("wb") as output:
        shutil.copyfileobj(upload.file, output, length=1024 * 1024)
    if not target.stat().st_size:
        raise ValueError(f"文件为空：{name}")
    return pdf_page_count(target, name) if suffix == ".pdf" else 1


def selected_pages(source, page_range=None):
    name, path = source["name"], source["path"]
    if not source["is_pdf"]:
        if page_range:
            raise ValueError(f"图片不支持指定页码范围：{name}")
        return [(name, path, None)]

    count = source["page_count"]
    raw = (page_range or "").strip()
    if raw in ("", "all"):
        start, end = 1, count
    else:
        match = re.fullmatch(r"([1-9][0-9]*)(?:\s*-\s*([1-9][0-9]*))?", raw)
        if not match:
            raise ValueError(f"{name}：请输入有效的连续页码范围，例如 1-5")
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end <= count:
            raise ValueError(f"{name}：页码范围必须在 1 至 {count} 之间，且起始页不得大于结束页")
    return [(name, path, page) for page in range(start, end + 1)]


def source_metadata(source):
    return {
        "id": source["id"], "name": source["name"],
        "page_count": source["page_count"], "is_pdf": bool(source["is_pdf"]),
    }


class TaskStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.directories = self.root / "jobs"
        self.directories.mkdir(exist_ok=True)
        self.database = self.root / "queue.sqlite3"

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.database, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    directory TEXT NOT NULL,
                    name TEXT NOT NULL,
                    options TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    unavailable_streak INTEGER NOT NULL DEFAULT 0,
                    paused_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS pages (
                    job_id TEXT NOT NULL REFERENCES jobs(id),
                    number INTEGER NOT NULL,
                    source_name TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    source_page INTEGER,
                    state TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    started_at REAL,
                    finished_at REAL,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    duration REAL NOT NULL DEFAULT 0,
                    result_dir TEXT,
                    PRIMARY KEY (job_id, number)
                );
                CREATE INDEX IF NOT EXISTS pages_queue ON pages(state, next_attempt_at, job_id, number);
                CREATE TABLE IF NOT EXISTS job_sources (
                    job_id TEXT NOT NULL REFERENCES jobs(id),
                    id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    path TEXT NOT NULL,
                    page_count INTEGER NOT NULL,
                    is_pdf INTEGER NOT NULL,
                    PRIMARY KEY (job_id, id)
                );
                CREATE TABLE IF NOT EXISTS settings (
                    name TEXT PRIMARY KEY,
                    value INTEGER NOT NULL
                );
            """)
            conn.execute("INSERT OR IGNORE INTO settings (name, value) VALUES ('ocr_concurrency', ?)",
                         (DEFAULT_CONCURRENCY,))
            conn.execute("UPDATE settings SET value=MIN(MAX(value, 1), ?) WHERE name='ocr_concurrency'",
                         (MAX_CONCURRENCY,))
            # A stopped process cannot finish its in-flight request. Keep all committed pages.
            conn.execute("""
                UPDATE pages SET state='pending', attempts=MAX(0, attempts-1),
                    started_at=NULL, next_attempt_at=0, error='上次服务退出，等待恢复处理'
                WHERE state='running'
            """)

    def _concurrency_status(self, conn):
        target = conn.execute("SELECT value FROM settings WHERE name='ocr_concurrency'").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM pages WHERE state='running'").fetchone()[0]
        return {"concurrency": target, "active_concurrency": active, "max_concurrency": MAX_CONCURRENCY}

    def concurrency_status(self):
        with self.connect() as conn:
            return self._concurrency_status(conn)

    def set_concurrency(self, value):
        if type(value) is not int or not 1 <= value <= MAX_CONCURRENCY:
            raise ValueError(f"并发数必须是 1 至 {MAX_CONCURRENCY} 之间的整数")
        with self.connect() as conn:
            conn.execute("UPDATE settings SET value=? WHERE name='ocr_concurrency'", (value,))
            return self._concurrency_status(conn)

    def create(self, job_id, files, options):
        existing = self.summary(job_id)
        if existing:
            if existing["draft"]:
                raise ValueError("任务正在选择页码，请使用开始解析接口")
            return existing
        if not files:
            raise ValueError("请先选择文件")

        directory = self.directories / uuid4().hex
        directory.mkdir()
        registered = False
        try:
            sources = directory / "sources"
            sources.mkdir()
            pages = []
            names = []
            for index, upload in enumerate(files, 1):
                name, suffix = source_filename(upload)
                relative = f"sources/{index}{suffix}"
                source = directory / relative
                count = copy_source(upload, source, name, suffix)
                names.append(name)
                pages.extend(selected_pages({
                    "name": name, "path": relative, "is_pdf": suffix == ".pdf", "page_count": count,
                }))

            label = names[0] if len(names) == 1 else f"{names[0]} 等 {len(names)} 个文件"
            inserted = False
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone():
                    conn.execute(
                        "INSERT INTO jobs (id, directory, name, options, created_at) VALUES (?, ?, ?, ?, ?)",
                        (job_id, directory.name, label, json.dumps(options), time.time()),
                    )
                    conn.executemany("""
                        INSERT INTO pages (job_id, number, source_name, source_path, source_page)
                        VALUES (?, ?, ?, ?, ?)
                    """, ((job_id, number, *page) for number, page in enumerate(pages, 1)))
                    inserted = True
            registered = inserted
            result = self.summary(job_id)
            if result["draft"]:
                raise ValueError("任务正在选择页码，请使用开始解析接口")
            return result
        finally:
            if not registered:
                try:
                    shutil.rmtree(directory)
                except OSError:
                    LOGGER.exception("Could not remove an unregistered upload: %s", directory)

    def stage_source(self, job_id, source_id, upload):
        """Upload an original once and inspect its page count before queuing OCR."""
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM job_sources WHERE job_id=? AND id=?", (job_id, source_id)
            ).fetchone()
        if existing is not None:
            return source_metadata(existing)

        name, suffix = source_filename(upload)
        target = None
        new_directory = None
        registered = False
        try:
            with tempfile.TemporaryDirectory(dir=self.root, prefix="upload-") as staging:
                temporary = Path(staging) / f"source{suffix}"
                page_count = copy_source(upload, temporary, name, suffix)
                with self.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    existing = conn.execute(
                        "SELECT * FROM job_sources WHERE job_id=? AND id=?", (job_id, source_id)
                    ).fetchone()
                    if existing is not None:
                        return source_metadata(existing)
                    if conn.execute("SELECT 1 FROM pages WHERE job_id=? LIMIT 1", (job_id,)).fetchone():
                        raise ValueError("任务已开始，不能继续添加文件")
                    job = conn.execute("SELECT directory FROM jobs WHERE id=?", (job_id,)).fetchone()
                    if job is None:
                        new_directory = self.directories / uuid4().hex
                        new_directory.mkdir()
                        directory = new_directory
                        conn.execute(
                            "INSERT INTO jobs (id, directory, name, options, created_at) VALUES (?, ?, ?, ?, ?)",
                            (job_id, directory.name, name, "{}", time.time()),
                        )
                    else:
                        directory = self.directories / job["directory"]
                    relative = f"sources/{uuid4().hex}{suffix}"
                    target = directory / relative
                    target.parent.mkdir(exist_ok=True)
                    temporary.replace(target)
                    conn.execute("""
                        INSERT INTO job_sources (job_id, id, name, path, page_count, is_pdf)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (job_id, source_id, name, relative, page_count, suffix == ".pdf"))
                registered = True
            return {"id": source_id, "name": name, "page_count": page_count, "is_pdf": suffix == ".pdf"}
        finally:
            if not registered:
                if target is not None:
                    target.unlink(missing_ok=True)
                if new_directory is not None:
                    shutil.rmtree(new_directory, ignore_errors=True)

    def sources(self, job_id):
        with self.connect() as conn:
            return [source_metadata(row) for row in conn.execute(
                "SELECT * FROM job_sources WHERE job_id=? ORDER BY rowid", (job_id,)
            )]

    def remove_sources(self, job_id, source_id=None):
        """Release staged originals; submitted page tasks keep their input files."""
        directory = None
        paths = []
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute("SELECT directory FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                return
            if conn.execute("SELECT 1 FROM pages WHERE job_id=? LIMIT 1", (job_id,)).fetchone():
                raise ValueError("任务已开始，无法移除已提交的文件")
            condition = " AND id=?" if source_id is not None else ""
            params = (job_id, source_id) if source_id is not None else (job_id,)
            paths = [self.directories / job["directory"] / row["path"] for row in conn.execute(
                f"SELECT path FROM job_sources WHERE job_id=?{condition}", params
            )]
            conn.execute(f"DELETE FROM job_sources WHERE job_id=?{condition}", params)
            if not conn.execute("SELECT 1 FROM job_sources WHERE job_id=?", (job_id,)).fetchone():
                conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
                directory = self.directories / job["directory"]
        try:
            if directory is not None:
                shutil.rmtree(directory)
            else:
                for path in paths:
                    path.unlink(missing_ok=True)
        except OSError:
            LOGGER.exception("Could not remove staged files for %s", job_id)

    def start(self, job_id, selections, options):
        """Create all selected page tasks in one transaction after range validation."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone():
                return None
            if not conn.execute("SELECT 1 FROM pages WHERE job_id=? LIMIT 1", (job_id,)).fetchone():
                sources = {row["id"]: row for row in conn.execute(
                    "SELECT * FROM job_sources WHERE job_id=?", (job_id,)
                )}
                selected_ids = [source_id for source_id, _ in selections]
                if not selected_ids or len(selected_ids) != len(sources) or set(selected_ids) != set(sources):
                    raise ValueError("请选择所有已上传文件的解析范围")
                pages = []
                names = []
                for source_id, page_range in selections:
                    source = sources[source_id]
                    pages.extend(selected_pages(source, page_range))
                    names.append(source["name"])
                label = names[0] if len(names) == 1 else f"{names[0]} 等 {len(names)} 个文件"
                conn.execute("UPDATE jobs SET name=?, options=?, created_at=? WHERE id=?",
                             (label, json.dumps(options), time.time(), job_id))
                conn.executemany("""
                    INSERT INTO pages (job_id, number, source_name, source_path, source_page)
                    VALUES (?, ?, ?, ?, ?)
                """, ((job_id, number, *page) for number, page in enumerate(pages, 1)))
        return self.summary(job_id)

    def summary(self, job_id):
        with self.connect() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                return None
            counts = dict.fromkeys(("pending", "running", "retry_wait", "succeeded", "failed"), 0)
            for row in conn.execute("SELECT state, COUNT(*) FROM pages WHERE job_id=? GROUP BY state", (job_id,)):
                counts[row[0]] = row[1]
            average, latest = conn.execute(
                "SELECT AVG(duration), MAX(number) FROM pages WHERE job_id=? AND state='succeeded'", (job_id,)
            ).fetchone()
            concurrency = self._concurrency_status(conn)
        total = sum(counts.values())
        remaining = counts["pending"] + counts["running"] + counts["retry_wait"]
        return {
            "id": job_id,
            "name": job["name"],
            "created_at": job["created_at"],
            "server_time": time.time(),
            "counts": counts,
            "total": total,
            "latest_succeeded_number": latest,
            "draft": total == 0,
            "remaining": remaining,
            "paused_reason": job["paused_reason"] if remaining else None,
            "average_seconds": average,
            "estimated_seconds": remaining * average / concurrency["concurrency"] if average is not None and not job["paused_reason"] else None,
            "max_attempts": MAX_ATTEMPTS,
            **concurrency,
        }

    def list_pages(self, job_id, status, offset, limit):
        condition = {
            "all": "1=1",
            "unfinished": "state IN ('pending', 'running', 'retry_wait')",
            "failed": "state='failed'",
            "succeeded": "state='succeeded'",
        }[status]
        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM pages WHERE job_id=? AND {condition}", (job_id,)
            ).fetchone()[0]
            rows = conn.execute(f"""
                SELECT p.*, j.directory FROM pages p JOIN jobs j ON j.id=p.job_id
                WHERE job_id=? AND {condition} ORDER BY number ASC LIMIT ? OFFSET ?
            """, (job_id, limit, offset)).fetchall()
        return total, rows

    def page(self, job_id, number):
        with self.connect() as conn:
            return conn.execute("""
                SELECT p.*, j.directory FROM pages p JOIN jobs j ON j.id=p.job_id
                WHERE job_id=? AND number=?
            """, (job_id, number)).fetchone()

    def claim(self):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Read the limit and claim the next page in the same write transaction.
            # A decrease takes effect before the next claim; already running pages finish normally.
            concurrency = self._concurrency_status(conn)
            if concurrency["active_concurrency"] >= concurrency["concurrency"]:
                return None
            row = conn.execute("""
                SELECT p.*, j.directory, j.options FROM pages p JOIN jobs j ON j.id=p.job_id
                WHERE p.state IN ('pending', 'retry_wait') AND p.next_attempt_at<=?
                    AND j.paused_reason IS NULL
                ORDER BY j.created_at, p.number LIMIT 1
            """, (time.time(),)).fetchone()
            if row is None:
                return None
            page = dict(row)
            page["attempts"] += 1
            page["started_at"] = time.time()
            conn.execute("""
                UPDATE pages SET state='running', attempts=?, started_at=?, finished_at=NULL
                WHERE job_id=? AND number=?
            """, (page["attempts"], page["started_at"], page["job_id"], page["number"]))
            return page

    def finish(self, page, error=None, result_dir=None):
        now = time.time()
        if error is None:
            state = "succeeded"
        elif isinstance(error, PipelineError) and error.retryable and page["attempts"] < MAX_ATTEMPTS:
            state = "retry_wait"
        else:
            state = "failed"
        retry_at = now + RETRY_DELAY if state == "retry_wait" else 0
        unavailable = isinstance(error, PipelineError) and error.unavailable
        with self.connect() as conn:
            cursor = conn.execute("""
                UPDATE pages SET state=?, error=?, started_at=NULL, finished_at=?, next_attempt_at=?,
                    duration=duration+?, result_dir=? WHERE job_id=? AND number=?
                    AND state='running' AND started_at=?
            """, (
                state, str(error) if error else None, now, retry_at,
                now - page["started_at"], result_dir, page["job_id"], page["number"], page["started_at"],
            ))
            if not cursor.rowcount:
                return
            if unavailable:
                conn.execute("""
                    UPDATE jobs SET unavailable_streak=unavailable_streak+1,
                        paused_reason=CASE WHEN unavailable_streak+1>=? THEN ? ELSE paused_reason END
                    WHERE id=?
                """, (SERVICE_ERROR_LIMIT, str(error), page["job_id"]))
            else:
                conn.execute("UPDATE jobs SET unavailable_streak=0 WHERE id=?", (page["job_id"],))

    def retry_failed(self, job_id, number=None):
        condition = " AND number=?" if number is not None else ""
        parameters = (job_id, number) if number is not None else (job_id,)
        with self.connect() as conn:
            cursor = conn.execute(f"""
                UPDATE pages SET state='pending', attempts=0, error=NULL, started_at=NULL,
                    finished_at=NULL, next_attempt_at=0, duration=0
                WHERE job_id=? AND state='failed'{condition}
            """, parameters)
            return cursor.rowcount

    def resume(self, job_id):
        with self.connect() as conn:
            conn.execute("UPDATE jobs SET paused_reason=NULL, unavailable_streak=0 WHERE id=?", (job_id,))

    def page_directory(self, page):
        return self.directories / page["directory"] / "pages" / str(page["number"])

    def preview(self, page):
        if page["source_page"] is None:
            return self.directories / page["directory"] / page["source_path"]
        return self.page_directory(page) / "preview.jpg"

    def render(self, page):
        preview = self.preview(page)
        if not preview.exists():
            source = self.directories / page["directory"] / page["source_path"]
            if page["source_page"] is None:
                raise FileNotFoundError(f"原始文件不存在：{page['source_name']}")
            preview.parent.mkdir(parents=True, exist_ok=True)
            with PDF_LOCK, pymupdf.open(source) as document:
                pdf_page = document.load_page(page["source_page"] - 1)
                pixmap = pdf_page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                rendered = pixmap.tobytes("jpeg", jpg_quality=90)
            temporary = preview.with_name(f".{uuid4().hex}.tmp")
            try:
                temporary.write_bytes(rendered)
                temporary.replace(preview)
            finally:
                temporary.unlink(missing_ok=True)
        return preview.read_bytes()

    def save_result(self, page, results):
        directory = self.page_directory(page) / f"result-{uuid4().hex}"
        directory.mkdir(parents=True)
        try:
            markdown = save_markdown(results, directory / "ocr_images", "ocr_images")
            (directory / "result.md").write_text(markdown, encoding="utf-8")
        except Exception:
            shutil.rmtree(directory)
            raise
        return directory.name

    def markdown(self, page):
        return (self.page_directory(page) / page["result_dir"] / "result.md").read_text(encoding="utf-8")

    def image(self, page, filename):
        if not page["result_dir"] or Path(filename).name != filename:
            return None
        return self.page_directory(page) / page["result_dir"] / "ocr_images" / filename

    def export(self, job_id):
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT p.*, j.directory FROM pages p JOIN jobs j ON j.id=p.job_id
                WHERE job_id=? AND state='succeeded' ORDER BY number
            """, (job_id,)).fetchall()
        if not rows:
            return None

        # Capture the successful page list once: pages finished later appear in the next download.
        with tempfile.NamedTemporaryFile(dir=self.root, suffix=".md", delete=False) as output:
            markdown_path = Path(output.name)
        archive_path = None
        try:
            images = []
            with markdown_path.open("w", encoding="utf-8") as output:
                output.write(f"# OCR 识别结果\n\n- 已完成页数/文件数：{len(rows)}\n\n---\n\n")
                for index, page in enumerate(rows, 1):
                    number = page["number"]
                    label = page["source_name"]
                    if page["source_page"] is not None:
                        label += f" (第 {page['source_page']} 页)"
                    output.write(f"<!-- 页面 {number}: {label.replace('--', '—')} -->\n\n")
                    text = self.markdown(page)
                    image_dir = self.page_directory(page) / page["result_dir"] / "ocr_images"
                    if image_dir.is_dir():
                        for file in image_dir.iterdir():
                            relative = f"ocr_images/{number}/{file.name}"
                            text = text.replace(f"ocr_images/{file.name}", relative)
                            images.append((file, relative))
                    output.write(text)
                    if index < len(rows):
                        output.write("\n---\n\n")
            name = f"ocr_results_{len(rows)}pages"
            if not images:
                return markdown_path, f"{name}.md", "text/markdown"
            with tempfile.NamedTemporaryFile(dir=self.root, suffix=".zip", delete=False) as output:
                archive_path = Path(output.name)
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.write(markdown_path, "README.md", compress_type=zipfile.ZIP_DEFLATED)
                for image, relative in images:
                    archive.write(image, relative)
            markdown_path.unlink()
            return archive_path, f"{name}.zip", "application/zip"
        except Exception:
            markdown_path.unlink(missing_ok=True)
            if archive_path:
                archive_path.unlink(missing_ok=True)
            raise


class TaskRunner:
    def __init__(self, store):
        self.store = store
        self.workers = set()
        self.scheduler = None

    async def start(self):
        self.store.initialize()
        self.client = httpx.AsyncClient()
        self.wake = asyncio.Event()
        self.scheduler = asyncio.create_task(self.run())

    async def stop(self):
        self.scheduler.cancel()
        await asyncio.gather(self.scheduler, return_exceptions=True)
        workers = list(self.workers)
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await self.client.aclose()

    async def set_concurrency(self, value):
        status = await asyncio.to_thread(self.store.set_concurrency, value)
        self.wake.set()
        return status

    def worker_finished(self, worker):
        self.workers.discard(worker)
        if not worker.cancelled():
            try:
                worker.result()
            except Exception:
                LOGGER.exception("OCR page worker failed")
        self.wake.set()

    async def run(self):
        while True:
            try:
                page = await asyncio.to_thread(self.store.claim)
            except sqlite3.Error:
                LOGGER.exception("Could not read the task queue")
                await asyncio.sleep(2)
                continue
            if page is None:
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
                self.wake.clear()
                continue
            worker = asyncio.create_task(self.process_page(page))
            self.workers.add(worker)
            worker.add_done_callback(self.worker_finished)

    async def process_page(self, page):
        error = None
        result_dir = None
        try:
            image = await asyncio.to_thread(self.store.render, page)
            results = await recognize(self.client, image, json.loads(page["options"]))
            result_dir = await asyncio.to_thread(self.store.save_result, page, results)
        except Exception as exc:
            LOGGER.warning("Job %s page %s attempt %s: %s", page["job_id"], page["number"], page["attempts"], exc)
            error = exc
        while True:
            try:
                await asyncio.to_thread(self.store.finish, page, error, result_dir)
                break
            except sqlite3.Error:
                LOGGER.exception("Could not persist the page result")
                await asyncio.sleep(2)
