FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY engine.py link.py webull_broker.py ./
ENV FAMLINK_DATA=/data
CMD ["sh", "-c", "uvicorn link:app --host 0.0.0.0 --port ${PORT:-8080}"]
