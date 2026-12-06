FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

ENV PORT=8080
EXPOSE 8080

# ジョブ状態をメモリ内で持つため、ワーカーは1つ・スレッドで並列化する
CMD gunicorn -b 0.0.0.0:${PORT} -w 1 --threads 8 --timeout 300 app:app
