"""fetcharr web app: browse by folder, pin/pattern auto-sync, dedupe history."""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
import time
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from . import metadata, netstats
from .config import Config, load_config
from .engine import Engine
from .items import build_items, match_pattern, parse_pattern_list
from .state import State

app = FastAPI(title="fetcharr")
_static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=_static_dir), name="static")
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    # browsers that ignore the <link> still probe /favicon.ico
    return FileResponse(os.path.join(_static_dir, "favicon.svg"), media_type="image/svg+xml")

@app.get("/cover/{fname}", include_in_schema=False)
def cover(fname: str):
    import re
    if not re.fullmatch(r"tt\d+\.jpg", fname):
        return Response(status_code=404)
    path = os.path.join(engine.covers_dir, fname)
    if not os.path.exists(path):
        return Response(status_code=404)
    # named by IMDb id, so the bytes never change: let the browser keep it
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=2592000, immutable"})

cfg: Optional[Config] = None
state: Optional[State] = None
engine: Optional[Engine] = None


@app.on_event("startup")
def _startup() -> None:
    global cfg, state, engine
    cfg = load_config()
    state = State(cfg.app.state_db)
    engine = Engine(cfg, state)
    engine.start()


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


templates.env.filters["human"] = _human

SPEED_COOKIE = "fetcharr-speed"   # "mbps" = megabits per second; anything else = MB/s


def _speed_unit(request: Optional[Request]) -> str:
    return "mbps" if request is not None and request.cookies.get(SPEED_COOKIE) == "mbps" else "MBps"


def _speed_parts(bps: Optional[float], unit: str):
    """(number, unit) for a transfer rate. MB/s uses the same binary units as file sizes;
    Mbps is decimal megabits, as ISPs and speed tests quote it."""
    if bps is None:
        return "–", ""
    if unit == "mbps":
        mbit = bps * 8 / 1e6
        if mbit >= 1000:
            return f"{mbit / 1000:.2f}", " Gbps"
        return (f"{mbit:.1f}" if mbit < 10 else f"{mbit:.0f}"), " Mbps"
    num, u = _human(bps).split(" ")
    return num, f" {u}/s"


def _speed(bps: Optional[float], unit: str, small: bool = False) -> Markup:
    """Rendered rate for templates; small=True puts the unit in <small> (stat tiles)."""
    num, u = _speed_parts(bps, unit)
    if not u:
        return Markup(escape(num))
    if small:
        return Markup(f"{escape(num)}<small>{escape(u)}</small>")
    return Markup(escape(num + u))


templates.env.globals["speed"] = _speed


