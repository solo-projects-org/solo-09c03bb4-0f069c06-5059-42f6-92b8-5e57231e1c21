FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FREIGHT_DB=/app/data/freight.sqlite

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY freight ./freight
COPY wsgi.py .

RUN mkdir -p /app/data
VOLUME ["/app/data"]
EXPOSE 8000

# One worker: SQLite is the shared store and writes must be serialised.
CMD ["gunicorn", "--workers", "1", "--threads", "4", "--bind", "0.0.0.0:8000", "wsgi:app"]
