# Multi-stage Dockerfile

# --- Frontend Build Stage ---
FROM node:20-slim AS frontend-build
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm install
COPY frontend/ ./
RUN npm run build

# --- Backend & Final Stage ---
FROM python:3.11-slim
WORKDIR /app

# Install ffmpeg for yt-dlp
RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend
COPY --from=frontend-build /app/frontend/dist ./frontend/dist

# Environment variables
ENV DOWNLOAD_DIR=/tmp/downloads
ENV PORT=8000

EXPOSE 8000

# Start script to serve frontend (static files) and backend
# For simplicity in this demo, we'll use a small python script or uvicorn
# to serve the static frontend from the backend app if needed, 
# but better to use a real server logic in main.py.
# Let's adjust main.py to serve static files.

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
