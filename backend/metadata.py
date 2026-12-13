"""Cover art + ratings (IMDb, Rotten Tomatoes) for Movies/TV items, via OMDb.

Looked up server-side and cached in SQLite, with posters saved under
/config/covers, so the API key never reaches the browser, each title costs one
lookup (OMDb's free tier allows 1000/day), and the page loads covers locally.
Entries are pruned once their item leaves the seedbox.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple

from .state import State

API = "https://www.omdbapi.com/"
RETRY_NOT_FOUND = 7 * 86400      # re-try an unmatched title after a week
REFRESH_RATINGS = 30 * 86400     # ratings drift slowly; refresh monthly
# (a match still missing its poster or rating, e.g. a new release, is retried weekly)
CALLS_PER_RUN = 500              # stay well inside the 1000/day free quota
NO_MATCH = "-"                   # imdb_id of a title set to "no cover" by hand: never looked up

_RE_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")
_RE_CUT = re.compile(r"\b(2160p|1080p|720p|480p|bluray|blu-ray|web-?dl|webrip|hdtv|remux|"
                     r"x26[45]|h\.?26[45]|s\d{1,2}e\d{1,3}|s\d{1,2})\b", re.I)
_VIDEO_EXT = re.compile(r"\.(mkv|mp4|avi|m4v|ts|mov|wmv)$", re.I)


def api_key() -> str:
    v = os.environ.get("OMDB_API_KEY", "").strip().strip("\"'")
    m = re.search(r"[?&]apikey=([^&\s]+)", v)  # tolerate the whole example URL
    return m.group(1) if m else v


def guess_title(name: str) -> Tuple[str, Optional[int]]:
    """'Confess, Fletch (2022)' -> ('Confess, Fletch', 2022);
    'Oasis.Dont.Look.Back.in.Anger.2026.1080p.WEB.h264-GRACE.mkv' -> ('Oasis Dont Look Back in Anger', 2026)."""
    s = _VIDEO_EXT.sub("", name)
    if s.count(".") >= 2 and " " not in s:
        s = s.replace(".", " ")
    s = s.replace("_", " ")
    cut = len(s)
    m = _RE_CUT.search(s)
    if m:
        cut = m.start()
    # A title can contain year-like numbers ("2012 (2009)", "Blade Runner 2049 (2017)",
    # "Wonder Woman 1984"), so: never the very start, never a future year, a bracketed
    # year wins, otherwise the LAST one before the release tags (2160p, BluRay, S01E02...).
    late = time.localtime().tm_year + 2
    ys = [y for y in _RE_YEAR.finditer(s) if y.start() > 0 and int(y.group(1)) <= late]
    before = [y for y in ys if y.start() < cut]
    bracketed = [y for y in before if s[y.start() - 1] in "(["]
    pick = (bracketed or before or ys or [None])[-1 if (bracketed or before) else 0]
    year = None
    if pick:
        year = int(pick.group(1))
        cut = min(cut, pick.start())
    title = s[:cut]
    title = re.sub(r"\((?:[A-Z]{2}|US|UK)\)", "", title)          # "Heartland (CA)"
    title = re.sub(r"\b(unrated|extended|remastered|director'?s cut|theatrical|imax)\b.*$", "",
                   title, flags=re.I)                            # edition tags
    title = re.sub(r"[\s(\[\-–:,.]+$", "", title.strip())        # trailing "(", "-", ...
    title = re.sub(r"\s+", " ", title).strip()
    return title or name, year


def _norm(s: str) -> str:
    s = s.lower().replace("&", "and").replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _y(s: Optional[str]) -> Optional[int]:
    m = re.match(r"\d{4}", s or "")
    return int(m.group(0)) if m else None


def _year_ok(want: Optional[int], got: Optional[str]) -> bool:
    """Release years drift a little between sources (festival vs wide release)."""
    g = _y(got)
    return not want or not g or abs(want - g) <= 2


class Omdb:
    def __init__(self, key: str):
        self.key = key
        self.calls = 0

    def _get(self, **params) -> dict:
        self.calls += 1
        params["apikey"] = self.key
        url = API + "?" + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 401:  # bad/unactivated key or daily limit: stop the whole run
                try:
                    msg = json.loads(e.read().decode()).get("Error", "unauthorised")
                except ValueError:
                    msg = "unauthorised"
                raise RuntimeError(msg)
            raise

    def _check(self, d: dict) -> dict:
        if "limit" in (d.get("Error") or "").lower():
            raise RuntimeError(d["Error"])
        return d

    def details(self, imdb_id: str) -> Optional[dict]:
        d = self._check(self._get(i=imdb_id))
        return d if d.get("Response") == "True" else None

    def lookup(self, title: str, year: Optional[int], kind: str) -> Optional[dict]:
        """Search first and keep EXACT title hits; OMDb's t= lookup is fuzzy
        ("Rust" -> "Rust 3"). Many titles share a name (Full House 1972/1987/2004…),
        so every exact hit within the year window is a candidate and the best known
        one (most IMDb votes) wins; folder years are often off by one."""
        typ = "series" if kind == "tv" else "movie"
        want = _norm(title)
        titles = [title] + ([title.replace(" - ", ": ")] if " - " in title else [])
        for t in titles:
            cands: dict = {}
            for q in ([{"y": year}] if year else []) + [{"page": 1}, {"page": 2}]:
                d = self._check(self._get(s=t, type=typ, **q))
                for h in d.get("Search") or []:
                    if _norm(h.get("Title", "")) == want and _year_ok(year, h.get("Year")):
                        cands.setdefault(h["imdbID"], h)
                if q.get("page") == 1 and int(d.get("totalResults") or 0) <= 10:
                    break   # nothing on page 2
            if cands:
                order = sorted(cands.values(),
                               key=lambda h: abs((_y(h.get("Year")) or 0) - year) if year else 0)
                full = [x for x in (self.details(h["imdbID"]) for h in order[:5]) if x]
                if full:
                    return max(full, key=_rank)
        # direct title lookup — accept only if title and year agree
        # ("Dexter - Resurrection" folder -> "Dexter: Resurrection"; "Mandalorian and Grogu"
        # -> "Star Wars: The Mandalorian and Grogu")
        for p in [dict(t=t, y=year) for t in titles] + [dict(t=t) for t in titles]:
            d = self._check(self._get(type=typ, **{k: v for k, v in p.items() if v}))
            if d.get("Response") != "True" or not _year_ok(year, d.get("Year")):
                continue
            got = _norm(d.get("Title", ""))
            if got == want or got.startswith(want + " ") or got.endswith(" " + want):
                return d
        return None


def _votes(d: dict) -> int:
    v = (d.get("imdbVotes") or "").replace(",", "")
    return int(v) if v.isdigit() else 0


def _rank(d: dict) -> tuple:
    """Well-known titles win by vote count; among obscure ones (a brand-new show has no
    votes yet) the newest wins, since seedbox content is mostly current."""
    v = _votes(d)
    known = v >= 1000
    return (known, v if known else (_y(d.get("Year")) or 0), d.get("Poster", "N/A") != "N/A")


def _plot(d: dict) -> Optional[str]:
    """OMDb's short plot (a sentence or two), or None."""
    p = (d.get("Plot") or "").strip()
    return p if p and p != "N/A" else None


