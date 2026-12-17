# One image, two uses: the dashboard (default command) and `dbt build` (a job that runs and stops).
# Runs as user 1000 on a read-only filesystem: databases in /data (a volume), dbt's own files in /tmp.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/app \
    ANALYTICS_DATA=/data DBT_PROFILES_DIR=/app DBT_TARGET_PATH=/tmp/target DBT_LOG_PATH=/tmp/logs \
    DBT_SEND_ANONYMOUS_USAGE_STATS=false
WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
RUN useradd --uid 1000 --create-home --home-dir /home/app app && chown 1000:1000 /home/app
USER 1000:1000
# DuckDB downloads its SQLite reader on first use: do it now, the job has no network.
RUN python -c "import duckdb; duckdb.connect().execute('INSTALL sqlite; LOAD sqlite')"
COPY . .
EXPOSE 8501
CMD ["streamlit", "run", "dashboard.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true"]
