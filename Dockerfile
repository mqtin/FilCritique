# Production image: no root, read-only filesystem except FILCRITIQUE_DB's folder (mount /data).
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FILCRITIQUE_DB=/data/filcritique.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir $(grep -v -e '^#' -e '^$' -e pytest -e httpx -e mypy -e types- -e yt-dlp requirements.txt | cut -d'#' -f1)
COPY filcritique/ filcritique/
COPY sources.toml .
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["uvicorn", "filcritique.web:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*"]
