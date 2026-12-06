"""
Jellyfin metadata and watched/played sync between Jellyfin (video) and Overcast (audio).

Video episodes live in yield_dir next to the audio, and Jellyfin reads that folder as a
library (type "movies", one library per podcast). For every video, pasjonsfrukt writes
<id>.nfo with title, description and date so Jellyfin needs no internet lookups, and
tells Jellyfin about new files.

With watched_sync on a podcast, each harvest compares, per user:

- Jellyfin: the user's played videos (an official API, with an API key).
- Overcast: the played episodes in the account's extended OPML export. Overcast has no
  public API; this uses the same endpoints as the overcast.fm web player.

and propagates what is new since the last run: watched in Jellyfin -> marked played in
Overcast (the app then removes it from the queue and deletes the download), played in
Overcast -> marked played in Jellyfin. Only changes since the last run are propagated,
so marking an episode unplayed again on one side is not undone by the other side.
"""

import json
import re
from datetime import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from xml.etree import ElementTree as ET

import aiohttp

from .config import Config, JellyfinConfig, OvercastAuth, User
from .main import (
    build_podcast_dir,
    build_podcast_video_file_path,
    log,
    write_text_atomic,
)

OVERCAST_URL = "https://overcast.fm"
# The value the overcast.fm web player sends as progress when an episode has played to
# the end (PROGRESS_FINISHED_SENTINEL in its script), whatever the episode's length.
OVERCAST_FINISHED = 0x7FFFFFFF
USER_AGENT = "pasjonsfrukt"
UNSAFE_COOKIES = False  # tests only: accept cookies from IP-address hosts
TIMEOUT = aiohttp.ClientTimeout(total=120)


class SyncError(Exception):
    pass


# --- Jellyfin ---


class JellyfinClient:
    def __init__(self, cfg: JellyfinConfig, session: aiohttp.ClientSession):
        self.base = cfg.url.rstrip("/")
        self.session = session
        self.headers = {
            "Authorization": f'MediaBrowser Token="{cfg.api_key}"',
            "User-Agent": USER_AGENT,
        }

    async def _request(self, method: str, path: str, **kwargs):
        async with self.session.request(
            method, self.base + path, headers=self.headers, **kwargs
        ) as resp:
            if resp.status >= 400:
                raise SyncError(f"Jellyfin {method} {path} gave HTTP {resp.status}")
            if resp.content_type == "application/json":
                return await resp.json()
            return None

    async def user_id(self, name: str) -> str:
        for user in await self._request("GET", "/Users"):
            if user["Name"].casefold() == name.casefold():
                return user["Id"]
        raise SyncError(f"Jellyfin user '{name}' not found")

    async def library_id(self, path: str) -> Optional[str]:
        """The id of the library whose folder holds path, or None."""
        path = path.rstrip("/")
        for folder in await self._request("GET", "/Library/VirtualFolders"):
            for location in folder.get("Locations") or []:
                location = location.rstrip("/")
                if path == location or path.startswith(location + "/"):
                    return folder.get("ItemId")
        return None

    async def videos(self, user_id: str, parent_id: Optional[str]) -> list[dict]:
        params = {
            "userId": user_id,
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Video,Episode",
            "Fields": "Path",
            "EnableImages": "false",
        }
        if parent_id:
            params["ParentId"] = parent_id
        data = await self._request("GET", "/Items", params=params)
        return data.get("Items") or []

    async def mark_played(self, user_id: str, item_id: str):
        await self._request(
            "POST", f"/UserPlayedItems/{item_id}", params={"userId": user_id}
        )

    async def notify_updated(self, paths: list[str], update_type: str = "Created"):
        if paths:
            await self._request(
                "POST",
                "/Library/Media/Updated",
                json={
                    "Updates": [{"Path": p, "UpdateType": update_type} for p in paths]
                },
            )


def jellyfin_slug_dir(config: Config, slug: str) -> str:
    return f"{config.jellyfin.media_path.rstrip('/')}/{slug}"


def jellyfin_video_path(config: Config, slug: str, episode_id: int) -> str:
    return f"{jellyfin_slug_dir(config, slug)}/{episode_id}.mp4"


def episode_id_from_jellyfin_path(
    config: Config, slug: str, path: str
) -> Optional[int]:
    prefix = jellyfin_slug_dir(config, slug) + "/"
    if not path or not path.startswith(prefix):
        return None
    m = re.fullmatch(r"(\d+)\.mp4", path[len(prefix) :])
    return int(m.group(1)) if m else None


# --- NFO metadata ---


