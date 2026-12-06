"""Transfer engine: drive lftp to pull a file, segmented over HTTPS or via SFTP.

Note: lftp preallocates (fallocate) the output file to its full length and emits
no progress when its output is piped, so neither file size nor lftp output can
report intra-file progress. Throughput is measured from network counters instead
(see engine), and progress is tracked at file granularity.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Callable, Optional, Tuple

from .config import Config
from .seedbox import https_base, https_server_path


def real_size(path: str) -> int:
    try:
        return os.stat(path).st_blocks * 512
    except OSError:
        return 0


# Fixed per-socket receive buffer (4 MB ≈ 12 MB/s per connection at 320 ms RTT).
# pget leaves its first connection open but unread once the file is split; with
# autotuned buffers each one soaked up to 64 MB and starved the whole VM.
SOCKET_BUFFER = 4 * 1024 * 1024


def _quote(s: str) -> str:
    """Quote a value for lftp's command parser."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _lftp_https(cfg: Config, server_path: str, local_path: str, segments: int) -> str:
    https = cfg.seedbox.https
    # The script (credentials included) goes to lftp on stdin, never argv where `ps` shows it.
    return (
        "set dns:order 'inet'\n"            # prefer IPv4 (seedbox is dual-stack; VM has no v6 route)
        "set ssl:verify-certificate true\n"
        "set net:timeout 20\nset net:max-retries 3\n"
        "set net:reconnect-interval-base 5\n"
        f"set net:socket-buffer {SOCKET_BUFFER}\n"
        "set xfer:clobber on\n"            # a retry overwrites its own partial file
        f"open -u {_quote(https.user or '')},{_quote(https.password or '')} {https_base(cfg)}\n"
        f"pget -n {segments} {_quote(server_path)} -o {_quote(local_path)}\n"
        "bye\n"
    )


def _lftp_sftp(cfg: Config, remote_path: str, local_path: str, segments: int) -> str:
    sb = cfg.seedbox
    connect_prog = (
        f"ssh -a -x -i {sb.ssh_key} -p {sb.ssh_port} "
        "-o StrictHostKeyChecking=accept-new -o BatchMode=yes"
    )
    return (
        "set dns:order 'inet'\n"            # prefer IPv4
        f"set sftp:connect-program {_quote(connect_prog)}\n"
        "set net:timeout 20\nset net:max-retries 3\n"
        f"set net:socket-buffer {SOCKET_BUFFER}\n"
        "set xfer:clobber on\n"            # a retry overwrites its own partial file
        f"open -u {_quote(sb.username)}, sftp://{sb.host}:{sb.ssh_port}\n"
        f"pget -n {segments} {_quote(remote_path)} -o {_quote(local_path)}\n"
        "bye\n"
    )


STATUS_SUFFIX = ".lftp-pget-status"


def download(cfg: Config, remote_path: str, local_path: str, total_size: int,
             channel: str, on_start: Optional[Callable] = None,
             resume: bool = False) -> Tuple[int, str]:
    """on_start(proc) gets the running lftp (own process group), so the engine
    can pause it (SIGSTOP/SIGCONT on the group) or stop it."""
    os.makedirs(os.path.dirname(local_path), exist_ok=True)

    use_https = channel == "https" or (channel == "auto" and cfg.seedbox.https.enabled)
    segments = cfg.transfer.segments_per_file
    if total_size < cfg.transfer.segment_min_mb * 1024 * 1024:
        segments = 1  # not worth segmenting a small file

    if use_https:
        script = _lftp_https(cfg, https_server_path(cfg, remote_path), local_path, segments)
    else:
        script = _lftp_sftp(cfg, remote_path, local_path, segments)
    # lftp saves each segment's position to <file>.lftp-pget-status; `pget -c`
    # continues from it. Tested: 12 hard kills (as a restart does) across 4 files,
    # every resumed file byte-identical (MD5) to the seedbox copy. Never use -c
    # without that file: lftp preallocates, so a partial looks complete by size.
    script = script.replace("set xfer:clobber on\n", "set xfer:clobber on\nset pget:save-status 5s\n")
    if resume:
        script = script.replace("pget -n ", "pget -c -n ")

    p = subprocess.Popen(["lftp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    if on_start:
        on_start(p)
    out, _ = p.communicate(script.encode())
    return p.returncode, redact(cfg, (out or b"").decode("utf-8", "replace"))


def redact(cfg: Config, text: str) -> str:
    """lftp echoes redirect URLs with user:password@ in them; never store that."""
    pwd = cfg.seedbox.https.password
    if pwd:
        text = text.replace(pwd, "***")
    return re.sub(r"//([^/:@\s]+):[^@\s]*@", r"//\1:***@", text)
