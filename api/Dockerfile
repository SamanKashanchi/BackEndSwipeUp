FROM python:3.11-slim

WORKDIR /app

# psycopg[binary] ships libpq in the wheel. ffmpeg is for the Studio editor (studio.py).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

# Cloud Run injects PORT; default to 8080 for local docker run.
ENV PORT=8080

# REQUIRED env vars at runtime (set on Cloud Run, NOT baked into the image):
#   DATABASE_URL          Supabase Postgres session-pooler URL
# OPTIONAL:
#   FIREBASE_PROJECT_ID   defaults to reel-swipe-app
#   ANTHROPIC_API_KEY     Claude key for /script/* (those routes 503 without it)
#   SCRIPT_MODEL          defaults to claude-opus-5-5
#   ELEVENLABS_API_KEY    ElevenLabs key for Studio voiceover (voice.py; 503 without it)
#   VOICE_MODEL           defaults to eleven_multilingual_v2

CMD exec uvicorn main:app --host 0.0.0.0 --port ${PORT}
