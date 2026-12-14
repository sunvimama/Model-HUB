#!/bin/sh
set -eu

PORT="${PORT:-8000}"
case "$PORT" in
  ''|*[!0-9]*)
    echo "PORT must be a numeric TCP port" >&2
    exit 1
    ;;
esac

python -c 'from app import app; from models import init_models; init_models(app)'

exec gunicorn \
  --bind "0.0.0.0:${PORT}" \
  --worker-class gthread \
  --workers 2 \
  --threads 4 \
  --timeout 240 \
  --graceful-timeout 30 \
  --access-logfile - \
  --error-logfile - \
  wsgi:app