def _ratings(d: dict) -> Tuple[Optional[str], Optional[str]]:
    imdb = d.get("imdbRating")
    imdb = imdb if imdb and imdb != "N/A" else None
    rt = next((r["Value"] for r in d.get("Ratings") or [] if r.get("Source") == "Rotten Tomatoes"), None)
    return imdb, rt


def _plex_poster_url(d: dict) -> Optional[str]:
    """Poster from Plex's metadata service, looked up by IMDb id with the PLEX_TOKEN
    fetcharr already has. Fallback for OMDb, whose poster links go stale when IMDb
    swaps an image. Undocumented (it's what Plex Web's Discover uses): on any
    failure this just returns None and the cover stays blank."""
    tok = os.environ.get("PLEX_TOKEN", "").strip()
    if not tok:
        return None
    q = urllib.parse.urlencode({"type": 2 if d.get("Type") == "series" else 1,
                                "guid": f"imdb://{d['imdbID']}", "title": d.get("Title", "")})
    req = urllib.request.Request(
        "https://metadata.provider.plex.tv/library/metadata/matches?" + q,
        headers={"X-Plex-Token": tok, "Accept": "application/json",
                 "X-Plex-Product": "fetcharr", "X-Plex-Client-Identifier": "fetcharr"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            hits = (json.loads(r.read().decode()).get("MediaContainer") or {}).get("Metadata") or []
    except (OSError, ValueError) as e:
        print(f"[meta] Plex poster {d['imdbID']}: {e}", flush=True)
        return None
    thumb = hits[0].get("thumb") if hits else None
    return thumb if thumb and thumb.startswith("https://") else None


def _fetch(url: str) -> Optional[bytes]:
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            return r.read()
    except OSError:
        return None


POSTER_W = 342   # px; the list shows 54 px covers, so this is plenty even on 3x screens


def _shrink(data: bytes) -> bytes:
    """Plex's fallback posters are multi-MB originals: scale to POSTER_W and re-encode."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        if im.width <= POSTER_W * 1.2 and len(data) < 200_000:
            return data
        im = im.convert("RGB")
        im.thumbnail((POSTER_W, POSTER_W * 3))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85, optimize=True)
        return out.getvalue()
    except Exception:   # not an image we can read: keep the original bytes
        return data


def _save_poster(d: dict, covers_dir: str) -> Optional[str]:
    """Save an OMDb result's poster as covers/<imdb id>.jpg: OMDb's link first, then Plex's."""
    imdb_id = d.get("imdbID") or ""
    if not re.fullmatch(r"tt\d+", imdb_id):
        return None
    fname = f"{imdb_id}.jpg"
    path = os.path.join(covers_dir, fname)
    if os.path.exists(path):
        return fname
    url = d.get("Poster") or ""
    data = _fetch(url) if url.startswith("http") else None
    if not data:
        alt = _plex_poster_url(d)
        data = _fetch(alt) if alt else None
    if not data:
        return None
    data = _shrink(data)
    os.makedirs(covers_dir, exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    return fname


def refresh(state: State, wanted: dict, covers_dir: str) -> str:
    """wanted = {profile: (kind, [item names])}. Fetch what's missing or stale,
    then drop entries (and posters) for items no longer on the seedbox."""
    for profile, (_, names) in wanted.items():
        state.prune_metadata(profile, set(names))
    keep = state.metadata_posters()
    for fname in os.listdir(covers_dir) if os.path.isdir(covers_dir) else []:
        if fname.endswith(".jpg") and fname not in keep:
            os.remove(os.path.join(covers_dir, fname))

    key = api_key()
    if not key:
        return "no OMDB_API_KEY set"
    api, now, found, missed = Omdb(key), time.time(), 0, 0
    for profile, (kind, names) in wanted.items():
        have = state.metadata_map(profile)
        for name in names:
            row = have.get(name)
            if row and row["imdb_id"] == NO_MATCH:
                continue
            if row:
                age = now - row["fetched_at"]
                complete = row["imdb_id"] and row["poster"] and row["imdb_rating"]
                if age < (REFRESH_RATINGS if complete else RETRY_NOT_FOUND):
                    continue
            if api.calls >= CALLS_PER_RUN:
                return f"{found} found, {missed} unmatched, paused at {api.calls} calls"
            title, year = guess_title(name)
            try:
                # already matched: just refresh it (new releases gain ratings/posters later)
                d = api.details(row["imdb_id"]) if row and row["imdb_id"] else None
                d = d or api.lookup(title, year, kind)
            except RuntimeError as e:   # daily limit reached
                return f"{found} found, {missed} unmatched, stopped: {e}"
            except OSError as e:
                print(f"[meta] {name}: {e}", flush=True)
                continue
            if not d:
                missed += 1
                state.set_metadata(profile, name, None, None, None, None, None, None)
                continue
            imdb, rt = _ratings(d)
            poster = _save_poster(d, covers_dir)
            state.set_metadata(profile, name, d.get("imdbID"), d.get("Title"),
                               d.get("Year"), imdb, rt, poster, _plot(d))
            found += 1
    return f"{found} found, {missed} unmatched ({api.calls} calls)"


# --- picking a match by hand ------------------------------------------------
_RE_IMDB_ID = re.compile(r"\btt\d{5,}\b")


def search(query: str, kind: str) -> list:
    """Candidates for the fix-match picker. Accepts a title, "Title (2017)", or an
    IMDb id / link. Raises RuntimeError (no key, quota) with a message to show."""
    key = api_key()
    if not key:
        raise RuntimeError("No OMDB_API_KEY set")
    api = Omdb(key)
    m = _RE_IMDB_ID.search(query)
    if m:
        d = api.details(m.group(0))
        return [d] if d else []
    title, year = guess_title(query.strip())
    typ = "series" if kind == "tv" else "movie"
    for p in ([{"type": typ, "y": year}] if year else []) + [{"type": typ}, {}]:
        hits = api._check(api._get(s=title, **p)).get("Search") or []
        if hits:
            return hits
    return []


def pin(state: State, profile: str, name: str, imdb_id: str, covers_dir: str) -> None:
    """Set an item's match by hand. Later refreshes go by this IMDb id, so it sticks."""
    if imdb_id == NO_MATCH:
        state.set_metadata(profile, name, NO_MATCH, None, None, None, None, None)
        return
    if not re.fullmatch(r"tt\d+", imdb_id):
        raise RuntimeError("Not an IMDb id")
    d = Omdb(api_key()).details(imdb_id)
    if not d:
        raise RuntimeError("OMDb doesn't know that title")
    imdb, rt = _ratings(d)
    poster = _save_poster(d, covers_dir)
    state.set_metadata(profile, name, d["imdbID"], d.get("Title"), d.get("Year"), imdb, rt, poster,
                       _plot(d))
