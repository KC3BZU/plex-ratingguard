# ratingguard

**Catches wrong age ratings in Plex before a kid profile shows them.**

Plex decides what a restricted (kid) profile can see from each title's content rating, and that
rating comes from metadata that is occasionally just wrong. One bad refresh can turn an adult
cartoon into `TV-Y`, and it quietly appears on a young child's home screen.

ratingguard is a small container that watches your Plex server and checks every new or
refreshed movie, show and episode before a kid is likely to find it:

1. **Rules (free).** Flags a rating that loosened since it was last seen, that is looser than
   Sonarr's or Radarr's certification or Plex's own upstream metadata, or an episode rated
   looser than its show.
2. **Quick model check.** A fast Claude model (Haiku by default) asks "is this rating plausible
   for this title?" for each new movie, show or season.
3. **Deep model check.** For titles a kid profile would actually see, a stronger Claude model
   (Opus by default) reviews the title, optionally searching parental guides.

When a check fails, ratingguard **holds** the title: it writes a stricter rating, locks it, adds
the label `ratingguard-held`, and sends you a Telegram message with **Allow original** and
**Keep held** buttons. Everything is a metadata edit: nothing restarts Plex, rescans a library
or interrupts playback.

Design choices worth knowing:

- **Your decisions win.** A locked Content Rating (one you set in Plex's Edit screen, or one you
  approved through the bot) is never touched or re-checked. A locked show rating covers its
  episodes. That lock is the allow-list.
- **The model can only make things stricter.** Its answers can cause a hold, never loosen a rating.
- **Fails open.** If the API is down, out of budget or refuses, the title keeps its rating and
  is retried later; a health file and `/status` report the problem.
- **Report-only mode** (`REPORT_ONLY=1`, the default) sends the same findings with *Allow as is*
  and *Hold now* buttons but changes nothing on its own. Start there.
- **Cost is capped.** A daily budget (estimated from token use) stops the checks, not the
  rules, when spent. The first pass over a whole library gets a separate one-time allowance.

> ratingguard is a safety net, not a parental-control system. Language models make mistakes,
> ratings systems differ between countries, and nothing replaces knowing what your kids watch.

## Telegram bot

With a Telegram bot configured, allowed users get alerts and can talk to it:

