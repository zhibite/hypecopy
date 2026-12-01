FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api.py config.py strategy.py paper.py store.py engine.py cli.py supervisor.py stream.py replay.py scout.py ./
COPY web ./web
COPY config.paper.json ./config.paper.json
COPY SCOUT.md ./SCOUT.md
COPY data/watchlist.json ./data/watchlist.json

RUN mkdir -p /app/runtime

EXPOSE 8043

# The default runs both bot and web in one container, which is what a Coolify
# Dockerfile application needs. docker-compose.yml overrides this per service.
CMD ["python", "supervisor.py"]
