FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api.py config.py strategy.py paper.py store.py engine.py cli.py ./
COPY web ./web
COPY config.paper.json ./config.paper.json
COPY data/watchlist.json ./data/watchlist.json

RUN mkdir -p /app/runtime

EXPOSE 8043

CMD ["python", "-m", "web"]
