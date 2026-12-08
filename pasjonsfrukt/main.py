import asyncio
import contextlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from time import time
from typing import Optional
from urllib.parse import urljoin

from podme_api import (
    PodMeDefaultAuthClient,
    PodMeUserCredentials,
    PodMeClient,
    PodMeEpisode,
)
from podme_api.models import PodMeDownloadProgressTask
from podme_api.const import PodMeRegion
from podme_api.models import PodMeLanguage
from rfeed import Item, Guid, Enclosure, Feed, Image, iTunesItem, iTunes
from yarl import URL

from .config import ApiConfig, Config, User


def log(msg: str):
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# --- Staging and atomic publishing ---
#
# Downloads are written to a local staging directory first and only then copied to
# yield_dir (usually a CIFS/SMB share): copy to <name>.part, fsync, os.replace to the
# final name. Clients never see a half-written file on the share, and the share gets
# short bursts instead of a long, live write stream.

STAGING_ENV = "STAGING_DIR"
DEFAULT_STAGING_DIR = "/app/staging"  # bind-mounted from local disk in Docker
STALE_AGE_S = (
    3600  # staging/.part files older than this are left over from a crashed run
)


def staging_dir() -> Path:
    """The local staging directory; falls back to the temp dir outside Docker."""
    for candidate in (os.environ.get(STAGING_ENV), DEFAULT_STAGING_DIR):
        if not candidate:
            continue
        path = Path(candidate)
        try:
            path.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            continue
    path = Path(tempfile.gettempdir()) / "pasjonsfrukt-staging"
    path.mkdir(parents=True, exist_ok=True)
    return path


def staging_path_for(final: Path) -> Path:
    """Where a download for `final` is written before it is published."""
    return staging_dir() / f"{final.parent.name}__{final.name}"


