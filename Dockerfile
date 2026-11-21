# Image for Render (or any Docker host): the bot + Tesseract (reads receipt photos)
# + Chromium (opens CBE receipt links).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt \
 && python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY . .
RUN useradd --create-home bot && mkdir -p /app/data && chown -R bot:bot /app /ms-playwright
USER bot

CMD ["python", "main.py"]
