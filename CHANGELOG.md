# Changelog

All notable changes to ratingguard. Versions follow [semantic versioning](https://semver.org);
each release is a `vX.Y.Z` tag with images on GHCR and Docker Hub.

## Unreleased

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
