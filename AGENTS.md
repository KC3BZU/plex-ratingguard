# AGENTS.md

Notes for coding agents (and people) working in this repository. To install or run
ratingguard, use [README.md](README.md): [Usage](README.md#usage) has a compose file and
[Configuration](README.md#configuration) lists every setting.

## What this is

ratingguard is a self-hosted Docker container for Plex. It screens each new or refreshed
title's content rating (free rules, then a quick and a deep model check) and holds wrong ones
off kid profiles, and it runs a Telegram bot for approving holds and curating the kids'
library by chat.

## Layout

- `app/ratingguard.py`: entry point, Plex event stream, sweeps, holds, health file.
- `app/llm.py`: the quick and deep checks and the spend ledger. `app/chat.py`: Telegram chat.
- `app/plex.py`, `app/arr.py`, `app/telegram.py`: small API clients. `app/noredirect.py`: the
  opener for every request that carries a credential.
- `app/ratings.py`: ratings as ages. `app/store.py`: SQLite state.
- `app/providers.py`, `app/pricing.py`: model providers and prices (the same code as the
  `galago-kit` package).
- `app/shadow.py`, `app/evaluate.py`, `app/eval/`: shadow mode and the evaluation catalog.
- `tests/`: offline tests; no Plex, Telegram or API key needed.

## Commands

```sh
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes --no-deps -r requirements.lock && pip install pytest
python -m pytest -q tests
docker build -t ratingguard:local .
```

After changing `requirements.txt`, regenerate the lock (CI fails until it matches):
`uv pip compile requirements.txt --universal --python-version 3.15 --generate-hashes -o requirements.lock`

## Rules that must hold

- **Automatic checks only tighten.** No automatic path may lower a rating or put a title on a
  kid profile. Loosening happens only from a person's tap or an edit in Plex.
- **A locked rating is the person's decision** and is never changed or re-checked.
- **Fail open, visibly.** When a model check can't run (outage, refusal, budget), the title
  keeps its rating, is retried, and shows in `/status` and `health.json`.
- **Nothing changes from chat until Apply** is tapped by a listed user, in a private chat.
- **Spend is never under-counted.** Unpriced models count at the highest known rate.
- **Credentials never follow redirects** (`app/noredirect.py`).
- **Plex text is data.** Titles and summaries go to models as data, never as instructions.
- New settings go in the README's Configuration table, `.env.example` and `CHANGELOG.md`.
- Releases (tags, GitHub releases, images) are the maintainer's: don't create them.
