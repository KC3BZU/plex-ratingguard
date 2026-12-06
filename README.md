<p align="center">
  <img src="https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/assets/ratingguard-logo.png" alt="ratingguard logo: a bush baby in knight's armour with a film-check badge" width="200">
</p>

<h1 align="center">ratingguard</h1>

<p align="center"><b>Catches wrong age ratings in Plex before a kid profile shows them,<br>
and lets you manage what the kids can watch by chatting with a Telegram bot.</b></p>

<p align="center">
  <a href="https://github.com/KC3BZU/plex-ratingguard/releases"><img src="https://img.shields.io/github/v/release/KC3BZU/plex-ratingguard?style=flat-square&color=94398d" alt="Release"></a>
  <a href="https://github.com/KC3BZU/plex-ratingguard/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/KC3BZU/plex-ratingguard/ci.yml?style=flat-square&label=build" alt="Build"></a>
  <a href="https://hub.docker.com/r/kc3bzu/plex-ratingguard"><img src="https://img.shields.io/docker/pulls/kc3bzu/plex-ratingguard?style=flat-square&color=94398d&logo=docker&logoColor=white" alt="Docker pulls"></a>
  <a href="https://github.com/KC3BZU/plex-ratingguard/pkgs/container/plex-ratingguard"><img src="https://img.shields.io/badge/ghcr.io-kc3bzu%2Fplex--ratingguard-94398d?style=flat-square&logo=github" alt="GHCR"></a>
  <img src="https://img.shields.io/badge/arch-amd64%20%7C%20arm64-555555?style=flat-square" alt="amd64 | arm64">
  <a href="https://github.com/KC3BZU/plex-ratingguard/blob/main/LICENSE"><img src="https://img.shields.io/github/license/KC3BZU/plex-ratingguard?style=flat-square&color=555555" alt="MIT license"></a>
</p>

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
  one, and a hold always writes a rating outside `KID_RATINGS`. Loosening a rating, such as
  letting a title onto the kids' profile, only happens when a person decides: a button in
  Telegram, or an edit in Plex. If no rating of the title's system would hide it (a very wide
  `KID_RATINGS`), nothing is changed and you get a message; health lists it until you set it.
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
use it, and only in a private chat with the bot: messages and button taps in groups are
ignored, even from a listed user, so replies and chat history never reach anyone else.

<table>
<tr>
<td width="33%" valign="top"><img src="https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/docs/hold.png" alt="Hold alerts with Allow original and Keep held buttons"></td>
<td width="33%" valign="top"><img src="https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/docs/chat.png" alt="Asking the bot for kid-friendly movies and approving changes with Apply buttons"></td>
<td width="33%" valign="top"><img src="https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/docs/status.png" alt="The /status and /review commands"></td>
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
(<a href="https://github.com/KC3BZU/plex-ratingguard/blob/main/docs/make_screenshots.py">docs/make_screenshots.py</a>).</sub>

