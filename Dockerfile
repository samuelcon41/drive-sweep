FROM python:3.12-slim

RUN pip install --no-cache-dir apprise && \
    apt-get update && apt-get install -y --no-install-recommends curl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY sweep.py monitor.py targets.yaml ./

ENV DRIVE_SWEEP_DATA=/data
VOLUME /data
EXPOSE 8790

HEALTHCHECK --interval=5m --timeout=10s --start-period=2m --retries=3 \
  CMD curl -fsS http://localhost:8790/healthz || exit 1

CMD ["python3", "-u", "monitor.py"]
