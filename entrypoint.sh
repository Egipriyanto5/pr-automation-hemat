#!/bin/sh
set -u
# Real Upstash credentials stay in the Render env vars as-is.
export REAL_UPSTASH_REDIS_REST_URL="${UPSTASH_REDIS_REST_URL:-}"
export REAL_UPSTASH_REDIS_REST_TOKEN="${UPSTASH_REDIS_REST_TOKEN:-}"
export PROXY_PORT="${PROXY_PORT:-18081}"
export PROXY_SYNC_INTERVAL_SEC="${PROXY_SYNC_INTERVAL_SEC:-600}"
export PROXY_SYNC_LOGS="${PROXY_SYNC_LOGS:-0}"
export PROXY_SNAPSHOT_FILE="${PROXY_SNAPSHOT_FILE:-/app/data/upstash-proxy-snapshot.json}"

python3 /app/upstash_proxy.py &
PROXY_PID=$!

# Wait for the proxy to accept connections.
i=0
while [ $i -lt 50 ]; do
  if wget -q -O /dev/null "http://127.0.0.1:${PROXY_PORT}/proxy-healthz" 2>/dev/null; then
    break
  fi
  i=$((i+1)); sleep 0.2
done

# Point the bot at the local proxy instead of Upstash directly.
export UPSTASH_REDIS_REST_URL="http://127.0.0.1:${PROXY_PORT}"
export UPSTASH_REDIS_REST_TOKEN="local-proxy"

 /app/pr-automation &
BOT_PID=$!

term() {
  kill -TERM "$BOT_PID" 2>/dev/null
  wait "$BOT_PID" 2>/dev/null
  kill -TERM "$PROXY_PID" 2>/dev/null
  wait "$PROXY_PID" 2>/dev/null
  exit 0
}
trap term TERM INT

wait "$BOT_PID"
BOT_EXIT=$?
kill -TERM "$PROXY_PID" 2>/dev/null
wait "$PROXY_PID" 2>/dev/null
exit "$BOT_EXIT"
