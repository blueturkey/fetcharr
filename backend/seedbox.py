"""Seedbox access: SFTP directory scan + path mapping between SFTP and HTTPS."""
from __future__ import annotations

import shlex
import socket
import stat
from typing import Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import paramiko

from .config import Config, Profile
from .state import State


# --- path mapping ---------------------------------------------------------
def _rel_after_prefix(cfg: Config, remote_path: str) -> str:
    prefix = cfg.seedbox.https.strip_prefix.rstrip("/")
    if prefix and remote_path.startswith(prefix):
        return remote_path[len(prefix):].lstrip("/")
    return remote_path.lstrip("/")


def https_base(cfg: Config) -> str:
    u = urlsplit(cfg.seedbox.https.base_url)
    return f"{u.scheme}://{u.netloc}"


def https_server_path(cfg: Config, remote_path: str) -> str:
    """The (decoded) URL path on the HTTPS host for a given SFTP absolute path."""
    base_path = urlsplit(cfg.seedbox.https.base_url).path.rstrip("/")
    return f"{base_path}/{_rel_after_prefix(cfg, remote_path)}"


# --- SFTP scan -------------------------------------------------------------
def _load_key(path: str):
    for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return cls.from_private_key_file(path)
        except paramiko.SSHException:
            continue
    raise paramiko.SSHException(f"could not load private key {path}")


CONNECT_TIMEOUT = 30    # TCP connect + SSH handshake/auth
READ_TIMEOUT = 300      # silence on an open channel; a full `find` takes seconds


def _connect(cfg: Config):
    """A silently dead connection (NAT/state loss) once left a scan blocked in
    recv() for six days, and no scan ran after it. Every step now times out."""
    key = _load_key(cfg.seedbox.ssh_key)
    sock = socket.create_connection((cfg.seedbox.host, cfg.seedbox.ssh_port),
                                    timeout=CONNECT_TIMEOUT)
    transport = paramiko.Transport(sock)
    transport.banner_timeout = transport.auth_timeout = CONNECT_TIMEOUT
    transport.connect(username=cfg.seedbox.username, pkey=key)
    transport.set_keepalive(30)
    sftp = paramiko.SFTPClient.from_transport(transport)
    sftp.get_channel().settimeout(READ_TIMEOUT)
    return sftp, transport


def _find(transport, root: str) -> Optional[List[Tuple[str, int, int]]]:
    """List every file under root with ONE remote `find` (seconds, vs ~1 round trip
    per directory for an SFTP walk at ~320 ms each). None if the shell refuses."""
    try:
        ch = transport.open_session(timeout=CONNECT_TIMEOUT)
        ch.settimeout(READ_TIMEOUT)  # recv() raises socket.timeout instead of waiting forever
        ch.exec_command("find %s -type f -printf '%%s %%T@ %%P\\0'" % shlex.quote(root))
        chunks = []
        while True:
            data = ch.recv(1 << 20)
            if not data:
                break
            chunks.append(data)
        if ch.recv_exit_status() != 0:
            return None
    except paramiko.SSHException:
        return None
    out = []
    for rec in b"".join(chunks).split(b"\0"):
        if not rec:
            continue
        size, mtime, rel = rec.decode("utf-8", "surrogateescape").split(" ", 2)
        out.append((f"{root}/{rel}", int(size), int(float(mtime))))
    return out


def _walk(sftp, root: str) -> Iterator[Tuple[str, int, int]]:
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = sftp.listdir_attr(d)
        except IOError:
            continue
        for e in entries:
            full = f"{d.rstrip('/')}/{e.filename}"
            if stat.S_ISDIR(e.st_mode):
                stack.append(full)
            elif stat.S_ISREG(e.st_mode):
                yield full, int(e.st_size or 0), int(e.st_mtime or 0)


def _list_root(sftp, transport, spec: str):
    """Yield (full, rel, size, mtime) for one root. "dir/*" drops the first level
    under dir, so dir/<group>/<Movie>/f.mkv is listed as <Movie>/f.mkv."""
    flatten = spec.rstrip("/").endswith("/*")
    root = spec.rstrip("/")[:-2] if flatten else spec.rstrip("/")
    files = _find(transport, root)
    if files is None:  # no shell access: fall back to the slow SFTP walk
        files = list(_walk(sftp, root))
    for full, size, mtime in files:
        rel = full[len(root):].lstrip("/")
        if flatten:
            if "/" not in rel:
                continue  # loose file beside the group folders
            rel = rel.split("/", 1)[1]
        yield full, rel, size, mtime


def scan_profile(cfg: Config, profile: Profile, state: State) -> int:
    sftp, transport = _connect(cfg)
    try:
        files = []
        for spec in [profile.remote_path] + list(profile.extra_paths):
            files.extend(_list_root(sftp, transport, spec))
        state.sync_files(profile.name, files)
        return len(files)
    finally:
        transport.close()
