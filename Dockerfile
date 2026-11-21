# syntax=docker/dockerfile:1
# Образ без pip-зависимостей: приложению нужен только Python 3.11+ и stdlib.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    KWORK_FORCE_CONTAINER=1 \
    TZ=Europe/Moscow

WORKDIR /app

# Непривилегированный пользователь: контейнер не должен работать под root.
RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app

COPY pyproject.toml README.md ./
COPY kwork_agent ./kwork_agent
COPY config.example.toml profile.toml ./

RUN mkdir -p /app/data /app/reports \
 && chown -R app:app /app

USER app

# Дашборд слушает внутри контейнера; наружу его отдаёт reverse proxy.
EXPOSE 8099

# Liveness: heartbeat планировщика, а не просто «порт открыт».
HEALTHCHECK --interval=30s --timeout=6s --start-period=25s --retries=3 \
    CMD python -c "import sys,urllib.request;\
resp=urllib.request.urlopen('http://127.0.0.1:8099/api/health', timeout=5);\
sys.exit(0 if resp.status==200 else 1)"

ENTRYPOINT ["python", "-m", "kwork_agent"]
CMD ["serve", "--dashboard"]
