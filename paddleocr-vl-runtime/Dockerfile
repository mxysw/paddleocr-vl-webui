
FROM python:3.10-slim

WORKDIR /workspace

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_DEFAULT_TIMEOUT=120

# 安装 Python 运行依赖
COPY requirements.txt /tmp/requirements.txt

RUN pip install --no-cache-dir -r /tmp/requirements.txt

# 下载并内置浏览器端依赖
RUN mkdir -p /opt/vendor \
    && python -c "from urllib.request import urlretrieve; urlretrieve('https://cdnjs.cloudflare.com/ajax/libs/marked/9.1.2/marked.min.js', '/opt/vendor/marked.min.js')"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=5)" || exit 1

CMD ["python", "/workspace/server.py"]
