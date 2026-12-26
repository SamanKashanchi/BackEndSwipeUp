FROM python:3.11-slim

# ffmpeg + cairo + fonts for code-drawn animation skills.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg libcairo2 fontconfig fonts-dejavu-core ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Node 22 + headless Chrome for skills that draw in a browser (three.js / WebGL,
# e.g. Arya's teddy style). The job has no GPU and no internet: Chrome draws
# WebGL in software (SwiftShader, shipped with Chrome for Testing), and
# everything is installed here at build time.
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/chrome
RUN npx -y playwright@1.66.1 install --with-deps --only-shell chromium \
 && rm -rf /root/.npm /var/lib/apt/lists/*
# One fixed command for skills: no sandbox (we are already in one, and Cloud Run
# has no user namespaces), no /dev/shm limits, software WebGL whatever flags the
# skill passes (the flags after "$@" win).
COPY chrome.sh /usr/local/bin/chrome
RUN chmod 755 /usr/local/bin/chrome \
 && ln -s /usr/local/bin/chrome /usr/bin/google-chrome \
 && ln -s /usr/local/bin/chrome /usr/bin/chromium \
 && node -v && chrome --version

# The agent's shell (and the skill's code) runs as this user, not root.
RUN useradd -m -u 10001 skill

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r requirements.txt
COPY worker.py .

# No secrets: swipeup-api starts each execution with a per-user SANDBOX_TOKEN (api/sandbox.py).
CMD ["python", "-u", "worker.py"]
