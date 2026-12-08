"""
Jellyfin metadata and watched/played sync between Jellyfin (video) and Overcast (audio).

Video episodes live in yield_dir next to the audio, and Jellyfin reads that folder as a
library (type "movies", one library per podcast). For every video, pasjonsfrukt writes
<id>.nfo with title, description and date so Jellyfin needs no internet lookups, and
tells Jellyfin about new files.

With watched_sync on a podcast, each harvest compares, per user:

- Jellyfin: the user's played videos (an official API, with an API key).
- Overcast: the played status shown on the podcast's page on overcast.fm. Overcast has
  no public API; this uses the same pages and requests as its website.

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
    build_podcast_video_dir,
    build_podcast_video_file_path,
    get_episodes_info,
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
    """The podcast's video folder (see build_podcast_video_dir) as Jellyfin sees it."""
    return f"{config.jellyfin.media_path.rstrip('/')}/{slug}/video"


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


def clean_title(title: Optional[str]) -> str:
    """Titles with runs of whitespace collapsed, as Overcast shows them
    (PodMe titles often end in a space)."""
    return " ".join((title or "").split())


def episode_nfo(episode, podcast_title: str, slug: str) -> str:
    """Jellyfin "movie" NFO for one video episode (read as <id>.nfo next to <id>.mp4)."""
    root = ET.Element("movie")

    def add(tag, text, **attrs):
        if text is not None and text != "":
            el = ET.SubElement(root, tag, attrs)
            el.text = str(text)

    date = episode.date_added
    add("title", clean_title(episode.title))
    # date first, so the default sort by name is chronological
    add("sorttitle", f"{date:%Y-%m-%d} {clean_title(episode.title)}")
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
    video_dir = build_podcast_video_dir(config, slug)
    if not video_dir.is_dir():
        return []
    missing = sorted(
        int(f.stem)
        for f in video_dir.glob("*.mp4")
        if f.stem.isdigit() and not f.with_suffix(".nfo").exists()
    )
    if not missing:
        return []
    episodes = await get_episodes_info(podme, missing)
    podcast_info = await podme.get_podcast_info(slug)
    for e in episodes:
        write_text_atomic(
            video_dir / f"{e.id}.nfo", episode_nfo(e, podcast_info.title, slug)
        )
    log(
        f"[INFO] Wrote Jellyfin metadata for {len(episodes)} '{slug}' video"
        f"{'s' if len(episodes) != 1 else ''}"
    )
    return [e.id for e in episodes]


# --- Overcast ---


class _LinkParser(HTMLParser):
    """Collect (href, text, classes) of <a> elements, and the text of child elements
    with given classes (title, caption2) inside them."""

    def __init__(self, fields=("title", "caption2")):
        super().__init__()
        self.fields = fields
        self.links: list[dict] = []
        self._link = None
        self._field = None
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "a":
            self._link = {"href": a.get("href") or "", "classes": classes, "text": ""}
            self._link.update({f: "" for f in self.fields})
        elif self._link is not None:
            if self._field is not None:
                self._depth += 1
            else:
                for f in self.fields:
                    if f in classes:
                        self._field, self._depth = f, 0

    def handle_endtag(self, tag):
        if tag == "a" and self._link is not None:
            for k in ("text", *self.fields):
                self._link[k] = " ".join(self._link[k].split())
            self.links.append(self._link)
            self._link, self._field = None, None
        elif self._field is not None:
            if self._depth == 0:
                self._field = None
            else:
                self._depth -= 1

    def handle_data(self, data):
        if self._link is not None:
            self._link["text"] += data
            if self._field is not None:
                self._link[self._field] += data


def parse_links(html: str) -> list[dict]:
    parser = _LinkParser()
    parser.feed(html)
    return parser.links


