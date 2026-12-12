# Changelog

All notable changes to ratingguard. Versions follow [semantic versioning](https://semver.org);
each release is a `vX.Y.Z` tag with images on GHCR and Docker Hub.

## 0.8.0 (2026-12-12)

Records each screening check, so a new model can later be tested on your own history.
No settings change; the new table is created at startup.

- Each screened title now leaves a record in `ratingguard.db` (`checks` table): the exact
  input the quick and deep checks were shown, the provider and model per check, their
  answers, the decision, how long each check took and what it cost. It's the groundwork for
  testing a new model on your own library's history instead of waiting out a shadow period.
  Recording never changes or delays screening.
- `usage.jsonl` records now carry `ms`, how long each model request took (screening and chat).

## 0.7.0 (2026-12-08)

Finishes usage and cost metering across providers (#15).

- `MODEL_PRICES` can mark a model instead of pricing it: `model=ceiling` counts it at the
  highest known rate (startup is allowed, nothing is logged), and `model=free` counts its tokens
  as free, for a server of your own that ratingguard can't tell is on your network.
- OpenAI web searches are now counted at $0.01 each, like Anthropic's. Before, they were free in
  the budgets.
- `/budget` lists every model that ran today with its calls, tokens and USD. Free local models
  and models counted at the highest known rate are marked; before, a local model's use didn't
  show at all.
- README: new [How spend is counted](README.md#how-spend-is-counted) section.

## 0.6.0 (2026-12-07)

- New shadow mode (#33): set `SHADOW_DEEP_MODEL` and/or `SHADOW_LIGHT_MODEL` (and optionally
  `SHADOW_PROVIDER`) to have a candidate model screen the same titles as the trusted one for
  `SHADOW_DAYS` (default 14), on its own budget (`SHADOW_DAILY_BUDGET_USD`, default $0.25). It
  never acts. `/shadow` and `ratingguard.py shadow-report` compare the two, missed holds first;
  admins get a summary when the period ends. See [Shadow mode](README.md#shadow-mode).

## 0.5.0 (2026-12-06)

- Model calls now go through a small provider layer (`app/providers.py`) with Anthropic as the
  only and default backend. Settings and behaviour are unchanged; this prepares for other
  providers (#13).
- Every quick-check answer and deep-review verdict is now checked locally before it can clear or
  hold a title: verdict value, a rating string, confidence between 0 and 1, and a non-empty
  reason, which is cut to 1,000 characters. A malformed answer is treated like an API error:
  fail open and retry later (#14).
- Spend is now metered per billed attempt at the rate of the model that ran it. Before, a deep
  check rescued by server-side fallback was priced as one call at the configured model's rate,
  and the declined attempt was not counted. Prices now cover every current Claude model,
  including per-model cache-read rates and Claude Haiku 5.5's long-prompt rate (#15).
- New `MODEL_PRICES` setting for models outside the built-in table. A configured model with no
  price stops startup with a message, since its budget couldn't be enforced (#15).
- `/budget` shows today's spend by model, and `usage.jsonl` records the provider, the model that
  ran and, after a fallback, the model that was requested (#15).
- New model providers (#13): Claude in Amazon Bedrock (`LLM_PROVIDER=bedrock`), OpenAI
  (`openai`, Responses API, web search limited to `SEARCH_DOMAINS`), and any OpenAI-compatible
  server (`openai-compatible` with `LLM_BASE_URL`, or the `ollama` preset). Anthropic stays the
  default. `LIGHT_PROVIDER`, `DEEP_PROVIDER` and `CHAT_PROVIDER` pick one per role, with
  `ALLOW_MIXED_PROVIDERS=1`. See [Model providers](README.md#model-providers).
- New `DEEP_SEARCH=off` lets the deep check review from the model's own knowledge, for
  providers without domain-limited search. New `LIGHT_EFFORT` (default `low`, as before).
- Startup now refuses settings that would only fail on the first title: a Claude model left as
  the default for another provider, a provider that can't search where `SEARCH_DOMAINS` asks,
  or a local model that doesn't call tools. Models on your own network cost nothing in the
  budgets.
- New evaluation catalog (#16): `ratingguard.py evaluate --live` (`docker compose run --rm
  ratingguard evaluate --live`) runs 21 kid-visible titles with known right answers through
  the configured provider's checks and reports missed holds, unnecessary holds, unavailable
  verdicts and the search setup, without touching Plex. Offline, it replays recorded answers
  through every backend. See [Evaluating a model](README.md#evaluating-a-model).
- Chat rejects tool arguments that aren't a JSON object, and its "couldn't reach" message no
  longer names Claude.

## 0.4.0 (2026-12-06)

- New `/budget` command: today's spend for the checks and for chat against their caps, any
  top-up, and how many kid-visible titles are waiting because the checks budget is spent.
  Admins can raise today's cap with `/budget +N` or `/budget chat +N`, or with the **+$1 today**
  / **+$2 today** buttons. Top-ups last until midnight (a restart keeps them), are limited by
  `BUDGET_TOPUP_MAX_USD` (5) per budget per day, are recorded in `usage.jsonl` and
  `audit.jsonl`, and run checks that were waiting for budget right away. Spend is never reset.
  Buttons from an earlier day are refused.
- Admins get one message a day when the checks budget runs out (with the count of kid-visible
  titles waiting and the top-up buttons) and when chat hits its cap, plus a heads-up at
  `BUDGET_WARN_PERCENT` (80) of a cap. Kept in the database, so a restart doesn't repeat them.
  The chat's "budget used up" reply now says how to top up.
- New `TELEGRAM_ADMIN_USERS` (default: the first user in `TELEGRAM_ALLOWED_USERS`).

## 0.3.0 (2026-12-06)

- The README describes screening as what it is: checks run after Plex adds or refreshes a
  title, after `DEBOUNCE_SECONDS`, and fail open (title stays visible) while the API is
  unavailable or the budget is spent. New section on Plex-native approval (a staging library,
  or *Allow Labels*) for households that need it before anything is visible (#12).
- `health.json` and `/status` gain a `screening` block: kid-visible titles waiting for a verdict,
  the oldest one's age and the reason, `degraded` after `SCREENING_DEGRADED_MINUTES` (15).
  `ok` and `problems` are unchanged, so existing monitors don't start alerting (#12).
- The first pass stays open until every title it found has a verdict, including checks
  deferred by an API error or a spent budget. Its one-time allowance is kept until then, and
  what it has paid for is recorded, so a restart or a new day doesn't grant it again.
  `health.json` (`first_pass`) and `/status` show checked, deferred and outstanding counts (#9).
- Holds survive a Plex error or restart part-way through: each item's hold is recorded before
  any write and marked as Plex confirms it; unfinished items are retried (re-checked first,
  skipping ones a person locked meanwhile) and stay owed for screening until then. The
  Telegram message is sent once, when the hold is complete, and counts confirmed writes (#8).
  The database gains a `hold_items` table, created automatically on start.
- A title is screened again when what its review saw changes while its rating stays the same
  (title, summary, genres, studio, tagline, episode text, or a rating from Sonarr/Radarr or
  Plex's metadata service). After a change to `KID_RATINGS`, `KID_AGES`, the models or the quick
  check's threshold, a kid-visible title is re-reviewed the next time it changes in Plex, not
  all at once. Locked titles are still left alone. The database's `items` table gains `inputs`
  and `policy` columns, added automatically on start (#11).

## 0.2.0 (2026-12-06)

Security and correctness fixes from a review of 0.1. Existing installs: read the changes below
before upgrading; behaviour that people see changed.

- Telegram bot answers only in private chats: messages and button taps from groups are
  ignored, even from a user on `TELEGRAM_ALLOWED_USERS` (#5).
- `usage.jsonl` no longer stores chat text: chat records carry a random request id instead.
  Records older than `USAGE_KEEP_DAYS` (default 90) are pruned at startup and at midnight,
  which also strips chat text written by earlier versions (#6).
- README: what `audit.jsonl`, `usage.jsonl` and the database store.
- Holds only ever hide a title and tighten its rating. Every hold target (rules, quick and
  deep model checks, *Hold now*) goes through one check: a rating of the item's own system
  (film or TV), stricter than its current rating and outside `KID_RATINGS`, rechecked per item
  before writing. With a custom `KID_RATINGS` (e.g. including `TV-Y7` or `PG`), the fallback
  walks up the ladder past every kid-visible rating instead of always writing `PG` / `TV-PG`.
- The rules gate counts the previous rating: a TV-14 show that Plex flips to TV-Y goes back
  to TV-14, not to a looser rating from Sonarr/Radarr or Plex's metadata service.
- If the quick check's rating would still be kid-visible, the deep check decides instead.
- When no rating can hide a kid-visible title, nothing is written: the finding is logged,
  sent to parents, and listed in health and `/status` until the rating is locked or changed.
- Chat proposals apply only if the title's rating (and lock) still match what the parent was
  shown; otherwise the message says so and asks for a fresh look. Untapped proposals expire
  after 7 days, and a button only works on its own message.
- Show-wide changes leave episodes that have their own locked rating alone, and the proposal
  says how many episodes would change.
- *Allow original* restores only items still at the held rating; *Allow as is* and *Hold now*
  skip items whose rating changed since the finding. Skipped items are counted in the reply.
- Buttons only work in a listed user's private chat with the bot.
- Existing databases gain a column (`proposals.old_locked`) at start.
- Episode reviews go to Claude in batches of at most 25 (`EPISODE_BATCH`), and each verdict
  only applies to the episodes it was shown. Before, a season over 25 episodes was cleared or
  held as a whole while the model only saw the first 25.
- Screening is tracked apart from the last-seen rating (`items.screened` / `items.coverage`).
  An item whose review was interrupted (a Plex error, a crash or restart) is reviewed again on
  retry or the next sweep, even when its rating hasn't changed. Before, it could be skipped.
- First-pass (backfill) episodes are recorded as covered by their show's episode sample, not as
  fully screened; `/status` shows how many. The show prompt now says how many episodes it has.
- Existing databases are migrated in place; items already seen count as screened, so the
  upgrade doesn't re-check the library.
- Requests that carry the Plex token or a Sonarr/Radarr API key no longer follow redirects
  (Python's default would re-send the credential to the new address, even another host or
  plain `http://`). A redirect is now an error naming both addresses; set the URL to the final
  address. Covers the Plex library client, the Plex event stream, Plex's upstream metadata
  lookup and the Sonarr/Radarr clients.
- Build inputs are pinned: workflow actions by commit SHA, the Python base image by digest,
  and runtime dependencies (direct and transitive) with hashes in `requirements.lock`.
  Dependabot proposes weekly updates. (#1)

## 0.1.1 (2026-12-06)

Documentation and packaging only; no change to how ratingguard behaves.

- README: copy-paste `docker compose` service block and a `docker run` command, for
  installing without cloning the repo or adding to an existing stack.
- README: image, architecture and tag tables, update instructions, building locally, badges.
- README images use absolute links, so the logo and screenshots also show on Docker Hub.
- Sample compose file names its volume `ratingguard-data`, matching the `plex-login` command.
- Images carry OCI annotations on the multi-arch index, so the GHCR page shows the
  description, license and source repository.
- GitHub releases are created from this changelog.

## 0.1.0 (2026-12-06)

First public release.

- Watches Plex's event stream plus a periodic sweep; checks new and refreshed titles with
  rules (Sonarr/Radarr certification, Plex upstream metadata, show vs episode), a quick
  Claude check, and a deep Claude check for kid-visible titles.
- Holds too-loose titles by raising and locking the rating, with Telegram alerts and
  Allow original / Keep held buttons. Report-only mode by default. Fails open.
- Telegram bot: `/status`, `/review`, and free-text chat to curate the kids' library, with
  every change confirmed by an Apply button.
- Daily spend caps, health file and Docker healthcheck, multi-arch images (amd64, arm64).
