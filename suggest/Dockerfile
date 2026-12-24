FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r requirements.txt
COPY worker.py .
# REQUIRED env (set on the Cloud Run Job, not baked in): DATABASE_URL, APIFY_TOKEN, ANTHROPIC_API_KEY
CMD ["python", "-u", "worker.py"]
