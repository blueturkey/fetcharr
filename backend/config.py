"""Load host-specific configuration from config.yml + secrets from the environment.

Nothing host-specific is ever hardcoded in the app; it all lives in config.yml
(git-ignored) so the project is shareable. Secrets (HTTPS basic-auth creds) come
only from environment variables, never from the YAML file.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel

CONFIG_PATH = os.environ.get("FETCHARR_CONFIG", "/config/config.yml")


class HttpsConfig(BaseModel):
    enabled: bool = False
    base_url: str = ""
    strip_prefix: str = ""
    auth: Literal["none", "basic"] = "none"
    # Populated from the environment at load time, never from YAML.
    user: Optional[str] = None
    password: Optional[str] = None


class SeedboxConfig(BaseModel):
    host: str
    ssh_port: int = 22
    username: str
    ssh_key: str
    https: HttpsConfig = HttpsConfig()


class TransferConfig(BaseModel):
    data_channel: Literal["auto", "https", "sftp"] = "auto"
    segments_per_file: int = 6
    parallel_files: int = 4
    max_connections: int = 16
    segment_min_mb: int = 50


class ScannerConfig(BaseModel):
    interval_seconds: int = 300
    stable_seconds: int = 120


class Profile(BaseModel):
    name: str
    remote_path: str
    # More seedbox folders merged into this profile (same local_path). A trailing
    # "/*" drops one grouping level: tmp/* lists tmp/<any>/<Movie>/ as <Movie>/.
    extra_paths: List[str] = []
    local_path: str
    # Auto-sync is driven by the UI (★ pins and patterns); an old `auto_sync:`
    # key in config.yml was never used and is ignored.
    kind: str = "auto"  # auto | movie | tv | generic (auto = infer from name)

    def kind_resolved(self) -> str:
        if self.kind != "auto":
            return self.kind
        n = self.name.lower()
        if any(w in n for w in ("tv", "show", "series", "episode")):
            return "tv"
        if any(w in n for w in ("movie", "film", "cinema")):
            return "movie"
        return "generic"


class PlexConfig(BaseModel):
    url: str = ""                 # e.g. https://plex.example.com ; token: PLEX_TOKEN in .env
    paths: Dict[str, str] = {}    # local root -> Plex path, only if folder names differ


class AppConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    state_db: str = "/config/fetcharr.db"
    write_uid: int = 1000
    write_gid: int = 1000


class Config(BaseModel):
    seedbox: SeedboxConfig
    transfer: TransferConfig = TransferConfig()
    scanner: ScannerConfig = ScannerConfig()
    profiles: List[Profile] = []
    plex: PlexConfig = PlexConfig()
    app: AppConfig = AppConfig()


def load_config(path: str = CONFIG_PATH) -> Config:
    data = yaml.safe_load(Path(path).read_text())
    cfg = Config(**data)
    # Inject secrets from the environment (kept out of the YAML on purpose).
    if cfg.seedbox.https.auth == "basic":
        cfg.seedbox.https.user = os.environ.get("HTTPS_USER") or cfg.seedbox.https.user
        cfg.seedbox.https.password = os.environ.get("HTTPS_PASS") or cfg.seedbox.https.password
    return cfg
