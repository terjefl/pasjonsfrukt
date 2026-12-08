"""Jellyfin metadata and Jellyfin <-> Overcast watched sync, against fake servers."""

import asyncio
import pathlib
from datetime import datetime, time, timezone
from types import SimpleNamespace as NS

import pytest
from aiohttp import web
from fastapi.testclient import TestClient

from pasjonsfrukt import api as api_module
from pasjonsfrukt import watched_sync as ws
from pasjonsfrukt.api import api, api_config
from pasjonsfrukt.config import (
    Auth,
    Config,
    JellyfinConfig,
    OvercastAuth,
    Podcast,
    User,
)
from pasjonsfrukt.main import write_harvest_status

HOST = "https://pf.example"
MEDIA = "/Media01/Podcast/PodMe"
API_KEY = "jf-key"


class FakeServices:
    """overcast.fm and Jellyfin, with the state the tests inspect."""

    def __init__(self):
        # Overcast
        self.password = "pw"
        # episode id -> (item id, title, played), in podcast page order
        self.page_episodes = {}
        self.page_loads = 0
        self.overcast_marked = []
        # Jellyfin
        self.jf_items = {}  # episode id -> played
        self.jf_marked = []
        self.jf_notified = []

    def app(self):
        app = web.Application()
        r = app.router
        r.add_post("/login", self.login)
        r.add_get("/podcasts", self.podcasts)
        r.add_get("/p5783612-oe83Cq", self.podcast_page)
        r.add_get("/p111-other", self.other_podcast_page)
        r.add_get("/+{code}", self.episode_page)
        r.add_post("/podcasts/set_progress/{item}", self.set_progress)
        r.add_get("/Users", self.jf_users)
        r.add_get("/Library/VirtualFolders", self.jf_folders)
        r.add_get("/Items", self.jf_list)
        r.add_post("/UserPlayedItems/{item}", self.jf_played)
        r.add_post("/Library/Media/Updated", self.jf_updated)
        return app

    # --- Overcast ---

    def logged_in(self, request):
        return request.cookies.get("o") == "session"

    async def login(self, request):
        form = await request.post()
        resp = web.Response(text="<html>podcasts</html>")
        if (
            form.get("email") == "t@example.com"
            and form.get("password") == self.password
        ):
            resp.set_cookie("o", "session")
        return resp

    async def podcasts(self, request):
        if not self.logged_in(request):
            return web.Response(text='<html><form action="/login"></form></html>')
        cell = (
            '<a class="feedcell" href="{}"><img class="art" src="x.jpg">'
            '<div class="cellcontent"><div class="titlestack">'
            '<div class="title">{}</div></div></div></a>'
        )
        return web.Response(
            text='<a href="/account">Account</a>'
            # another podcast with the same title, listed first: the feed decides
            + cell.format("/p111-other", "Papaya")
            + cell.format("/p5783612-oe83Cq", "Papaya")
            + cell.format("/itunes1/psst", "Psst")
        )

    async def other_podcast_page(self, request):
        return web.Response(text='<a href="https://other.example/papaya">RSS</a>')

    async def podcast_page(self, request):
        assert self.logged_in(request)
        self.page_loads += 1
        cells = "".join(
            f'<a class="extendedepisodecell usernewepisode" href="/+c{e}">'
            f'<div class="titlestack"><div class="title singleline">{title}</div>'
            f'<div class="caption2 singleline">Dec 3 &bull; '
            f'{"played" if played else "73 min"}</div></div></a>'
            for e, (_, title, played) in self.page_episodes.items()
        )
        return web.Response(
            text=f'<html><a href="{HOST}/papaya?secret=s1&amp;x=1">RSS</a>{cells}</html>'
        )

    async def episode_page(self, request):
        e = int(request.match_info["code"].removeprefix("c"))
        item = self.page_episodes[e][0]
        return web.Response(
            text=f'<audio id="audioplayer" data-item-id="{item}">'
            f'<source src="{HOST}/papaya/{e}?secret=s1" type="audio/mpeg"></audio>'
        )

    async def set_progress(self, request):
        assert self.logged_in(request)
        form = await request.post()
        assert form["p"] == "2147483647"
        self.overcast_marked.append(request.match_info["item"])
        return web.Response(text="123")

    # --- Jellyfin ---

    def check_key(self, request):
        assert request.headers["Authorization"] == f'MediaBrowser Token="{API_KEY}"'

    async def jf_users(self, request):
        self.check_key(request)
        return web.json_response([{"Name": "Terje", "Id": "u1"}])

    async def jf_folders(self, request):
        self.check_key(request)
        return web.json_response(
            [
                {"Name": "Filmer", "Locations": ["/Media02/Film"], "ItemId": "lib0"},
                {
                    "Name": "Papaya",
                    "Locations": [f"{MEDIA}/papaya/video"],
                    "ItemId": "lib1",
                },
            ]
        )

    async def jf_list(self, request):
        self.check_key(request)
        assert request.query["userId"] == "u1" and request.query["ParentId"] == "lib1"
        items = [
            {
                "Id": f"jf{e}",
                "Path": f"{MEDIA}/papaya/video/{e}.mp4",
                "UserData": {"Played": p},
            }
            for e, p in self.jf_items.items()
        ] + [
            {
                "Id": "x",
                "Path": f"{MEDIA}/papaya/video/14.nfo",
                "UserData": {"Played": True},
            }
        ]
        return web.json_response({"Items": items})

    async def jf_played(self, request):
        self.check_key(request)
        assert request.query["userId"] == "u1"
        self.jf_marked.append(request.match_info["item"])
        return web.json_response({"Played": True})

    async def jf_updated(self, request):
        self.check_key(request)
        self.jf_notified.extend(u["Path"] for u in (await request.json())["Updates"])
        return web.Response(status=204)


