FROM python:3.11.15-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    iptables \
    iproute2 \
    procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY infrastructure/router/entrypoint.py /app/entrypoint.py

CMD ["python", "/app/entrypoint.py"]