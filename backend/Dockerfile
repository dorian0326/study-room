FROM python:3.11-slim
WORKDIR /app
COPY pyproject.toml ./
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./
RUN pip install --no-cache-dir . && mkdir -p /app/data/backups
ENV STUDYROOM_DATABASE_URL=sqlite:////app/data/study_room.db \
    STUDYROOM_BACKUP_DIR=/app/data/backups
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
