# Base image pinned by multi-arch index digest (amd64 + arm64); Dependabot keeps it current.
FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
LABEL org.opencontainers.image.title="ratingguard" \
      org.opencontainers.image.description="Screens Plex age ratings after each add or refresh and pulls wrong ones off kid profiles" \
      org.opencontainers.image.licenses="MIT"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data
# requirements.lock pins every runtime package, direct and transitive, with hashes.
COPY requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir --require-hashes --no-deps -r /app/requirements.lock \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin ratingguard \
 && mkdir -p /data && chown 10001:10001 /data && chmod 700 /data
COPY app/ /app/
USER 10001:10001
WORKDIR /app
VOLUME /data
HEALTHCHECK --interval=60s --timeout=5s --start-period=120s \
  CMD python -c "import os,sys,time; sys.exit(time.time()-os.path.getmtime('/tmp/heartbeat') > 300)"
ENTRYPOINT ["python", "/app/ratingguard.py"]
