# fetcharr

Sync media from a remote seedbox to your own storage: fast over long, high-latency
links, from one mobile-friendly web UI. A lighter, single-instance take on
[seedsync](https://github.com/nitrobass24/seedsync): one container handles **all** your
categories (Movies, TV, Files, …) instead of one per category.

## Features

- **Browse by title:** each profile (Movies, TV, …) lists the top-level folders on the
  seedbox, with what's new, what you already have, and what's in flight. Search, plus a
  "to download" filter (the default) that hides what you already own.
- **Fast transfers:** big files are split across several HTTPS connections at once
  (`lftp pget -n`, needs HTTP Range support), several files run in parallel, and the
  link is TCP-tuned (BBR, sized buffers). Falls back to SFTP when HTTPS isn't available.
- **Pause, resume, stop:** per file or per title. Downloads in progress **continue after
  a restart or redeploy** from where they stopped instead of starting over.
- **Auto-sync:** star a title or add a wildcard pattern (`star*`, `*2160p*`) and new
  files are pulled as they appear.
- **Knows your library:** a download history plus a one-off library import recognise
  what you already have under any file name, so it isn't fetched twice. Spots
  **upgrades** (higher resolution, a modern codec that saves space, AVI/XviD to
  replace) and offers to replace the old copy.
- **Follows the seedbox:** hourly scans (or **Rescan**) pick up new files and drop ones
  the seedbox has removed; a scan is a single remote `find`, so it takes seconds.
  Extra seedbox folders can be merged into a profile.
- **Covers and ratings:** posters, IMDb ratings and Rotten Tomatoes scores for Movies and
  TV via [OMDb](https://www.omdbapi.com/), fetched and cached server-side
  (with Plex as a poster fallback when a Plex token is set). Click a
  cover to pick the right title by hand when the automatic match is wrong.
- **Plex:** after a download lands, Plex is asked to scan just that folder, so new
  titles appear within seconds even when Plex reads the library over the network.
- **Live status:** a header badge on every page (throughput, active / queued, seedbox
  reachability), and a Network page with a throughput graph (15 min to 7 days),
  queue ETA, daily totals, disk space, latency and retransmits.

## Quick start

```bash
git clone <this repo> fetcharr && cd fetcharr
cp config/config.example.yml config/config.yml
cp config/.env.example config/.env
# 1. edit config/config.yml: seedbox host, username, paths, profiles
# 2. put your seedbox SSH private key at config/id_seedbox
# 3. fill in config/.env (HTTPS credentials; optional OMDb key and Plex token)

mkdir -p data                         # dev: downloads land in ./data
docker compose up --build -d
```

Open `http://<host>:8080`. To write straight into your media library, point the
`/data` volume at it: `DATA_DIR=/path/to/media docker compose up -d`.

The container uses host networking, so `lftp` uses the host's TCP stack; tune the host
for long fat pipes (see `infra/05-productionize.sh` for the sysctl settings).

## Configuration

Everything host-specific lives in `config/`. Those files are git-ignored, and the code
has no hardcoded hosts, paths or keys:

| File | What |
|---|---|
| `config/config.yml` | seedbox host and paths, profiles, transfer tuning, Plex URL ([example](config/config.example.yml), every field documented) |
| `config/.env` | secrets only: `HTTPS_USER` / `HTTPS_PASS`, `OMDB_API_KEY`, `PLEX_TOKEN` ([example](config/.env.example)) |
| `config/id_seedbox` | SSH private key for SFTP scans (and SFTP transfers) |

Key ideas:

- **profiles:** each maps a seedbox `remote_path` (plus optional `extra_paths`) to a
  `local_path` under `/data`, with its own `auto_sync`. A profile's kind (movie / TV /
  generic) is inferred from its name or set with `kind:`.
- **HTTPS channel:** `https.base_url` must serve the same tree as SFTP;
  `https.strip_prefix` maps an SFTP path onto it.
- **Speed vs politeness:** total connections = `parallel_files × segments_per_file`.
  Keep that within what your seedbox allows.
- **Ownership:** downloaded files are chowned to `app.write_uid` / `write_gid` so Plex
  and other apps can read them.

## Security

- **The web UI has no login.** Anyone who can reach port 8080 can browse your seedbox
  listing and start, stop or delete downloads. Keep it on a trusted LAN, or put it
  behind a reverse proxy that adds authentication.
- Secrets stay server-side: the HTTPS password reaches `lftp` on stdin (never the
  process list), and it is redacted from stored error messages.
- **Replace** deletes the old copy of a title from your library, only after the new one
  has landed, and only inside a profile's `local_path`. Auto-sync never deletes.

## How it works

```
seedbox ──SSH `find`──▶ scanner ──▶ SQLite (files, history, rules, metadata)
        ──HTTPS pget──▶ workers ──▶ /data/<profile>/… ──▶ Plex partial scan
                            ▲
FastAPI + htmx UI ──────────┘  (queue / pause / resume / stop, auto-sync rules)
```

- `backend/seedbox.py`: SSH/SFTP scanning, HTTPS path mapping
- `backend/transfer.py`: lftp scripts (segmented HTTPS / SFTP), resume, redaction
- `backend/engine.py`: scheduler, workers, auto-sync, pause/stop, restart recovery
- `backend/items.py`, `media.py`: grouping into titles, media keys, upgrade rules
- `backend/metadata.py`, `plex.py`: OMDb covers and ratings, Plex partial scans
- `backend/main.py` + `templates/`: the web UI

Resuming relies on lftp's `<file>.lftp-pget-status`. lftp preallocates the full file
size up front, so fetcharr never judges a download complete by its size, and only
continues one when that status file exists.

## Deploying to a VM (example)

`infra/` holds the scripts used to run fetcharr on a Proxmox VE VM. They're examples:
every setting is an environment variable with a neutral default.

| Script | Does |
|---|---|
| `01-create-vm.sh` | Debian 13 cloud-init VM on a Proxmox host |
| `02-provision-vm.sh` | Docker, guest agent, app folders |
| `03-probe-seedbox.sh` | checks SSH key auth and whether HTTPS honours Range requests |
| `04-deploy.sh` | ships the repo plus your `config/` over SSH, rebuilds and restarts |
| `05-productionize.sh` | virtiofs-mounts a host media folder into the VM, applies TCP tuning |

## License

[MIT](LICENSE)
