# Dockerfile für das automultilangx_poc Projekt
# Multi-Stage Build: Frontend (Node.js) und Backend (Python)

# ---- Stage 1: Frontend (Vite + TypeScript) bauen ----
FROM node:20-alpine AS frontend-builder

WORKDIR /app

# Abhängigkeiten für Node.js installieren
RUN apk add --no-cache python3 py3-pip && \
    pip3 install --upgrade pip --break-system-packages

# Frontend-Abhängigkeiten kopieren und installieren
COPY package.json tsconfig.json vite.config.ts ./
RUN npm install

# Quellcode kopieren
COPY src/ ./src/
COPY index.html ./

# Frontend bauen
RUN npm run build

# ---- Stage 2: Backend (Python + FastAPI + PaddleOCR) ----
FROM python:3.12-slim

WORKDIR /app

# Systemabhängigkeiten für PaddleOCR installieren
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Umgebungsvariable setzen, um die "externally-managed-environment"-Einschränkung zu umgehen
ENV PIP_BREAK_SYSTEM_PACKAGES=1

# Python-Abhängigkeiten installieren
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Frontend-Build aus Stage 1 kopieren
COPY --from=frontend-builder /app/dist ./public

# Backend-Quellcode und Konfiguration kopieren
COPY server.py paddle_ocr.py config.json ./
COPY ara.traineddata deu.traineddata eng.traineddata rus.traineddata ./

# Port freigeben
EXPOSE 8000

# Umgebungsvariable für Whisper-Modell setzen
ENV WHISPER_MODEL=large-v3-turbo

# Standardbefehl: FastAPI-Server starten
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
