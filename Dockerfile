FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY crawler.py storage.py bot.py ./

ENV PYTHONUNBUFFERED=1
ENV TOY_DB_PATH=/data/toys.db
ENV CHECK_INTERVAL_MINUTES=120

CMD ["python", "bot.py"]
