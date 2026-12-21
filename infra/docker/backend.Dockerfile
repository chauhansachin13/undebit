# API and worker image. Build from the repository root:
#   docker build -f infra/docker/backend.Dockerfile -t undebit-backend .
FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    UNDEBIT_MODEL_DIR=/app/models
WORKDIR /app

COPY backend/pyproject.toml backend/pyproject.toml
COPY backend/README.md backend/README.md
COPY backend/src backend/src
RUN pip install ./backend

COPY data data
# The package finds data/ three levels above its source; point it at /app/data explicitly.
ENV UNDEBIT_DATA_DIR=/app/data
# Train the intent model at build time so containers start fast (about 10 s, cached in the image).
RUN undebit train-intent > /dev/null

RUN useradd --create-home --uid 10001 undebit && chown -R undebit /app
USER undebit
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health').status==200 else 1)"
CMD ["undebit", "serve", "--host", "0.0.0.0", "--port", "8000"]
