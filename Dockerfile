# once: API and console in one small container. Fits Cloud Run as is.
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 ONCE_PROVIDER=api ONCE_DB=/data/once.db ONCE_AUDIT=/data/audit.jsonl
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py apidoc.py audit.py gate.py llm.py pipeline.py server.py service.py sig.py store.py ./
COPY data ./data
COPY web ./web
COPY proof ./proof
RUN mkdir -p /data cache && useradd --system once && chown -R once /app /data
USER once
VOLUME /data
EXPOSE 8080
# Supply ANTHROPIC_API_KEY, ONCE_SIGNING_KEY and ONCE_CONSOLE_TOKEN as secrets, never in the image.
CMD ["sh", "-c", "python app.py serve --host 0.0.0.0 --port ${PORT:-8080}"]
