FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY crawler.py storage.py bot.py ./

ENV PYTHONUNBUFFERED=1
ENV TZ=Asia/Seoul
ENV TOY_DB_PATH=/data/toys.db
ENV CHECK_INTERVAL_MINUTES=120
ENV DUE_NOTIFY_HOUR=9

CMD ["python", "bot.py"]
