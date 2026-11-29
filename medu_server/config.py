import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


def flag(name, default):
    value = os.environ.get(name, default).strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{name} must be true or false")


@dataclass(frozen=True)
class Settings:
    jellyfin_url: str
    jellyfin_username: str = ""
    jellyfin_password: str = field(default="", repr=False)
    database_path: Path = Path("data/catalogue.sqlite3")
    catalogue_page_size: int = 200
    upstream_connect_timeout: float = 10
    audiomuse_url: str = ""
    audiomuse_token: str = field(default="", repr=False)
    audiomuse_server: str = ""
    music_path_map: dict[str, str] = field(default_factory=dict)
    sync_interval_hours: float = 0
    enable_smart_mix: bool = True
    ffmpeg_path: str = "ffmpeg"
    replace_audio_suggestions: bool = False
    acoustic_auto_analysis: bool = True
    exclusive_playback: bool = True

    def __post_init__(self):
        url = urlsplit(self.jellyfin_url)
        if url.scheme not in {"http", "https"} or not url.hostname:
            raise ValueError("JELLYFIN_URL must be an absolute HTTP(S) URL")
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("JELLYFIN_URL cannot contain credentials, a query or a fragment")
        if not 1 <= self.catalogue_page_size <= 1000:
            raise ValueError("CATALOGUE_PAGE_SIZE must be between 1 and 1000")
        if self.upstream_connect_timeout <= 0:
            raise ValueError("UPSTREAM_CONNECT_TIMEOUT must be positive")
        object.__setattr__(self, "jellyfin_url", self.jellyfin_url.rstrip("/"))
        if self.audiomuse_url:
            provider = urlsplit(self.audiomuse_url)
            if provider.scheme not in {"http", "https"} or not provider.hostname:
                raise ValueError("AUDIOMUSE_URL must be an absolute HTTP(S) URL")
            if provider.username or provider.password or provider.query or provider.fragment:
                raise ValueError("AUDIOMUSE_URL cannot include credentials, query or fragment")
            object.__setattr__(self, "audiomuse_url", self.audiomuse_url.rstrip("/"))
        if self.sync_interval_hours < 0:
            raise ValueError("SYNC_INTERVAL_HOURS cannot be negative")
        if not isinstance(self.music_path_map, dict):
            raise ValueError("MUSIC_PATH_MAP must be a JSON object")
        for source, target in self.music_path_map.items():
            if not isinstance(source, str) or not isinstance(target, str):
                raise ValueError("MUSIC_PATH_MAP must map paths to paths")
            if not Path(source).is_absolute() or not Path(target).is_absolute():
                raise ValueError("MUSIC_PATH_MAP paths must be absolute")

    @property
    def indexing_configured(self):
        return bool(self.jellyfin_username and self.jellyfin_password)

    @classmethod
    def from_env(cls):
        load_dotenv()
        return cls(
            jellyfin_url=os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096"),
            jellyfin_username=os.environ.get("JELLYFIN_USERNAME", ""),
            jellyfin_password=os.environ.get("JELLYFIN_PASSWORD", ""),
            database_path=Path(os.environ.get("DATABASE_PATH", "data/catalogue.sqlite3")),
            catalogue_page_size=int(os.environ.get("CATALOGUE_PAGE_SIZE", "200")),
            upstream_connect_timeout=float(os.environ.get("UPSTREAM_CONNECT_TIMEOUT", "10")),
            audiomuse_url=os.environ.get("AUDIOMUSE_URL", ""),
            audiomuse_token=os.environ.get("AUDIOMUSE_TOKEN", ""),
            audiomuse_server=os.environ.get("AUDIOMUSE_SERVER", ""),
            music_path_map=json.loads(os.environ.get("MUSIC_PATH_MAP", "{}")),
            sync_interval_hours=float(os.environ.get("SYNC_INTERVAL_HOURS", "0")),
            enable_smart_mix=flag("ENABLE_SMART_MIX", "true"),
            ffmpeg_path=os.environ.get("FFMPEG_PATH", "ffmpeg"),
            replace_audio_suggestions=flag("REPLACE_AUDIO_SUGGESTIONS", "false"),
            acoustic_auto_analysis=flag("ACOUSTIC_AUTO_ANALYSIS", "true"),
            exclusive_playback=flag("EXCLUSIVE_PLAYBACK", "true"),
        )
