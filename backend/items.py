"""Group tracked files into top-level items (movie folders, TV series, loose files)
and compute per-item status, auto-sync rule matches, and dedupe/upgrade flags."""
from __future__ import annotations

import fnmatch
import json
import os
from datetime import datetime
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import media
from .config import Config
from .state import State


def match_pattern(name: str, pattern: str) -> bool:
    name_l, pat = name.lower(), pattern.lower().strip()
    if not pat:
        return False
    if any(c in pat for c in "*?["):
        return fnmatch.fnmatch(name_l, pat)
    return pat in name_l  # bare word = substring (e.g. "star" -> Star Trek, Stargate)


def parse_pattern_list(text: str) -> List[str]:
    """Patterns pasted in bulk: one per line, or comma-separated on a single line
    (names can contain commas, e.g. "Love, Death & Robots", so put those one per line).
    A JSON list, or {"patterns": [...]}, as exported by other tools, works too."""
    text = (text or "").strip()
    raw: List[str] = []
    if text[:1] in "[{":
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                data = data.get("patterns", [])
            for x in data if isinstance(data, list) else []:
                if isinstance(x, dict):
                    x = x.get("pattern") or x.get("value") or x.get("name") or ""
                if isinstance(x, str):
                    raw.append(x)
        except ValueError:
            raw = []
    if not raw:
        raw = text.splitlines() if "\n" in text else text.split(",")
    out, seen = [], set()
    for x in raw:
        x = x.strip().strip("\"'").strip()
        if x and x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return out


def matches_any(name: str, patterns: List[str]) -> bool:
    return any(match_pattern(name, p) for p in patterns)


@dataclass
class Item:
    name: str
    is_dir: bool
    n_files: int = 0
    size: int = 0
    bytes_done: int = 0
    newest_mtime: int = 0
    local: int = 0
    active: int = 0          # queued + downloading + paused
    paused: int = 0
    failed: int = 0
    new_files: int = 0       # not local, not already owned (in library/history)
    owned_files: int = 0     # not local, but already in library (history key match)
    upgrade: Optional[str] = None
    pinned: bool = False
    matched: bool = False
    main_name: str = ""      # largest media file on the seedbox (the candidate)
    main_size: int = 0
    main_mtime: int = 0
    new_items: list = field(default_factory=list)  # {name, date} for each new file that would download
    upgrade_old: Optional[dict] = None   # existing copy being replaced: {name, size, date}
    upgrade_new: Optional[dict] = None   # the better copy: {name, size, date}
    file_ids: List[int] = field(default_factory=list)
    eligible_ids: List[int] = field(default_factory=list)  # new files (auto-sync queues these)
    redownload_ids: List[int] = field(default_factory=list)  # downloaded before, since deleted
    manual_ids: List[int] = field(default_factory=list)    # all not-local files (manual queues these)

    @property
    def have(self) -> int:
        return self.local + self.owned_files

    @property
    def status(self) -> str:
        if self.active:
            return "paused" if self.paused == self.active else "syncing"
        if self.n_files and self.local == self.n_files:
            return "local"
        if self.failed:
            return "failed"
        if self.new_files == 0 and self.have > 0:
            return "owned"
        if self.new_files > 0 and self.have > 0:
            return "partial"
        return "new"

    @property
    def available(self) -> bool:
        """Something to act on: downloadable, replaceable, or already in flight."""
        return bool(self.active or self.new_files or self.failed
                    or (self.upgrade and self.status == "owned"))

    @property
    def pct(self) -> int:
        return int(self.bytes_done * 100 / self.size) if self.size else 0

    @property
    def auto(self) -> bool:
        return self.pinned or self.matched


def _mtime(path) -> int:
    try:
        return int(os.path.getmtime(path)) if path else 0
    except OSError:
        return 0


def _fmt_date(mt: int) -> str:
    if not mt:
        return ""
    try:
        return datetime.fromtimestamp(mt).strftime("%d %b %Y")
    except (ValueError, OSError):
        return ""


def _human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return "%.0f %s" % (n, u) if u == "B" else "%.1f %s" % (n, u)
        n /= 1024
    return "%.1f TB" % n


