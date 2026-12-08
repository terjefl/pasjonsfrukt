# 🍹 pasjonsfrukt

Scrape PodMe podcast streams to mp3 and host with RSS feed.

> A valid PodMe subscription is required to access premium content.

This is a personal fork of [mathiazom/pasjonsfrukt](https://github.com/mathiazom/pasjonsfrukt) with the following additions:
- **Podcast index page** (`GET /`) — a mobile-friendly HTML overview of all configured podcasts, with RSS links and one-tap buttons for Overcast and Pocket Casts.
- **Multi-user support** — define multiple users in config, each with their own secret. Each user gets private RSS feeds with their secret embedded in episode URLs.
- **Disable index** — optional config flag to turn off the index page entirely.

---

### Docker Compose

The recommended way to run pasjonsfrukt is with Docker Compose.

**`compose.yml`**
```yaml
services:
  pasjonsfrukt:
    image: ghcr.io/terjefl/pasjonsfrukt:latest
    container_name: pasjonsfrukt
    restart: unless-stopped
    ports:
      - "8100:8000"
    environment:
      - TZ=Europe/Oslo
      - PASJONSFRUKT_MODE=web
    volumes:
      - /path/to/config.yaml:/app/config.yaml:ro
      - /path/to/podcast/files:/app/yield
    healthcheck:
      test: ["CMD-SHELL", "curl -f http://localhost:8000/health || exit 1"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s

  pasjonsfrukt-harvest:
    image: ghcr.io/terjefl/pasjonsfrukt:latest
    container_name: pasjonsfrukt-harvest
    restart: unless-stopped
    environment:
      - TZ=Europe/Oslo
      - PASJONSFRUKT_MODE=harvest
    volumes:
      - /path/to/config.yaml:/app/config.yaml:ro
      - /path/to/crontab:/etc/cron.d/pasjonsfrukt-crontab:ro
      - /path/to/podcast/files:/app/yield
      - /path/on/local/disk/pasjonsfrukt-staging:/app/staging
```

The image runs in one of two modes, selected with `PASJONSFRUKT_MODE`:

- `web` (default): only the HTTP server. No crontab and no cron daemon.
- `harvest`: only cron with the mounted crontab, no server.

Run them as two containers from the same image, as above, so the bulk writes of a harvest to the share do not share a process, cgroup or I/O queue with the server. Downloads go to `STAGING_DIR` (default `/app/staging`; bind-mount local disk there) and are then copied to `yield_dir` as `<name>.part`, fsynced and renamed to the final name, so clients never see a half-written file on the share. Staging files and `.part` files older than an hour are removed when a harvest starts.

The crontab controls when harvesting runs. It is installed with `crontab` inside the harvest container, so use the user-crontab format (no user column). Avoid starting on the hour, when other jobs (e.g. Plex analysis) often read the same share. Example:

```cron
37 5-20 * * *  cd /app || exit 1; PATH=$PATH:/usr/local/bin pasjonsfrukt harvest >> /var/log/pasjonsfrukt.log 2>&1
```

---

### Tests

```sh
pip install -e . -r requirements-dev.txt
pytest
```

---

### Configuration

Copy [`config.template.yaml`](config.template.yaml) to `config.yaml` and fill in your details.

```yaml
host: "https://your-domain-here"
yield_dir: "yield"

auth:
  email: "your@email.com"
  password: "yourpassword"

podcasts:
  podcast-slug:
    feed_name: "feed"
    most_recent_episodes_limit: 50
  another-podcast-slug:
```

#### `host`

The public base URL of your instance. Used to build links in RSS feeds and on the index page — must be reachable by your podcast app.

#### `yield_dir`

Directory where downloaded MP3 files and generated RSS feeds are stored. Defaults to `"yield"`.

#### `secret`

Adds a `?secret=<value>` query parameter requirement on all endpoints. Useful for keeping feeds semi-private when hosted publicly. All clients share the same secret.

```yaml
secret: "my-shared-secret"
```

#### `users`

Per-user secrets for multi-user setups. Each user gets their own private RSS feeds — episode URLs in each feed contain that user's secret, so podcast apps can fetch audio without extra configuration. MP3 files are not duplicated; the secret is only a URL parameter.

```yaml
users:
  - alias: "alice"
    secret: "alice-secret"
  - alias: "bob"
    secret: "bob-secret"
```

When `users` is configured it takes precedence over `secret`. After adding or changing users, run `pasjonsfrukt sync` to regenerate all feed files.

> **Migrating from `secret` to `users`:** The existing `<feed_name>.xml` files on disk become orphaned — the server now looks for `<feed_name>-<alias>.xml` instead. Run `pasjonsfrukt sync` to generate the new per-user feed files, then remove the old ones manually.

#### `disable_index`

Set to `true` to disable the HTML index page. `GET /` will return 404.

```yaml
disable_index: true
```

Defaults to `false`.

#### `api`

PodMe API settings. All fields are optional.

```yaml
api:
  language: NO                     # NO, SE, FI (default: NO)
  region: NO                       # NO, SE, FI (default: NO)
  request_timeout: 30.0            # HTTP timeout in seconds (default: 30.0)
  disable_credentials_storage: false  # Don't cache auth tokens to disk (default: false)
  max_concurrent_downloads: 3      # Max simultaneous episode downloads (default: 3)
  health_max_harvest_age: 36000   # /status returns 503 if the last harvest is older than this, in seconds (default: 10h)
```

`max_concurrent_downloads` limits how many episodes are downloaded in parallel during a harvest. Reduce it if you hit rate limits or want to lower network load.

#### `podcasts`

A map of podcast slugs to per-podcast settings. The slug is the identifier used in the PodMe URL.

```yaml
podcasts:
  podcast-slug:
    feed_name: "feed"              # Base name for the RSS XML file (default: "feed")
    most_recent_episodes_limit: 50 # Only harvest the N most recent episodes (default: no limit)
    video: true                    # Also download video and serve a video feed (default: false)
    video_max_height: 720          # Best video variant at or below this height (default: 1080)
    video_episodes_limit: 10       # Only download video for the N most recent episodes (default: no limit)
  another-podcast-slug:            # Minimal entry — all settings use defaults
```

`feed_name` is the base filename of the RSS XML file stored on disk. **It has no effect on the URL** — the endpoint is always `GET /{slug}` regardless of this setting. The default (`"feed"`) is fine in most cases; only change it if you have a specific reason to name the file differently.

File location on disk:
- Single-secret / no-auth: `yield/{slug}/{feed_name}.xml`
- Multi-user: `yield/{slug}/{feed_name}-{alias}.xml` per user

#### Video podcasts

Some PodMe podcasts (e.g. Papaya) are video podcasts. Their episodes are delivered as an HLS stream with several video variants and a separate audio track. By default pasjonsfrukt only keeps the audio. With `video: true` on a podcast it also downloads the video:

- The audio feed (`GET /{slug}`) is unchanged, so audio-only apps such as Overcast keep working.
- A separate video feed is served at `GET /{slug}/video`, with episodes as `video/mp4` enclosures at `GET /{slug}/{episode_id}.mp4`. Episodes that have no video fall back to the audio file in that feed. Pocket Casts, Apple Podcasts and Plex can play it.
- The video variant is the highest resolution at or below `video_max_height`; the segments are decrypted and muxed with the audio by ffmpeg. The video is not re-encoded. The audio is: PodMe's audio segments overlap by one AAC frame each, which makes players that play the samples back to back (Jellyfin Web, Apple TV) drift about 2.4 seconds per hour out of sync, so ffmpeg drops the overlap and encodes the audio again at 128 kbit/s.
- Video files are large (about 1 GB per hour at 720p, roughly twice that at 1080p). They are downloaded to the staging directory first, which needs room for about three times the size of an episode per concurrent download. Use `video_episodes_limit` to keep the backlog down; video is only downloaded for episodes whose audio was harvested.
- Episodes found to have no video get a `{episode_id}.novideo` marker so they are not checked again. A failed video download is retried on the next harvest.

Video files and feeds on disk: `yield/{slug}/video/{episode_id}.mp4` and `yield/{slug}/{feed_name}-video.xml` (or `{feed_name}-video-{alias}.xml` per user).

`pasjonsfrukt check <slug>` reports which episodes have video and in which resolutions.

#### Jellyfin and watched sync with Overcast

Video episodes can be watched in Jellyfin while the audio is listened to in Overcast. With a `jellyfin` section in the config, pasjonsfrukt writes a Jellyfin NFO file (`video/{episode_id}.nfo`: title, description, date, runtime) next to every video, so Jellyfin shows proper titles without internet lookups, and tells Jellyfin about new videos right away.

With `watched_sync: true` on a podcast (which also needs `video: true`), every harvest syncs played status for each user that has both `jellyfin_user` and `overcast` set:

- watched in Jellyfin → marked played in Overcast (the app then drops it from the queue and deletes the download, as if it had played to the end there)
- played in Overcast → marked played in Jellyfin

Only changes since the previous run are passed on, so marking an episode unplayed again on one side (to listen again) is not undone by the other side. The state is kept in `yield/{slug}/.watched-sync-{alias}.json`.

```yaml
jellyfin:
  url: "http://10.11.12.16:8096"
  api_key: "<Jellyfin API key>"          # Dashboard → API Keys
  media_path: "/Media01/Podcast/PodMe"   # yield_dir as Jellyfin sees it
  notify_new_videos: true                # default
users:
  - alias: "terje"
    secret: "<secret>"
    jellyfin_user: "terje"
    overcast:
      email: "<overcast email>"          # if the account has email + password,
      password: "<overcast password>"
      # cookie: "<Cookie header>"        # otherwise a logged-in overcast.fm session
podcasts:
  papaya:
    video: true
    watched_sync: true
```

Jellyfin setup, once per video podcast: add a library of type **Movies** with the folder `{media_path}/{slug}/video` (e.g. `/Media01/Podcast/PodMe/papaya/video`), with the NFO metadata reader on and the internet metadata downloaders off. The videos have a folder of their own because Jellyfin takes an audio file with the same name next to a video (`{episode_id}.mp3`) as an extra audio track of the video, and lists it first; Apple TV then fails to play it.

Overcast has no public API. The sync uses the same pages and requests as the overcast.fm website: the podcast's page, found in the subscription list by title and confirmed by our feed link, for played status, and the web player's `set_progress` with the "finished" value to mark an episode played. Each video's Overcast episode is found on that page by title and confirmed by its enclosure URL, once, and remembered in `.watched-sync-<alias>.json`. That is one podcast page per podcast per harvest. The account's OPML export is not used, because Overcast rate limits it. If Overcast changes these pages, the sync stops working; the audio and video feeds are not affected.

Errors (wrong password, Jellyfin down) never fail a harvest. They are listed in `/status` under `warnings`, and under `problems` when the same sync fails in two full harvests in a row. `pasjonsfrukt jellyfin-sync [slug]...` runs the metadata and sync step on its own.

---

### Endpoints

| Endpoint | Description |
|---|---|
| `GET /` | HTML index of all configured podcasts |
| `GET /{slug}` | RSS feed for a podcast |
| `GET /{slug}/{episode_id}` | Episode audio file |
| `GET /{slug}/video` | Video feed (podcasts with `video: true`) |
| `GET /{slug}/{episode_id}.mp4` | Episode video file |
| `GET /health` | Unauthenticated liveness check (JSON), always 200 while the process answers |
| `GET /status` | Unauthenticated deep check (JSON), 200 or 503, cached for 60 s |

**With `secret`:** append `?secret=<value>` to all requests.

**With `users`:** append `?secret=<user-secret>` to all requests. The RSS feed at `GET /{slug}` will contain episode URLs pre-populated with that user's secret, so podcast apps fetch audio correctly without further configuration.

#### Health check

`GET /health` is the liveness check for the Docker healthcheck and monitoring (InfraDash, Uptime Kuma). It needs no secret, does no file I/O and has no dependencies, so it returns `200` with `{"status": "ok", "version": ..., "uptime_seconds": ...}` as long as the process answers, also when the share with `yield_dir` is slow or missing.

`GET /status` is the deep check, also without a secret. It returns `200` with `{"status": "ok", ...}` when every podcast has its feed file(s) (including the video feed for podcasts with `video: true`) and the last full `pasjonsfrukt harvest` finished within `api.health_max_harvest_age` seconds (default 10 hours, which covers a nightly pause in the cron schedule) without a persistent failure. Otherwise it returns `503` with the reasons listed in `problems`. A podcast that failed in the last full harvest but not in the one before is listed under `warnings` and does not give `503`; one that fails in two full harvests in a row does. The response also carries `last_harvest`, `last_harvest_age_seconds` and `last_harvest_duration_seconds`, and never includes secrets. The file lookups run in a thread, the result is cached for 60 seconds, and a lookup that takes more than 10 seconds gives `503` instead of hanging.

`pasjonsfrukt serve` passes extra options to uvicorn, including `--workers N`. Each worker reads the same config file (through `PASJONSFRUKT_CONFIG_FILE`, which `serve` sets), and secrets are redacted from the access log in every worker.

The harvest status is written to `<yield_dir>/.harvest-status.json` at the end of every full harvest (runs limited to specific slugs do not update it). All log lines from `harvest` and `sync` are prefixed with a timestamp.

#### Podcast index page

The index page (`GET /`) lists all configured podcasts as cards with title, description, and direct links to subscribe in Overcast or Pocket Casts. Feed URLs on the page include the requesting user's secret automatically. Can be disabled with `disable_index: true`.

---

### Checking CDN compatibility before adding a podcast

Some PodMe podcasts distribute episodes via Acast's CDN (`flex2.acast.com`) instead of PodMe's own CDN. Acast episodes will always fail with 403 Forbidden and cannot be harvested — and the split between PodMe and Acast episodes within a single series is unpredictable, meaning some episodes may work while others silently fail.

Before adding a new slug to `config.yaml`, run:

```sh
pasjonsfrukt check <slug>
```

This fetches the 20 most recent episodes and checks each download URL:

```
  ✅ 12345: PODME  (https://dd-podme.akamaized.net/...)  🎬 video: 1080p, 720p, 480p
  ❌ 12346: ACAST  (https://flex2.acast.com/s/...)

Resultat for 'min-serie': 1/2 på PodMe-CDN
🎬 1 av 2 episoder har video (kan hentes med 'video: true' i config)
❌ Ikke trygg – 1 episode er på Acast-CDN og vil feile med 403
```

Only add slugs where 100% of episodes are on PodMe CDN. Use `-n` to check more episodes:

```sh
pasjonsfrukt check <slug> -n 50
```

---

### Development

#### Formatting

```sh
poe fmt
```

> Uses [Black](https://black.readthedocs.io/en/stable/)
