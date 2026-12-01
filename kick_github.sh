#!/bin/bash
# Starts the GitHub run for Krit + Noriel (Cloudflare blocks this server for those two).
cd "$(dirname "$0")"; set -a; . ./.env; set +a
[ -z "$GH_TOKEN" ] && { echo "no GH_TOKEN"; exit 0; }
code=$(curl -s -o /tmp/kick.out -w '%{http_code}' -X POST -m 20 \
  -H "Authorization: Bearer $GH_TOKEN" -H 'Accept: application/vnd.github+json' \
  https://api.github.com/repos/iByster/pokemon-restock-bot/actions/workflows/watch.yml/dispatches \
  -d '{"ref":"main","inputs":{"report":"false"}}')
echo "$(date -u +%FT%TZ) github kick -> $code"; [ "$code" = 204 ] || head -c 300 /tmp/kick.out
# Latest Krit + Noriel results for /status: the GitHub watcher saves them to branch kn-state
curl -sf -m 20 -H "Authorization: Bearer $GH_TOKEN" -H 'Accept: application/vnd.github.raw' \
  'https://api.github.com/repos/iByster/pokemon-restock-bot/contents/state.json?ref=kn-state' \
  -o state/kn_state.json.tmp && mv state/kn_state.json.tmp state/kn_state.json && echo "kn-state updated" || echo "kn-state not available yet"
