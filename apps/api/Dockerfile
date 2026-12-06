# API and worker image. The same image runs both; compose picks the command.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRADING_PLATFORM_DB_PATH=/data/platform.db

WORKDIR /app
COPY requirements.txt requirements-providers.txt ./
# INSTALL_PROVIDERS=1 adds the optional OpenAI, Google and Bedrock clients.
ARG INSTALL_PROVIDERS=0
RUN pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_PROVIDERS" = "1" ]; then pip install --no-cache-dir -r requirements-providers.txt; fi

COPY trading_platform_api ./trading_platform_api

RUN useradd --create-home --uid 10001 platform && mkdir -p /data && chown platform /data
USER platform
VOLUME ["/data"]
EXPOSE 8000

CMD ["uvicorn", "trading_platform_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
