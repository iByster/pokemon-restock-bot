#!/bin/bash
# Runs bot.py forever: direct shops every FAST seconds, proxy shops every PROXY_EVERY seconds.
cd "$(dirname "$0")"
set -a; . ./.env; set +a
P="$PROXY_URL"; last=0
while true; do
  s=$(date +%s)
  if [ -n "$P" ] && [ $((s-last)) -ge ${PROXY_EVERY:-300} ]; then
    PROXY_URL="$P" timeout 600 .venv/bin/python bot.py; last=$s
  else
    PROXY_URL="$P" FAST_RUN=1 timeout 600 .venv/bin/python bot.py
  fi
  w=$(( ${FAST:-60} - ($(date +%s) - s) )); [ $w -gt 5 ] && sleep $w || sleep 5
done