def _minutes(length) -> Optional[int]:
    if isinstance(length, time):
        return length.hour * 60 + length.minute + (1 if length.second >= 30 else 0)
    return None


def episode_nfo(episode, podcast_title: str, slug: str) -> str:
    """Jellyfin "movie" NFO for one video episode (read as <id>.nfo next to <id>.mp4)."""
    root = ET.Element("movie")

    def add(tag, text, **attrs):
        if text is not None and text != "":
            el = ET.SubElement(root, tag, attrs)
            el.text = str(text)

    date = episode.date_added
    add("title", episode.title)
    # date first, so the default sort by name is chronological
    add("sorttitle", f"{date:%Y-%m-%d} {episode.title}")
    add("plot", episode.description)
    add("premiered", f"{date:%Y-%m-%d}")
    add("releasedate", f"{date:%Y-%m-%d}")
    add("year", date.year)
    add("runtime", _minutes(episode.length))
    add("studio", podcast_title)
    add("genre", "Podcast")
    add("tag", slug)
    add("uniqueid", episode.id, type="podme", default="true")
    ET.indent(root)
    return (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        + ET.tostring(root, encoding="unicode")
        + "\n"
    )


async def write_video_metadata(podme, config: Config, slug: str) -> list[int]:
    """Write <id>.nfo for every video that has none. Returns the episode ids."""
    podcast_dir = build_podcast_dir(config, slug)
    if not podcast_dir.is_dir():
        return []
    missing = sorted(
        int(f.stem)
        for f in podcast_dir.glob("*.mp4")
        if f.stem.isdigit() and not f.with_suffix(".nfo").exists()
    )
    if not missing:
        return []
    episodes = await podme.get_episodes_info(missing)
    podcast_info = await podme.get_podcast_info(slug)
    for e in episodes:
        write_text_atomic(
            podcast_dir / f"{e.id}.nfo", episode_nfo(e, podcast_info.title, slug)
        )
    log(
        f"[INFO] Wrote Jellyfin metadata for {len(episodes)} '{slug}' video"
        f"{'s' if len(episodes) != 1 else ''}"
    )
    return [e.id for e in episodes]


# --- Overcast ---


class _EpisodeCellParser(HTMLParser):
    """Collect (href, title) of the episode cells on an overcast.fm podcast page."""

    def __init__(self):
        super().__init__()
        self.cells: list[tuple[str, str]] = []
        self._href = None
        self._in_title = False
        self._title = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "a" and "extendedepisodecell" in classes:
            self._href, self._title = a.get("href"), ""
        elif tag == "div" and self._href and "title" in classes:
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "div" and self._in_title:
            self._in_title = False
        elif tag == "a" and self._href:
            self.cells.append((self._href, self._title.strip()))
            self._href = None

    def handle_data(self, data):
        if self._in_title:
            self._title += data


class OvercastClient:
    def __init__(self, auth: OvercastAuth, session: aiohttp.ClientSession):
        self.auth = auth
        self.session = session
        self.headers = {"User-Agent": USER_AGENT}
        if auth.cookie:
            self.headers["Cookie"] = auth.cookie
        self._podcasts_page: Optional[str] = None

    async def _get(self, path: str) -> str:
        async with self.session.get(OVERCAST_URL + path, headers=self.headers) as resp:
            if resp.status >= 400:
                raise SyncError(f"Overcast GET {path} gave HTTP {resp.status}")
            return await resp.text()

    async def login(self):
        if self.auth.cookie:
            return
        if not (self.auth.email and self.auth.password):
            raise SyncError("Overcast needs email + password or cookie")
        async with self.session.post(
            OVERCAST_URL + "/login",
            headers=self.headers,
            data={
                "then": "podcasts",
                "email": self.auth.email,
                "password": self.auth.password,
            },
        ) as resp:
            if resp.status >= 400:
                raise SyncError(f"Overcast login gave HTTP {resp.status}")

    async def export(self) -> ET.Element:
        text = await self._get("/account/export_opml/extended")
        if "<opml" not in text[:2000]:
            raise SyncError(
                "Overcast export is not OPML: not logged in (wrong password or expired cookie?)"
            )
        return ET.fromstring(text)

    async def podcast_page_path(self, overcast_feed_id: str) -> Optional[str]:
        if self._podcasts_page is None:
            self._podcasts_page = await self._get("/podcasts")
        m = re.search(rf'href="(/p{overcast_feed_id}-[^"]+)"', self._podcasts_page)
        return m.group(1) if m else None

    async def episode_cells(self, page_path: str) -> list[tuple[str, str]]:
        parser = _EpisodeCellParser()
        parser.feed(await self._get(page_path))
        return parser.cells

    async def episode_item(self, href: str) -> tuple[Optional[str], Optional[str]]:
        """(item id, enclosure URL) from an episode page."""
        html = await self._get(href)
        item = re.search(r'data-item-id="([^"]+)"', html)
        src = re.search(r'<source[^>]*\ssrc="([^"]+)"', html)
        return (item.group(1) if item else None), (src.group(1) if src else None)

    async def mark_played(self, item_id: str):
        async with self.session.post(
            f"{OVERCAST_URL}/podcasts/set_progress/{item_id}",
            headers=self.headers,
            data={"p": str(OVERCAST_FINISHED), "speed": "0", "v": "0"},
        ) as resp:
            if resp.status >= 400:
                raise SyncError(f"Overcast set_progress gave HTTP {resp.status}")


