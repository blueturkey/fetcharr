"""Media-name parsing for dedupe keys and quality comparison.

A "media key" identifies the same movie/episode across slightly different release
names, so a re-added title still matches what we already downloaded:
  movie   -> "<normalised title>|<year>"
  episode -> "<normalised series>|sNNeNN"
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional, Tuple

_RES_WEIGHT = {"2160p": 4, "1440p": 3, "1080p": 2, "720p": 1, "480p": 0}
_SRC_WEIGHT = {"remux": 5, "bluray": 4, "webdl": 3, "webrip": 2, "hdtv": 1, "dvdrip": 1, "dvd": 1}

_RE_EP = re.compile(r"[Ss](\d{1,2})[._ -]?[Ee](\d{1,3})")
_RE_YEAR = re.compile(r"(?<![0-9])((?:19|20)\d{2})(?![0-9xp])")   # not 1920x1080 / 2160p
_RE_RES = re.compile(r"(2160p|1440p|1080p|720p|480p)", re.I)
_RE_SRC = re.compile(r"(remux|blu-?ray|web-?dl|webrip|hdtv|dvd-?rip|dvd)", re.I)

_VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv", ".flv"}


def normalise_title(s: str) -> str:
    s = s.replace("'", "").replace("’", "")   # don't -> dont (not "don t")
    s = re.sub(r"[._]", " ", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def _src_norm(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    return raw.lower().replace("-", "")


def parse_quality(name: str) -> Tuple[Optional[str], Optional[str], int]:
    """Return (resolution, source, quality_rank) for a release name."""
    base = name.rsplit("/", 1)[-1]
    rm = _RE_RES.search(base)
    res = rm.group(1).lower() if rm else None
    sm = _RE_SRC.search(base)
    src = _src_norm(sm.group(1)) if sm else None
    rank = _RES_WEIGHT.get(res or "", 0) * 10 + _SRC_WEIGHT.get(src or "", 0)
    return res, src, rank


def pick_year(s: str, cut: int):
    """The release-year match in a name, or None. A title can contain year-like numbers
    ("2012 (2009)", "Blade Runner 2049 (2017)", "Wonder Woman 1984"), so: never at the
    very start, never a future year, a bracketed year wins, otherwise the LAST one before
    `cut` (where the release tags such as 2160p / BluRay begin), else the first after it."""
    late = time.localtime().tm_year + 2
    ys = [y for y in _RE_YEAR.finditer(s) if y.start() > 0 and int(y.group(1)) <= late]
    before = [y for y in ys if y.start() < cut]
    bracketed = [y for y in before if s[y.start() - 1] in "(["]
    if bracketed or before:
        return (bracketed or before)[-1]
    return ys[0] if ys else None


def _title_year(name: str) -> Tuple[str, Optional[int]]:
    base = name.rsplit("/", 1)[-1]
    # the title ends at the first quality/source marker or at the release year
    cut = len(base)
    for rx in (_RE_RES, _RE_SRC):
        m = rx.search(base)
        if m:
            cut = min(cut, m.start())
    ym = pick_year(base, cut)
    year = int(ym.group(1)) if ym else None
    if ym:
        cut = min(cut, ym.start())
    title = normalise_title(base[:cut])
    return title, year


def find_episode(path: str) -> Optional[Tuple[int, int]]:
    m = _RE_EP.search(path)
    return (int(m.group(1)), int(m.group(2))) if m else None


def is_media_file(name: str, size: int, min_bytes: int) -> bool:
    ext = os.path.splitext(name)[1].lower()
    return ext in _VIDEO_EXT or size >= min_bytes


# Codec efficiency: higher = newer/more space-efficient for the same quality.
_CODEC_RANK = {"av1": 3, "hevc": 2, "h264": 1, "mpeg2": 0, "xvid": 0, "divx": 0}


def res_rank(res: Optional[str]) -> int:
    return _RES_WEIGHT.get((res or "").lower(), -1)


def resolution_of(name: str) -> Optional[str]:
    return parse_quality(name)[0]


def parse_codec(name: str) -> Optional[str]:
    b = name.rsplit("/", 1)[-1].lower()
    if re.search(r"(x265|h[. ]?265|hevc)", b):
        return "hevc"
    if "av1" in b:
        return "av1"
    if re.search(r"(x264|h[. ]?264|avc)", b):
        return "h264"
    if "xvid" in b:
        return "xvid"
    if "divx" in b:
        return "divx"
    if re.search(r"mpeg[ -]?2", b):
        return "mpeg2"
    return None


def codec_rank(codec: Optional[str]) -> int:
    return _CODEC_RANK.get(codec or "", -1)


_OLD_EXT = {".avi"}
_OLD_CODEC = {"xvid", "divx", "mpeg2"}


def is_old_format(name: str) -> bool:
    """True for a dated, inefficient copy worth upgrading (AVI / XviD / DivX)."""
    ext = os.path.splitext(name.rsplit("/", 1)[-1])[1].lower()
    return ext in _OLD_EXT or parse_codec(name) in _OLD_CODEC


def old_format_label(name: str) -> str:
    ext = os.path.splitext(name.rsplit("/", 1)[-1])[1].lower()
    if ext in _OLD_EXT:
        return "AVI"
    return (parse_codec(name) or "old").upper()


def compute_key(kind: str, item_name: str, rel_path: str) -> Optional[str]:
    """Dedupe key for a file, given its profile kind and top-level item name."""
    if kind == "tv":
        ep = find_episode(rel_path)
        if not ep:
            return None
        return f"{normalise_title(item_name)}|s{ep[0]:02d}e{ep[1]:02d}"
    if kind == "movie":
        title, year = _title_year(item_name)
        if not title:
            return None
        return f"{title}|{year if year else ''}"
    return None
