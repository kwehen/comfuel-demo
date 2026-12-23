# Build from the services/ directory: docker build -f quality-orchestrator/Dockerfile services/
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
COPY quality-orchestrator/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY common/comfuel_common /app/comfuel_common
COPY quality-orchestrator/main.py /app/main.py
# Audit evidence file shared with the audit-shipper sidecar (an emptyDir in k8s).
RUN mkdir -p /audit && chown 10001:10001 /audit

USER 10001:10001
EXPOSE 8080
CMD ["ddtrace-run", "python", "main.py"]
