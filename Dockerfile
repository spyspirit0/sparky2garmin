FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sparky2garmin.py .
ENV DATA_DIR=/data
VOLUME ["/data"]
# Synchronise toutes les SYNC_INTERVAL secondes (défaut: 1 h)
CMD ["sh", "-c", "while true; do python sparky2garmin.py sync; sleep ${SYNC_INTERVAL:-3600}; done"]
