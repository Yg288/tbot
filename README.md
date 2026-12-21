# ClipFromLinkBot — standalone

The same bot, running on your own machine. No Muse, no credits,
no approval cards, nothing to wake up. It downloads X / Instagram /
YouTube links and does the product-post editing exactly as before.

## What you need

1. **A machine that stays on.** Any one of:
   - A cheap VPS (~$4–6/month, e.g. Hetzner CX22 or similar) — simplest.
   - Oracle Cloud Always Free or Google Cloud e2-micro free tier.
   - A computer/Raspberry Pi at home that stays on.
   Code alone can't run by itself — it needs one of these to live on.
   That machine is the only ongoing cost; everything else is free.
2. **The bot token.** In Telegram, open **@BotFather** → `/mybots` →
   **ClipFromLinkBot** → **API Token**. Copy it. Do not send it to
   anyone, including Muse — you paste it only into the installer
   prompt or the `.env` file on your server.

## Install (VPS, recommended)

On a fresh Ubuntu/Debian server, as root:

```bash
apt-get update && apt-get install -y unzip
unzip clipfromlinkbot-standalone.zip
cd clipfromlinkbot-standalone
bash install.sh
```

Paste the token when asked. That's it: systemd starts the bot on
boot, restarts it if it crashes, and updates yt-dlp/gallery-dl
weekly by itself (sites change; the downloaders must keep up).

Check it: `journalctl -u clipfromlinkbot -f`
You should see `mode: polling` (or `webhook+wake-queue`, see below).

## Install (Docker, any machine)

```bash
cp .env.example .env   # put the token in .env
docker compose up -d --build
docker compose logs -f
```

## Cutover from the Muse copy — read this

Only one copy may answer at a time.

- **Plain polling (fully independent, recommended):** the bot talks
  directly to Telegram. Before starting the standalone copy, the
  webhook must be removed or Telegram rejects polling. Run once,
  anywhere:
  `curl "https://api.telegram.org/bot<TOKEN>/deleteWebhook"`
  Then start the standalone bot. You lose the instant 👀 receipt
  (that came from the Cloudflare queue); everything else is the
  same, and Telegram itself queues messages for 24h if your server
  is briefly down.
- **Keep the Cloudflare queue:** set `QUEUE_SECRET` (and optionally
  `WORKER_URL`) in `.env` and leave the webhook in place. The bot
  then consumes the same queue as before, with the instant 👀 /
  Done toast. Cloudflare is your account, not Muse, so this is
  still independent of Muse and credits.

Either way, tell Muse to stop its copy (watchdog + wake-check)
once the standalone one answers a test link, so the two don't
fight. Rollback is the reverse: stop the standalone bot, restore
the webhook if you removed it, restart the Muse copy.

## Files

- `bot.py` — the bot (same code as the Muse copy, token from env).
- `telegram.py` — Telegram API helper, token from `BOT_TOKEN`.
- `install.sh` — VPS installer (systemd + weekly self-update).
- `Dockerfile`, `docker-compose.yml` — container install.
- `.env.example` — token / optional queue settings.
- State (journal, offsets, Done pairs) lives in `BOT_DATA_DIR`
  (`/opt/clipfromlinkbot/data` or the Docker `botdata` volume).

## GitHub Actions (free, no server)

`.github/workflows/bot.yml` runs the bot on GitHub's machines:
each run polls Telegram for ~5h45m, a 5-minute schedule keeps the
next run queued, state carries over in the Actions cache, and
yt-dlp/gallery-dl install fresh (latest) every run. The repo must
be public — private repos get only 2,000 free Actions minutes a
month, far too few for an always-on bot. The code is public; the
token is an encrypted repo secret and state is never committed.

Setup is one secret: repo **Settings → Secrets and variables →
Actions → New repository secret**, name `BOT_TOKEN`, value = the
token from @BotFather. The bot starts by itself within 5 minutes,
removes the old webhook, and takes over polling. No Muse, no
credits, no approval cards.
