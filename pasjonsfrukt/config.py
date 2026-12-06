from dataclasses import dataclass, field
from io import TextIOWrapper
from typing import Optional

from dataclass_wizard import YAMLWizard


@dataclass
class Auth:
    email: str
    password: str


@dataclass
class Podcast:
    feed_name: str = "feed"
    most_recent_episodes_limit: Optional[int] = None
    # Also download the video of video-podcast episodes and serve a separate video feed
    video: bool = False
    # Pick the best video variant at or below this height (e.g. 720); None = best available
    video_max_height: Optional[int] = 1080
    # Only download video for the N most recent episodes (video files are large); None = all
    video_episodes_limit: Optional[int] = None


@dataclass
class ApiConfig:
    language: Optional[str] = None  # "NO", "SE", "FI"
    region: Optional[str] = None  # "NO", "SE", "FI"
    request_timeout: float = 30.0
    disable_credentials_storage: bool = False
    max_concurrent_downloads: int = 3
    health_max_harvest_age: int = (
        36000  # /status reports 503 if the last harvest is older than this (10h: covers the 20:00-05:00 cron gap)
    )


@dataclass
class User:
    alias: str
    secret: str


@dataclass
class Config(YAMLWizard):
    host: str
    auth: Auth
    podcasts: dict[
        str, Optional[Podcast]
    ]  # Podcast is not actually optional, see __post_init__
    yield_dir: str = "yield"
    secret: Optional[str] = None
    disable_index: bool = False
    users: list[User] = field(default_factory=list)
    api: ApiConfig = field(default_factory=ApiConfig)

    def __post_init__(self):
        # All Podcast properties are currently optional, but default values need to be initialized
        # This allows the YAML config to specify a podcast without an otherwise required empty object ("{}")
        self.podcasts = {
            k: (v if v is not None else Podcast()) for k, v in self.podcasts.items()
        }


def config_from_stream(stream: TextIOWrapper) -> Config:
    return Config.from_yaml(stream)
