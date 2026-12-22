FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libimage-exiftool-perl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .

RUN useradd --create-home --shell /bin/bash dxtonia \
    && mkdir -p /app/instance /app/uploads /app/outputs /app/models /app/backups /app/.run \
    && chown -R dxtonia:dxtonia /app

USER dxtonia

EXPOSE 5000

CMD ["python", "run.py"]
