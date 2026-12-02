#!/bin/bash
# Runs bot.py forever: direct shops every FAST seconds, proxy shops every PROXY_EVERY seconds.
# If bot.py fails 5 rounds in a row, it sends one Telegram warning (and one when it recovers).
cd "$(dirname "$0")"
set -a; . ./.env; set +a
P="$PROXY_URL"; last=0; bad=0
tg() { curl -s -m 15 -o /dev/null "https://api.telegram.org/bot$TELEGRAM_TOKEN/sendMessage" \
        --data-urlencode "chat_id=$TELEGRAM_CHAT_ID" --data-urlencode "text=$1"; }
while true; do
  s=$(date +%s)
  if [ -n "$P" ] && [ $((s-last)) -ge ${PROXY_EVERY:-300} ]; then
    PROXY_URL="$P" timeout 600 .venv/bin/python bot.py; rc=$?; last=$s
  else
    PROXY_URL="$P" FAST_RUN=1 timeout 600 .venv/bin/python bot.py; rc=$?
  fi
  if [ $rc -ne 0 ]; then
    bad=$((bad+1))
    [ $bad -eq 5 ] && tg " Restock bot (${LANE:-main} loop) is CRASHING on the Oracle server (5 rounds in a row, last exit code $rc). Alerts from 20 shops have stopped. Check: sudo journalctl -u ${UNIT:-restock.service} -n 50"
  else
    [ $bad -ge 5 ] && tg " Restock bot (${LANE:-main} loop) on the Oracle server is running again."
    bad=0
  fi
  w=$(( ${FAST:-60} - ($(date +%s) - s) )); [ $w -gt 5 ] && sleep $w || sleep 5
done
