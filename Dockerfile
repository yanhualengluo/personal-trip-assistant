FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY trip_assistant ./trip_assistant
RUN uv sync --locked --no-dev --all-extras --no-editable \
    && useradd --create-home --uid 10001 travel && mkdir /data && chown travel /data
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
USER travel
WORKDIR /data
CMD ["uvicorn","trip_assistant.api:app","--host","0.0.0.0","--port","8000","--no-access-log"]
