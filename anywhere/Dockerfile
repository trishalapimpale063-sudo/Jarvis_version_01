FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-relay.txt .
RUN python -m pip install --no-cache-dir -r requirements-relay.txt
COPY __init__.py relay.py queue.py store.py /app/anywhere/
COPY web /app/anywhere/web/
USER 65532:65532
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "anywhere.relay:production", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
