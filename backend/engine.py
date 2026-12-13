"""Background engine: periodic scans, rule-based auto-sync, and transfer workers.

Auto-sync queues a file only when its top-level item is pinned or matches a
pattern, the file is stable, and it is NOT already in the download history.
Every completed download is recorded in history so re-added releases are not
pulled again.
"""
from __future__ import annotations

import os
import collections
import queue
import shutil
import signal
import threading
import time
from typing import List, Optional

from . import media, metadata
from .plex import Plex
from .config import Config, Profile
from .items import build_items
from .seedbox import scan_profile
from .state import State
from .transfer import STATUS_SUFFIX, download, real_size


class Engine:
    def __init__(self, cfg: Config, state: State):
        self.cfg = cfg
        self.state = state
        self.plex = Plex(cfg)
        self.q: "queue.Queue[int]" = queue.Queue()
        self._stop = threading.Event()
        # persisted, so a restart doesn't trigger a rescan before the next one is due
        self.last_scan: float = float(state.get_meta("last_scan", "0") or 0)
        self.scanning: bool = False
        self.scan_started: float = 0.0
        self._scan_lock = threading.Lock()
        self.importing: bool = False
        self.fetching_meta: bool = False
        self._meta_lock = threading.Lock()
        self.covers_dir = os.path.join(os.path.dirname(os.path.abspath(cfg.app.state_db)), "covers")
        self._delete_after: dict = {}  # file_id -> old library path to remove once replaced
        # throughput measured from the VM's inbound network counters
        self.rate_bps: float = 0.0
        self._rx_prev = (time.time(), 0)
        self.rate_hist = collections.deque(maxlen=1800)  # (ts, bps) every 2s = last hour
        self.peak_bps: float = 0.0                       # since start
        self._dl_started: dict = {}                      # file_id -> time downloading began
        self._procs: dict = {}                           # file_id -> running lftp (Popen)
        self._stopping: set = set()                      # file_ids the user stopped
        # seedbox reachability, probed in the background (no page waits on it)
        self.seedbox = {"ok": None, "rtt_ms": None, "checked": 0.0}

    def start(self) -> None:
        requeue = self.state.restore_active()  # downloads survive restarts / deploys
        for fid in requeue:
            self.q.put(fid)
        if requeue:
            print(f"[restore] re-queued {len(requeue)} download(s) to continue", flush=True)
        self._rekey_history()
        self._backfill_history()
        for _ in range(max(1, self.cfg.transfer.parallel_files)):
            threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._scheduler, daemon=True).start()
        threading.Thread(target=self._rate_sampler, daemon=True).start()
        threading.Thread(target=self._seedbox_probe, daemon=True).start()
        threading.Thread(target=self.plex.run, args=(self._stop,), daemon=True).start()
        self.start_metadata()  # fill in anything missing since the last run

    @staticmethod
    def _rx_bytes() -> int:
        total = 0
        try:
            with open("/proc/net/dev") as fh:
                for line in fh:
                    if ":" not in line:
                        continue
                    iface, data = line.split(":", 1)
                    if iface.strip() == "lo":
                        continue
                    total += int(data.split()[0])  # rx_bytes column
        except OSError:
            pass
        return total

    def _rate_sampler(self) -> None:
        """Every 2s: current rate + the last hour in memory; per-minute avg/peak to
        SQLite (7 days) so the graph survives restarts."""
        self._rx_prev = (time.time(), self._rx_bytes())
        minute, samples = int(time.time() // 60 * 60), []
        while not self._stop.is_set():
            self._stop.wait(2)
            now, rx = time.time(), self._rx_bytes()
            dt = now - self._rx_prev[0]
            if dt > 0:
                self.rate_bps = max(0.0, (rx - self._rx_prev[1]) / dt)
            self._rx_prev = (now, rx)
            self.rate_hist.append((now, self.rate_bps))
            self.peak_bps = max(self.peak_bps, self.rate_bps)
            m = int(now // 60 * 60)
            if m != minute:
                if samples:
                    try:
                        self.state.add_rate(minute, sum(samples) / len(samples), max(samples))
                    except Exception as e:
                        print(f"[rate] {e}", flush=True)
                minute, samples = m, []
            samples.append(self.rate_bps)

    def _seedbox_probe(self) -> None:
        from . import netstats
        port = 443 if self.cfg.seedbox.https.enabled else self.cfg.seedbox.ssh_port
        while not self._stop.is_set():
            rtt = netstats.probe_rtt(netstats.resolve(self.cfg.seedbox.host), port)
            self.seedbox = {"ok": rtt is not None, "rtt_ms": rtt, "checked": time.time()}
            self._stop.wait(30)

    def stop(self) -> None:
        self._stop.set()

    def _profile(self, name: str) -> Optional[Profile]:
        return next((p for p in self.cfg.profiles if p.name == name), None)

    def import_library(self) -> None:
        from .library import import_all
        self.importing = True
        try:
            res = import_all(self.cfg, self.state)
            print(f"[library] imported history entries: {res}", flush=True)
        finally:
            self.importing = False

    # --- history ----------------------------------------------------------
    def _record_history(self, f: dict) -> None:
        prof = self._profile(f["profile"])
        if not prof:
            return
        kind = prof.kind_resolved()
        top = f["rel_path"].split("/", 1)[0]
        key = media.compute_key(kind, top, f["rel_path"])
        min_bytes = self.cfg.transfer.segment_min_mb * 1024 * 1024
        if not key or not media.is_media_file(f["rel_path"], f["size"], min_bytes):
            return
        res, src, rank = media.parse_quality(f["rel_path"])
        self.state.add_history(key, f["profile"], f["rel_path"], res, src, rank,
                               f["size"], f.get("local_path"))

    HISTORY_KEY_VERSION = "2"   # 2: a number in a movie title is no longer taken as its year

    def _rekey_history(self) -> None:
        """One-off: bring stored dedupe keys in line with the current media.compute_key."""
        if self.state.get_meta("history_key_version") == self.HISTORY_KEY_VERSION:
            return
        kinds = {p.name: p.kind_resolved() for p in self.cfg.profiles}
        def key_for(profile: str, name: str):
            kind = kinds.get(profile)
            return media.compute_key(kind, name.split("/", 1)[0], name) if kind else None
        n = self.state.rekey_history(key_for)
        self.state.set_meta("history_key_version", self.HISTORY_KEY_VERSION)
        if n:
            print(f"[history] re-keyed {n} entr{'y' if n == 1 else 'ies'} (title/year parsing)", flush=True)

    def _backfill_history(self) -> None:
        """Seed history from files already downloaded (e.g. before this feature)."""
        for prof in self.cfg.profiles:
            for f in self.state.list_files(prof.name, status="local"):
                self._record_history(f)

    # --- queue / workers --------------------------------------------------
    # --- pause / resume / stop (per file) -------------------------------------
    def _signal(self, fid: int, sig) -> bool:
        p = self._procs.get(fid)
        if not p or p.poll() is not None:
            return False
        try:
            os.killpg(p.pid, sig)  # lftp runs in its own process group
            return True
        except ProcessLookupError:
            return False

    def pause(self, fid: int) -> bool:
        """Freeze a running download in place (it keeps its slot; lftp reconnects on
        resume and the file comes out byte-identical), or hold a queued one."""
        f = self.state.get_file(fid)
        if not f:
            return False
        if f["status"] == "downloading" and self._signal(fid, signal.SIGSTOP):
            self.state.set_status(fid, "paused", bytes_done=f["bytes_done"])
            return True
        if f["status"] == "queued":  # never started: the worker skips it when dequeued
            self.state.set_status(fid, "paused")
            return True
        return False

    def resume(self, fid: int) -> bool:
        f = self.state.get_file(fid)
        if not f or f["status"] != "paused":
            return False
        if fid in self._procs:  # frozen mid-transfer
            self._signal(fid, signal.SIGCONT)
            self.state.set_status(fid, "downloading", bytes_done=f["bytes_done"])
            return True
        self.state.set_status(fid, "queued")
        self.q.put(fid)
        return True

    def stop(self, fid: int) -> bool:
        """Cancel: end the transfer, delete the partial file, back to 'remote'."""
        f = self.state.get_file(fid)
        if not f:
            return False
        if fid in self._procs:
            self._stopping.add(fid)
            self._signal(fid, signal.SIGCONT)   # a frozen process can't act on TERM
            self._signal(fid, signal.SIGTERM)
            threading.Timer(10, self._signal, (fid, signal.SIGKILL)).start()
            return True
        if f["status"] in ("queued", "paused"):
            self._remove_partial(f)  # paused before a restart: its partial is on disk
            self.state.set_status(f["id"], "remote", bytes_done=0)
            return True
        return False

    def _local_path(self, f: dict) -> Optional[str]:
        prof = self._profile(f["profile"])
        return os.path.join(prof.local_path, f["rel_path"]) if prof else None

    def has_partial(self, f: dict) -> bool:
        local = self._local_path(f)
        return bool(local and os.path.exists(local + STATUS_SUFFIX))

    def _remove_partial(self, f: dict) -> None:
        local = self._local_path(f)
        if not local or not os.path.exists(local + STATUS_SUFFIX):
            return  # no status file = not ours mid-transfer; never delete a library file
        for leftover in (local, local + STATUS_SUFFIX):
            try:  # lftp preallocates, so the partial looks full size: always delete
                os.remove(leftover)
            except OSError:
                pass
        self._discard_partial(local, f["size"])  # tidies the now-empty folder

    def item_files(self, profile: str, item_name: str, statuses) -> List[int]:
        return [f["id"] for f in self.state.list_files(profile)
                if f["status"] in statuses
                and (f["rel_path"] == item_name or f["rel_path"].startswith(item_name + "/"))]

    def queue_file(self, file_id: int) -> bool:
        f = self.state.get_file(file_id)
        if not f or f["status"] not in ("remote", "failed"):
            return False
        self.state.set_status(file_id, "queued")
        self.q.put(file_id)
        return True

    def queue_item(self, profile: str, item_name: str, which: str = "new") -> int:
        """Queue an item's files. "auto": never-downloaded files only (auto-sync).
        "new": those plus files downloaded before but since deleted (Download button).
        "all": every not-local file."""
        for it in build_items(self.cfg, self.state, profile):
            if it.name == item_name:
                ids = {"auto": it.eligible_ids,
                       "new": it.eligible_ids + it.redownload_ids}.get(which, it.manual_ids)
                return sum(1 for fid in ids if self.queue_file(fid))
        return 0

    def queue_upgrade(self, profile: str, item_name: str) -> int:
        """Download the better copy, then delete the old one it replaces."""
        prof = self._profile(profile)
        if not prof:
            return 0
        kind = prof.kind_resolved()
        for it in build_items(self.cfg, self.state, profile):
            if it.name != item_name or not it.upgrade:
                continue
            old_path = None
            if kind == "movie":
                key = media.compute_key("movie", it.name, it.name)
                det = self.state.history_detail(key) if key else None
                old_path = det.get("local_path") if det else None
            n = 0
            for fid in it.manual_ids:
                if self.queue_file(fid):
                    if old_path:
                        self._delete_after[fid] = old_path
                    n += 1
            return n
        return 0

    def _safe_delete(self, old_path: str, new_path: str) -> None:
        try:
            if not old_path or os.path.abspath(old_path) == os.path.abspath(new_path):
                return
            if not os.path.isfile(old_path):
                return
            roots = [os.path.abspath(p.local_path) + os.sep for p in self.cfg.profiles]
            if not any(os.path.abspath(old_path).startswith(r) for r in roots):
                return  # never delete outside a profile's library path
            os.remove(old_path)
            print(f"[upgrade] replaced — deleted old copy: {old_path}", flush=True)
            old_dir = os.path.dirname(os.path.abspath(old_path))
            root = next(r for r in roots if old_dir.startswith(r) or old_dir + os.sep == r)
            if old_dir + os.sep != root:
                try:
                    os.rmdir(old_dir)  # only if the delete left it empty
                except OSError:
                    pass
            # let Plex drop the old copy (its folder may differ from the new one's)
            top = os.path.relpath(old_dir, root).split(os.sep)[0]
            self.plex.touch(root.rstrip(os.sep), root + top if top != "." else root.rstrip(os.sep))
        except OSError as e:
            print(f"[upgrade] delete failed for {old_path}: {e}", flush=True)

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                fid = self.q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self._download(fid)
            except Exception as e:
                self.state.set_status(fid, "failed", error=repr(e))
            finally:
                self.q.task_done()

    def _download(self, fid: int) -> None:
        f = self.state.get_file(fid)
        if not f or f["status"] != "queued":
            return  # paused or stopped while it waited in the queue
        prof = self._profile(f["profile"])
        if not prof:
            return
        local = os.path.join(prof.local_path, f["rel_path"])
        # disk-space guard: never fill the target volume (keep a 512MB margin)
        try:
            free = shutil.disk_usage(prof.local_path).free
            # a resumed file already holds its full size on disk (lftp preallocates)
            need = 0 if os.path.exists(local + STATUS_SUFFIX) else f["size"]
            if need + 512 * 1024 * 1024 > free:
                self.state.set_status(
                    fid, "failed",
                    error=f"insufficient disk space: need {f['size']:,} B, {free:,} B free")
                return
        except OSError:
            pass
        self.state.set_status(fid, "downloading", local_path=local, bytes_done=0)
        started = self._dl_started[fid] = time.time()
        try:
            self._finish(fid, f, prof, local, started)
        finally:
            self._dl_started.pop(fid, None)
            self._procs.pop(fid, None)
            self._stopping.discard(fid)

    def _finish(self, fid: int, f: dict, prof: Profile, local: str, started: float) -> None:
        resume = os.path.exists(local + STATUS_SUFFIX)
        if resume:
            print(f"[resume] {f['rel_path']} continuing from saved position", flush=True)
        rc, out = download(
            self.cfg, f["remote_path"], local, f["size"],
            self.cfg.transfer.data_channel,
            on_start=lambda p: self._procs.__setitem__(fid, p),
            resume=resume,
        )
        if fid in self._stopping:  # cancelled by the user: clean up, not a failure
            self._delete_after.pop(fid, None)
            for leftover in (local, local + STATUS_SUFFIX):
                try:  # lftp preallocates, so a cancelled file looks full size: always delete
                    os.remove(leftover)
                except OSError:
                    pass
            self._discard_partial(local, f["size"])  # tidies the now-empty folder
            self.state.set_status(fid, "remote", bytes_done=0)
            print(f"[stop] {f['rel_path']} cancelled", flush=True)
            return
        ok = rc == 0 and real_size(local) >= f["size"] > 0
        try:
            self.state.log_transfer(f["profile"], f["rel_path"].rsplit("/", 1)[-1],
                                    f["size"], time.time() - started, ok)
        except Exception as e:
            print(f"[stats] {e}", flush=True)
        if ok:
            try:
                os.chown(local, self.cfg.app.write_uid, self.cfg.app.write_gid)
            except OSError:
                pass
            self.state.set_status(fid, "local", local_path=local, bytes_done=f["size"])
            self._record_history(self.state.get_file(fid))
            # ask Plex to scan this item's folder (batched; Movies/X or TV/Show)
            top = f["rel_path"].split("/", 1)[0] if "/" in f["rel_path"] else ""
            self.plex.touch(prof.local_path, os.path.join(prof.local_path, top) if top else prof.local_path)
            old = self._delete_after.pop(fid, None)
            if old:
                self._safe_delete(old, local)
        elif "404 Not Found" in (out or ""):
            # removed from the seedbox since the last scan (it clears space over
            # time): drop it from the list instead of showing a failure
            self._delete_after.pop(fid, None)
            self._remove_partial(f)
            self._discard_partial(local, f["size"])
            self.state.delete_file(fid)
            print(f"[gone] {f['rel_path']} no longer on the seedbox", flush=True)
        else:
            self._delete_after.pop(fid, None)  # keep the old copy if the new one failed
            self.state.set_status(fid, "failed", error=(out[-800:] if out else f"rc={rc}"))

    @staticmethod
    def _discard_partial(local: str, size: int) -> None:
        """Remove a never-completed download and its now-empty folder."""
        try:
            if os.path.exists(local) and real_size(local) < size:
                os.remove(local)
            os.rmdir(os.path.dirname(local))  # only succeeds if empty
        except OSError:
            pass

    # --- scanning / auto-sync --------------------------------------------
    def _scheduler(self) -> None:
        # Scan on a schedule measured from the last *completed* scan (manual ones count),
        # not from process start.
        while not self._stop.is_set():
            due_in = self.last_scan + self.cfg.scanner.interval_seconds - time.time()
            if due_in > 0:
                self._stop.wait(min(due_in, 60))
                continue
            self.scan_all()

    def scan_all(self) -> None:
        if not self._scan_lock.acquire(blocking=False):
            return  # a scan is already running
        self.scanning = True
        self.scan_started = time.time()
        try:
            for prof in self.cfg.profiles:
                try:
                    scan_profile(self.cfg, prof, self.state)
                    self._reconcile(prof)
                    self._auto_sync(prof)
                except Exception as e:
                    print(f"[scan] {prof.name}: {e}", flush=True)
            self._refresh_history()
        finally:
            self.scanning = False
            self.last_scan = time.time()
            self.state.set_meta("last_scan", str(self.last_scan))
            self._scan_lock.release()
        self.start_metadata()

    def start_metadata(self) -> None:
        threading.Thread(target=self._refresh_metadata, daemon=True).start()

    def _refresh_metadata(self) -> None:
        """Covers + ratings for Movies/TV items (Files has none)."""
        if not self._meta_lock.acquire(blocking=False):
            return
        self.fetching_meta = True
        try:
            wanted = {}
            for prof in self.cfg.profiles:
                kind = prof.kind_resolved()
                if kind in ("movie", "tv"):
                    names = sorted({f["rel_path"].split("/", 1)[0]
                                    for f in self.state.list_files(prof.name)})
                    wanted[prof.name] = (kind, names)
            res = metadata.refresh(self.state, wanted, self.covers_dir)
            print(f"[meta] {res}", flush=True)
        except Exception as e:
            print(f"[meta] {e}", flush=True)
        finally:
            self.fetching_meta = False
            self._meta_lock.release()

    def _refresh_history(self) -> None:
        try:
            res = self.state.refresh_history_presence([p.local_path for p in self.cfg.profiles])
            print(f"[history] {res}", flush=True)
        except Exception as e:
            print(f"[history] {e}", flush=True)

    def _reconcile(self, prof: Profile) -> None:
        for f in self.state.list_files(prof.name):
            if f["status"] not in ("remote", "local"):
                continue
            local = os.path.join(prof.local_path, f["rel_path"])
            present = real_size(local) >= f["size"] > 0
            if present and f["status"] == "remote":
                self.state.set_status(f["id"], "local", local_path=local,
                                      bytes_done=f["size"])
                self._record_history(self.state.get_file(f["id"]))
            elif not present and f["status"] == "local":
                self.state.set_status(f["id"], "remote", bytes_done=0)  # removed externally

    def _auto_sync(self, prof: Profile) -> None:
        stable_age = self.cfg.scanner.stable_seconds
        now = time.time()
        for it in build_items(self.cfg, self.state, prof.name):
            if not it.auto:
                continue
            for fid in it.eligible_ids:
                f = self.state.get_file(fid)
                if f and f["status"] == "remote" and (now - f["mtime"]) >= stable_age:
                    self.queue_file(fid)
