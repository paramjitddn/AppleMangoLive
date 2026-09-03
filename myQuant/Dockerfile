FROM python:3.11.9-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.lock.txt /tmp/requirements.lock.txt
RUN python -m pip install --no-deps -r /tmp/requirements.lock.txt

COPY . /app/myQuant

RUN addgroup --system panther \
    && adduser --system --ingroup panther panther \
    && mkdir -p /data /exports \
    && mkdir -p /data/checkpoints \
    && chown -R panther:panther /data /exports

USER panther

ENV MYQUANT_DATA_DIR=/data \
    MYQUANT_ARTIFACT_DIR=/exports \
    MYQUANT_CHECKPOINT_DIR=/data/checkpoints \
    MYQUANT_HEADLESS=1 \
    PYTHONPATH=/app

# Third-party broker libraries create relative runtime folders such as
# ``logs``. Keep every such write under the persistent, writable data volume
# rather than the read-only application directory.
WORKDIR /data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).read()"]

CMD ["python", "-m", "uvicorn", "myQuant.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--ws", "websockets-sansio"]
