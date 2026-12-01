#!/bin/sh
set -eu
export POSTGRES_DB_PASSWORD="${POSTGRES_PASSWORD:?}"
export RABBITMQ_URL="amqp://${RABBITMQ_DEFAULT_USER:?}:${RABBITMQ_DEFAULT_PASS:?}@rabbitmq:5672"
if [ "${FLOW_RUN_MIGRATIONS:-false}" = "true" ]; then
  node_modules/.bin/typeorm migration:run -d dist/database/ormconfig.js
  exit 0
fi
exec node dist/main.js
