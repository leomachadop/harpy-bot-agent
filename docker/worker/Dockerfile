FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN groupadd --system --gid 10001 harpy \
    && useradd --system --uid 10001 --gid harpy --home-dir /app --shell /usr/sbin/nologin harpy

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt

COPY --chown=harpy:harpy src/worker /app/worker

USER harpy

STOPSIGNAL SIGTERM
CMD ["python", "-m", "worker"]
