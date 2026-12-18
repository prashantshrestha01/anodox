FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .
COPY config ./config
COPY worker ./worker
RUN useradd --system --uid 10001 anodox
USER anodox

# Test image: same code plus pytest, run inside the compose network.
FROM base AS test
USER root
RUN pip install "pytest>=8" "pytest-asyncio>=0.24"
COPY tests ./tests
USER anodox
CMD ["pytest", "-v", "-p", "no:cacheprovider", "tests"]

FROM base AS runtime
EXPOSE 8080
CMD ["uvicorn", "anodox.api:app", "--host", "0.0.0.0", "--port", "8080", "--no-server-header"]
