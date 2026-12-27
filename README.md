# aurral-metadata-proxy

A lightweight FastAPI metadata sidecar for [Aurral](https://github.com/lklynet/aurral) that transparently proxies `https://data.aurral.org` and enriches sparse or unavailable MusicBrainz responses with **Apple Music / iTunes**, **Deezer**, and optional **Spotify Web API** metadata.

## Why This Exists
MusicBrainz / `data.aurral.org` occasionally experiences `503` rate-limit spikes or has incomplete discographies and missing artist artwork for independent and regional artists. This sidecar sits in front of `data.aurral.org` and guarantees complete discographies, high-resolution artist portraits/backdrops, and consistent UUID mapping without modifying Aurral's core image.

## Key Capabilities
- **Transparent Upstream Proxy:** Passes all `/v1/*` requests through to `https://data.aurral.org` first and preserves upstream MusicBrainz UUIDs (`artistId` / `albumId`) so downstream library imports and request validation stay unambiguous.
- **Full Discography Enrichment:** Resolves exact Apple Music `artistId`s via `itunes.apple.com/lookup?entity=album&limit=200` and merges missing albums, EPs, and singles into MusicBrainz artist profiles and search results.
- **Official Artist Portraits & Backdrops:** Extracts artist-updated `AMCArtistImages` portraits (`800x800cc.jpg` as `Poster`) and landscape backdrops (`1200x630cw.jpg` as `Fanart` / `Background`) with a 7-day SQLite cache.
- **Zero-Key Fallbacks + Optional Spotify UI:** Works out of the box with Apple Music/iTunes and Deezer (no API keys required), plus an optional `/settings` web UI to configure Spotify Web API Client ID & Secret.
- **Deterministic UUID Mapping:** Persists deterministic `uuid5` mappings in SQLite (`/config/idmap.db`) so synthetic fallback artist/album/track IDs resolve reliably across restarts.

## Quick Start
1. Copy `docker-compose.example.yml` to `docker-compose.yml` (or add the service to your existing Aurral compose stack) and run:
   ```bash
   docker compose up -d --build
   ```
2. Point Aurral's metadata base URL (`integrations.metadata.baseUrl`) at `http://aurral-metadata-proxy:3002`.
3. *(Optional)* Visit `http://<host>:3002/settings` to configure Spotify credentials or toggle providers, and `http://<host>:3002/health` to verify status.
