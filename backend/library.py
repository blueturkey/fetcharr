"""Import an existing local library into the dedupe history.

Walks each profile's local_path and records a history entry (by media-key) for
every media file already present, so content you already have is recognised as
"owned" regardless of filename, season-folder padding, or format differences —
and is never auto-synced again.
"""
from __future__ import annotations

import os
from typing import Dict

from . import media
from .config import Config
from .state import State


def import_profile(cfg: Config, state: State, profile) -> int:
    kind = profile.kind_resolved()
    root = profile.local_path
    min_bytes = cfg.transfer.segment_min_mb * 1024 * 1024
    added = 0
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            full = os.path.join(dirpath, fn)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if not media.is_media_file(fn, size, min_bytes):
                continue
            rel = os.path.relpath(full, root)
            top = rel.split(os.sep, 1)[0]
            key = media.compute_key(kind, top, rel)
            if not key:
                continue
            res, src, rank = media.parse_quality(fn)
            state.add_history(key, profile.name, rel, res, src, rank, size, full)
            added += 1
    return added


def import_all(cfg: Config, state: State) -> Dict[str, int]:
    result: Dict[str, int] = {}
    for p in cfg.profiles:
        try:
            result[p.name] = import_profile(cfg, state, p)
        except Exception as e:  # keep going across profiles
            print(f"[library] {p.name}: {e}", flush=True)
            result[p.name] = -1
    return result
