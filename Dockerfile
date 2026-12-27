FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QWQ_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src

RUN groupadd --gid 10001 qwq \
    && useradd --uid 10001 --gid qwq --no-create-home --shell /usr/sbin/nologin qwq \
    && mkdir -p /data \
    && chown -R qwq:qwq /data /app

USER qwq

VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/auth/status', timeout=3).read()"

CMD ["python", "src/web/server.py", "--host", "0.0.0.0", "--port", "8765"]
