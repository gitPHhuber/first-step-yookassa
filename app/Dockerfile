FROM python:3.12-slim

WORKDIR /srv/first-step
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --system --uid 10001 --no-create-home firststep \
    && printf '%s\n' 'image/webp webp' 'font/woff2 woff2' >> /etc/mime.types \
    && install -d -m 0700 -o firststep -g firststep /data

USER firststep
ENV PYTHONUNBUFFERED=1 DATABASE_PATH=/data/first-step.sqlite3
EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn main:app_factory --factory --host 0.0.0.0 --port \"${PORT:-8000}\" --workers 1 --no-access-log"]
