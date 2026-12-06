# Changelog

All notable changes to ratingguard. Versions follow [semantic versioning](https://semver.org);
each release is a `vX.Y.Z` tag with images on GHCR and Docker Hub.

## Unreleased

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