def _assess_upgrade(cand_name: str, cand_size: int, owned_name: str, owned_size: int):
    """Compare the seedbox copy to the one already on disk.

    Old-format: owned is AVI/XviD and the candidate is modern — always worth it.
    Space-saver: same/better resolution, same/better codec, meaningfully smaller.
    Otherwise flag a higher-resolution copy (bigger, but better quality).
    """
    if media.is_old_format(owned_name) and not media.is_old_format(cand_name):
        return "upgrade %s" % media.old_format_label(owned_name)
    cr, orr = media.res_rank(media.resolution_of(cand_name)), media.res_rank(media.resolution_of(owned_name))
    cc, oc = media.codec_rank(media.parse_codec(cand_name)), media.codec_rank(media.parse_codec(owned_name))
    if cand_size and cand_size < owned_size and cr >= orr and cc >= oc:
        saved = owned_size - cand_size
        if saved >= 1024 ** 3:  # at least 1 GB saved to be worth replacing
            codec = media.parse_codec(cand_name)
            if cc > oc and codec:
                return "%s · saves %s" % (codec.upper(), _human(saved))
            return "smaller · saves %s" % _human(saved)
    if cr > orr:
        return "higher res (%s)" % (media.resolution_of(cand_name) or "better")
    return None


def build_items(cfg: Config, state: State, profile_name: str) -> List[Item]:
    prof = next((p for p in cfg.profiles if p.name == profile_name), None)
    if not prof:
        return []
    kind = prof.kind_resolved()
    pins = set(state.list_pins(profile_name))
    patterns = [p["pattern"] for p in state.list_patterns(profile_name)]
    hist_keys = state.history_keys()
    gone_keys = state.history_gone_keys()
    min_bytes = cfg.transfer.segment_min_mb * 1024 * 1024

    groups: Dict[str, Item] = {}
    for f in state.list_files(profile_name):
        rel = f["rel_path"]
        top = rel.split("/", 1)[0]
        it = groups.get(top)
        if it is None:
            it = Item(name=top, is_dir=("/" in rel))
            it.pinned = top in pins
            it.matched = matches_any(top, patterns)
            groups[top] = it

        it.n_files += 1
        it.size += f["size"]
        it.bytes_done += f["bytes_done"]
        it.newest_mtime = max(it.newest_mtime, f["mtime"])
        it.file_ids.append(f["id"])

        st = f["status"]
        if st == "local":
            it.local += 1
        elif st in ("queued", "downloading", "paused"):
            it.active += 1
            it.paused += st == "paused"
        elif st == "failed":
            it.failed += 1

        # the upgrade candidate is the largest media file we DON'T already have
        if st != "local" and media.is_media_file(rel, f["size"], min_bytes) and f["size"] > it.main_size:
            it.main_size, it.main_name, it.main_mtime = f["size"], rel, f["mtime"]

        if st != "local":
            it.manual_ids.append(f["id"])
            key = media.compute_key(kind, top, rel)
            if key and key in hist_keys:
                it.owned_files += 1
            else:
                it.new_files += 1
                # deleted after an earlier download: Download fetches it, auto-sync doesn't
                (it.redownload_ids if key in gone_keys else it.eligible_ids).append(f["id"])
                it.new_items.append((rel.rsplit("/", 1)[-1], f["mtime"]))

    for it in groups.values():
        it.new_items = [{"name": n, "date": _fmt_date(mt)}
                        for n, mt in sorted(it.new_items)]
        if kind == "movie" and it.have > 0 and it.main_name:
            key = media.compute_key("movie", it.name, it.name)
            det = state.history_detail(key) if key else None
            if det and det.get("size"):
                it.upgrade = _assess_upgrade(it.main_name, it.main_size,
                                             det["name"], det["size"])
                if it.upgrade:
                    it.upgrade_old = {
                        "name": (det["name"] or "").rsplit("/", 1)[-1],
                        "size": _human(det["size"]),
                        "date": _fmt_date(_mtime(det.get("local_path"))),
                    }
                    it.upgrade_new = {
                        "name": it.main_name.rsplit("/", 1)[-1],
                        "size": _human(it.main_size),
                        "date": _fmt_date(it.main_mtime),
                    }

    return sorted(groups.values(), key=lambda i: i.name.lower())
