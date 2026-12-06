"""Tell Plex to scan just the folder a download landed in.

Plex reads the library over the network, where it can't see new files by itself
(no inotify), so after downloads finish we ask for a *partial* scan of each
item's folder (GET /library/sections/{id}/refresh?path=...): seconds, not a
full library scan. Folders are batched: a scan is sent once nothing has landed
in that folder for SETTLE seconds, so a season of episodes costs one scan.

Path mapping: a Plex library location whose last folder name matches the
profile's local folder name (/data/Movies <-> .../Movies) is used automatically;
`plex.paths` in config.yml overrides it when the names differ.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

from .config import Config

SETTLE = 60  # seconds of quiet in a folder before asking Plex to scan it


class Plex:
    def __init__(self, cfg: Config):
        self.url = (cfg.plex.url or "").rstrip("/")
        self.token = os.environ.get("PLEX_TOKEN", "").strip()
        self.overrides = {k.rstrip("/"): v.rstrip("/") for k, v in (cfg.plex.paths or {}).items()}
        self._pending: Dict[str, float] = {}   # local folder -> last time something landed
        self._lock = threading.Lock()
        self._sections: Optional[List[Tuple[str, str]]] = None  # [(section key, location)]
        self.last: str = ""                     # last result, for the UI/logs

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.token)

    def _get(self, endpoint: str, **params) -> bytes:
        q = urllib.parse.urlencode(params)
        req = urllib.request.Request(f"{self.url}{endpoint}" + (f"?{q}" if q else ""),
                                     headers={"X-Plex-Token": self.token,
                                              "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read()

    def sections(self, refresh: bool = False) -> List[Tuple[str, str]]:
        if self._sections is None or refresh:
            data = json.loads(self._get("/library/sections"))
            self._sections = [(d["key"], loc["path"].rstrip("/"))
                              for d in data["MediaContainer"].get("Directory", [])
                              for loc in d.get("Location", [])]
        return self._sections

    def map_path(self, local_root: str, local_dir: str) -> Optional[Tuple[str, str]]:
        """(section key, Plex-side folder) for a folder under a profile's local root."""
        root = local_root.rstrip("/")
        rel = os.path.relpath(local_dir, root)
        rel = "" if rel == "." else rel
        plex_root = self.overrides.get(root)
        for key, loc in self.sections():
            if (plex_root and loc == plex_root) or \
               (not plex_root and os.path.basename(loc).lower() == os.path.basename(root).lower()):
                return key, f"{loc}/{rel}" if rel else loc
        return None

    def touch(self, local_root: str, local_dir: str) -> None:
        if self.enabled:
            with self._lock:
                self._pending[(local_root, local_dir)] = time.time()

    def run(self, stop: threading.Event) -> None:
        """Background loop: send one partial scan per folder once it's gone quiet."""
        while not stop.wait(10):
            now = time.time()
            with self._lock:
                due = [k for k, t in self._pending.items() if now - t >= SETTLE]
                for k in due:
                    del self._pending[k]
            for local_root, local_dir in due:
                self.scan(local_root, local_dir)

    def scan(self, local_root: str, local_dir: str) -> str:
        try:
            hit = self.map_path(local_root, local_dir)
            if not hit:
                self.last = f"no Plex library for {local_root}"
            else:
                key, plex_dir = hit
                self._get(f"/library/sections/{key}/refresh", path=plex_dir)
                self.last = f"scanned {plex_dir}"
        except Exception as e:  # never let Plex trouble affect downloads
            self._sections = None  # re-read libraries next time
            self.last = f"error: {e}"
        print(f"[plex] {self.last}", flush=True)
        return self.last
