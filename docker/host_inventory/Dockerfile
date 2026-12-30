FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST_PROC_ROOT=/host/proc \
    TEXTILE_DIR=/textfile

RUN addgroup -S app && adduser -S -G app app \
    && mkdir -p /textfile && chown app:app /textfile

COPY docker/host_inventory/collector.py /app/collector.py
RUN chmod 0444 /app/collector.py

USER app

CMD ["python", "/app/collector.py"]
