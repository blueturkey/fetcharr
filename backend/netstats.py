"""Live network telemetry to the seedbox, read from the kernel's TCP stats.

Uses `ss -ti` (iproute2) against the seedbox IP to get real per-socket smoothed
RTT and retransmitted-segment counts. The container runs with host networking,
so these are the VM's actual connections.
"""
from __future__ import annotations

import re
import socket
import subprocess
import time
from typing import Dict, Optional

_RE_RTT = re.compile(r"rtt:([\d.]+)/")
_RE_RETRANS = re.compile(r"retrans:\d+/(\d+)")
_RE_DSEGS = re.compile(r"data_segs_out:(\d+)")

_ip_cache: Dict[str, tuple] = {}


def resolve(host: str) -> Optional[str]:
    hit = _ip_cache.get(host)
    if hit and time.time() - hit[1] < 300:
        return hit[0]
    try:
        ip = socket.gethostbyname(host)
        _ip_cache[host] = (ip, time.time())
        return ip
    except OSError:
        return None


def connections(ip: Optional[str], timeout: int = 5) -> Dict:
    if not ip:
        return {"available": False}
    try:
        out = subprocess.run(
            ["ss", "-tinH", "dst", ip],
            capture_output=True, text=True, timeout=timeout,
        ).stdout
    except Exception:
        return {"available": False}

    n = 0
    rtts = []
    retrans = 0
    segs = 0
    for line in out.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            n += 1  # a socket row (info is on indented continuation lines)
        m = _RE_RTT.search(line)
        if m:
            rtts.append(float(m.group(1)))
        mr = _RE_RETRANS.search(line)
        if mr:
            retrans += int(mr.group(1))
        md = _RE_DSEGS.search(line)
        if md:
            segs += int(md.group(1))

    return {
        "available": True,
        "connections": n,
        "avg_rtt_ms": (sum(rtts) / len(rtts)) if rtts else None,
        "retrans": retrans,
        "segs": segs,
        "loss_pct": (retrans / segs * 100) if segs else None,
    }


def probe_rtt(ip: Optional[str], port: int, timeout: float = 4.0) -> Optional[float]:
    """TCP-connect round-trip time in ms — a latency reading even when idle."""
    if not ip:
        return None
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    t0 = time.time()
    try:
        s.connect((ip, port))
        return (time.time() - t0) * 1000
    except OSError:
        return None
    finally:
        s.close()
