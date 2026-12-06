<p align="center">
  <img src="assets/ratingguard-logo.png" alt="ratingguard logo: a bush baby in knight's armour with a film-check badge" width="200">
</p>

<h1 align="center">ratingguard</h1>

<p align="center"><b>Catches wrong age ratings in Plex before a kid profile shows them,<br>
and lets you manage what the kids can watch by chatting with a Telegram bot.</b></p>

Plex decides what a restricted (kid) profile can see from each title's content rating, and that
rating comes from metadata that is occasionally just wrong. One bad refresh can turn an adult
cartoon into `TV-Y`, and it quietly appears on a young child's home screen. Fixing it by hand,
or deciding which borderline titles the kids may see, means digging through Plex's Edit screens.

ratingguard is a small container that does two jobs:

- **Screens every new or refreshed title automatically**, and holds anything rated too loosely.
- **Gives you a Telegram bot** to approve or undo holds, check on things, and curate the kids'
  library in plain language ("which of our PG movies would suit a 5 year old?"). Nothing
  changes until you tap a button.

## Automatic screening

ratingguard listens to Plex's live event stream and checks each new or refreshed movie, show
and episode:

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

How the screening behaves:

- **It only ever tightens.** The automatic checks can raise a rating (a hold) but never lower
  one. Loosening a rating, such as letting a title onto the kids' profile, only happens when a
  person decides: a button in Telegram, or an edit in Plex.
- **Your decisions win.** A locked Content Rating (set in Plex's Edit screen, or through the
  bot) is never touched or re-checked. A locked show rating covers its episodes. That lock is
  the allow-list.
- **Fails open.** If the API is down, out of budget or refuses, the title keeps its rating and
  is retried later; a health file and `/status` report the problem.
- **Report-only mode** (`REPORT_ONLY=1`, the default) sends the same findings with *Allow as is*
  and *Hold now* buttons but changes nothing on its own. Start there.
- **Cost is capped.** A daily budget (estimated from token use) stops the model checks, not
  the rules, when spent. The first pass over a whole library gets a separate one-time allowance.

## The Telegram bot

The bot is where you live with ratingguard day to day. Only the Telegram users you list can
use it.

<table>
<tr>
<td width="33%" valign="top"><img src="docs/hold.png" alt="Hold alerts with Allow original and Keep held buttons"></td>
<td width="33%" valign="top"><img src="docs/chat.png" alt="Asking the bot for kid-friendly movies and approving changes with Apply buttons"></td>
<td width="33%" valign="top"><img src="docs/status.png" alt="The /status and /review commands"></td>
</tr>
<tr>
<td valign="top"><b>Holds.</b> Every hold arrives with the reason and one-tap <i>Allow original</i> /
<i>Keep held</i>.</td>
<td valign="top"><b>Chat.</b> Ask about the library and curate the kids' profile; changes wait for
<i>Apply</i>.</td>
<td valign="top"><b>/status and /review.</b> Health and spend, and findings still waiting for
a decision.</td>
</tr>
</table>

<sub>Mock-ups built from the bot's real message formats, with made-up titles and numbers
(<a href="docs/make_screenshots.py">docs/make_screenshots.py</a>).</sub>

- **Allow-list and block by chatting.** Write in plain language: "which PG or unrated movies
  could work for a 5 year old?", "let the kids see The Iron Giant", "keep Over the Garden
  Wall off the kids' profile". A Claude model (Sonnet by default) looks things up in your
  library, gives its reasoning, and sends each proposed change as its own message with
  **Apply** / **Skip**. Applying sets and locks the rating (for a show, its episodes too), so
  this is how you grow the kids' library deliberately, not only how you clean up mistakes. The
  chat's lookups are read-only, and nothing changes until you tap Apply. Chat has its own
  daily budget.
- **Decide on holds.** *Allow original* restores the rating and locks it so it won't be held
  again; *Keep held* records your decision.
- `/status`: health, holds waiting for a decision, today's API spend.
- `/review`: re-sends report-only findings that a kid profile can still see, with buttons.
- `/new`: starts a fresh chat conversation.

Without Telegram, ratingguard still screens and holds titles and logs what it did, but you
can't approve, undo or chat from your phone.

> ratingguard is a safety net, not a parental-control system. Language models make mistakes,
> ratings systems differ between countries, and nothing replaces knowing what your kids watch.

## Requirements

- Plex Media Server, reachable from the container, with a kid profile restricted by rating
  (Plex: Settings > Manage Library Access / Plex Home > the user > Restrictions).
- An Anthropic API key. Typical cost is cents per day; the first pass over a large library is
  well under a few dollars (`BACKFILL_BUDGET_USD` caps it).
- Recommended: a Telegram bot (from [@BotFather](https://t.me/BotFather)). Give it the logo
  from `assets/` with BotFather's `/setuserpic` if you like.
- Optional: Sonarr and/or Radarr.
- Docker on amd64 or arm64.

## Quick start

Images are published for `linux/amd64` and `linux/arm64` on both registries:
`ghcr.io/kc3bzu/plex-ratingguard` and `docker.io/kc3bzu/plex-ratingguard`. Tags: `latest`
(newest release), `X.Y.Z` / `X.Y`, and `edge` (the main branch).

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
3. Fill in `ANTHROPIC_API_KEY` and the Telegram settings (optional, but that's how you
   approve, undo and chat), plus Sonarr/Radarr if you use them.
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
- Titles and summaries from Plex are passed to the models as data; the prompts say so. An
  automatic check can only tighten a rating, and a chat suggestion only takes effect when a
  listed user taps Apply.
- Plex and Sonarr/Radarr access is read-only except Plex rating and label edits.

## License

[MIT](LICENSE)

The ratingguard logo was generated with OpenAI image generation. Any copyright the project
author holds in the logo is licensed under this repository's MIT License. See
[assets/LOGO-PROVENANCE.md](assets/LOGO-PROVENANCE.md).
