FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr tesseract-ocr-spa poppler-utils imagemagick \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir fastapi uvicorn python-multipart "pyjwt[crypto]"
ADD https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/main/spa.traineddata /opt/tess/spa.traineddata
ADD https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/spa.traineddata /opt/tess_fast/spa.traineddata
WORKDIR /app
COPY app.py app.js index.html logo-vq.png /app/
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]