# Voice Health AI -- production image.  Build: docker build -t voice-health-ai .
#   Run:  docker run --rm -p 8000:8000 --env-file .env -v vh-data:/app/instance voice-health-ai
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TRUST_PROXY=0
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg tesseract-ocr tesseract-ocr-eng tesseract-ocr-tam tesseract-ocr-tel tesseract-ocr-hin tesseract-ocr-kan tesseract-ocr-mal \
        libreoffice-writer libreoffice-impress fonts-noto-core libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --system --create-home vh && mkdir -p /app/instance && chown -R vh /app/instance
USER vh
VOLUME ["/app/instance"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health').status==200 else 1)"
# SECRET_KEY and ENCRYPTION_KEY must be supplied (env file / secrets); the app refuses to start without them.
CMD ["gunicorn", "-w", "2", "--threads", "4", "-b", "0.0.0.0:8000", "app:create_app()"]
