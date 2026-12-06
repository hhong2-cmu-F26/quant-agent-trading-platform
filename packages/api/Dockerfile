# The API and worker share the same installed Python package.
FROM python:3.13-slim AS platform

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRADING_PLATFORM_DB_PATH=/data/platform.db \
    TRADING_PLATFORM_DATA_CACHE_DIR=/data/cache

WORKDIR /app
COPY packages/trading-platform /tmp/trading-platform
ARG INSTALL_PROVIDERS=0
RUN if [ "$INSTALL_PROVIDERS" = "1" ]; then \
        pip install --no-cache-dir "/tmp/trading-platform[providers]"; \
    else \
        pip install --no-cache-dir /tmp/trading-platform; \
    fi

RUN useradd --create-home --uid 10001 platform && mkdir -p /data && chown platform /data
USER platform
VOLUME ["/data"]

FROM platform AS worker
COPY packages/worker/run.py ./worker.py
CMD ["python", "worker.py", "--schedule"]

FROM platform AS api
EXPOSE 8000
CMD ["uvicorn", "trading_platform_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
