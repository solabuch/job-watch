# job_watch

Watches Telegram job channels and the DOU / Djinni RSS feeds for Python and automation vacancies, freelance orders and simple entry-level jobs, filters out the noise and sends a digest to a Telegram bot. Runs every 30 minutes from a scheduler; new items can also land in the inbox of [tracker-miniapp](https://github.com/solabuch/tracker-miniapp).

Messages and UI strings are in Ukrainian – the sources are Ukrainian job boards and channels.

## Sources

- **Telegram channels** – read through a user account with Telethon, without joining them. The last seen message id is stored per channel; a newly added channel is read only for the last `first_run_hours`. Chats marked `noisy: true` pass only posts that look like a vacancy or an order.
- **RSS** – the official DOU and Djinni feeds (no page scraping). Djinni's feed has no work-format field, so the same feed is also fetched with `&employment=remote`, `partly_remote` and `office`, and every vacancy is labelled "remote", "hybrid" or "office". DOU puts the format in the title ("…, Kyiv, remote").
- **Office-only vacancies** are dropped when `office.drop` is on, hybrid ones too with `office.drop_hybrid`, except titles matching `office.keep` (a city where an office job is fine).

## Filtering

All rules are regular expressions in `config.json → patterns`, so tuning needs no code changes.

| Category | Rule |
|---|---|
| 🐍 Python / automation | Python, bots, scraping, n8n/Zapier, LLM… |
| 🛠 Orders | the same, plus signs of a one-off task (spec, budget, "need to build") |
| 🍃 Simple jobs | support, QA, moderation, data labelling – matched on the **title only**, because such words appear everywhere |

Dropped: senior/lead roles, language-specific support roles, off-topic titles (sales, design, SMM, teaching, forex), scam patterns (pay per day, "chatters", 18+), freelancers advertising themselves.

Duplicates are removed by a hash of the normalized text (the same post reposted in several channels) and by the link without its query string. Seen keys are kept for 45 days.

## Digest

HTML messages grouped by category, split to stay under Telegram's 4096-character limit, sent silently during quiet hours (`quiet_hours`). If the tracker is configured, the last message gets a Web App button that opens the tracker's inbox. If sending fails the state is not saved, so the next run retries.

## Setup

```bash
pip install telethon            # RSS part needs only the standard library
cp .env.example .env            # bot token, chat id, Telegram API id/hash
python watch.py --login         # once: phone + code, creates the session
python watch.py --dry           # print the digest, send and save nothing
python watch.py                 # one pass
python watch.py --no-tg         # RSS only
```

Schedule it every 30 minutes – Windows Task Scheduler (`pythonw.exe watch.py`) or cron.

## Files

- `watch.py` – everything: sources, classification, dedup, digest, sending.
- `config.json` – channels, feeds, patterns, quiet hours.
- `.env` – tokens (not committed), see `.env.example`.
- `state.json` – last ids and seen keys; delete it to start from scratch.
- `watch.log` – rotating log.
