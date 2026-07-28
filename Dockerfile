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

# ffmpeg: conversão para MP3 e embutir capa/metadados.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# O YouTube exige resolver desafios em JavaScript. Sem um runtime, o yt-dlp
# emite "No supported JavaScript runtime could be found" e algumas faixas
# ficam sem formatos disponíveis.
COPY --from=denoland/deno:bin-2.9.4 /deno /usr/local/bin/deno

COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend
COPY --from=frontend-build /app/frontend/dist ./frontend/dist

ENV DOWNLOAD_DIR=/tmp/downloads
ENV PORT=8000
# Teto de faixas por playlist/álbum, protege disco e CPU.
ENV MAX_PLAYLIST_ITEMS=100
# Tempo até os arquivos de uma tarefa serem apagados.
ENV FILE_TTL_SECONDS=3600

EXPOSE 8000

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
