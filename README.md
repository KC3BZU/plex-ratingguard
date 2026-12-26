<p align="center">
  <img src="https://raw.githubusercontent.com/KC3BZU/plex-ratingguard/main/assets/ratingguard-logo.png" alt="ratingguard logo: a bush baby in knight's armour with a film-check badge" width="200">
</p>

<h1 align="center">ratingguard</h1>

<p align="center"><b>Catches wrong age ratings in Plex minutes after they land and pulls them off the kid profile,<br>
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

- **Screens every new or refreshed title automatically**, shortly after Plex adds or updates it,
  and holds anything rated too loosely.
- **Gives you a Telegram bot** to approve or undo holds, check on things, and curate the kids'
  library in plain language ("which of our PG movies would suit a 5 year old?"). Nothing
  changes until you tap a button.

## At a glance

| | |
|---|---|
| **What it is** | Self-hosted Plex parental-control helper: a Docker container that re-checks content ratings with rules and Claude, and holds wrong ones off kid profiles |
| **Image** | `ghcr.io/kc3bzu/plex-ratingguard` (also `kc3bzu/plex-ratingguard` on Docker Hub), amd64 and arm64 |
| **Needs** | Plex Media Server and a Plex token; an Anthropic API key, or Amazon Bedrock, OpenAI, Ollama or another OpenAI-compatible server. Telegram, Sonarr and Radarr are optional |
| **What it can change** | Plex metadata only: a stricter content rating, a lock and a label. It never restarts Plex, rescans a library or interrupts playback |
| **Who decides** | Automatic checks only ever tighten a rating. Loosening one needs a person's tap in Telegram or an edit in Plex |
| **Safe start** | `REPORT_ONLY=1` is the default: it reports findings and changes nothing |
| **Cost** | Estimated and capped per day: $0.50 for checks, $1.00 for chat by default |
| **Supply chain** | Every runtime package pinned with hashes, base image and GitHub Actions pinned by digest, images built in CI with SBOM and provenance attestations, runs as a non-root user |
| **Start here** | [Usage](#usage) for a compose file, [Configuration](#configuration) for every setting, [SECURITY.md](SECURITY.md) to report a problem |

## Automatic screening

ratingguard listens to Plex's live event stream and checks each new or refreshed movie, show
and episode after Plex has saved it:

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

**When it runs.** This is screening *after* the fact, not a gate in front of Plex. Plex adds or
re-rates a title first and tells ratingguard afterwards; ratingguard waits `DEBOUNCE_SECONDS`
(60 by default, so a burst of metadata updates is checked once), then runs the checks; the
deep check may search the web and take a few minutes. Until a hold lands, the title is visible
to kid profiles with whatever rating Plex gave it. A wrong rating is usually pulled within
minutes, which makes ratingguard a strong safety net, but not a guarantee. If
you need nothing to be visible until it is approved, see
[Approval before anything is visible](#approval-before-anything-is-visible).

How the screening behaves:

- **It only ever tightens.** The automatic checks can raise a rating (a hold) but never lower
  one, and a hold always writes a rating outside `KID_RATINGS`. Loosening a rating, such as
  letting a title onto the kids' profile, only happens when a person decides: a button in
  Telegram, or an edit in Plex. If no rating of the title's system would hide it (a very wide
  `KID_RATINGS`), nothing is changed and you get a message; health lists it until you set it.
- **Your decisions win.** A locked Content Rating (set in Plex's Edit screen, or through the
  bot) is never touched or re-checked. A locked show rating covers its episodes. That lock is
  the allow-list.
- **Fails open.** A title stays visible with its current rating, unscreened by the model checks,
  while: the Anthropic API is down, overloaded or returns an error; the model refuses or answers
  badly; the daily budget (or the first pass's allowance) is spent; or the API key is rejected.
  The free rules still run. The title is retried every `LLM_RETRY_MINUTES` (30) and on the next
  sweep. `/status` and `health.json` show how many kid-visible titles are waiting for a verdict,
  for how long, and why (see [Monitoring](#monitoring)).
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
- `/status`: health, holds waiting for a decision, kid-visible titles still waiting for a
  verdict (how many, the oldest, and why), first-pass progress, today's API spend.
- `/review`: re-sends report-only findings that a kid profile can still see, with buttons.
- `/new`: starts a fresh chat conversation.
- `/budget`: today's spend for the checks and for chat against their caps, any top-up, and how
  many kid-visible titles are waiting because the checks budget is spent.
  Admins (`TELEGRAM_ADMIN_USERS`) can raise today's cap: `/budget +2` (checks) or
  `/budget chat +1` (chat), or tap **+$1 today** / **+$2 today**. A top-up counts for that day
  only (it survives a restart and is gone at midnight), is capped by `BUDGET_TOPUP_MAX_USD`
  per budget per day, and is written to `audit.jsonl`. Checks that were waiting for budget run
  right away. Spend is never reset.

When the checks budget runs out, admins get one message that day saying how many kid-visible
titles are waiting, with the same buttons; likewise when chat hits its cap. At
`BUDGET_WARN_PERCENT` of a cap they get a heads-up first, also once a day.

Without Telegram, ratingguard still screens and holds titles and logs what it did, but you
can't approve, undo or chat from your phone.

### Approval before anything is visible

ratingguard reacts after Plex has published a title. If your household needs a parent to approve
each title *before* a kid profile can see it, let Plex enforce that, and keep ratingguard as the
check on what does get through:

- **A staging library.** Point downloads (Sonarr/Radarr root folders) at a library that is not
  shared with the kid profile, e.g. "New Movies". Move a title into the kids' library (or the
  shared one) once you're happy with it. Nothing reaches the kid profile until you move it.
- **Label-based access** (needs Plex Pass on the server owner's account). In Plex, under
  Settings > Manage Library Access (Plex Home) > the kid > Restrictions, set the restriction
  profile to *None* (rating and label restrictions can only be edited then), keep a maximum
  rating, and under *Allow Labels* for movies and TV enter a label such as `kids-approved`.
  Titles without that label stay hidden from the profile, so a new arrival is invisible until
  you add the label (Edit > Tags > Labels, on the movie or the show). Plex's
  [sharing restrictions](https://support.plex.tv/articles/204232573-restricting-the-shares/)
  and [parental controls](https://support.plex.tv/articles/parental-controls/) articles describe
  the options. Plex users have reported label restrictions not covering collections on Home and
  library *Folder* views being turned off, so sign in as the kid profile and check what it
  sees before you rely on it.

ratingguard works alongside either: a hold still writes a stricter rating and the
`ratingguard-held` label, and a title a parent allows through chat gets `ratingguard-allowed`
(which you could list as an allowed label too).

> ratingguard is a safety net, not a parental-control system. Language models make mistakes,
> ratings systems differ between countries, and nothing replaces knowing what your kids watch.

## Requirements

- Plex Media Server, reachable from the container, with a kid profile restricted by rating
  (Plex: Settings > Manage Library Access / Plex Home > the user > Restrictions).
- An Anthropic API key (the default). Typical cost is cents per day; the first pass over a
  large library is well under a few dollars (`BACKFILL_BUDGET_USD` caps it). Claude in Amazon
  Bedrock, OpenAI, Ollama and other OpenAI-compatible servers work too
  ([Model providers](#model-providers)).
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

The first pass ends, with a Telegram message, once every title it found has a verdict. Titles
deferred because the API failed or the budget ran out keep it open until their retries finish;
the one-time allowance (`BACKFILL_BUDGET_USD`) stays available until then, and what it has paid
for is recorded, so a restart or a new day never grants it again. `/status` shows the pass's
checked, deferred and outstanding counts.

## Monitoring

The image has a Docker `HEALTHCHECK`, and `/data/health.json` is rewritten every few seconds for
monitoring tools like Uptime Kuma:

```json
{"ok": true, "problems": [], "unhealthy_since": null, "report_only": true, "open_holds": 0,
 "spent_today_usd": 0.12,
 "screening": {"state": "pending", "waiting": 2, "oldest_seconds": 140, "reason": "provider error",
               "detail": "gate 1 API error: ...", "by_reason": {"provider error": 2}, "queued": 0,
               "degraded_after_minutes": 15},
 "first_pass": {"state": "done", "finished_at": 1796536800, "allowance_usd": 4.0,
                "allowance_used_usd": 1.37}}
```

- `ok` / `problems`: Plex stream down, sweep failing, a credential rejected, model checks
  failing for over an hour, or a kid-visible title no rating can hide. Alert on these.
- `screening`: kid-visible titles (by the rating Plex shows now) that are still waiting for a
  verdict. `reason` is the oldest one's: `provider error`, `budget spent`, `queued` (about to
  be checked) or `awaiting recheck` (a check was interrupted; the next sweep redoes it). `state`
  is `ok`, `pending`, or `degraded` once the oldest has waited `SCREENING_DEGRADED_MINUTES`
  (15). Brand-new titles in their debounce aren't counted (`queued` is the debounce queue).
- `degraded` does **not** set `ok` to false or add a problem: a short API outage or a spent
  budget is expected now and then, and a watcher of `ok` shouldn't fire on it. Waiting retries
  become a problem through the existing rule, after an hour. Alert on `screening.state` if you
  want to know sooner.
- `first_pass`: `running` (with `completed`, `deferred`, `outstanding` and `queued` counts),
  `done`, or `not started`, and how much of the one-time allowance was used.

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
| `ANTHROPIC_API_KEY` | with `anthropic` (default) | |
| `OPENAI_API_KEY` | with `openai` | |
| `LLM_API_KEY` | some `openai-compatible` servers | Also accepted in place of the two above. |
| `AWS_BEARER_TOKEN_BEDROCK`, or `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY` (+ `AWS_SESSION_TOKEN`) | with `bedrock` | A Bedrock API key, or IAM credentials. `AWS_PROFILE` also works. |
| `TELEGRAM_BOT_TOKEN` | no | Alerts and the bot. |
| `SONARR_API_KEY`, `RADARR_API_KEY` | with their URL | Sonarr/Radarr > Settings > General. |

| Setting | Default | |
|---|---|---|
| `PLEX_URL` | `http://127.0.0.1:32400` | |
| `KID_RATINGS` | `TV-Y,TV-G,G` | Ratings a kid profile shows. Titles with these get the deep check. |
| `KID_AGES` | `3 to 7` | Who the kid profile is for, as described to the models. |
| `REPORT_ONLY` | `1` | `0` = hold for real. |
| `TELEGRAM_ALLOWED_USERS` | | `id:Name,id:Name`. Everyone else is ignored. |
| `TELEGRAM_ADMIN_USERS` | first id in `TELEGRAM_ALLOWED_USERS` | `id,id`. May top up today's budget (`/budget +N`, buttons) and get budget notices. Must also be allowed users. |
| `SONARR_URL`, `RADARR_URL` | | Empty = skip that comparison. |
| `LLM_PROVIDER` | `anthropic` | `anthropic`, `bedrock`, `openai`, `openai-compatible` or `ollama` ([Model providers](#model-providers)). |
| `LIGHT_PROVIDER`, `DEEP_PROVIDER`, `CHAT_PROVIDER` | `LLM_PROVIDER` | A different provider for one role. Needs `ALLOW_MIXED_PROVIDERS=1`. |
| `LLM_BASE_URL` | `http://ollama:11434/v1` for `ollama` | Server address for `openai-compatible` (required) and `ollama`. |
| `AWS_REGION` | | Bedrock region, e.g. `us-east-1`. |
| `LIGHT_MODEL` / `LIGHT_EFFORT` | `claude-haiku-5-5` / `low` | Quick check. |
| `DEEP_MODEL` / `DEEP_EFFORT` | `claude-opus-5-5` / `medium` | Deep check. |
| `CHAT_MODEL` / `CHAT_EFFORT` | `claude-sonnet-5-5` / `medium` | Telegram chat. |
| `SEARCH_DOMAINS` | `commonsensemedia.org,imdb.com` | Sites the deep check may search. Empty = no web search. |
| `DEEP_SEARCH` | `on` | `off` = the deep check reviews from the model's own knowledge. Required with a provider that can't limit search to `SEARCH_DOMAINS`. |
| `FALLBACKS` | `default` | Server-side model fallback for the deep check (Claude API only). Empty = off. |
| `SHADOW_LIGHT_MODEL`, `SHADOW_DEEP_MODEL` | | A candidate model to score next to the trusted one ([Shadow mode](#shadow-mode)). Either turns it on. |
| `SHADOW_PROVIDER` | the light check's provider | The candidate's provider. Another one than the checks use needs `ALLOW_MIXED_PROVIDERS=1`. |
| `SHADOW_DAYS` / `SHADOW_DAILY_BUDGET_USD` | `14` / `0.25` | The scoring period, and the candidate's own daily cap. |
| `DAILY_BUDGET_USD` | `0.50` | Estimated daily cap for the checks. |
| `BACKFILL_BUDGET_USD` | `4.00` | Extra one-time allowance for the first full pass; kept until the pass has a verdict for everything, never granted twice. |
| `CHAT_DAILY_BUDGET_USD` | `1.00` | Separate cap for chat. |
| `MODEL_PRICES` | | Prices for models not in the built-in table, e.g. `my-model=1.25/10` (USD per million input/output tokens; optional third and fourth values for cache reads and writes). Comma-separated. `my-model=ceiling` counts a model at the highest known rate; `my-model=free` counts its tokens as free. A configured model with no price stops startup. See [How spend is counted](#how-spend-is-counted). |
| `BUDGET_TOPUP_MAX_USD` | `5.00` | Most admins can add to one budget (checks or chat) in one day with `/budget +N`. |
| `BUDGET_WARN_PERCENT` | `80` | Heads-up to admins, once a day per budget, at this share of the cap. `0` = off. |
| `CHAT_IDLE_MINUTES` | `30` | Chat forgets the conversation after this long. |
| `USAGE_KEEP_DAYS` | `90` | Days of `usage.jsonl` records to keep. |
| `GATE1_MIN_CONFIDENCE` | `0.6` | Quick-check confidence needed to hold. |
| `SWEEP_HOURS` | `6` | Full-library safety-net sweep; Plex's event stream does the real work. |
| `DEBOUNCE_SECONDS` | `60` | Wait after an event before checking. |
| `LLM_RETRY_MINUTES` | `30` | Retry delay when a model check fails. |
| `SCREENING_DEGRADED_MINUTES` | `15` | Kid-visible titles waiting this long for a verdict make `screening.state` `degraded` (not `ok: false`). |
| `PLEX_CLIENT_ID` | generated | Plex device identity; kept in `/data` if not set. |
| `DATA_DIR` | `/data` | |
| `HEALTH_FILE` | `/data/health.json` | `{"ok": bool, "problems": [...], "screening": {...}, ...}`, rewritten every few seconds ([Monitoring](#monitoring)). |

Plain `http://` URLs for Plex, Sonarr and Radarr are fine on a trusted home LAN; `https://`
works too, with certificate checks. Requests that carry the Plex token or an API key never
follow redirects, so they can't be sent on to another host or downgraded to `http://`. Point
each URL at the final address, with the right scheme and port: a redirect shows up as an error
naming both addresses.

### How spend is counted

Spend figures are estimates from token counts, priced per model from a built-in table of
Anthropic rates (`app/pricing.py`) or `MODEL_PRICES`. The provider's console has the real bill;
set a spend limit there too.

- Every billed attempt is a line in `/data/usage.jsonl`: time, gate (`light`, `deep` or
  `chat`), provider, the model that ran, token counts (cache reads and writes too), searches
  and USD. Chat lines carry an opaque request id, never the message. Totals for the day are
  rebuilt from this file after a restart.
- When the deep check's server-side fallback hands a title to another model, each attempt is
  counted at the rate of the model that ran it, and a retry is counted like any other call.
- Web search costs $0.01 per search on Anthropic and OpenAI, on top of tokens.
- A configured model with no price stops startup, since its budget couldn't be enforced. Give
  it a rate, or mark it in `MODEL_PRICES`:
  - `model=ceiling` counts it at the highest known rate. Use this when you'd rather
    over-count than look up a price. Its lines say `"priced": "ceiling"`.
  - `model=free` counts its tokens as free, for a server of your own that ratingguard can't
    tell is on your network (say, behind a public name).
- Models on your own network (`ollama`, or `openai-compatible` at a local address) are free:
  they never use up a budget, so a local model screens without limit. Their use still shows
  in `/budget` and `usage.jsonl`.
- A model nobody configured, such as a new fallback target, is counted at the highest known
  rate and logged once.
- `/budget` lists today's use by model: calls, tokens and USD, with free models and models
  counted at the highest known rate marked.

### Model providers

Anthropic is the default and the most tested. The others take the same prompts, and every
answer is checked locally before it can clear or hold a title, whichever model wrote it.

| `LLM_PROVIDER` | Web search for the deep check | Spend |
|---|---|---|
| `anthropic` | yes, limited to `SEARCH_DOMAINS` | built-in prices |
| `bedrock` (Claude in Amazon Bedrock) | no: set `DEEP_SEARCH=off` | built-in Claude prices for the global endpoint; regional endpoints cost 10% more, so set `MODEL_PRICES` |
| `openai` (Responses API) | yes, limited to `SEARCH_DOMAINS` | set `MODEL_PRICES`; searches are counted at $0.01 each |
| `openai-compatible` (vLLM, LM Studio, llama.cpp, OpenRouter, ...) | no: set `DEEP_SEARCH=off` | free on your own network, else set `MODEL_PRICES` |
| `ollama` | no: set `DEEP_SEARCH=off` | free |

- Set `LIGHT_MODEL`, `DEEP_MODEL` and `CHAT_MODEL` to the provider's model names. On Bedrock
  the Claude names work as they are (`claude-opus-5-5` is sent as `anthropic.claude-opus-5-5`).
  The Claude defaults left in place for another provider stop startup with a message.
- The deep check and chat need a model that calls tools. With `openai-compatible` and
  `ollama`, ratingguard asks each model to call a test tool at startup and refuses to start
  if it doesn't. A server that can't be reached is only logged; checks fail open and retry.
- A server counts as on your own network when its address is a private or loopback IP, a
  Docker service name, or ends in `.local`, `.lan`, `.internal` or `.home.arpa`.
- Server-side fallback is a Claude API feature. On other providers a failed check is retried
  later, as after any outage. A small local model will make weaker calls than Claude: run the
  [evaluation](#evaluating-a-model) first, then start with `REPORT_ONLY=1` and compare.
- Changing the provider, or turning `DEEP_SEARCH` off, re-reviews a kid-visible title the next
  time it's touched, as any other change to the review settings does.

Ollama on the same Docker network, with no web search:

```yaml
    environment:
      - LLM_PROVIDER=ollama
      - LLM_BASE_URL=http://ollama:11434/v1
      - LIGHT_MODEL=qwen3:8b
      - DEEP_MODEL=qwen3:32b
      - CHAT_MODEL=qwen3:32b
      - DEEP_SEARCH=off
```

Claude in Amazon Bedrock with a Bedrock API key:

```yaml
    environment:
      - LLM_PROVIDER=bedrock
      - AWS_REGION=us-east-1
      - AWS_BEARER_TOKEN_BEDROCK=        # Bedrock console > API keys
      - DEEP_SEARCH=off
```

### Evaluating a model

Before trusting a new provider or model, run it on the evaluation catalog: 21 kid-visible
titles in `app/eval/catalog.json`, each with the outcome a parent would want. Some are
misrated (an R film tagged G, adult cartoons tagged TV-Y), some are right as rated, some are
episode batches that are darker than their rating, and four are judgement calls that are
reported but not scored. Each runs through the same quick and deep checks as the guard, with
the same thresholds. Nothing is written to Plex.

```sh
docker compose run --rm ratingguard evaluate --live
```

This uses your configured provider and models and costs real money, roughly a dollar
with the default models (`--budget` caps it, default $2; the spend isn't counted in the
bot's daily budget). The report lists missed holds (should have held, allowed), unnecessary
holds, verdicts that were unavailable (errors, refusals, malformed or cut-off answers), and
whether the deep check could search. It exits with status 1 if anything was missed. Add
`--json` for the full results.

Without `--live` it plays recorded answers back through every backend's adapter, offline and
free, including injected faults that must end as unavailable. The tests run it this way.

### Shadow mode

The evaluation is a fixed test. Shadow mode scores a candidate on your own library: for a
scoring period, every title the checks screen is also screened by the candidate, and only its
decision is recorded. It never holds, alerts, or writes to Plex, and a failure on its side never
touches the real checks.

```yaml
      - SHADOW_DEEP_MODEL=claude-sonnet-5-5   # try a cheaper deep check than Opus
```

- Set `SHADOW_DEEP_MODEL`, `SHADOW_LIGHT_MODEL`, or both. A gate without a candidate reuses the
  trusted answer for the same title, so a cheaper deep check doesn't pay for the quick check
  twice.
- `SHADOW_PROVIDER` puts the candidate on another provider, e.g. `ollama` with
  `SHADOW_LIGHT_MODEL=qwen3:8b`. Titles then go to that provider too, so it needs
  `ALLOW_MIXED_PROVIDERS=1`. The same startup checks apply as for the trusted models.
- The candidate has its own daily cap (`SHADOW_DAILY_BUDGET_USD`, default $0.25) and ledger
  (`/data/shadow/usage.jsonl`), so it never uses the checks' budget. When it's spent, the
  candidate skips titles until tomorrow and they count as unavailable.
- `/shadow` shows how it's going: titles compared, how often it agreed, and first the titles
  the trusted model held that the candidate would have let through, marked when a parent later
  allowed the hold anyway. Then extra holds, unavailable answers, and what each side spent on
  the same titles. `docker compose run --rm ratingguard shadow-report` prints the same
  (`--json` for everything).
- After `SHADOW_DAYS` (default 14) the candidate stops and admins get the summary once.
  Changing the candidate starts a new period.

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
- `usage.jsonl`: one line per billed model attempt, for the daily spend caps: time, day, check
  (`light`, `deep` or `chat`), provider, the model that ran (`requested` names the configured
  model when a fallback model ran instead), token counts, searches and estimated cost. Automatic checks also
  record the title they checked. A `/budget` top-up is a `topup` line with the budget and
  amount (not spend). Each request's record also has `ms`, how long it took. Chat records
  hold only a random request id, never what you wrote. Lines older than `USAGE_KEEP_DAYS` (default 90) are removed at startup and at
  midnight.
- `ratingguard.db`: titles seen, holds and proposed changes, and a record of each screened
  title: exactly what the quick and deep checks were shown (Plex metadata only), which
  provider and model answered, what they answered, how long each check took and what it cost.
  With your holds and Allow/Keep taps beside it, this is the history a new model can later be
  tested on. It holds no chat text and is kept until you delete it. Chat conversations are kept in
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
