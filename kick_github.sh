#!/bin/bash
# Starts the GitHub run for Krit + Noriel (Cloudflare blocks this server for those two).
cd "$(dirname "$0")"; set -a; . ./.env; set +a
[ -z "$GH_TOKEN" ] && { echo "no GH_TOKEN"; exit 0; }
code=$(curl -s -o /tmp/kick.out -w '%{http_code}' -X POST -m 20 \
  -H "Authorization: Bearer $GH_TOKEN" -H 'Accept: application/vnd.github+json' \
  https://api.github.com/repos/iByster/pokemon-restock-bot/actions/workflows/watch.yml/dispatches \
  -d '{"ref":"main","inputs":{"report":"false"}}')
echo "$(date -u +%FT%TZ) github kick -> $code"; [ "$code" = 204 ] || head -c 300 /tmp/kick.out
# Fetch the latest Krit + Noriel results for /status
url=$(curl -s -m 20 -H "Authorization: Bearer $GH_TOKEN" -H 'Accept: application/vnd.github+json' \
  'https://api.github.com/repos/iByster/pokemon-restock-bot/actions/artifacts?name=kn-state&per_page=1' \
  | .venv/bin/python -c 'import sys,json; a=json.load(sys.stdin).get("artifacts",[]); print(a[0]["archive_download_url"] if a and not a[0]["expired"] else "")')
if [ -n "$url" ]; then
  curl -s -L -m 30 -H "Authorization: Bearer $GH_TOKEN" -o /tmp/kn.zip "$url" && mkdir -p state && \
  .venv/bin/python -c 'import zipfile; z=zipfile.ZipFile("/tmp/kn.zip"); open("state/kn_state.json.tmp","wb").write(z.read(z.namelist()[0]))' && \
  mv state/kn_state.json.tmp state/kn_state.json && echo "kn-state updated"
fi
