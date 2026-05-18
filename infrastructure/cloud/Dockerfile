FROM python:3.11.15-slim-bookworm

WORKDIR /app

COPY infrastructure/cloud/entrypoint.py /app/entrypoint.py

COPY certs/cloud.crt /app/certs/cloud.crt
COPY certs/cloud.key /app/certs/cloud.key
COPY certs/cloud_ed25519.pem /app/certs/cloud_ed25519.pem

RUN pip install --no-cache-dir \
    flask==3.1.3 \
    cryptography==48.0.0


CMD ["python", "/app/entrypoint.py"]