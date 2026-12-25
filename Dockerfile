FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY backend/requirements.txt backend/requirements.txt
RUN pip install -r backend/requirements.txt

# Only application code and migrations are copied; secrets, .env files and local
# data are excluded via .dockerignore and are supplied at runtime.
COPY alembic.ini ./
COPY alembic ./alembic
COPY backend ./backend
# Scene Pack validation (backend/app/routers/{packs,scenes}.py import packages.scene_pack).
COPY packages ./packages

RUN useradd --system --uid 10001 --no-create-home inrealm \
    && mkdir -p /app/data \
    && chown -R inrealm:inrealm /app/data
USER inrealm

EXPOSE 8000

# Run migrations before starting the API process.
CMD ["sh", "-c", "python -m alembic upgrade head && exec uvicorn backend.app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips=\"${FORWARDED_ALLOW_IPS:-127.0.0.1}\""]
