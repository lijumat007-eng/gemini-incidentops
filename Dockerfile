FROM python:3.13-slim

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY backend/pyproject.toml backend/uv.lock /app/backend/
COPY backend/app /app/backend/app
COPY config /app/config
COPY frontend /app/frontend

WORKDIR /app/backend
RUN uv sync --frozen --no-dev
ENV PATH="/app/backend/.venv/bin:$PATH"

EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