class FakePodMe:
    def __init__(self):
        self.auth_client = NS(async_get_access_token=self.token)

    async def token(self):
        return "token"

    async def get_episodes_info(self, ids):
        return [
            NS(
                id=i,
                title=f"Ep {i} ",  # PodMe titles often end in a space
                description=f"Om episode {i} & <mer>",
                date_added=datetime(2026, 12, i, 6, tzinfo=timezone.utc),
                length=time(1, 2, 40),
            )
            for i in ids
        ]

    async def get_podcast_info(self, slug):
        return NS(title="Papaya")


async def run_with_fake(fake, coro_fn):
    runner = web.AppRunner(fake.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    old = ws.OVERCAST_URL, ws.UNSAFE_COOKIES
    # the fake runs on an IP address, where aiohttp drops cookies unless told otherwise
    ws.OVERCAST_URL, ws.UNSAFE_COOKIES = base, True
    try:
        return await coro_fn(base)
    finally:
        ws.OVERCAST_URL, ws.UNSAFE_COOKIES = old
        await runner.cleanup()


def make_config(tmp_path, base, password="pw"):
    return Config(
        host=HOST,
        auth=Auth(email="x", password="y"),
        podcasts={"papaya": Podcast(video=True, watched_sync=True), "lyd": Podcast()},
        yield_dir=str(tmp_path / "yield"),
        users=[
            User(
                alias="terje",
                secret="s1",
                jellyfin_user="terje",
                overcast=OvercastAuth(email="t@example.com", password=password),
            ),
            User(alias="anders", secret="s2"),  # no sync configured
        ],
        jellyfin=JellyfinConfig(url=base, api_key=API_KEY, media_path=MEDIA),
    )


@pytest.fixture
def fake():
    f = FakeServices()
    # 1: played in Overcast, unplayed in Jellyfin -> Jellyfin
    # 2: played in Jellyfin, unplayed in Overcast  -> Overcast
    # 3: the same, and 33 has the same title and comes first: the enclosure decides
    # 4: unplayed on both sides                    -> nothing
    # 5: played in Overcast, no video              -> nothing
    f.page_episodes = {
        1: ("i1", "Ep 1", True),
        2: ("i2", "Ep 2", False),
        33: ("i33", "Ep 3", False),
        3: ("i3", "Ep 3", False),
        4: ("i4", "Ep 4", False),
        5: ("i5", "Ep 5", True),
    }
    f.jf_items = {1: False, 2: True, 3: True, 4: False}
    return f


def setup_files(config):
    p = pathlib.Path(config.yield_dir) / "papaya"
    p.mkdir(parents=True)
    for e in (1, 2, 3, 4, 5):
        (p / f"{e}.mp3").write_bytes(b"a")
    v = p / "video"
    v.mkdir()
    for e in (1, 2, 3, 4):
        (v / f"{e}.mp4").write_bytes(b"v")
    return v


def test_sync_both_ways_metadata_and_no_ping_pong(tmp_path, fake):
    async def scenario(base):
        config = make_config(tmp_path, base)
        d = setup_files(config)

        errors = await ws.run_jellyfin_sync(FakePodMe(), config, ["papaya", "lyd"])
        assert errors == {}
        assert sorted(fake.overcast_marked) == ["i2", "i3"]
        assert fake.jf_marked == ["jf1"]
        # metadata for every video, and Jellyfin told about them
        assert sorted(f.name for f in d.glob("*.nfo")) == [
            f"{e}.nfo" for e in (1, 2, 3, 4)
        ]
        nfo = (d / "3.nfo").read_text()
        assert (
            "<title>Ep 3</title>" in nfo
            and "<sorttitle>2026-12-03 Ep 3</sorttitle>" in nfo
        )
        assert "&amp; &lt;mer&gt;" in nfo and "<runtime>63</runtime>" in nfo
        assert sorted(fake.jf_notified) == [
            f"{MEDIA}/papaya/video/{e}.mp4" for e in (1, 2, 3, 4)
        ]

        # the two services now agree; a second run changes nothing
        fake.page_episodes[2] = ("i2", "Ep 2", True)
        fake.page_episodes[3] = ("i3", "Ep 3", True)
        fake.jf_items[1] = True
        fake.overcast_marked.clear(), fake.jf_marked.clear(), fake.jf_notified.clear()
        assert await ws.run_jellyfin_sync(FakePodMe(), config, ["papaya"]) == {}
        assert (
            fake.overcast_marked == []
            and fake.jf_marked == []
            and fake.jf_notified == []
        )

        # marked unplayed again in Overcast (to listen again): Jellyfin must not undo it
        fake.page_episodes[2] = ("i2", "Ep 2", False)
        assert await ws.run_jellyfin_sync(FakePodMe(), config, ["papaya"]) == {}
        assert fake.overcast_marked == []

        # newly watched in Jellyfin -> Overcast
        fake.jf_items[4] = True
        assert await ws.run_jellyfin_sync(FakePodMe(), config, ["papaya"]) == {}
        assert fake.overcast_marked == ["i4"]

        # one podcast page load per run; item ids are looked up once and remembered
        assert fake.page_loads == 4
        state = ws.read_sync_state(config, "papaya", "terje")
        assert state["overcast_page"] == "/p5783612-oe83Cq"
        assert state["overcast_items"] == {
            e: [f"/+c{e}", f"i{e}"] for e in (1, 2, 3, 4)
        }

    asyncio.run(run_with_fake(fake, scenario))


def test_late_video_and_not_found_episodes_are_retried(tmp_path, fake):
    async def scenario(base):
        config = make_config(tmp_path, base)
        setup_files(config)
        # 1 is played in Overcast but its video is not in Jellyfin yet;
        # 4 is watched in Jellyfin but not on the Overcast podcast page yet
        fake.jf_items = {2: False, 4: True}
        fake.page_episodes = {1: ("i1", "Ep 1", True)}
        assert await ws.run_jellyfin_sync(FakePodMe(), config, ["papaya"]) == {}
        assert fake.jf_marked == [] and fake.overcast_marked == []

        # Jellyfin has scanned video 1, and Overcast lists episode 4
        fake.jf_items[1] = False
        fake.page_episodes = {1: ("i1", "Ep 1", True), 4: ("i4", "Ep 4", False)}
        assert await ws.run_jellyfin_sync(FakePodMe(), config, ["papaya"]) == {}
        assert fake.jf_marked == ["jf1"] and fake.overcast_marked == ["i4"]

    asyncio.run(run_with_fake(fake, scenario))


def test_overcast_login_failure_is_reported_not_raised(tmp_path, fake):
    async def scenario(base):
        config = make_config(tmp_path, base, password="wrong")
        setup_files(config)
        errors = await ws.run_jellyfin_sync(FakePodMe(), config, ["papaya"])
        assert list(errors) == ["terje/watched-sync"]
        assert "not logged in" in errors["terje/watched-sync"]
        assert fake.overcast_marked == [] and fake.jf_marked == []
        # metadata is still written
        assert len(fake.jf_notified) == 4
        return config

    config = asyncio.run(run_with_fake(fake, scenario))

    # /status: a warning after one failed run, a problem after two in a row
    started = datetime.now(timezone.utc)
    api.dependency_overrides[api_config] = lambda: config
    try:
        for expected in ("warnings", "problems"):
            write_harvest_status(
                config, started, [], sync_errors={"terje/watched-sync": "SyncError: x"}
            )
            api_module._status_cache = None
            body = TestClient(api).get("/status").json()
            assert any("terje/watched-sync" in m for m in body[expected]), body
    finally:
        api.dependency_overrides.clear()
        api_module._status_cache = None


def test_no_jellyfin_section_does_nothing(tmp_path):
    config = make_config(tmp_path, "http://unused")
    config.jellyfin = None
    assert asyncio.run(ws.run_jellyfin_sync(FakePodMe(), config, ["papaya"])) == {}


def test_episode_id_from_url():
    config = make_config(pathlib.Path("/tmp"), "http://x")
    assert (
        ws.episode_id_from_url(config, "papaya", f"{HOST}/papaya/14404332?secret=a")
        == 14404332
    )
    assert (
        ws.episode_id_from_url(config, "papaya", f"{HOST}/papaya/14404332.mp4?secret=a")
        == 14404332
    )
    assert (
        ws.episode_id_from_url(config, "papaya", f"{HOST}/papayax/1?secret=a") is None
    )
    assert ws.episode_id_from_url(config, "papaya", "https://other/papaya/1") is None


def test_get_episodes_info_refreshes_an_expired_token_once():
    """podme_api fetches every episode at once; with an expired token each request
    would refresh it at the same time. The token must be refreshed once, first."""
    from pasjonsfrukt.main import get_episodes_info

    class Client:
        def __init__(self):
            self.expired, self.refreshes = True, 0
            self.auth_client = NS(async_get_access_token=self.token)

        async def token(self):
            if self.expired:
                self.refreshes += 1
                await asyncio.sleep(0.01)
                self.expired = False
            return "token"

        async def get_episodes_info(self, ids):
            await asyncio.gather(*(self.token() for _ in ids))
            return ids

    client = Client()
    assert asyncio.run(get_episodes_info(client, [1, 2, 3])) == [1, 2, 3]
    assert client.refreshes == 1
