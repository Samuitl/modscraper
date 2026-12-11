# One image for API and worker.
# Build without browsers (smaller, only fetcher "http"):  docker build --build-arg INSTALL_BROWSERS=0 .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    CRAWLEE_STORAGE_DIR=/tmp/crawlee \
    OUTPUT_DIR=/data

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[server]"
# Fail the build (not the first job) if a compiled dependency uses CPU instructions
# this machine lacks (exit code 132 = illegal instruction, e.g. NumPy >= 2.4 on pre-2009 CPUs)
RUN python -c "import crawlee.crawlers, modscraper.fetchers, modscraper.api, modscraper.worker" \
 || (echo "A Python dependency does not run on this CPU (see error above)" >&2; exit 1)

ARG INSTALL_BROWSERS=1
# libatomic1: Playwright's bundled Node needs it before "install --with-deps" can even run
RUN mkdir -p /ms-playwright \
 && if [ "$INSTALL_BROWSERS" = "1" ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends libatomic1 \
      && playwright install --with-deps chromium; \
    fi \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 scraper \
 && mkdir -p /data /tmp/crawlee \
 && chown -R scraper:scraper /data /tmp/crawlee /ms-playwright
USER scraper

EXPOSE 8000
CMD ["modscraper", "api", "--host", "0.0.0.0", "--port", "8000"]
