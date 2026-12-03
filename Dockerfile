FROM python:3.14-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TMPDIR=/data/tmp
COPY pyproject.toml ./
COPY transformer ./transformer
COPY config ./config
COPY config.toml ./
COPY deploy/entrypoint.sh ./entrypoint.sh
RUN pip install --no-cache-dir '.[parquet,zstd,excel,mcp]' \
    && useradd --system --uid 1001 app && mkdir -p /data && chown app /data && chmod +x entrypoint.sh
USER app
EXPOSE 8000
CMD ["./entrypoint.sh"]
