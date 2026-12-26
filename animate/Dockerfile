FROM python:3.11-slim

# ffmpeg + cairo + fonts for code-drawn animation skills.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg libcairo2 fontconfig fonts-dejavu-core ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Node 22 for skills whose tools are JavaScript (e.g. kit styles that draw in the
# creator's browser: their planners/checkers run here, the drawing doesn't).
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node

# The agent's shell (and the skill's code) runs as this user, not root.
RUN useradd -m -u 10001 skill

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r requirements.txt
COPY worker.py .

# No secrets: swipeup-api starts each execution with a per-user SANDBOX_TOKEN (api/sandbox.py).
CMD ["python", "-u", "worker.py"]
