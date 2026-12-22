FROM python:3.11-slim

# The app shows local times, so it must run on Boston time whatever the host uses
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=America/New_York

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

COPY cli.py ./
COPY src/ ./src/
COPY config/ ./config/

RUN useradd --system appuser
USER appuser

# Unhealthy if no cycle has succeeded for 20 minutes, e.g. when TRMNL keeps rejecting updates
HEALTHCHECK --interval=1m --timeout=10s --start-period=2m CMD \
    ["python", "-c", "import os, sys, time; sys.exit(time.time() - os.path.getmtime('/tmp/trmnl-mbta-heartbeat') > 1200)"]

CMD ["python", "cli.py"]