class OvercastClient:
    """
    overcast.fm through the same pages and requests as its website. The extended OPML
    export is deliberately not used: it is rate limited (HTTP 429 after a few
    downloads), while the podcast page shows the played status of every episode.
    """

    def __init__(self, auth: OvercastAuth, session: aiohttp.ClientSession):
        self.auth = auth
        self.session = session
        self.headers = {"User-Agent": USER_AGENT}
        if auth.cookie:
            self.headers["Cookie"] = auth.cookie
        self._pages: dict[str, str] = {}  # one client per run: read each page once

    async def _get(self, path: str) -> str:
        if path not in self._pages:
            async with self.session.get(
                OVERCAST_URL + path, headers=self.headers
            ) as resp:
                if resp.status >= 400:
                    raise SyncError(f"Overcast GET {path} gave HTTP {resp.status}")
                self._pages[path] = await resp.text()
        return self._pages[path]

    async def login(self):
        """Log in (unless a cookie is given) and check that the session works."""
        if not self.auth.cookie:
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
        if 'href="/account"' not in await self._get("/podcasts"):
            raise SyncError(
                "Overcast: not logged in (wrong email/password or expired cookie?)"
            )

    async def find_podcast_page(
        self, podcast_title: str, feed_url: str
    ) -> Optional[str]:
        """The path of the podcast page whose feed is ours (feed_url, any query)."""
        candidates = [
            link["href"]
            for link in parse_links(await self._get("/podcasts"))
            if "feedcell" in link["classes"]
            and link["title"] == clean_title(podcast_title)
        ]
        for path in candidates:
            for link in parse_links(await self._get(path)):
                href = link["href"].replace("&amp;", "&")
                if href == feed_url or href.startswith(feed_url + "?"):
                    return path
        return None

    async def episode_cells(self, page_path: str) -> list[dict]:
        """Episodes on a podcast page: href, title and played."""
        return [
            {
                "href": link["href"],
                "title": link["title"],
                "played": link["caption2"].endswith("played"),
            }
            for link in parse_links(await self._get(page_path))
            if "extendedepisodecell" in link["classes"]
        ]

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


# --- Sync ---


def sync_state_path(config: Config, slug: str, alias: str) -> Path:
    return build_podcast_dir(config, slug) / f".watched-sync-{alias}.json"


def read_sync_state(config: Config, slug: str, alias: str) -> dict:
    try:
        data = json.loads(sync_state_path(config, slug, alias).read_text())
    except (FileNotFoundError, ValueError):
        data = {}
    return {
        "jellyfin_played": set(data.get("jellyfin_played") or []),
        "overcast_played": set(data.get("overcast_played") or []),
        "overcast_page": data.get("overcast_page"),
        # episode id -> [href on overcast.fm, Overcast item id], looked up once
        "overcast_items": {
            int(k): v for k, v in (data.get("overcast_items") or {}).items()
        },
    }


def write_sync_state(config: Config, slug: str, alias: str, state: dict):
    data = {
        "jellyfin_played": sorted(state["jellyfin_played"]),
        "overcast_played": sorted(state["overcast_played"]),
        "overcast_page": state["overcast_page"],
        "overcast_items": {
            str(k): v for k, v in sorted(state["overcast_items"].items())
        },
    }
    write_text_atomic(sync_state_path(config, slug, alias), json.dumps(data, indent=2))


async def resolve_overcast_items(
    podme,
    overcast: OvercastClient,
    config: Config,
    slug: str,
    cells: list[dict],
    episode_ids,
    known: dict,
):
    """
    Find the Overcast cell and item id of each episode not in `known`: candidates by
    title, confirmed on the episode page by our enclosure URL (titles can repeat).
    Adds what it finds to `known`.
    """
    missing = [e for e in episode_ids if e not in known]
    if not missing:
        return
    titles = {
        e.id: clean_title(e.title) for e in await get_episodes_info(podme, missing)
    }
    for episode_id in missing:
        for cell in cells:
            if cell["title"] != titles.get(episode_id):
                continue
            item_id, enclosure = await overcast.episode_item(cell["href"])
            if item_id and episode_id_from_url(config, slug, enclosure) == episode_id:
                known[episode_id] = [cell["href"], item_id]
                break