def _mins(secs: float) -> str:
    m = int(secs // 60)
    return "%dh %dm" % (m // 60, m % 60) if m >= 60 else "%dm" % m


def _ago(ts: float) -> str:
    return "" if not ts else ("just now" if time.time() - ts < 60 else _mins(time.time() - ts) + " ago")


def _until(ts: float) -> str:
    left = ts - time.time()
    return "now" if left < 60 else "in " + _mins(left)


def _default_profile(profile: Optional[str]) -> str:
    names = [p.name for p in cfg.profiles]
    return profile if profile in names else (names[0] if names else "")


def _ctx(request: Request, profile: str, q: str = "", show: str = "avail") -> dict:
    all_items = build_items(cfg, state, profile)
    ql = q.strip().lower()
    matched = [i for i in all_items if ql in i.name.lower()] if ql else all_items
    # default view: only what can be downloaded / replaced (or is in flight)
    items = matched if show == "all" else [i for i in matched if i.available]
    prof = next((p for p in cfg.profiles if p.name == profile), None)
    has_meta = bool(prof and prof.kind_resolved() in ("movie", "tv"))
    return {
        "has_meta": has_meta,
        "meta": state.metadata_map(profile) if has_meta else {},
        "fetching_meta": engine.fetching_meta,
        "request": request,
        "profiles": cfg.profiles,
        "profile": profile,
        "items": items,
        "hidden": len(matched) - len(items),
        "q": q,
        "show": "all" if show == "all" else "avail",
        "scanning": engine.scanning,
        # a scan running >10 min is stuck, not busy: say so instead of "scanning now"
        "scan_stuck": _mins(time.time() - engine.scan_started)
                      if engine.scanning and time.time() - engine.scan_started > 600 else "",
        "importing": engine.importing,
        "channel": cfg.transfer.data_channel,
        "scan_interval": cfg.scanner.interval_seconds,
        "last_scan": _ago(engine.last_scan),
        "next_scan": _until(engine.last_scan + cfg.scanner.interval_seconds),
        "summary": {
            "n_items": len(all_items),
            "available": sum(1 for i in all_items if i.available),
            "have": sum(1 for i in all_items if i.have > 0),
            "new": sum(1 for i in all_items if i.status == "new"),
            "syncing": sum(1 for i in all_items if i.status == "syncing"),
            "auto": sum(1 for i in all_items if i.auto),
            "upgrades": sum(1 for i in all_items if i.upgrade),
        },
    }


def _render_files(ctx: dict) -> tuple:
    """Render the file list and stamp it with a content hash (its version)."""
    html = templates.get_template("_files.html").render(ctx)
    ver = hashlib.md5(html.encode()).hexdigest()[:12]
    return html.replace("__V__", ver), ver


def _files(request: Request, profile: Optional[str], q: str = "", show: str = "avail", v: str = ""):
    html, ver = _render_files(_ctx(request, _default_profile(profile), q, show))
    if v and v == ver:
        # the poller already shows this exact list: 204 = htmx leaves the page untouched
        return Response(status_code=204)
    return HTMLResponse(html)


def _autosync_ctx(request: Request, msg: str = "", msg_profile: str = "") -> dict:
    rules = []
    for p in cfg.profiles:
        items = build_items(cfg, state, p.name)
        names = [i.name for i in items]
        patterns = state.list_patterns(p.name)
        for pat in patterns:   # what each pattern catches today, so loose ones stand out
            pat["matches"] = [n for n in names if match_pattern(n, pat["pattern"])]
        rules.append({
            "name": p.name,
            "patterns": patterns,
            "pinned": [i for i in items if i.pinned],
            "msg": msg if p.name == msg_profile else "",
        })
    return {"request": request, "profiles": cfg.profiles, "rules": rules}


@app.get("/", response_class=HTMLResponse)
def index(request: Request, profile: Optional[str] = None, q: str = "", show: str = "avail"):
    ctx = _ctx(request, _default_profile(profile), q, show)
    ctx["files_html"] = _render_files(ctx)[0]
    return templates.TemplateResponse("index.html", ctx)


@app.get("/partial/files", response_class=HTMLResponse)
def partial_files(request: Request, profile: Optional[str] = None, q: str = "", show: str = "avail",
                  v: str = ""):
    return _files(request, profile, q, show, v)


@app.post("/item/queue", response_class=HTMLResponse)
def item_queue(request: Request, profile: str = Form(...), item: str = Form(...),
               mode: str = Form("new"), q: str = Form(""), show: str = Form("avail")):
    # "new": not-owned/not-local only · "all": every not-local · "upgrade": replace + delete old
    if mode == "upgrade":
        engine.queue_upgrade(profile, item)
    else:
        engine.queue_item(profile, item, "all" if mode == "all" else "new")
    return _files(request, profile, q, show)


@app.post("/item/transfer", response_class=HTMLResponse)
def item_transfer(request: Request, profile: str = Form(...), item: str = Form(...),
                  action: str = Form(...), q: str = Form(""), show: str = Form("avail")):
    """Pause / resume / stop every in-flight file of an item."""
    want = {"pause": ("downloading", "queued"), "resume": ("paused",),
            "stop": ("downloading", "queued", "paused")}.get(action, ())
    fn = {"pause": engine.pause, "resume": engine.resume, "stop": engine.stop}.get(action)
    for fid in engine.item_files(profile, item, want):
        fn(fid)
    return _files(request, profile, q, show)


@app.post("/transfer/{action}", response_class=HTMLResponse)
def file_transfer(request: Request, action: str, fid: int = Form(...)):
    fn = {"pause": engine.pause, "resume": engine.resume, "stop": engine.stop}.get(action)
    if fn:
        fn(fid)
    return templates.TemplateResponse("_netstats.html", _net_ctx(request))


def _kind(profile: str) -> str:
    prof = next((p for p in cfg.profiles if p.name == profile), None)
    return prof.kind_resolved() if prof else ""


def _match_ctx(request: Request, profile: str, item: str, mq: str) -> dict:
    ctx = {"request": request, "profile": profile, "item": item, "mq": mq,
           "m": state.metadata_map(profile).get(item), "results": [], "error": ""}
    try:
        ctx["results"] = metadata.search(mq, _kind(profile)) if mq.strip() else []
    except (RuntimeError, OSError) as e:
        ctx["error"] = f"Search failed: {e}"
    return ctx


@app.get("/match", response_class=HTMLResponse)
def match_open(request: Request, profile: str, item: str):
    """The fix-match picker for one title, pre-searched with its guessed title."""
    title, year = metadata.guess_title(item)
    mq = f"{title} ({year})" if year else title
    return templates.TemplateResponse("_match.html", _match_ctx(request, profile, item, mq))


@app.get("/match/search", response_class=HTMLResponse)
def match_search(request: Request, profile: str, item: str, mq: str = ""):
    return templates.TemplateResponse("_match_results.html", _match_ctx(request, profile, item, mq))


@app.post("/match/set", response_class=HTMLResponse)
def match_set(request: Request, profile: str = Form(...), item: str = Form(...),
              imdb_id: str = Form(...), q: str = Form(""), show: str = Form("avail")):
    try:
        metadata.pin(state, profile, item, imdb_id, engine.covers_dir)
    except (RuntimeError, OSError) as e:
        return Response(str(e), status_code=422)
    return _files(request, profile, q, show)


@app.post("/item/pin", response_class=HTMLResponse)
def item_pin(request: Request, profile: str = Form(...), item: str = Form(...),
             q: str = Form(""), show: str = Form("avail")):
    state.toggle_pin(profile, item)
    return _files(request, profile, q, show)


@app.post("/sync", response_class=HTMLResponse)
def sync_all(request: Request, profile: str = Form(...)):
    for it in build_items(cfg, state, profile):
        if it.auto:
            engine.queue_item(profile, it.name, "auto")
    return _files(request, profile)


@app.post("/library/import", response_class=HTMLResponse)
def library_import(request: Request, profile: Optional[str] = Form(None),
                   q: str = Form(""), show: str = Form("avail")):
    if not engine.importing:
        threading.Thread(target=engine.import_library, daemon=True).start()
    return _files(request, profile, q, show)


@app.post("/scan", response_class=HTMLResponse)
def scan_now(request: Request, profile: str = Form(...), q: str = Form(""), show: str = Form("avail")):
    threading.Thread(target=engine.scan_all, daemon=True).start()
    return _files(request, profile, q, show)


@app.post("/pattern/add", response_class=HTMLResponse)
def pattern_add(request: Request, profile: str = Form(...), pattern: str = Form("")):
    """One pattern, or many: one per line, comma-separated, or a pasted JSON list."""
    pats = parse_pattern_list(pattern)
    added, skipped = state.add_patterns(profile, pats)
    msg = ""
    if len(pats) > 1 or skipped:
        msg = f"Added {added} pattern{'s' if added != 1 else ''}"
        if skipped:
            msg += f" ({skipped} already there)"
    return templates.TemplateResponse("_autosync.html", _autosync_ctx(request, msg, profile))


@app.post("/pattern/del", response_class=HTMLResponse)
def pattern_del(request: Request, profile: str = Form(...), id: int = Form(...)):
    state.del_pattern(id)
    return templates.TemplateResponse("_autosync.html", _autosync_ctx(request))


@app.post("/autosync/unpin", response_class=HTMLResponse)
def autosync_unpin(request: Request, profile: str = Form(...), item: str = Form(...)):
    if state.is_pinned(profile, item):
        state.toggle_pin(profile, item)
    return templates.TemplateResponse("_autosync.html", _autosync_ctx(request))


@app.get("/autosync", response_class=HTMLResponse)
def autosync_page(request: Request):
    return templates.TemplateResponse("autosync.html", _autosync_ctx(request))


@app.get("/partial/autosync", response_class=HTMLResponse)
def partial_autosync(request: Request):
    return templates.TemplateResponse("_autosync.html", _autosync_ctx(request))


def _history_ctx(request: Request) -> dict:
    rows = []
    for h in state.list_history():
        quality = " ".join(x for x in (h.get("resolution"), h.get("source")) if x) or "—"
        when = (datetime.fromtimestamp(h["downloaded_at"]).strftime("%Y-%m-%d %H:%M")
                if h.get("downloaded_at") else "")
        rows.append({
            "id": h["id"],
            "name": (h.get("name") or "").rsplit("/", 1)[-1],
            "profile": h.get("profile") or "",
            "quality": quality,
            "size_h": _human(h.get("size") or 0),
            "when": when,
            "key": h.get("media_key") or "",
        })
    return {"request": request, "profiles": cfg.profiles, "rows": rows,
            "scan_interval": cfg.scanner.interval_seconds}


@app.get("/history", response_class=HTMLResponse)
def history_page(request: Request):
    return templates.TemplateResponse("history.html", _history_ctx(request))


@app.get("/partial/history", response_class=HTMLResponse)
def partial_history(request: Request):
    return templates.TemplateResponse("_history.html", _history_ctx(request))


@app.post("/history/del", response_class=HTMLResponse)
def history_del(request: Request, id: int = Form(...)):
    state.del_history(id)
    return templates.TemplateResponse("_history.html", _history_ctx(request))


@app.post("/history/clear", response_class=HTMLResponse)
def history_clear(request: Request):
    state.clear_history()
    return templates.TemplateResponse("_history.html", _history_ctx(request))


def _protocol_label() -> str:
    t = cfg.transfer
    if t.data_channel in ("auto", "https") and cfg.seedbox.https.enabled:
        return f"HTTPS · {t.segments_per_file}-segment"
    return "SFTP"


def _dur(secs: float) -> str:
    secs = int(max(0, secs))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs // 3600}h {secs % 3600 // 60:02d}m"


def _status(request: Optional[Request] = None) -> dict:
    """Compact live status for the header badge on every page."""
    counts = state.status_counts()
    active = counts.get("downloading", {}).get("n", 0)
    queued = counts.get("queued", {}).get("n", 0)
    paused = counts.get("paused", {}).get("n", 0)
    sb = engine.seedbox
    if sb["ok"] is False:
        level, label = "bad", "seedbox unreachable"
    elif engine.scanning and engine.scan_started and time.time() - engine.scan_started > 600:
        level, label = "warn", "scan stuck"
    elif active:
        level, label = "busy", "transferring"
    elif paused:
        level, label = "warn", "paused"
    elif engine.scanning:
        level, label = "busy", "scanning"
    elif sb["ok"] is None:
        level, label = "idle", "checking…"
    else:
        level, label = "ok", "connected · idle"
    return {"level": level, "label": label, "active": active, "queued": queued, "paused": paused,
            "rate_bps": engine.rate_bps, "unit": _speed_unit(request), "rtt": sb["rtt_ms"],
            "left_h": _human(sum(c["bytes"] for c in counts.values()))}


templates.env.globals["live_status"] = _status  # header badge on every page
templates.env.globals["app_version"] = os.environ.get("FETCHARR_VERSION", "dev")


@app.get("/partial/status", response_class=HTMLResponse)
def partial_status(request: Request):
    return templates.TemplateResponse("_status.html", {"request": request})


@app.get("/api/rate")
def api_rate(range: str = "15m"):
    """Throughput series for the graph: [[epoch_s, bytes_per_s, peak], ...]."""
    now = time.time()
    if range in ("15m", "1h"):
        since = now - (900 if range == "15m" else 3600)
        pts = [[round(t, 1), round(b), round(b)] for t, b in engine.rate_hist if t >= since]
        if len(pts) < 2 and range == "1h":  # just restarted: fall back to the minute log
            pts = [[t, a, pk] for t, a, pk in state.rate_since(since)]
    else:
        span, bucket = (86400, 60) if range == "24h" else (7 * 86400, 900)
        rows = state.rate_since(now - span)
        agg = {}
        for t, a, pk in rows:
            k = int(t // bucket * bucket)
            n, sa, mp = agg.get(k, (0, 0.0, 0.0))
            agg[k] = (n + 1, sa + a, max(mp, pk))
        pts = [[k, round(sa / n), round(mp)] for k, (n, sa, mp) in sorted(agg.items())]
        since = now - span
    return {"range": range, "since": since, "now": now, "points": pts}


def _net_ctx(request: Request) -> dict:
    ip = netstats.resolve(cfg.seedbox.host)
    conns = netstats.connections(ip)
    rtt = conns.get("avg_rtt_ms") if conns.get("available") else None
    probed = False
    if rtt is None and ip:
        rtt = netstats.probe_rtt(ip, 443 if cfg.seedbox.https.enabled else cfg.seedbox.ssh_port)
        probed = True
    now = time.time()
    active = []
    for f in state.list_files():
        if f["status"] in ("downloading", "queued", "paused"):
            started = engine._dl_started.get(f["id"])
            active.append({
                "id": f["id"], "frozen": f["id"] in engine._procs,
                "partial": f["status"] == "paused" and engine.has_partial(f),
                "name": f["rel_path"].rsplit("/", 1)[-1], "profile": f["profile"],
                "status": f["status"], "size_h": _human(f["size"]), "size": f["size"],
                "elapsed": _dur(now - started) if started else "",
            })
    order = {"downloading": 0, "paused": 1, "queued": 2}
    active.sort(key=lambda a: (order[a["status"]], a["name"].lower()))
    # today / 24h / 7d from the transfer + rate logs
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    week = state.transfers_since(now - 7 * 86400)
    def _sum(since):
        done = [t for t in week if t["ts"] >= since and t["ok"]]
        return {"n": len(done), "bytes_h": _human(sum(t["size"] for t in done)),
                "failed": sum(1 for t in week if t["ts"] >= since and not t["ok"])}
    day_rates = state.rate_since(now - 86400)
    busy = [a for _, a, _ in day_rates if a > 1024 * 1024]  # minutes actually transferring
    left = sum(a["size"] for a in active)
    recent = [dict(t, size_h=_human(t["size"]), when=_ago(t["ts"]),
                   bps=t["size"] / t["seconds"] if t["seconds"] > 0 else None)
              for t in week[:8]]
    try:
        du = shutil.disk_usage("/data")
        disk = {"free_h": _human(du.free), "total_h": _human(du.total),
                "pct": round(du.used * 100 / du.total)}
    except OSError:
        disk = None
    return {
        "request": request, "profiles": cfg.profiles,
        "protocol": _protocol_label(),
        "speed_unit": _speed_unit(request),
        "rate_bps": engine.rate_bps,
        "conns": conns, "rtt": rtt, "rtt_probed": probed,
        "active": active, "host": cfg.seedbox.host,
        "n_down": sum(1 for a in active if a["status"] == "downloading"),
        "n_queued": sum(1 for a in active if a["status"] == "queued"),
        "n_paused": sum(1 for a in active if a["status"] == "paused"),
        "left_h": _human(left),
        "eta": _dur(left / engine.rate_bps) if left and engine.rate_bps > 256 * 1024 else "",
        "today": _sum(midnight), "week": _sum(now - 7 * 86400),
        "avg_active_bps": sum(busy) / len(busy) if busy else None,
        "peak24_bps": max((pk for _, _, pk in day_rates), default=engine.peak_bps),
        "recent": recent, "disk": disk,
        "seedbox": engine.seedbox, "last_scan": _ago(engine.last_scan),
        "parallel": cfg.transfer.parallel_files,
        "segments": cfg.transfer.segments_per_file,
    }


@app.get("/network", response_class=HTMLResponse)
def network_page(request: Request):
    return templates.TemplateResponse("network.html", _net_ctx(request))


@app.get("/partial/netstats", response_class=HTMLResponse)
def partial_netstats(request: Request):
    return templates.TemplateResponse("_netstats.html", _net_ctx(request))


@app.get("/health")
def health():
    return {"status": "ok", "version": os.environ.get("FETCHARR_VERSION", "dev"),
            "profiles": [p.name for p in cfg.profiles]}
