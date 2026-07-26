FROM python:3.12-slim

RUN pip install --no-cache-dir apprise && \
    apt-get update && apt-get install -y --no-install-recommends curl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY sweep.py monitor.py targets.yaml ./

ENV DRIVE_SWEEP_DATA=/data
VOLUME /data
EXPOSE 8790

# start-period must outlast one full sweep (~10-12 min for the SPD catalogue),
# or a fresh container is "unhealthy" through its own first poll and autoheal
# restarts it before it can ever report healthy.
HEALTHCHECK --interval=5m --timeout=10s --start-period=20m --retries=3 \
  CMD curl -fsS http://localhost:8790/healthz || exit 1

CMD ["python3", "-u", "monitor.py"]
