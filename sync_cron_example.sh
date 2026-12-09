#!/bin/sh
# Ejemplo para un cron propio (si no usás cron-job.org). Requiere APP_URL y SYNC_TOKEN.
#   */10 * * * *  mantener despierto el servicio gratuito (no usa la base de datos)
#   */15 * * * *  sincronizar con Uma.moe
case "$1" in
  ping) curl --fail --silent --show-error "${APP_URL}/healthz" ;;
  sync) curl --fail --silent --show-error -X POST \
          -H "X-Sync-Token: ${SYNC_TOKEN}" "${APP_URL}/internal/sync" ;;
  *) echo "uso: $0 ping|sync" >&2; exit 2 ;;
esac
