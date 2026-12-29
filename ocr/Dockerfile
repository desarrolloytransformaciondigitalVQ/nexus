FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-spa \
        ghostscript \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
        fastapi \
        uvicorn \
        python-multipart \
        httpx \
        "pyjwt[crypto]"

WORKDIR /app

COPY app.py index.html logo-vq.png /app/

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]