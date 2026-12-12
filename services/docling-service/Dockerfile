FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    poppler-utils \
    libgl1 \
    libglib2.0-0 \
    tesseract-ocr \
    tesseract-ocr-vie \
    && rm -rf /var/lib/apt/lists/*

# Upgrade Tesseract language models to tessdata_best (vie + eng) for much higher Vietnamese OCR accuracy
RUN set -eux; \
    TESSDATA_DIR="/usr/share/tesseract-ocr/5/tessdata"; \
    mkdir -p "$TESSDATA_DIR"; \
    for lang in vie eng; do \
      curl -fsSL --retry 3 --max-time 120 \
        "https://github.com/tesseract-ocr/tessdata_best/raw/main/${lang}.traineddata" \
        -o "${TESSDATA_DIR}/${lang}.traineddata.tmp" \
      && mv "${TESSDATA_DIR}/${lang}.traineddata.tmp" "${TESSDATA_DIR}/${lang}.traineddata"; \
    done

RUN useradd --create-home --shell /bin/bash appuser

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --upgrade pip \
    && pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu \
    && pip install . \
    && python -c "import torch; assert torch.version.cuda is None"

COPY app ./app

RUN chown -R appuser:appuser /app
USER appuser

EXPOSE 8001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001"]