async def sync_user_podcast(
    podme,
    config: Config,
    slug: str,
    user: User,
    overcast: OvercastClient,
    jellyfin: JellyfinClient,
    jellyfin_user_id: str,
):
    state = read_sync_state(config, slug, user.alias)
    tag = f"Watched sync {user.alias}/{slug}"

    library = await jellyfin.library_id(jellyfin_slug_dir(config, slug))
    if library is None:
        log(f"[WARN] {tag}: no Jellyfin library for {jellyfin_slug_dir(config, slug)}")
    jellyfin_items: dict[int, str] = {}  # episode id -> Jellyfin item id
    jellyfin_played: set[int] = set()
    for item in await jellyfin.videos(jellyfin_user_id, library):
        episode_id = episode_id_from_jellyfin_path(config, slug, item.get("Path"))
        if episode_id is None:
            continue
        jellyfin_items[episode_id] = item["Id"]
        if (item.get("UserData") or {}).get("Played"):
            jellyfin_played.add(episode_id)
    if not jellyfin_items:
        log(f"[INFO] {tag}: no videos in Jellyfin yet")
        return

    feed_url = f"{config.host.rstrip('/')}/{slug}"
    page = state["overcast_page"]
    if page is None:
        podcast_title = (await podme.get_podcast_info(slug)).title
        page = await overcast.find_podcast_page(podcast_title, feed_url)
        if page is None:
            log(f"[INFO] {tag}: not subscribed to {feed_url} in Overcast")
            return
        state["overcast_page"] = page
    cells = await overcast.episode_cells(page)
    played_hrefs = {c["href"] for c in cells if c["played"]}

    known = state["overcast_items"]
    await resolve_overcast_items(
        podme, overcast, config, slug, cells, jellyfin_items.keys(), known
    )
    overcast_played = {
        e for e in jellyfin_items if e in known and known[e][0] in played_hrefs
    }

    to_overcast = sorted((jellyfin_played - state["jellyfin_played"]) - overcast_played)
    to_jellyfin = sorted((overcast_played - state["overcast_played"]) - jellyfin_played)

    marked_overcast, not_found = [], []
    for episode_id in to_overcast:
        if episode_id not in known:
            not_found.append(episode_id)
            continue
        await overcast.mark_played(known[episode_id][1])
        marked_overcast.append(episode_id)
    if not_found:
        log(f"[WARN] {tag}: not found in Overcast yet: {not_found}")

    marked_jellyfin = []
    for episode_id in to_jellyfin:
        await jellyfin.mark_played(jellyfin_user_id, jellyfin_items[episode_id])
        marked_jellyfin.append(episode_id)

    # Remember only what has been handled, so the rest is tried again next run: an
    # episode not found in Overcast yet is looked up again, and one played in Overcast
    # before its video reached Jellyfin is passed on when the video shows up.
    state["jellyfin_played"] = (jellyfin_played - set(not_found)) | set(marked_jellyfin)
    state["overcast_played"] = overcast_played | set(marked_overcast)
    # forget items of videos that are gone, so the state does not grow forever
    state["overcast_items"] = {e: v for e, v in known.items() if e in jellyfin_items}
    write_sync_state(config, slug, user.alias, state)
    if marked_overcast or marked_jellyfin:
        log(
            f"[INFO] {tag}: {len(marked_overcast)} marked played in Overcast"
            f" {marked_overcast}, {len(marked_jellyfin)} marked played in Jellyfin"
            f" {marked_jellyfin}"
        )
    else:
        log(f"[INFO] {tag}: nothing to sync")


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
                            overcast,
                            jellyfin,
                            jellyfin_user_id,
                        )
                    except Exception as e:
                        fail(f"{user.alias}/watched-sync/{slug}", e)
    return errors