def episode_id_from_url(config: Config, slug: str, url: Optional[str]) -> Optional[int]:
    """The PodMe episode id in one of our enclosure URLs (<host>/<slug>/<id>?secret=...)."""
    if not url:
        return None
    url = url.replace("&amp;", "&")
    prefix = f"{config.host.rstrip('/')}/{slug}/"
    if not url.startswith(prefix):
        return None
    m = re.match(r"(\d+)(?:\.mp4)?(?:[?#]|$)", url[len(prefix) :])
    return int(m.group(1)) if m else None


def overcast_feed(
    config: Config, export: ET.Element, slug: str
) -> Optional[ET.Element]:
    """The subscribed feed outline for our audio feed of slug."""
    feed_url = f"{config.host.rstrip('/')}/{slug}"
    for outline in export.iter("outline"):
        if outline.get("type") != "rss":
            continue
        url = outline.get("xmlUrl") or ""
        if url == feed_url or url.startswith(feed_url + "?"):
            return outline
    return None


# --- Sync ---


def sync_state_path(config: Config, slug: str, alias: str) -> Path:
    return build_podcast_dir(config, slug) / f".watched-sync-{alias}.json"


def read_sync_state(config: Config, slug: str, alias: str) -> dict:
    try:
        data = json.loads(sync_state_path(config, slug, alias).read_text())
        return {
            "jellyfin_played": set(data.get("jellyfin_played") or []),
            "overcast_played": set(data.get("overcast_played") or []),
        }
    except (FileNotFoundError, ValueError):
        return {"jellyfin_played": set(), "overcast_played": set()}


def write_sync_state(config: Config, slug: str, alias: str, state: dict):
    write_text_atomic(
        sync_state_path(config, slug, alias),
        json.dumps({k: sorted(v) for k, v in state.items()}, indent=2),
    )


async def find_overcast_item(
    overcast: OvercastClient,
    config: Config,
    slug: str,
    feed: ET.Element,
    episode_id: int,
    title: Optional[str],
) -> Optional[str]:
    """
    Overcast's item id for an episode that is not in the export yet (Overcast only
    exports episodes the user has interacted with): find its cell on the podcast page
    by title and confirm on the episode page that the enclosure is ours.
    """
    if not title:
        return None
    page = await overcast.podcast_page_path(feed.get("overcastId"))
    if page is None:
        return None
    for href, cell_title in await overcast.episode_cells(page):
        if cell_title != title:
            continue
        item_id, enclosure = await overcast.episode_item(href)
        if item_id and episode_id_from_url(config, slug, enclosure) == episode_id:
            return item_id
    return None


