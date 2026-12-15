#!/bin/sh
# Railway entrypoint: the API plus the 15-minute digest worker sync_data.sh runs on Vultr.
# Same container because the worker shares the API's SQLite volume, and a Railway volume
# attaches to one service only.
set -eu

if [ "${NOTIFICATIONS_ENABLED:-0}" = "1" ]; then
  (
    while :; do
      sleep 900
      timeout -k 10 240 python -m api.notification_job \
        || echo "warning: notification worker failed or timed out; next run will retry"
    done
  ) &
fi

# Railway's edge reaches the container from 100.64.0.0/10. Trust only that range for
# X-Forwarded-For, so rate limits and visit hashes see the real client. Never "*".
exec uvicorn api.server:app --host 0.0.0.0 --port "${PORT:-8100}" --workers 1 \
  --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-100.64.0.0/10}"
