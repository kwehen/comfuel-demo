# Build from the services/ directory: docker build -f retention-job/Dockerfile services/
FROM python:3.12.16-slim-trixie

ARG APP_VERSION=1.0.0
ARG GIT_COMMIT_SHA=unknown
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    APP_VERSION=${APP_VERSION} \
    DD_GIT_REPOSITORY_URL=github.com/kwehen/comfuel-demo \
    DD_GIT_COMMIT_SHA=${GIT_COMMIT_SHA}
LABEL org.opencontainers.image.source="https://github.com/kwehen/comfuel-demo" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_COMMIT_SHA}"

WORKDIR /app
COPY retention-job/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY common/comfuel_common /app/comfuel_common
COPY retention-job/retention.py retention-job/seed_history.py /app/

USER 10001:10001
# Default: one retention run. The seed-history Job overrides the command with seed_history.py.
CMD ["ddtrace-run", "python", "retention.py"]
