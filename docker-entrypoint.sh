#!/bin/sh
set -eu

PORT="${PORT:-8000}"
case "$PORT" in
  ''|*[!0-9]*)
    echo "PORT must be a numeric TCP port" >&2
    exit 1
    ;;
esac

case "${INIT_SCHEMA:-true}" in
  1|true|yes|on)
    python -c 'from app import app; from models import init_models; init_models(app)'
    ;;
  0|false|no|off)
    ;;
  *)
    echo "INIT_SCHEMA must be a boolean value" >&2
    exit 1
    ;;
esac

WEB_CONCURRENCY="${WEB_CONCURRENCY:-2}"
case "$WEB_CONCURRENCY" in
  ''|*[!0-9]*|0)
    echo "WEB_CONCURRENCY must be a positive integer" >&2
    exit 1
    ;;
esac

# Requests mostly wait on upstream AI providers (and streamed replies hold a
# thread until they finish), so many threads per worker are cheap and keep the
# site responsive on a small instance.
GUNICORN_THREADS="${GUNICORN_THREADS:-16}"
case "$GUNICORN_THREADS" in
  ''|*[!0-9]*|0)
    echo "GUNICORN_THREADS must be a positive integer" >&2
    exit 1
    ;;
esac

exec gunicorn \
  --bind "0.0.0.0:${PORT}" \
  --worker-class gthread \
  --workers "$WEB_CONCURRENCY" \
  --threads "$GUNICORN_THREADS" \
  --timeout 240 \
  --graceful-timeout 30 \
  --access-logfile - \
  --error-logfile - \
  wsgi:app
