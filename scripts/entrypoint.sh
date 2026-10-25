#!/bin/sh
# Container entrypoint: migrate (as the DB owner) then start the requested process.
set -eu
case "${1:-api}" in
  api)
    alembic -c backend/alembic.ini upgrade head
    exec uvicorn --factory app.api.main:create_production_app --host 0.0.0.0 --port 8000 --proxy-headers
    ;;
  worker)
    exec python -m app.worker
    ;;
  *)
    exec "$@"
    ;;
esac
