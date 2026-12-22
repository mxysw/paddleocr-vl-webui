import asyncio
import base64
import os
import re
from pathlib import Path
from uuid import uuid4

import httpx


PADDLE_SERVICE_URL = os.getenv("PADDLE_SERVICE_URL", "http://localhost:8080/layout-parsing")
OCR_TIMEOUT = max(1.0, float(os.getenv("OCR_PAGE_TIMEOUT", "180")))


class PipelineError(Exception):
    def __init__(self, message, *, status=502, retryable=False, unavailable=False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.unavailable = unavailable


async def recognize(client, image, options):
    if isinstance(image, bytes):
        image = base64.b64encode(image).decode("ascii")
    elif "base64," in image:
        image = image.split("base64,", 1)[1]

    payload = {
        "file": image,
        "fileType": 1,
        "useLayoutDetection": options.get("useLayoutDetection", True),
        "useDocUnwarping": options.get("useDocUnwarping", False),
        "useDocOrientationClassify": options.get("useDocOrientationClassify", False),
        "visualize": False,
    }
    if payload["useLayoutDetection"] and options.get("useChartRecognition", False):
        payload["useChartRecognition"] = True
    try:
        response = await asyncio.wait_for(
            client.post(PADDLE_SERVICE_URL, json=payload, timeout=OCR_TIMEOUT),
            timeout=OCR_TIMEOUT,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        raise PipelineError(
            f"OCR 单页请求超时（{OCR_TIMEOUT:g} 秒）", status=504, retryable=True, unavailable=True
        ) from exc
    except httpx.RequestError as exc:
        raise PipelineError(
            f"OCR 服务连接异常：{exc}", retryable=True, unavailable=True
        ) from exc

    if response.status_code != 200:
        status = response.status_code
        raise PipelineError(
            f"OCR HTTP {status}：{response.text[:500]}",
            status=status,
            retryable=status in (408, 429) or status >= 500,
            unavailable=status in (408, 429) or status >= 500,
        )
    try:
        data = response.json()
        if data.get("errorCode", 0) != 0:
            raise PipelineError(
                f"OCR 服务错误：{data.get('errorMsg', '未知错误')}", retryable=True, unavailable=True
            )
        results = data["result"]["layoutParsingResults"]
        if not isinstance(results, list) or not results or any(not isinstance(page["markdown"]["text"], str) for page in results):
            raise ValueError("missing markdown")
        return results
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise PipelineError("OCR 服务返回了无效的 Markdown 结果", retryable=True, unavailable=True) from exc


def save_markdown(results, image_dir: Path, image_prefix: str):
    """Save extracted images with unique names and return the rewritten Markdown."""
    sections = []
    for page in results:
        markdown = page["markdown"]
        text = markdown["text"]
        for original, encoded in (markdown.get("images") or {}).items():
            image_dir.mkdir(parents=True, exist_ok=True)
            suffix = Path(original).suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
                suffix = ".jpg"
            filename = f"{uuid4().hex}{suffix}"
            if "base64," in encoded:
                encoded = encoded.split("base64,", 1)[1]
            (image_dir / filename).write_bytes(base64.b64decode(encoded))
            text = text.replace(original, f"{image_prefix}/{filename}")
        sections.append(text)
    return "\n\n".join(sections) + "\n\n"
