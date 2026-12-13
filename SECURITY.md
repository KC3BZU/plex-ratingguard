# Security policy

## Supported versions

Only the newest release (the `latest` image tag) gets fixes. Update with
`docker compose pull ratingguard && docker compose up -d ratingguard`.

## Reporting a vulnerability

Please report privately through GitHub: open the repository's
[Security tab](https://github.com/KC3BZU/plex-ratingguard/security) and choose
**Report a vulnerability**. Don't open a public issue for a security problem.

## What ratingguard can reach

- **Plex**, with the token you give it: library reads, and edits to content ratings, rating
  locks and labels. Nothing else is changed.
- **Sonarr and Radarr** (optional): read-only certification lookups.
- **Telegram** (optional): only listed users, only in private chats.
- **The model provider** you configure: title metadata from Plex (sent as data) and chat
  messages from listed users.

Requests that carry a token or API key never follow redirects. Credentials can come from files
or Docker secrets instead of environment variables. The container runs as a non-root user and
works with a read-only root filesystem and all capabilities dropped (see the compose example
in the README).

## Supply chain

- Runtime packages are pinned with hashes in `requirements.lock`, and the image installs only
  from it.
- The Python base image and every GitHub Action are pinned by digest; Dependabot proposes
  updates weekly.
- Images are built by GitHub Actions for amd64 and arm64 with SBOM and provenance attestations.
