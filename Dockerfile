FROM python:3.10-slim

WORKDIR /app

ENV PIP_DEFAULT_TIMEOUT=120
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY server.py ocr_pipeline.py task_queue.py ./
COPY static/ ./static/

ENV OCR_DATA_DIR=/app/ocr_data
RUN mkdir -p static/ocr_images /app/ocr_data /opt/vendor \
    && python -c "from urllib.request import urlretrieve; urlretrieve('https://cdnjs.cloudflare.com/ajax/libs/marked/9.1.2/marked.min.js', '/opt/vendor/marked.min.js')"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=5)" || exit 1

CMD ["python", "server.py"]
