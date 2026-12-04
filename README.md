# laptop-price-watcher

Discord-alerted price watcher for **gaming/pro laptops** and **prebuilt gaming desktops** in Quebec/Canada. It runs on GitHub Actions twice daily using a standard Discord webhook (`DISCORD_WEBHOOK_URL`) — no custom always-on bot host required — posting NEW/DROP deal alerts for both laptops and prebuilt desktops plus a clean daily Top-10 value digest.

Retailer coverage includes Best Buy CA (with live batch stock checks), Newegg CA, Walmart CA, Canada Computers, Memory Express, Lenovo CA, RedFlagDeals, Apple CA, and Visions Electronics.

## Watched tiers

- **Laptops (`watch_tiers`)**: four CPU tiers covering Intel Core Ultra/Core HX, AMD Ryzen HX / Ryzen AI, and Apple M3/M4/M5 Pro/Max chips. Snapdragon processors are excluded.
- **Prebuilt Desktops (`prebuilt_watch_tiers`)**: five GPU tiers covering RTX 5090/5080/5070 Ti/5070/5060 Ti/5060, RTX 40-series, and Radeon RX 9070 XT/9070/9060 XT/7900/7800/7700 builds, paired with modern desktop CPUs (`prebuilt_require_modern_cpu: true` filters out legacy i7-6700/i5-8400 marketplace towers).

See `config.yaml` for the canonical allowlists and CAD price ceilings.

## Setup

### 1. Discord webhook (standard setup)

1. Open Discord, go to the server you want alerts in.
2. **Server Settings → Integrations → Webhooks → New Webhook**.
3. Name it (e.g. "PC deals"), pick the channel, click **Copy Webhook URL**.
4. Paste into `.env` (for local runs) or GitHub Actions secret `DISCORD_WEBHOOK_URL`:
   ```
   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
   ```
5. Treat that URL like a password — `.env` is already in `.gitignore`.

### 2. Install

```bash
pip install -r requirements.txt
cp .env.example .env   # then edit .env
```

### 3. Optional interactive Discord bot

The regular webhook setup already delivers NEW/DROP alerts and the daily scannable Top-10 digest for both laptops and prebuilt desktops. If you also want on-demand `/deals`, `/laptops`, `/prebuilts`, and `/digest` slash commands:

1. Create an application at the [Discord Developer Portal](https://discord.com/developers/applications), add a bot, and copy its token.
2. Under **OAuth2 → URL Generator**, select `bot` and `applications.commands`; grant **Send Messages** and **Embed Links**, then invite it to the server.
3. Set `DISCORD_BOT_TOKEN` (and optionally `DISCORD_GUILD_ID` / `DISCORD_CHANNEL_ID`) in `.env`.
4. Run `python discord_bot.py` on an always-on host (and optionally set `ranking.presentation: menu` in `config.yaml` if you want the interactive bot instead of the webhook to post the daily digest).

### 4. Verify locally

```bash
pytest tests/                                                        # unit tests
python -m notifier.discord --test                                    # smoke-test webhook (laptop + prebuilt + digest)
python watcher.py --digest-preview                                   # inspect current Top 10 laptops & prebuilts in terminal
python watcher.py --dry-run --retailer bestbuy_prebuilts --debug     # dry-run one prebuilt retailer
python watcher.py --dry-run --debug                                  # dry-run all retailers
python watcher.py --once                                             # refresh catalog + NEW/DROP alerts + daily digest
```

### 5. GitHub Actions

1. Push to a GitHub repo.
2. **Settings → Secrets and variables → Actions → New repository secret**:
   - Name: `DISCORD_WEBHOOK_URL`
   - Value: same URL from step 1
3. **Actions tab → Laptop watcher → Run workflow** to trigger a canary run.
4. The twice-daily schedule (`0 13,1 * * *`) takes over after the canary succeeds.

## Daily value digest & UX

By default (`ranking.presentation: digest`, `only_on_change: true`), the regular webhook posts one compact, easy-to-scan message per category (**Laptops** and **Prebuilt Desktops**, up to 10 each, ≤ $3,000 CAD) at most once per UTC day — and **only when that category's Top 10 actually changed** since the last posted digest:

- **Top-10 Quick-Compare Leaderboard** (`#1` best-first) with medals, inline change callouts (`✨ What's new`, `🆕` new Top-10 entries, `📉`/`📈` price moves, `▲`/`▼` rank shifts), clickable titles, CAD price, compact specs (`CPU · GPU · RAM · Storage`), value score, retailer, and stock indicator (`🟢` verified in stock / `⚪` check retailer).
- **Top 3 Spotlight Cards** (`ranking.spotlight_count: 3`) with thumbnails, estimated hardware value margin, and full spec fields.
- Multi-alert cycles also prepend a **Quick-Scan Overview** embed grouping new laptop and prebuilt alerts at the top before the detailed cards.

Legacy modes remain supported in `config.yaml`: `presentation: stack` (10 individual cards worst-first) and `presentation: menu` (disables webhook daily rankings when using `discord_bot.py`).

The auditable value index in `ranking.py` is:

```
estimated fair hardware value / current price × 100
```

## BuyRAM.ca refresh monitor

`buyram_monitor.py` tracks [https://buyram.ca/shop/](https://buyram.ca/shop/) (via its public WooCommerce Store API, WP product `modified_gmt` timestamps, and `/shop/` product grid) to record exact refresh/restock timestamps:

```bash
python buyram_monitor.py                   # monitor continuously every 15s
python buyram_monitor.py --interval 10     # custom interval
python buyram_monitor.py --status          # show status, historical batches, and detected refreshes
python buyram_monitor.py --webhook         # also post refresh/restock alerts to DISCORD_WEBHOOK_URL
```

State and refresh logs are written locally to `buyram_state.json`, `buyram_events.jsonl`, and `buyram_monitor.log` (all gitignored).

## Flags

```bash
python watcher.py --once                  # single run, then exit
python watcher.py --dry-run               # print would-be alerts, no Discord, no DB writes
python watcher.py --retailer NAME         # restrict to one retailer (repeatable)
python watcher.py --digest-preview        # print current Top 10 laptops & prebuilts from state.db
python watcher.py --debug                 # verbose logging + per-retailer scan stats
```
