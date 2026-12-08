FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATABASE_PATH=/data/alfred.db ALFRED_HEALTH_PATH=/tmp/alfred-health.json
WORKDIR /app
RUN groupadd --gid 10001 alfred && useradd --uid 10001 --gid 10001 --no-create-home alfred && mkdir /data && chown 10001:10001 /data
COPY alfred /app/alfred
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python", "-m", "alfred.health"]
ENTRYPOINT ["python", "-m", "alfred"]