async def sync_user_podcast(
    podme,
    config: Config,
    slug: str,
    user: User,
    export: ET.Element,
    overcast: OvercastClient,
    jellyfin: JellyfinClient,
    jellyfin_user_id: str,
):
    feed = overcast_feed(config, export, slug)
    if feed is None:
        log(f"[INFO] Watched sync {user.alias}/{slug}: not subscribed in Overcast")
        return

    overcast_items: dict[int, str] = {}  # episode id -> Overcast item id
    overcast_played: set[int] = set()
    for outline in feed.iter("outline"):
        if outline.get("type") != "podcast-episode":
            continue
        episode_id = episode_id_from_url(config, slug, outline.get("enclosureUrl"))
        if episode_id is None:
            continue
        overcast_items[episode_id] = outline.get("overcastId")
        if outline.get("played") == "1":
            overcast_played.add(episode_id)

    library = await jellyfin.library_id(jellyfin_slug_dir(config, slug))
    jellyfin_items: dict[int, str] = {}  # episode id -> Jellyfin item id
    jellyfin_played: set[int] = set()
    for item in await jellyfin.videos(jellyfin_user_id, library):
        episode_id = episode_id_from_jellyfin_path(config, slug, item.get("Path"))
        if episode_id is None:
            continue
        jellyfin_items[episode_id] = item["Id"]
        if (item.get("UserData") or {}).get("Played"):
            jellyfin_played.add(episode_id)

    state = read_sync_state(config, slug, user.alias)
    to_overcast = sorted((jellyfin_played - state["jellyfin_played"]) - overcast_played)
    to_jellyfin = sorted(
        ((overcast_played - state["overcast_played"]) - jellyfin_played)
        & jellyfin_items.keys()
    )

    titles = {}
    missing = [e for e in to_overcast if e not in overcast_items]
    if missing:
        titles = {e.id: e.title for e in await podme.get_episodes_info(missing)}

    marked_overcast = []
    for episode_id in to_overcast:
        item_id = overcast_items.get(episode_id) or await find_overcast_item(
            overcast, config, slug, feed, episode_id, titles.get(episode_id)
        )
        if item_id is None:
            log(
                f"[WARN] Watched sync {user.alias}/{slug}: episode {episode_id} not found in Overcast"
            )
            continue
        await overcast.mark_played(item_id)
        marked_overcast.append(episode_id)

    marked_jellyfin = []
    for episode_id in to_jellyfin:
        await jellyfin.mark_played(jellyfin_user_id, jellyfin_items[episode_id])
        marked_jellyfin.append(episode_id)

    # Remember only what has been handled, so the rest is tried again next run: an
    # episode played in Overcast before its video is in Jellyfin is passed on when the
    # video shows up, and one not found in Overcast is looked up again.
    not_found = set(to_overcast) - set(marked_overcast)
    state["jellyfin_played"] = (jellyfin_played - not_found) | set(marked_jellyfin)
    state["overcast_played"] = (overcast_played & jellyfin_items.keys()) | set(
        marked_overcast
    )
    write_sync_state(config, slug, user.alias, state)
    if marked_overcast or marked_jellyfin:
        log(
            f"[INFO] Watched sync {user.alias}/{slug}: {len(marked_overcast)} marked played"
            f" in Overcast {marked_overcast}, {len(marked_jellyfin)} marked played in"
            f" Jellyfin {marked_jellyfin}"
        )
    else:
        log(f"[INFO] Watched sync {user.alias}/{slug}: nothing to sync")


async def run_jellyfin_sync(podme, config: Config, slugs) -> dict[str, str]:
    """
    Jellyfin metadata for video podcasts, then watched sync for podcasts with
    watched_sync. Never raises: returns {"<who>/<what>": error} for /status.
    """
    if config.jellyfin is None:
        return {}
    slugs = [s for s in slugs if s in config.podcasts and config.podcasts[s].video]
    if not slugs:
        return {}
    errors: dict[str, str] = {}

    def fail(key: str, exc: Exception):
        msg = f"{type(exc).__name__}: {exc}"
        errors[key] = msg
        log(f"[WARN] {key} failed: {msg}")

    async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
        jellyfin = JellyfinClient(config.jellyfin, session)

        for slug in slugs:
            try:
                written = await write_video_metadata(podme, config, slug)
                if written and config.jellyfin.notify_new_videos:
                    await jellyfin.notify_updated(
                        [jellyfin_video_path(config, slug, i) for i in written]
                    )
            except Exception as e:
                fail(f"jellyfin/{slug}", e)

        sync_slugs = [s for s in slugs if config.podcasts[s].watched_sync]
        users = [u for u in config.users if u.jellyfin_user and u.overcast]
        for user in users if sync_slugs else []:
            # cookies of one Overcast account must not leak into another's session
            async with aiohttp.ClientSession(
                timeout=TIMEOUT, cookie_jar=aiohttp.CookieJar(unsafe=UNSAFE_COOKIES)
            ) as overcast_session:
                overcast = OvercastClient(user.overcast, overcast_session)
                try:
                    await overcast.login()
                    export = await overcast.export()
                    jellyfin_user_id = await jellyfin.user_id(user.jellyfin_user)
                except Exception as e:
                    fail(f"{user.alias}/watched-sync", e)
                    continue
                for slug in sync_slugs:
                    try:
                        await sync_user_podcast(
                            podme,
                            config,
                            slug,
                            user,
                            export,
                            overcast,
                            jellyfin,
                            jellyfin_user_id,
                        )
                    except Exception as e:
                        fail(f"{user.alias}/watched-sync/{slug}", e)
    return errors
