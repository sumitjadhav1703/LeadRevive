FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.txt requirements-dev.txt ./
# Dev deps (pytest, ruff) are included so the suite can run inside the image (CI does this).
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY . .

RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
# Migrations are idempotent; running them on API start keeps a fresh setup one command.
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
