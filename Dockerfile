FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# tzdata — для Europe/Moscow (zoneinfo), ca-certificates — для HTTPS к Telegram/Google
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Исходники и ключ сервисного аккаунта кладём в образ.
# .env передаётся при запуске (env_file / --env-file), в образ не попадает.
COPY main.py calendar_client.py ./
COPY google_key.json ./

CMD ["python", "main.py"]