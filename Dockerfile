FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY free5gc_agent/ ./free5gc_agent/
RUN python -m pip install --no-cache-dir '.[run,investigation]' httpx
COPY examples/ ./examples/

USER 10001:10001
ENTRYPOINT ["python", "-m", "free5gc_agent"]
