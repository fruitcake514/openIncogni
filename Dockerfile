FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    OPENINCOGNI_DATA_DIR=/data

WORKDIR /app

# Create the data directory (SQLite DB, secret key, identity folders) with safe permissions.
RUN mkdir -p /data && chmod 700 /data

# Copy only what is needed to run the app.
COPY openincogni ./openincogni
COPY templates ./templates
COPY static ./static
COPY wsgi.py ./wsgi.py
COPY run.py ./run.py
COPY requirements.txt ./requirements.txt
COPY pyproject.toml ./pyproject.toml
COPY README.md ./README.md

# Install runtime dependencies (app requirements + gunicorn for the WSGI server).
RUN pip install --no-cache-dir -r /app/requirements.txt "gunicorn>=22"

EXPOSE 5000

# The app exposes /healthz; use it for Docker's health check.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=3).status == 200 else 1)"

# One worker, several threads: the job queue, scheduler and identity locks are in-process.
CMD ["gunicorn", "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:5000", "wsgi:app"]