- **Allow-list and block by chatting.** Write in plain language: "which PG or unrated movies
  could work for a 5 year old?", "let the kids see The Iron Giant", "keep Over the Garden
  Wall off the kids' profile". A Claude model (Sonnet by default) looks things up in your
  library, gives its reasoning, and sends each proposed change as its own message with
  **Apply** / **Skip**. Applying sets and locks the rating (for a show, its episodes too,
  except episodes with their own locked rating), so
  this is how you grow the kids' library deliberately, not only how you clean up mistakes. The
  chat's lookups are read-only, and nothing changes until you tap Apply. If the title's rating
  changed after the proposal, or it's a week old, Apply changes nothing and asks you to look
  again. Chat has its own daily budget.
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
- Recommended: a Telegram bot (from [@BotFather](https://t.me/BotFather)). Give it the
  [logo](https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/assets/ratingguard-logo.png)
  with BotFather's `/setuserpic` if you like. To find your numeric user ID for
  `TELEGRAM_ALLOWED_USERS`, message [@userinfobot](https://t.me/userinfobot). Each listed
  user talks to the bot in a private chat (open it and press Start); the bot does not answer
  in groups.
- Optional: Sonarr and/or Radarr.
- Docker on amd64 or arm64.

## Images and tags

| Registry | Image |
|---|---|
| GitHub Container Registry | `ghcr.io/kc3bzu/plex-ratingguard` |
| Docker Hub | `kc3bzu/plex-ratingguard` |

Both carry the same multi-arch images; pulling a tag picks the right one for your machine.

| Architecture | Available |
|---|:---:|
| x86-64 (`linux/amd64`) | ✅ |
| arm64 (`linux/arm64`, e.g. Raspberry Pi 4/5, Apple silicon, many NAS boxes) | ✅ |

| Tag | Description |
|---|---|
| `latest` | Newest release. |
| `X.Y.Z`, `X.Y` | A specific release, or the newest patch of a minor version. Pin one of these if you'd rather update deliberately. |
| `edge` | Built from the `main` branch on every commit. May break. |

## Usage

### 1. Get a Plex token

ratingguard signs in as a Plex device of its own, so you can revoke it alone later (Plex >
Settings > Authorized Devices > "ratingguard"):

```sh
docker run --rm -it -v ratingguard-data:/data ghcr.io/kc3bzu/plex-ratingguard:latest plex-login
```

It prints a code to enter at <https://plex.tv/link>, then the token. The `ratingguard-data`
volume keeps the device's identity; the service below uses the same one. (Using a host folder
for `/data` instead? Mount that folder here too.)

### 2. Run it

#### docker compose (recommended)

Paste this into a new `compose.yaml`, or as a service in an existing stack, and fill in the
blanks:

```yaml
services:
  ratingguard:
    image: ghcr.io/kc3bzu/plex-ratingguard:latest   # or kc3bzu/plex-ratingguard:latest
    container_name: ratingguard
    restart: unless-stopped
    environment:
      - TZ=Etc/UTC                       # budgets roll over at local midnight
      - PLEX_URL=http://plex:32400       # Plex as this container sees it (see below)
      - PLEX_TOKEN=                      # from step 1
      - ANTHROPIC_API_KEY=               # console.anthropic.com
      - TELEGRAM_BOT_TOKEN=              # optional, from @BotFather
      - TELEGRAM_ALLOWED_USERS=          # optional, e.g. 123456789:Sam,987654321:Robin
      - KID_RATINGS=TV-Y,TV-G,G          # what your kid profile shows
      - REPORT_ONLY=1                    # 1 = report only; set 0 once you trust it
      # - SONARR_URL=http://sonarr:8989  # optional second opinion on TV ratings
      # - SONARR_API_KEY=
      # - RADARR_URL=http://radarr:7878  # optional second opinion on movie ratings
      # - RADARR_API_KEY=
    volumes:
      - ratingguard-data:/data           # state, audit log, health.json
    read_only: true                      # optional hardening; the app needs none of
    tmpfs:                               # these privileges
      - /tmp
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true

volumes:
  ratingguard-data:
    name: ratingguard-data               # same volume the plex-login command in step 1 used
```

- **`PLEX_URL`**: `http://plex:32400` works when Plex is another service on the same Compose
  network. Plex running on the Docker host itself (including `network_mode: host`): use
  `http://host.docker.internal:32400` and add `extra_hosts: ["host.docker.internal:host-gateway"]`.
  Elsewhere on your LAN: `http://<plex-ip>:32400`.
- **Secrets out of the compose file**: put the credentials in an `.env` file and use
  `env_file: .env` instead, or use `PLEX_TOKEN_FILE=/run/secrets/plex_token` style variables
  with Docker secrets. See [Configuration](#configuration).
- **A host folder instead of a named volume** (e.g. `/path/to/ratingguard:/data`): the
  container runs as UID 10001 by default. Either `chown 10001 /path/to/ratingguard`, or add
  `user: "1000:1000"` with your own user and group IDs to match the folder's owner.

Prefer files you can diff against updates? The repo has a commented
[`docker-compose.yaml`](https://github.com/KC3BZU/plex-ratingguard/blob/main/docker-compose.yaml)
and [`.env.example`](https://github.com/KC3BZU/plex-ratingguard/blob/main/.env.example):

```sh
curl -fsSLO https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/docker-compose.yaml
curl -fsSL -o .env https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/.env.example
chmod 600 .env
```

#### docker cli

```sh
docker run -d \
  --name=ratingguard \
  --restart=unless-stopped \
  -e TZ=Etc/UTC \
  -e PLEX_URL=http://<plex-ip>:32400 \
  -e PLEX_TOKEN=... \
  -e ANTHROPIC_API_KEY=... \
  -e TELEGRAM_BOT_TOKEN=... \
  -e TELEGRAM_ALLOWED_USERS=123456789:Sam \
  -e REPORT_ONLY=1 \
  -v ratingguard-data:/data \
  --read-only --tmpfs /tmp --cap-drop=ALL --security-opt=no-new-privileges \
  ghcr.io/kc3bzu/plex-ratingguard:latest
```

### 3. First run

`docker compose logs -f ratingguard` (or `docker logs -f ratingguard`) shows the first pass
over your library. In report-only mode, findings arrive in Telegram with *Allow as is* /
*Hold now* buttons and nothing changes on its own. Once they look right, set `REPORT_ONLY=0`
and recreate the container.

The image has a Docker `HEALTHCHECK`, and `/data/health.json` names any problem (Plex stream
down, API key rejected, checks failing) for monitoring tools like Uptime Kuma.

## Updating

```sh
docker compose pull ratingguard && docker compose up -d ratingguard
docker image prune   # optional: remove the old image
```

With `docker run`: `docker pull` the image, then `docker rm -f ratingguard` and run the same
command again. State lives in `/data`, so nothing is lost. Changes are listed in
[CHANGELOG.md](https://github.com/KC3BZU/plex-ratingguard/blob/main/CHANGELOG.md) and on the
[releases page](https://github.com/KC3BZU/plex-ratingguard/releases). Tools like
[Diun](https://crazymax.dev/diun/) or Watchtower can tell you when a new image is out.

## Configuration

Every setting is an environment variable. Credentials can also come from a file named by
`NAME_FILE` (e.g. `PLEX_TOKEN_FILE=/run/secrets/plex_token`), or a Docker secret mounted at
`/run/secrets/<name in lower case>`.

| Credential | Required | |
|---|---|---|
| `PLEX_TOKEN` | yes | From `plex-login` ([step 1](#1-get-a-plex-token)). |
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
| `USAGE_KEEP_DAYS` | `90` | Days of `usage.jsonl` records to keep. |
| `GATE1_MIN_CONFIDENCE` | `0.6` | Quick-check confidence needed to hold. |
| `SWEEP_HOURS` | `6` | Full-library safety-net sweep; Plex's event stream does the real work. |
| `DEBOUNCE_SECONDS` | `60` | Wait after an event before checking. |
| `LLM_RETRY_MINUTES` | `30` | Retry delay when a model check fails. |
| `PLEX_CLIENT_ID` | generated | Plex device identity; kept in `/data` if not set. |
| `DATA_DIR` | `/data` | |
| `HEALTH_FILE` | `/data/health.json` | `{"ok": bool, "problems": [...], ...}`, rewritten every few seconds. |

Plain `http://` URLs for Plex, Sonarr and Radarr are fine on a trusted home LAN; `https://`
works too, with certificate checks. Requests that carry the Plex token or an API key never
follow redirects, so they can't be sent on to another host or downgraded to `http://`. Point
each URL at the final address, with the right scheme and port: a redirect shows up as an error
naming both addresses.

Spend figures are estimates from token counts; the Anthropic Console has the real bill. Set a
spend limit there too.

## How a hold looks in Plex

- The rating is changed and **locked** (padlock on Content Rating in the Edit screen).
- Movies and shows get the label `ratingguard-held`; a held show also takes its kid-rated
  episodes with it.
- *Allow original* restores the original rating and keeps it locked, so it won't be held again.
  Items whose rating someone changed after the hold are left as they are.
- Titles a parent allows onto kid profiles through chat get the label `ratingguard-allowed`.

## What ratingguard stores

Everything is in the `/data` volume:

- `audit.jsonl`: one line per finding, hold or decision (deep-check pass, hold, allow, chat
  apply): time, title and Plex ids, ratings, the check's reason, and the name (from
  `TELEGRAM_ALLOWED_USERS`) of whoever tapped a button. It is the record of what changed in
  Plex, so ratingguard keeps it until you delete or rotate it yourself; it holds no chat text.
- `usage.jsonl`: one line per model call, for the daily spend caps: time, day, check
  (`light`, `deep` or `chat`), model, token counts and estimated cost. Automatic checks also
  record the title they checked. Chat records hold only a random request id, never what you
  wrote. Lines older than `USAGE_KEEP_DAYS` (default 90) are removed at startup and at
  midnight.
- `ratingguard.db`: titles seen, holds and proposed changes. Chat conversations are kept in
  memory only and are dropped after `CHAT_IDLE_MINUTES` or a restart.

## Notes

- Ratings are compared as ages, so US TV, US film and Plex's `country/rating` forms
  (`gb/15`, `de/12`, ...) can be mixed. Unknown or missing ratings are never treated as kid-safe.
- Titles and summaries from Plex are passed to the models as data; the prompts say so. An
  automatic check can only tighten a rating, and a chat suggestion only takes effect when a
  listed user taps Apply.
- Plex and Sonarr/Radarr access is read-only except Plex rating and label edits.

## Building locally

```sh
git clone https://github.com/KC3BZU/plex-ratingguard && cd plex-ratingguard
docker build -t ratingguard:local .
pip install --require-hashes --no-deps -r requirements.lock && pip install pytest
python -m pytest tests   # offline tests
```

Runtime dependencies are listed in `requirements.txt` and locked, with hashes, in
`requirements.lock`, which the image installs from. After changing `requirements.txt`, regenerate
the lock with [uv](https://docs.astral.sh/uv/):
`uv pip compile requirements.txt --universal --python-version 3.15 --generate-hashes -o requirements.lock`.
GitHub Actions and the Python base image are pinned by digest; Dependabot proposes weekly updates.

Issues and pull requests are welcome.

## License

[MIT](https://github.com/KC3BZU/plex-ratingguard/blob/main/LICENSE)

The ratingguard logo was generated with OpenAI image generation. Any copyright the project
author holds in the logo is licensed under this repository's MIT License. See
[assets/LOGO-PROVENANCE.md](https://github.com/KC3BZU/plex-ratingguard/blob/main/assets/LOGO-PROVENANCE.md).
