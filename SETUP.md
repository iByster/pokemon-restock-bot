# Pokemon / Riftbound restock bot  setup

Watches 23 Romanian TCG shops and sends a Telegram message when a Pokemon or
Riftbound product is NEW, BACK IN STOCK or CHEAPER. Merch (Funko, plush, clothes...),
singles under 50 lei and price increases are ignored.

## How it runs (3 workers)

| Worker | Shops | How often | Cost |
|---|---|---|---|
| Oracle Cloud server (Always Free VM, Frankfurt) | 14 shops directly | ~every 1 min | free |
| Same server, through a residential proxy (DataImpulse) | 6 shops that block servers (`"use_proxy": true`) | every 2 min | ~$1 per GB |
| GitHub Actions (this repo, public = free minutes) | Krit, Noriel, Smyk (block the server and the proxy) | ~every 1 min | free |

- The server runs `loop.sh` forever (systemd service `restock`).
- Every 5 min the server starts the GitHub workflow (`kick_github.sh`, systemd timer `kick-github`).
  Each GitHub run checks its shops 5 times, ~1 min apart, and uploads its results (artifact `kn-state`);
  the server downloads them so `/status` covers every shop.
- Only the server answers Telegram commands and sends the daily health check.

## Telegram commands

- `/status` - every shop, product counts, problems.
- `/deals` (also `/promo`, `/oferte`, `/reduceri`) - running promotions (server shops).

## Built-in alarms

- A shop not loading for ~6 hours -> warning (and an all-clear when it's back).
- A shop suddenly showing far fewer products than usual (page changed) -> warning.
- `bot.py` crashing 5 rounds in a row on the server -> warning (sent by `loop.sh`).
- The server not starting GitHub for 20+ min (server down) -> warning from GitHub's own timer,
  at most about once an hour.

## Files

| File | What it is |
|---|---|
| `bot.py` | the checker: reads shops, compares with last time, sends alerts |
| `shops.json` | the shop list: URLs, `use_proxy`, `exclude`, `enabled` |
| `loop.sh` | server loop (speeds come from `.env`) |
| `kick_github.sh` | starts the GitHub run, fetches its results |
| `.github/workflows/watch.yml` | GitHub run for Krit, Noriel, Smyk (+ server watchdog) |
| `.github/workflows/test-shops.yml` | manual test: can GitHub reach a shop? (sends nothing) |

## Server settings (`/home/ubuntu/bot/.env`, never committed)

```
TELEGRAM_TOKEN=...        # from @BotFather
TELEGRAM_CHAT_ID=...      # your chat id
PROXY_URL=http://...      # DataImpulse proxy line
GH_TOKEN=github_pat_...   # fine-grained token, this repo only, Actions: read and write
FAST=60                   # seconds between rounds
PROXY_EVERY=120           # seconds between proxy rounds
SKIP_SHOPS=Krit,Noriel,Smyk
EXTERNAL_STATE=/home/ubuntu/bot/state/kn_state.json
SPEED_NOTE="..."          # line shown in /status
```

GitHub secrets (Settings -> Secrets -> Actions): `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `PROXY_URL`.

## Everyday operations (on the server)

Get in: Oracle console -> Cloud Shell -> `ssh -i ~/.ssh/restockbot ubuntu@$(cat ~/bot_ip)`

```
systemctl status restock                      # is the bot running?
sudo journalctl -u restock -n 50              # recent output / errors
sudo journalctl -u kick-github -n 10          # GitHub starts (expect "-> 204")
sudo systemctl restart restock                # after editing .env, bot.py or shops.json
git pull / git commit / git push              # the server pushes with its deploy key
```

## When a shop breaks

1. Test it from the server: `curl -s -o /dev/null -w '%{http_code}' <url>`.
2. Blocked from the server? Set `"use_proxy": true` in `shops.json` (costs proxy data).
3. Blocked through the proxy too? Run the "Test shops from GitHub" workflow; if GitHub
   reaches it, add it to `ONLY_SHOPS` in `watch.yml` and to `SKIP_SHOPS` in `.env`.
4. Behind Cloudflare's "Just a moment" check everywhere? Pause it (`"enabled": false`).
   The bot does not try to get around bot checks.

## Rollback

- Branch `stable` = last known-good version from before the server move.
- To go back to GitHub-only: remove `ONLY_SHOPS`, `NO_COMMANDS`, `NO_DAILY` from `watch.yml`
  and run `sudo systemctl disable --now restock kick-github.timer` on the server.
