FROM python:3.13-slim
LABEL org.opencontainers.image.source="https://github.com/spyspirit0/sparky2garmin"
LABEL org.opencontainers.image.description="Copie les exercices et workouts SparkyFitness vers Garmin Connect"
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sparky2garmin.py exercise_map.example.json ./
# Everything that must survive (.env, Garmin tokens, state, exercise map) lives in /data.
ENV DATA_DIR=/data \
    ENV_FILE=/data/.env \
    PYTHONUNBUFFERED=1 \
    SYNC_INTERVAL=21600
VOLUME ["/data"]
CMD ["sh", "-c", "while true; do python sparky2garmin.py sync; sleep ${SYNC_INTERVAL}; done"]