def _fsync_dir(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # not supported on every file system (e.g. some CIFS mounts)
    finally:
        os.close(fd)


def publish_file(src: Path, final: Path, move: bool = True):
    """Copy `src` to `final` atomically: <final>.part, fsync, os.replace. Removes `src` when `move`."""
    final.parent.mkdir(parents=True, exist_ok=True)
    part = final.with_name(final.name + ".part")
    try:
        with src.open("rb") as fin, part.open("wb") as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(part, final)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    _fsync_dir(final.parent)
    if move:
        src.unlink(missing_ok=True)


def write_text_atomic(final: Path, text: str):
    """Write a small text file (feed, status) so readers see either the old or the new version."""
    final.parent.mkdir(parents=True, exist_ok=True)
    part = final.with_name(final.name + ".part")
    try:
        with part.open("w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, final)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def remove_stale(
    directory: Path, pattern: str, max_age_s: int = STALE_AGE_S
) -> list[Path]:
    """Delete files matching `pattern` older than `max_age_s` (newer ones may belong to a running harvest)."""
    removed = []
    cutoff = time() - max_age_s
    try:
        candidates = list(directory.glob(pattern))
    except OSError:
        return removed
    for f in candidates:
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                removed.append(f)
        except OSError:
            continue
    return removed


def clean_staging():
    """Remove downloads left in the staging directory by a crashed harvest."""
    for f in remove_stale(staging_dir(), "*"):
        log(f"[INFO] Removed stale staging file: {f.name}")


# --- Harvest status (read by GET /status) ---


def harvest_status_path(config: Config) -> Path:
    return Path(config.yield_dir) / ".harvest-status.json"


def as_int(value, default: int) -> int:
    """int(value), or default for anything that is not a number (hand-edited or corrupt status file)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def write_harvest_status(
    config: Config,
    started: datetime,
    failed: list[str],
    error: Optional[str] = None,
    sync_errors: Optional[dict[str, str]] = None,
):
    """
    Record the outcome of a full harvest for GET /status.

    ``failed_streak`` counts, per failed podcast, how many full harvests in a row it
    has failed: a slug that also failed in the previous run gets that run's streak + 1,
    otherwise 1. /status only reports a podcast as down from a streak of 2.
    """
    previous = read_harvest_status(config) or {}
    previous_failed = previous.get("failed") or []
    previous_streak = previous.get("failed_streak")
    if not isinstance(previous_streak, dict):
        # Status file from before streaks were recorded: its failures count as one run.
        previous_streak = {slug: 1 for slug in previous_failed}
    failed_streak = {
        slug: (
            as_int(previous_streak.get(slug, 1), default=1) + 1
            if slug in previous_failed
            else 1
        )
        for slug in failed
    }
    finished = datetime.now(timezone.utc)
    status = {
        "started": started.isoformat(timespec="seconds"),
        "finished": finished.isoformat(timespec="seconds"),
        "duration_seconds": int((finished - started).total_seconds()),
        "failed": failed,
        "failed_streak": failed_streak,
        "previous_failed": previous_failed,
        "error": error,
        # Jellyfin / watched sync errors ({"<who>/<what>": message}); /status reports
        # one as a problem when it also failed in the previous run
        "sync_errors": sync_errors or {},
        "previous_sync_errors": previous.get("sync_errors") or {},
    }
    write_text_atomic(harvest_status_path(config), json.dumps(status, indent=2))


def read_harvest_status(config: Config) -> Optional[dict]:
    try:
        return json.loads(harvest_status_path(config).read_text())
    except (FileNotFoundError, ValueError):
        return None


@contextlib.asynccontextmanager
async def get_podme_client(email: str, password: str, api_config: ApiConfig = None):
    api_config = api_config or ApiConfig()
    auth_client = PodMeDefaultAuthClient(
        user_credentials=PodMeUserCredentials(email=email, password=password),
    )
    client = PodMeClient(
        auth_client=auth_client,
        request_timeout=api_config.request_timeout,
        disable_credentials_storage=api_config.disable_credentials_storage,
    )
    if api_config.region is not None:
        auth_client.region = PodMeRegion[api_config.region.upper()]
    client.region = auth_client.region
    if api_config.language is not None:
        client.language = PodMeLanguage[api_config.language.upper()]
    try:
        await client.__aenter__()
        yield client
    finally:
        await client.__aexit__(None, None, None)


async def get_episodes_info(client: PodMeClient, episode_ids) -> list:
    """
    client.get_episodes_info, after refreshing the access token once if it has
    expired. get_episodes_info requests every episode at the same time, and with an
    expired token each of those requests refreshes it at once; after a long harvest
    (video downloads) that choked the connection pool and crashed the harvest.
    """
    await client.auth_client.async_get_access_token()
    return await client.get_episodes_info(list(episode_ids))


async def harvest_podcast(client: PodMeClient, config: Config, slug: str):
    if slug not in config.podcasts:
        log(f"[FAIL] The slug '{slug}' did not match any podcasts in the config file")
        return
    most_recent_episodes_limit = config.podcasts[slug].most_recent_episodes_limit
    if most_recent_episodes_limit is None:
        episodes = await client.get_episode_list(slug)
    else:
        episodes = await client.get_latest_episodes(slug, most_recent_episodes_limit)

    if len(episodes) == 0:
        log(f"[WARN] Could not find any published episodes for '{slug}'")
        return

    published_ids = [e.id for e in episodes]
    harvested_ids = await harvested_episode_ids(client, config, slug)
    to_harvest = [e for e in published_ids if e not in harvested_ids]
    limit_note = (
        f" (only looking at {most_recent_episodes_limit} most recent)"
        if most_recent_episodes_limit is not None
        else ""
    )
    podcast_dir = build_podcast_dir(config, slug)
    if podcast_dir.is_dir():
        # left over from before staging existed, or from a publish that was interrupted
        for f in podcast_dir.glob("*_interim*"):
            log(f"[INFO] Removing stale interim file: {f.name}")
            f.unlink()
        for f in remove_stale(podcast_dir, "*.part"):
            log(f"[INFO] Removed stale partial file: {f.name}")

    if len(to_harvest) == 0:
        log(
            f"[INFO] Nothing new from '{slug}', all available episodes already harvested"
            f"{limit_note}"
        )
    else:
        log(
            f"[INFO] Found {len(to_harvest)} new episode{'s' if len(to_harvest) > 1 else ''} of '{slug}' ready to harvest"
            f"{limit_note}"
        )
        podcast_dir.mkdir(parents=True, exist_ok=True)
        await harvest_audio(client, config, podcast_dir, to_harvest)

    video = config.podcasts[slug].video
    new_videos = video and await harvest_videos(client, config, slug, episodes)
    # a feed can be missing with nothing new: video just turned on, a new user, or
    # episodes moved here from another slug
    aliases = [u.alias for u in config.users] or [None]
    missing_feed = not all(
        build_podcast_feed_path(config, slug, alias=a, video=v).is_file()
        for a in aliases
        for v in ((False, True) if video else (False,))
    )

    if to_harvest or new_videos or missing_feed:
        await sync_slug_feed(
            client, config, slug, harvested_ids=harvested_ids + to_harvest
        )


async def harvest_audio(
    client: PodMeClient, config: Config, podcast_dir: Path, to_harvest: list[int]
):
    download_urls = await client.get_episode_download_url_bulk(to_harvest)
    download_infos = [
        (url, podcast_dir / f"{episode_id}.mp3") for episode_id, url in download_urls
    ]

    def log_progress(_: PodMeDownloadProgressTask, url: str, progress: int, total: int):
        log(f"[INFO] Downloading from {url}: {progress}/{total}.")

    def log_finished(url: str, path: str):
        log(f"[INFO] Finished downloading {url} to {path}.")

    placeholder = Path(__file__).parent.parent / "episode_not_available.mp3"
    sem = asyncio.Semaphore(config.api.max_concurrent_downloads)

    async def download_one(url, path):
        # download to local staging, then publish to the share in one short, atomic copy
        staged = staging_path_for(path)
        staged.unlink(missing_ok=True)
        async with sem:
            try:
                url = await resolve_redirects(client, url)
                if is_hls_url(url):
                    await download_hls_audio(client, url, staged)
                else:
                    await client.download_file(
                        url, staged, on_progress=log_progress, on_finished=log_finished
                    )
                    if is_hls_playlist_file(staged):
                        # Served as a playlist without .m3u8 in the URL
                        staged.unlink()
                        await download_hls_audio(client, url, staged)
                await asyncio.to_thread(publish_file, staged, path)
            except Exception as e:
                log(f"[WARN] Download failed for {path.name}: {e}")
                staged.unlink(missing_ok=True)
                if path.exists():
                    path.unlink()
                if placeholder.exists():
                    await asyncio.to_thread(publish_file, placeholder, path, False)
                    path.with_suffix(".unavailable").touch()
                    log(f"[INFO] Placed unavailable-episode placeholder at {path.name}")

    await asyncio.gather(*[download_one(url, path) for url, path in download_infos])


async def harvest_videos(
    client: PodMeClient, config: Config, slug: str, episodes: list
) -> bool:
    """
    Download the video of harvested episodes that have one (podcasts with
    video: true). Episodes without video get a <id>.novideo marker so their
    playlist is not checked again on every run. A failed video download is
    retried on the next run; the audio feed is not affected.

    Returns True if any new video file was written.
    """
    podcast = config.podcasts[slug]
    podcast_dir = build_podcast_dir(config, slug)
    newest_first = sorted(episodes, key=lambda e: e.date_added, reverse=True)
    if podcast.video_episodes_limit is not None:
        newest_first = newest_first[: podcast.video_episodes_limit]
    candidates = [
        e
        for e in newest_first
        if build_podcast_episode_file_path(config, slug, e.id).is_file()
        and not (podcast_dir / f"{e.id}.unavailable").exists()
        and not (podcast_dir / f"{e.id}.novideo").exists()
        and not build_podcast_video_file_path(config, slug, e.id).exists()
    ]
    if not candidates:
        return False
    log(
        f"[INFO] Checking {len(candidates)} episode{'s' if len(candidates) > 1 else ''}"
        f" of '{slug}' for video"
    )
    download_urls = await client.get_episode_download_url_bulk(candidates)
    sem = asyncio.Semaphore(config.api.max_concurrent_downloads)
    downloaded = []

    async def download_one(episode_id, url):
        path = build_podcast_video_file_path(config, slug, episode_id)
        # download to local staging, then publish to the share in one short, atomic copy
        staged = staging_path_for(path)
        staged.unlink(missing_ok=True)
        async with sem:
            try:
                if await download_hls_video(
                    client, url, staged, podcast.video_max_height
                ):
                    await asyncio.to_thread(publish_file, staged, path)
                    downloaded.append(episode_id)
                else:
                    (podcast_dir / f"{episode_id}.novideo").touch()
                    log(f"[INFO] Episode {slug}/{episode_id} has no video")
            except Exception as e:
                log(f"[WARN] Video download failed for {slug}/{path.name}: {e}")
            finally:
                staged.unlink(missing_ok=True)

    await asyncio.gather(*[download_one(i, url) for i, url in download_urls])
    return bool(downloaded)


async def resolve_redirects(client: PodMeClient, url, max_hops: int = 10) -> URL:
    """
    Follow redirects without re-quoting the Location headers.

    Acast (e.g. E24-podden) redirects to a signed stitcher URL. aiohttp/yarl
    re-quote that URL when following redirects, which breaks the signature and
    gives 403, so every download failed and got a placeholder. Resolving the
    final URL with encoded=True and passing that to download_file avoids it.
    """
    client._ensure_session()
    url = URL(str(url), encoded=True)
    for _ in range(max_hops):
        async with client.session.get(url, allow_redirects=False) as resp:
            location = resp.headers.get("Location")
            if resp.status not in (301, 302, 303, 307, 308) or not location:
                return url
            url = url.join(URL(location, encoded=True))
    return url


def is_hls_url(url) -> bool:
    return ".m3u8" in URL(str(url), encoded=True).path


def is_hls_playlist_file(path: Path) -> bool:
    """True if the file is an HLS playlist (text) rather than audio."""
    try:
        if path.stat().st_size > 1024 * 1024:
            return False
        with path.open("rb") as f:
            return f.read(7) == b"#EXTM3U"
    except OSError:
        return False


def _hls_attrs(line: str) -> dict[str, str]:
    """Parse the attribute list of an HLS tag line (KEY=VALUE,KEY="VALUE")."""
    _, _, attrs = line.partition(":")
    return {
        k: v.strip('"') for k, v in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', attrs)
    }


async def _hls_get(client: PodMeClient, url: str) -> bytes:
    # encoded=True: the Akamai URLs are signed and must be sent byte for byte
    async with client.session.get(URL(url, encoded=True)) as resp:
        resp.raise_for_status()
        return await resp.read()


def _hls_variants(master_url: str, master: str) -> list[tuple[dict[str, str], str]]:
    """List the (attributes, absolute URL) of each #EXT-X-STREAM-INF variant."""
    lines = master.splitlines()
    variants = []
    for i, line in enumerate(lines[:-1]):
        if line.startswith("#EXT-X-STREAM-INF"):
            uri = lines[i + 1].strip()
            if uri and not uri.startswith("#"):
                variants.append((_hls_attrs(line), urljoin(master_url, uri)))
    return variants


def _hls_codecs(attrs: dict[str, str]) -> list[str]:
    return [c.strip() for c in attrs.get("CODECS", "").split(",") if c.strip()]


def _hls_is_video_variant(attrs: dict[str, str]) -> bool:
    codecs = _hls_codecs(attrs)
    return "RESOLUTION" in attrs or any(not c.startswith("mp4a") for c in codecs)


def _hls_height(attrs: dict[str, str]) -> int:
    try:
        return int(attrs.get("RESOLUTION", "").split("x")[1])
    except (IndexError, ValueError):
        return 0


def _hls_audio_playlist(master_url: str, master: str) -> str:
    """Pick the audio-only media playlist from an HLS master playlist."""
    # Audio-only variant: #EXT-X-STREAM-INF with only an mp4a codec
    for attrs, uri in _hls_variants(master_url, master):
        codecs = _hls_codecs(attrs)
        if codecs and all(c.startswith("mp4a") for c in codecs):
            return uri
    # Separate audio rendition
    for line in master.splitlines():
        if line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line:
            uri = _hls_attrs(line).get("URI")
            if uri:
                return urljoin(master_url, uri)
    raise RuntimeError("No audio playlist found in HLS master playlist")


def _hls_video_variant(
    master_url: str, master: str, max_height: Optional[int]
) -> Optional[tuple[dict[str, str], str]]:
    """
    Pick the video variant to download: the highest resolution at or below
    max_height (highest bandwidth on ties). If every variant is taller than
    max_height, take the smallest. None if the stream has no video.
    """
    videos = [
        v for v in _hls_variants(master_url, master) if _hls_is_video_variant(v[0])
    ]
    if not videos:
        return None
    allowed = [
        v for v in videos if max_height is None or _hls_height(v[0]) <= max_height
    ]
    if not allowed:
        smallest = min(_hls_height(a) for a, _ in videos)
        allowed = [v for v in videos if _hls_height(v[0]) == smallest]

    def bandwidth(attrs):
        try:
            return int(attrs.get("BANDWIDTH", 0))
        except ValueError:
            return 0

    return max(allowed, key=lambda v: (_hls_height(v[0]), bandwidth(v[0])))


def _hls_audio_for_variant(
    master_url: str, master: str, attrs: dict[str, str]
) -> Optional[str]:
    """
    The audio playlist to mux with a video variant, or None if the variant
    already carries the audio itself.
    """
    group = attrs.get("AUDIO")
    if group:
        renditions = []
        for line in master.splitlines():
            if line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line:
                media = _hls_attrs(line)
                if media.get("GROUP-ID") == group and media.get("URI"):
                    renditions.append(media)
        if renditions:
            default = next(
                (m for m in renditions if m.get("DEFAULT") == "YES"), renditions[0]
            )
            return urljoin(master_url, default["URI"])
    if any(c.startswith("mp4a") for c in _hls_codecs(attrs)):
        return None  # audio muxed into the video variant
    return _hls_audio_playlist(master_url, master)


def describe_hls_video(master: str, master_url: str = "") -> Optional[str]:
    """Short description of the video variants in a master playlist, or None."""
    heights = sorted(
        {
            _hls_height(a)
            for a, _ in _hls_variants(master_url, master)
            if _hls_is_video_variant(a)
        },
        reverse=True,
    )
    if not heights:
        return None
    return ", ".join(f"{h}p" if h else "?" for h in heights)


async def _aes128_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "openssl", "enc", "-d", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, err = await proc.communicate(data)
    if proc.returncode != 0:
        raise RuntimeError(f"AES-128 decryption failed: {err.decode(errors='replace')}")
    return out


async def _hls_download_playlist(
    client: PodMeClient, playlist_url: str, out: Path, label: str, concurrency: int = 8
):
    """
    Fetch an HLS media playlist of (optionally AES-128 encrypted) fMP4
    segments and write init segment + decrypted segments to one file.
    """
    playlist = (await _hls_get(client, playlist_url)).decode()

    init_url = None
    segments = []  # (url, key_info, sequence number)
    key_info = None
    sequence = 0
    for line in playlist.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            sequence = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-MAP:"):
            init_url = urljoin(playlist_url, _hls_attrs(line)["URI"])
        elif line.startswith("#EXT-X-KEY:"):
            attrs = _hls_attrs(line)
            method = attrs.get("METHOD", "NONE")
            if method == "NONE":
                key_info = None
            elif method == "AES-128":
                key_info = (
                    urljoin(playlist_url, attrs["URI"]),
                    attrs.get("IV"),
                )
            else:
                raise RuntimeError(f"Unsupported HLS encryption method {method}")
        elif line and not line.startswith("#"):
            segments.append((urljoin(playlist_url, line), key_info, sequence))
            sequence += 1
    if not segments:
        raise RuntimeError(f"HLS {label} playlist has no segments")

    keys: dict[str, bytes] = {}
    for _, info, _ in segments:
        if info is not None and info[0] not in keys:
            keys[info[0]] = await _hls_get(client, info[0])

    async def fetch_segment(seg_url, info, seq):
        data = await _hls_get(client, seg_url)
        if info is None:
            return data
        key_url, iv = info
        iv_bytes = (
            bytes.fromhex(iv[2:] if iv.lower().startswith("0x") else iv)
            if iv
            else seq.to_bytes(16, "big")
        )
        return await _aes128_decrypt(keys[key_url], iv_bytes, data)

    log(f"[INFO] Downloading {len(segments)} HLS {label} segments for {out.name}")
    with out.open("wb") as f:
        if init_url is not None:
            f.write(await _hls_get(client, init_url))
        for i in range(0, len(segments), concurrency):
            batch = segments[i : i + concurrency]
            for data in await asyncio.gather(*(fetch_segment(*s) for s in batch)):
                f.write(data)


async def _ffmpeg_remux(args: list[str], interim: Path, path: Path):
    """Run ffmpeg writing to interim, then move it into place at path."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        *args,
        str(interim),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not interim.exists() or interim.stat().st_size == 0:
        raise RuntimeError(
            f"ffmpeg failed ({proc.returncode}): {stderr.decode(errors='replace')[-500:]}"
        )
    interim.replace(path)


async def download_hls_audio(client: PodMeClient, url, path: Path):
    """
    Download the audio track of an HLS stream.

    Video podcasts (e.g. Papaya) are delivered as an HLS master playlist with
    video variants and an audio-only playlist of AES-128 encrypted fMP4
    segments. Downloading the URL directly just saves the playlist text, and
    ffmpeg (5.1 in the image) stops after the first encrypted fMP4 segment.
    So fetch and decrypt the audio segments here, concatenate them after the
    init segment, and let ffmpeg remux the result (no re-encoding) into a
    regular MP4 container, like the other episodes.

    Relative URIs are resolved with urljoin on plain strings: yarl's join
    normalises the signed path (%2f -> /), and Akamai then answers 403.
    """
    client._ensure_session()
    master_url = str(url)
    master = (await _hls_get(client, master_url)).decode()
    if "#EXT-X-STREAM-INF" in master:
        playlist_url = _hls_audio_playlist(master_url, master)
    else:
        playlist_url = master_url

    fragments = path.with_name(f"{path.stem}_interim.frag.mp4")
    interim = path.with_stem(f"{path.stem}_interim")
    try:
        await _hls_download_playlist(client, playlist_url, fragments, "audio")
        await _ffmpeg_remux(
            [
                "-i", str(fragments),
                "-map", "0:a:0", "-vn", "-c:a", "copy",
                "-map_metadata", "-1",
                "-f", "mp4", "-brand", "isomiso2mp41",
            ],
            interim,
            path,
        )  # fmt: skip
    finally:
        fragments.unlink(missing_ok=True)
        interim.unlink(missing_ok=True)
    log(f"[INFO] Finished downloading HLS audio to {path}")


# PodMe's HLS audio segments (32 s) each hold one AAC frame too many: the
# segments overlap by ~21 ms. Players that follow the timestamps are fine, but
# players that play the audio samples back to back (Jellyfin Web, Apple TV)
# drift ~2.4 s per hour behind the picture. So the audio of a video is
# re-encoded with aresample dropping the overlap, which makes it contiguous
# again; the video stream is still copied as it is.
VIDEO_AUDIO_ARGS = [
    "-af", "aresample=async=1:min_hard_comp=0.01:first_pts=0",
    "-c:a", "aac", "-b:a", "128k",
]  # fmt: skip


async def download_hls_video(
    client: PodMeClient, url, path: Path, max_height: Optional[int]
) -> bool:
    """
    Download the video of an HLS video-podcast episode, with its audio, to an
    MP4 file at path. Same approach as download_hls_audio: fetch and decrypt
    the fMP4 segments of the chosen video variant (and the audio playlist if
    the audio is separate) and let ffmpeg mux them without re-encoding.

    Returns False, without downloading anything, if the episode has no video.
    """
    client._ensure_session()
    url = await resolve_redirects(client, url)
    if not is_hls_url(url):
        return False
    master_url = str(url)
    master = (await _hls_get(client, master_url)).decode()
    variant = _hls_video_variant(master_url, master, max_height)
    if variant is None:
        return False
    attrs, video_url = variant
    audio_url = _hls_audio_for_variant(master_url, master, attrs)
    log(
        f"[INFO] Video variant for {path.name}: {attrs.get('RESOLUTION', '?')}"
        f" ({attrs.get('BANDWIDTH', '?')} bit/s"
        f"{', separate audio' if audio_url else ''})"
    )

    video_frag = path.with_name(f"{path.stem}_interim.video.frag.mp4")
    audio_frag = path.with_name(f"{path.stem}_interim.audio.frag.mp4")
    interim = path.with_stem(f"{path.stem}_interim")
    try:
        await _hls_download_playlist(client, video_url, video_frag, "video")
        args = ["-i", str(video_frag)]
        if audio_url is not None:
            await _hls_download_playlist(client, audio_url, audio_frag, "audio")
            args += ["-i", str(audio_frag), "-map", "0:v:0", "-map", "1:a:0"]
        else:
            args += ["-map", "0:v:0", "-map", "0:a:0?"]
        args += [
            "-c:v", "copy",
            *VIDEO_AUDIO_ARGS,
            "-map_metadata", "-1",
            "-movflags", "+faststart",
            "-f", "mp4",
        ]  # fmt: skip
        await _ffmpeg_remux(args, interim, path)
    finally:
        video_frag.unlink(missing_ok=True)
        audio_frag.unlink(missing_ok=True)
        interim.unlink(missing_ok=True)
    log(f"[INFO] Finished downloading HLS video to {path}")
    return True


async def harvested_episode_ids(client: PodMeClient, config: Config, slug: str):
    podcast_dir = build_podcast_dir(config, slug)
    if not podcast_dir.is_dir():
        # no directory, so clearly no harvested episodes
        return []
    episode_ids = await client.get_episode_ids(slug)
    harvested = []
    for f in podcast_dir.iterdir():
        if not f.is_file():
            continue
        m = re.match(r"^(\d+)\.mp3$", f.name)  # fix #1: only match numeric filenames
        if m is not None:
            episode_id = int(m.group(1))
            if is_hls_playlist_file(f):
                # Earlier versions saved the HLS playlist instead of the audio.
                # Remove it so the episode is harvested again.
                log(
                    f"[INFO] Removing broken playlist file {slug}/{f.name}, will re-harvest"
                )
                f.unlink()
                continue
            if episode_id in episode_ids:
                harvested.append(episode_id)
    return harvested


PODME_CDN_HOSTS = ("dd-podme.akamaized.net", "amd-podme.akamaized.net")
ACAST_CDN_HOST = "flex2.acast.com"


async def check_slug_compatibility(client: PodMeClient, slug: str, episode_count: int):
    episodes = await client.get_latest_episodes(slug, episode_count)
    if not episodes:
        log(f"[WARN] No episodes found for '{slug}'")
        return
    episode_ids = [e.id for e in episodes]
    download_urls = await client.get_episode_download_url_bulk(episode_ids)
    podme_count = 0
    acast_count = 0
    video_count = 0
    client._ensure_session()
    for episode_id, url in download_urls:
        url = str(url)
        if any(host in url for host in PODME_CDN_HOSTS):
            video = None
            try:
                resolved = await resolve_redirects(client, url)
                if is_hls_url(resolved):
                    master = (await _hls_get(client, str(resolved))).decode()
                    video = describe_hls_video(master, str(resolved))
            except Exception as e:
                video = f"? ({e})"
            if video:
                video_count += 1
            video_note = f"  🎬 video: {video}" if video else ""
            print(f"  ✅ {episode_id}: PODME  ({url[:60]}...){video_note}")
            podme_count += 1
        elif ACAST_CDN_HOST in url:
            print(f"  ❌ {episode_id}: ACAST  ({url[:60]}...)")
            acast_count += 1
        else:
            print(f"  ❓ {episode_id}: UNKNOWN ({url[:60]}...)")
    total = podme_count + acast_count
    print(f"\nResultat for '{slug}': {podme_count}/{total} på PodMe-CDN")
    if video_count:
        print(
            f"🎬 {video_count} av {len(download_urls)} episoder har video"
            f" (kan hentes med 'video: true' i config)"
        )
    if acast_count == 0:
        print(f"✅ Trygg å legge til – alle episoder er på PodMe-CDN")
    else:
        print(
            f"❌ Ikke trygg – {acast_count} episode{'r' if acast_count > 1 else ''} er på Acast-CDN og vil feile med 403"
        )


def get_secret_query_parameter(config: Config):
    if config.secret is None:
        return ""  # no secret required, so don't append query parameter
    return f"?secret={config.secret}"


def build_podcast_dir(config: Config, slug: str):
    return Path(config.yield_dir) / slug


def build_podcast_feed_path(
    config: Config, slug: str, alias: Optional[str] = None, video: bool = False
):
    base = config.podcasts[slug].feed_name
    if video:
        base = f"{base}-video"
    filename = f"{base}-{alias}.xml" if alias else f"{base}.xml"
    return build_podcast_dir(config, slug) / filename


def build_podcast_episode_file_path(config: Config, podcast_slug: str, episode_id: int):
    return build_podcast_dir(config, podcast_slug) / f"{episode_id}.mp3"


def build_podcast_video_dir(config: Config, podcast_slug: str):
    """
    Videos (and their Jellyfin .nfo files) live in a subfolder of their own,
    which is what the Jellyfin library points at. Next to <id>.mp3, Jellyfin
    would take the audio file as an external audio track of <id>.mp4 (listed
    first), which made Apple TV fail to play and Jellyfin Web pick the wrong
    audio.
    """
    return build_podcast_dir(config, podcast_slug) / "video"


def build_podcast_video_file_path(config: Config, podcast_slug: str, episode_id: int):
    return build_podcast_video_dir(config, podcast_slug) / f"{episode_id}.mp4"


def build_feed(
    config: Config,
    episodes: list[PodMeEpisode],
    slug: str,
    title: str,
    description: str,
    image_url: str,
    unavailable_ids: set[int] = None,
    secret: Optional[str] = None,
    video: bool = False,
):
    """
    Build the RSS feed. With video=True, episodes that have a video file get
    it as a video/mp4 enclosure; the rest fall back to the audio file.
    """
    secret_query_param = (
        f"?secret={secret}"
        if secret is not None
        else get_secret_query_parameter(config)
    )
    unavailable_ids = unavailable_ids or set()
    items = []
    for e in episodes:
        episode_id = e.id
        episode_path = f"{slug}/{episode_id}"
        episode_title = (
            f"[Ikke tilgjengelig] {e.title}"
            if episode_id in unavailable_ids
            else e.title
        )
        video_path = build_podcast_video_file_path(config, slug, episode_id)
        if video and video_path.is_file():
            enclosure = Enclosure(
                url=f"{config.host}/{episode_path}.mp4{secret_query_param}",
                type="video/mp4",
                length=video_path.stat().st_size,
            )
        else:
            enclosure = Enclosure(
                url=f"{config.host}/{episode_path}{secret_query_param}",
                type="audio/mpeg",
                length=build_podcast_episode_file_path(config, slug, episode_id)
                .stat()
                .st_size,
            )
        items.append(
            Item(
                title=episode_title,
                description=e.description,
                guid=Guid(episode_id, isPermaLink=False),
                enclosure=enclosure,
                pubDate=e.date_added,
                extensions=[
                    iTunesItem(
                        author=e.author_full_name,
                        duration=e.length,
                    )
                ],
            )
        )
    feed_link = f"{config.host}/{slug}{'/video' if video else ''}{secret_query_param}"
    if video:
        title = f"{title} (video)"
    feed = Feed(
        title=title,
        link=feed_link,
        description=description,
        language="no",
        image=Image(url=image_url, title=title, link=feed_link),
        items=sorted(items, key=lambda i: i.pubDate, reverse=True),
        extensions=[iTunes(block="Yes")],
    )
    return feed.rss()


async def sync_slug_feed(
    client: PodMeClient,
    config: Config,
    slug: str,
    harvested_ids: list[int] = None,
):
    if slug not in config.podcasts:
        log(f"[FAIL] The slug '{slug}' did not match any podcasts in the config file")
        return
    log(f"[INFO] Syncing '{slug}' feed...")
    episode_ids = (
        harvested_ids
        if harvested_ids is not None
        else await harvested_episode_ids(client, config, slug)
    )
    episodes = await get_episodes_info(client, episode_ids)
    podcast_info = await client.get_podcast_info(slug)
    podcast_dir = build_podcast_dir(config, slug)
    unavailable_ids = {
        int(f.stem) for f in podcast_dir.glob("*.unavailable") if f.stem.isdigit()
    }
    build_podcast_dir(config, slug).mkdir(parents=True, exist_ok=True)
    variants = [False, True] if config.podcasts[slug].video else [False]
    aliases = [(u.alias, u.secret) for u in config.users] or [(None, None)]
    for video in variants:
        for alias, secret in aliases:
            feed = build_feed(
                config,
                episodes,
                slug,
                podcast_info.title,
                podcast_info.description,
                podcast_info.image_url,
                unavailable_ids=unavailable_ids,
                secret=secret,
                video=video,
            )
            write_text_atomic(
                build_podcast_feed_path(config, slug, alias=alias, video=video), feed
            )
    users_note = (
        f" for {len(config.users)} user{'s' if len(config.users) != 1 else ''}"
        if config.users
        else ""
    )
    log(
        f"[INFO] '{slug}' {'audio and video feeds' if len(variants) > 1 else 'feed'} written{users_note}"
        f" ({len(episodes)} episode{'s' if len(episodes) != 1 else ''})"
    )
