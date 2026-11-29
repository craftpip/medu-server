FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY medu_server ./medu_server
RUN pip install --no-cache-dir . \
    && useradd --uid 10001 --create-home backend \
    && mkdir /data && chown backend:backend /data
USER backend
ENV DATABASE_PATH=/data/catalogue.sqlite3
EXPOSE 8097
CMD ["uvicorn", "medu_server.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8097", "--no-access-log", "--timeout-graceful-shutdown", "180"]
