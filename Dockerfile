FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Kolkata \
    PORT=8080

WORKDIR /app

COPY requirements.txt ./
RUN mkdir -p /app/data

COPY backend/ ./backend/
COPY btc_engine/ ./btc_engine/
COPY gold_engine/ ./gold_engine/
COPY indian_engine/ ./indian_engine/
COPY frontend/ ./frontend/
COPY ui/ ./ui/
COPY run.py main.py ./

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/status', timeout=3)" || exit 1

CMD ["python", "-u", "run.py"]