- `/status`: health, holds waiting for a decision, today's API spend.
- `/review`: re-sends report-only findings that a kid profile can still see.
- `/new`: starts a fresh chat conversation.
- **Free text**: ask about the library ("which PG movies would suit a 6 year old?", "let the
  kids see My Neighbor Totoro"). A Claude model answers with read-only lookups; any rating
  change it suggests arrives as its own message with **Apply** / **Skip** buttons, and nothing
  changes until you tap Apply. Chat has its own daily budget.

Without Telegram, ratingguard still holds titles and logs what it did, but you can't approve or
undo from your phone.

## Requirements

- Plex Media Server, reachable from the container, with a kid profile restricted by rating
  (Plex: Settings > Manage Library Access / Plex Home > the user > Restrictions).
- An Anthropic API key. Typical cost is cents per day; the first pass over a large library is
  well under a few dollars (`BACKFILL_BUDGET_USD` caps it).
- Optional: a Telegram bot (from [@BotFather](https://t.me/BotFather)), Sonarr and/or Radarr.
- Docker on amd64 or arm64.

## Quick start

```sh
mkdir ratingguard && cd ratingguard
curl -fsSLO https://raw.githubusercontent.com/kc3bzu/plex-ratingguard/main/docker-compose.yaml
curl -fsSL -o .env https://raw.githubusercontent.com/kc3bzu/plex-ratingguard/main/.env.example
chmod 600 .env
```

1. Edit `docker-compose.yaml`: set `TZ`, `PLEX_URL` and `KID_RATINGS` to match your setup.
2. Get a Plex token for ratingguard's own device and put it in `.env` as `PLEX_TOKEN`:
   ```sh
   docker compose run --rm ratingguard plex-login
   ```
   It prints a code to enter at <https://plex.tv/link>, then the token. The device shows up
   as "ratingguard" under Plex > Settings > Authorized Devices, where you can revoke it alone.
3. Fill in `ANTHROPIC_API_KEY`, and optionally the Telegram and Sonarr/Radarr settings.
4. Start it and watch the first pass:
   ```sh
   docker compose up -d && docker compose logs -f
   ```
5. Once the report-only findings look right, set `REPORT_ONLY: "0"` and `docker compose up -d`.

## Configuration

Credentials go in `.env` (or any of: env var `NAME`, a file named by `NAME_FILE`, or a Docker
secret at `/run/secrets/<name in lower case>`).

| Credential | Required | |
|---|---|---|
| `PLEX_TOKEN` | yes | From `plex-login` above. |
| `ANTHROPIC_API_KEY` | yes | |
| `TELEGRAM_BOT_TOKEN` | no | Alerts and the bot. |
| `SONARR_API_KEY`, `RADARR_API_KEY` | with their URL | Sonarr/Radarr > Settings > General. |

| Setting | Default | |
|---|---|---|
| `PLEX_URL` | `http://127.0.0.1:32400` | |
| `KID_RATINGS` | `TV-Y,TV-G,G` | Ratings a kid profile shows. Titles with these get the deep check. |
| `KID_AGES` | `3 to 7` | Who the kid profile is for, as described to the models. |
| `REPORT_ONLY` | `1` | `0` = hold for real. |
| `TELEGRAM_ALLOWED_USERS` | | `id:Name,id:Name`. Everyone else is ignored. |
| `SONARR_URL`, `RADARR_URL` | | Empty = skip that comparison. |
| `LIGHT_MODEL` | `claude-haiku-5-5` | Quick check. |
| `DEEP_MODEL` / `DEEP_EFFORT` | `claude-opus-5-5` / `medium` | Deep check. |
| `CHAT_MODEL` / `CHAT_EFFORT` | `claude-sonnet-5-5` / `medium` | Telegram chat. |
| `SEARCH_DOMAINS` | `commonsensemedia.org,imdb.com` | Sites the deep check may search. Empty = no web search. |
| `FALLBACKS` | `default` | Server-side model fallback for the deep check. Empty = off. |
| `DAILY_BUDGET_USD` | `0.50` | Estimated daily cap for the checks. |
| `BACKFILL_BUDGET_USD` | `4.00` | Extra one-time allowance for the first full pass. |
| `CHAT_DAILY_BUDGET_USD` | `1.00` | Separate cap for chat. |
| `CHAT_IDLE_MINUTES` | `30` | Chat forgets the conversation after this long. |
| `GATE1_MIN_CONFIDENCE` | `0.6` | Quick-check confidence needed to hold. |
| `SWEEP_HOURS` | `6` | Full-library safety-net sweep; Plex's event stream does the real work. |
| `DEBOUNCE_SECONDS` | `60` | Wait after an event before checking. |
| `LLM_RETRY_MINUTES` | `30` | Retry delay when a model check fails. |
| `PLEX_CLIENT_ID` | generated | Plex device identity; kept in `/data` if not set. |
| `DATA_DIR` | `/data` | |
| `HEALTH_FILE` | `/data/health.json` | `{"ok": bool, "problems": [...], ...}`, rewritten every few seconds. |

Spend figures are estimates from token counts; the Anthropic Console has the real bill. Set a
spend limit there too.

## How a hold looks in Plex

- The rating is changed and **locked** (padlock on Content Rating in the Edit screen).
- Movies and shows get the label `ratingguard-held`; a held show also takes its kid-rated
  episodes with it.
- *Allow original* restores the original rating and keeps it locked, so it won't be held again.
- Titles a parent allows onto kid profiles through chat get the label `ratingguard-allowed`.

Everything ratingguard does is written to `/data/audit.jsonl`; model spend to `/data/usage.jsonl`.

## Notes

- Ratings are compared as ages, so US TV, US film and Plex's `country/rating` forms
  (`gb/15`, `de/12`, ...) can be mixed. Unknown or missing ratings are never treated as kid-safe.
- Titles and summaries from Plex are passed to the models as data; the prompts say so, and a
  model's answer can only tighten a rating.
- Plex and Sonarr/Radarr access is read-only except Plex rating and label edits.

## License

[MIT](LICENSE)
