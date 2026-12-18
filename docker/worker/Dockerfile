FROM python:3.15-slim

# Only requirements.txt and the production worker package are copied. The root
# .dockerignore allowlist keeps .env files, host state, logs, tests and other
# local files out of the build context, so nothing private can enter the image.

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN groupadd --system --gid 10001 harpy \
    && useradd --system --uid 10001 --gid harpy --home-dir /app --shell /usr/sbin/nologin harpy

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt

# src/worker/tests is excluded by .dockerignore; only runtime modules are copied.
COPY --chown=harpy:harpy src/worker /app/worker

USER harpy

STOPSIGNAL SIGTERM
CMD ["python", "-m", "worker"]
