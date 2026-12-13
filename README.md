# fetcharr

Sync media from a remote seedbox to your own storage: fast over long, high-latency
links, from one mobile-friendly web UI. A lighter, single-instance take on
[seedsync](https://github.com/nitrobass24/seedsync): one container handles **all** your
categories (Movies, TV, Files, …) instead of one per category.

<p align="center">
  <img src="docs/movies.jpg" alt="Movies list with covers, ratings and download buttons" width="68%">
  &nbsp;
  <img src="docs/phone.jpg" alt="The same list on a phone" width="26%">
</p>
<p align="center">
  <img src="docs/network.jpg" alt="Network page: throughput graph, queue and transfer stats" width="68%">
</p>
<p align="center"><sub>Demo data (public-domain films)</sub></p>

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
  files are pulled as they appear. Paste a whole list at once (one per line, comma-separated
  or JSON), e.g. when moving over from seedsync; each pattern shows what it matches.
- **Knows your library:** a download history plus a one-off library import recognise
  what you already have under any file name, so it isn't fetched twice. Spots
  **upgrades** (higher resolution, a modern codec that saves space, AVI/XviD to
  replace) and offers to replace the old copy.
- **Follows the seedbox:** hourly scans (or **Rescan**) pick up new files and drop ones
  the seedbox has removed; a scan is a single remote `find`, so it takes seconds.
  Extra seedbox folders can be merged into a profile.
- **Covers and ratings:** posters, a short synopsis, IMDb ratings and Rotten Tomatoes scores for Movies and
  TV via [OMDb](https://www.omdbapi.com/), fetched and cached server-side
  (with Plex as a poster fallback when a Plex token is set). Click a
  cover to pick the right title by hand when the automatic match is wrong.
- **Plex:** after a download lands, Plex is asked to scan just that folder, so new
  titles appear within seconds even when Plex reads the library over the network.
- **Live status:** a header badge on every page (throughput, active / queued, seedbox
  reachability), and a Network page with a throughput graph (15 min to 7 days),
  queue ETA, daily totals, disk space, latency and retransmits. Speeds show in MB/s by
  default; a toggle on the Network page switches every speed to Mbps (saved per browser).

## Quick start

You need a Linux machine with Docker (Compose included), and SSH access to your seedbox.

```bash
git clone https://github.com/blueturkey/fetcharr && cd fetcharr
./setup.sh
```

`setup.sh` asks for your seedbox's address and username, its HTTPS URL if it has one,
which seedbox folders to sync, and where downloads should go. It creates an SSH key if
you don't have one and shows the line to add on the seedbox. It writes everything to
`config/`, then downloads the prebuilt image and starts it. Open
`http://<this machine>:8080`.

Run `./setup.sh` again any time to change the answers, or edit `config/config.yml`.

**Keeping it up to date:** the clone only holds the setup files (`setup.sh`,
`docker-compose.yml`, examples). fetcharr itself runs from the same prebuilt image as the
image-only setup below, `ghcr.io/blueturkey/fetcharr:latest`. To update, in the
`fetcharr` folder:

```bash
git pull && docker compose pull && docker compose up -d
```

`git pull` brings any changes to the setup files; the rest downloads the new image and
restarts on it. Your answers, database and covers in `config/` are kept. More in
[Updating](#updating).

<details>
<summary>Setting it up by hand instead</summary>

```bash
cp config/config.example.yml config/config.yml   # seedbox, folders, options
cp config/.env.example config/.env               # HTTPS login, optional OMDb key / Plex token
cp ~/.ssh/your_seedbox_key config/id_seedbox     # SSH private key for the seedbox
echo "DATA_DIR=/path/to/media" > .env            # where downloads go (default ./data)
docker compose pull && docker compose up -d
```

See [Configuration](#configuration) for what each setting does.
</details>

### Using the image only (no clone)

The image is `ghcr.io/blueturkey/fetcharr` (`latest`, or a version such as `1.0.0`), for
x86-64 and ARM. You need three files in a `config/` folder: settings, secrets, and the
seedbox SSH key.

```bash
mkdir -p fetcharr/config && cd fetcharr
curl -fsSL -o config/config.yml https://raw.githubusercontent.com/blueturkey/fetcharr/main/config/config.example.yml
curl -fsSL -o config/.env https://raw.githubusercontent.com/blueturkey/fetcharr/main/config/.env.example
cp ~/.ssh/your_seedbox_key config/id_seedbox
```

Edit `config/config.yml` (seedbox host, username, HTTPS URL, folders) and `config/.env`
(HTTPS login; optional OMDb key and Plex token). Then save this as `docker-compose.yml`,
changing `/path/to/media` to where downloads should go:

```yaml
services:
  fetcharr:
    image: ghcr.io/blueturkey/fetcharr:latest
    container_name: fetcharr
    network_mode: host            # lftp uses the host's (tunable) TCP stack
    volumes:
      - ./config:/config          # settings, database, cached covers
      - /path/to/media:/data      # Movies/, TV/, Files/ land here
    env_file: config/.env
    restart: unless-stopped
```

```bash
docker compose up -d
```

Open `http://<this machine>:8080`. Update later with
`docker compose pull && docker compose up -d`.

<details>
<summary>Plain <code>docker run</code> instead of Compose</summary>

```bash
docker run -d --name fetcharr --network host --restart unless-stopped \
  -v "$PWD/config:/config" -v /path/to/media:/data \
  --env-file config/.env ghcr.io/blueturkey/fetcharr:latest
```

`docker run --env-file` keeps quotes as part of the value, so write
`HTTPS_PASS=secret`, not `HTTPS_PASS="secret"`. To update:

```bash
docker pull ghcr.io/blueturkey/fetcharr:latest
docker rm -f fetcharr     # then the same docker run command again
```
</details>

See [Deployment](#deployment) for running it long-term, and why a small dedicated VM
gets noticeably more speed out of a distant seedbox.

## Configuration

Everything host-specific lives in `config/`. Those files are git-ignored, and the code
has no hardcoded hosts, paths or keys:

| File | What |
|---|---|
| `config/config.yml` | seedbox host and paths, profiles, transfer tuning, Plex URL ([example](config/config.example.yml), every field documented) |
| `config/.env` | secrets only: `HTTPS_USER` / `HTTPS_PASS`, `OMDB_API_KEY`, `PLEX_TOKEN` ([example](config/.env.example)) |
| `config/id_seedbox` | SSH private key for SFTP scans (and SFTP transfers) |

### Seedbox connection

The seedbox is set at the top of `config/config.yml`:

```yaml
seedbox:
  host: seedbox.example.net        # SSH/SFTP host, used for scanning
  ssh_port: 22
  username: myuser
  ssh_key: /config/id_seedbox      # private key file, dropped into config/

  https:                           # the fast download channel
    enabled: true
    base_url: https://myuser.seedbox.example.net/   # the seedbox URL
    strip_prefix: /home/myuser     # maps an SFTP path onto that URL
    auth: basic
```

- **`host`** is the server fetcharr reaches over SSH to list files (one remote `find` per
  scan).
- **`base_url`** is the web address files are downloaded from: what most providers call
  your seedbox URL. It must serve the same folders you see over SFTP and support HTTP
  Range requests, so files can be split across connections.
- **`strip_prefix`** converts between the two: with the values above, the SFTP path
  `/home/myuser/downloads/x` is fetched from `base_url` + `downloads/x`.
- **Credentials** never go in this file: the web login goes in `config/.env` as
  `HTTPS_USER` / `HTTPS_PASS`, and the SSH private key goes in `config/id_seedbox`.
- No HTTPS access? Set `https.enabled: false` and downloads go over SFTP instead. Files
  are still split across connections, but it's usually slower on long links: SSH adds
  its own flow-control window and encryption overhead, and many seedboxes cap SSH
  sessions.

`infra/03-probe-seedbox.sh` checks that the SSH key works and that `base_url` supports
Range requests.

### Other settings

- **profiles:** each maps a seedbox `remote_path` (plus optional `extra_paths`) to a
  `local_path` under `/data`. What auto-syncs is set in the UI (★ pins and patterns on
  the Auto-sync page), not here. A profile's kind (movie / TV /
  generic) is inferred from its name or set with `kind:`.
- **Scan interval:** `scanner.interval_seconds` (default 3600) is the gap between the
  end of one scan and the start of the next, so a slow scan never overlaps the next one,
  and a **Rescan** resets the clock. Only one scan runs at a time (pressing Rescan during
  a scan does nothing). A scan is one remote `find` and usually takes seconds, so a
  short interval such as 300 is fine; it just lists the seedbox over SSH more often.
  Downloads run separately and aren't paused by a scan. If a scan runs for more than
  10 minutes, the header turns red ("scan stuck") so a hung SSH connection is easy to spot.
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

## Deployment

fetcharr is one Docker container, so it runs anywhere Docker does. Where you put that
container decides how fast it can pull from a seedbox on the other side of the world.

### As a Docker container

The [Quick start](#quick-start) is the whole install. For long-term use:

- **Use a Linux host.** The container uses host networking (`network_mode: host`) so
  `lftp` gets the host's TCP stack directly, with no NAT or bridge in the way. Docker
  Desktop on macOS or Windows runs containers inside its own hidden VM, so you can't
  tune that stack and the speed gains below don't apply.
- **Volumes:** `./config` holds settings, the SQLite database and cached covers;
  `DATA_DIR` (mounted at `/data`) is where media lands. Point `DATA_DIR` at your library
  so Plex/Jellyfin and Sonarr/Radarr see files as soon as they finish.
- **Ownership:** set `app.write_uid` / `write_gid` in `config.yml` to the user your media
  apps run as.
- **Updating:** see [Updating](#updating). Downloads in progress pick up where they
  stopped after the restart.
- **Port 8080** has no login (see [Security](#security)).

### Updating

Releases are published as a ready-built image, `ghcr.io/blueturkey/fetcharr`, for
x86-64 and ARM (Raspberry Pi, ARM NAS boxes). Updating swaps the container for the new
image; your settings, database and covers live in `config/` and are kept, and downloads
in progress continue from where they stopped.

Both quick starts run the same image, so updating is the same apart from `git pull`:

**Cloned the repo and ran `setup.sh`:** in the `fetcharr` folder:

```bash
git pull && docker compose pull && docker compose up -d
```

**Image only, with your own `docker-compose.yml`:** in that folder:

```bash
docker compose pull && docker compose up -d
```

**With `docker run`:**

```bash
docker pull ghcr.io/blueturkey/fetcharr:latest
docker rm -f fetcharr     # then your docker run command again
```

**Automatically:** a nightly cron job is all it takes (`crontab -e`):

```cron
30 4 * * * cd /path/to/fetcharr && docker compose pull -q && docker compose up -d
```

`up -d` only restarts the container when the image actually changed. Clean up old images
now and then with `docker image prune`.

Good to know:

- **Which version am I on?** Hover over the status badge, or open
  `http://<host>:8080/health`.
- **What's new?** See the [tags](https://github.com/blueturkey/fetcharr/tags) and
  [commits](https://github.com/blueturkey/fetcharr/commits/main).
- **Stay on a version:** use a version tag instead of `latest`
  (`ghcr.io/blueturkey/fetcharr:1.0.0`). In the cloned repo's compose file, set
  `FETCHARR_TAG=1.0.0` in the `.env` next to it. `edge` follows unreleased changes on `main`.
- **Why `git pull` for a clone?** The image carries the app; `git pull` only updates
  the files around it (`docker-compose.yml`, `setup.sh`, examples), which rarely change.
  The cron job above skips it, so run it by hand now and then.
- **Building from source:** `git pull && docker compose up -d --build` builds from your
  checkout. That also happens automatically if the image can't be pulled.

### Why a dedicated VM is worth it

The container works on any Docker host, NAS or not. A small VM of its own (2 vCPU and
2 GB RAM is plenty) is what makes it fast, for one reason: **TCP tuning is host-wide.**

A seedbox in Europe seen from Australia or the US West Coast is often 250–350 ms away.
On a link like that, a single TCP connection's speed is capped by how much data it may
have in flight: roughly *buffer ÷ round-trip time*. With 4 MB per connection at 320 ms
that is about 12 MB/s, however fast both ends are. fetcharr goes faster in two ways:

1. **Many connections:** each file is split across `segments_per_file` HTTPS
   connections, with `parallel_files` files at once (6 × 4 = 24 by default).
2. **A tuned kernel:** `infra/05-productionize.sh` sets:

   | Setting | Why |
   |---|---|
   | `tcp_congestion_control=bbr`, `default_qdisc=fq` | BBR estimates the path's real bandwidth instead of halving speed at every lost packet, which is what makes default CUBIC crawl on long, slightly lossy routes. `fq` paces packets the way BBR expects. |
   | `rmem_max` / `wmem_max` / `tcp_rmem` / `tcp_wmem` up to 16 MB | Lets each connection's window grow to cover the round trip (16 MB ≈ 400 Mbit/s at 320 ms). |
   | `tcp_mem` cap | Stops dozens of big buffers pushing the kernel into TCP memory pressure, which throttles *every* connection on the machine. |
   | `tcp_mtu_probing=1` | Recovers when a router on the path silently drops large packets. |

These are kernel-wide settings: a container using host networking shares them with
everything else on the host. On a NAS or a busy Docker host, switching congestion
control and resizing buffers for one app's benefit changes the behaviour of every other
service's traffic, and other apps may tune the same settings differently. A VM has its
own kernel, so fetcharr can be tuned aggressively without touching anything else.

A VM also gives you:

- **Isolation:** two dozen saturated connections and constant disk writes stay inside a
  box with fixed CPU and memory, and a stuck transfer can't slow your NAS or Plex.
- **Direct storage:** on Proxmox, virtiofs shares a host folder into the VM at
  near-native speed, with no NFS or SMB in between, so files land straight in the library.
- **Snapshots and backups** of the whole setup, and a clean way to throw it away.

Running the container straight on a Linux host is fine too, especially one that does
little else: see the next section.

### Tuning a Docker host by hand

To run only the container, apply the same network settings to the host yourself. They
need root, affect every program on that host, and must be set on the host: a container
using host networking can't change them, and Docker won't apply `net.*` sysctls to one.

**Most important:** fetcharr asks for a fixed 4 MB receive buffer per connection, and the
kernel silently caps that at `net.core.rmem_max`, which defaults to about 208 KB. Left
alone, each connection tops out at roughly 1 MB/s on a 300 ms link. If you change only
one thing, raise `rmem_max`.

**1. Note the current values** so you can undo later. (`sysctl` is in `/usr/sbin`, which
some distros, Debian included, leave off a normal user's PATH, hence `sudo`.)

```bash
sudo sysctl net.ipv4.tcp_congestion_control net.core.default_qdisc \
  net.core.rmem_max net.core.wmem_max net.ipv4.tcp_rmem net.ipv4.tcp_wmem \
  net.ipv4.tcp_mem net.ipv4.tcp_mtu_probing | tee ~/sysctl-before-fetcharr.txt
```

**2. Check BBR is available** (Linux 4.9+; it is a module on most distros):

```bash
sudo modprobe tcp_bbr
sudo sysctl net.ipv4.tcp_available_congestion_control # should list bbr
echo tcp_bbr | sudo tee /etc/modules-load.d/bbr.conf  # load it at boot
```

**3. Create `/etc/sysctl.d/99-fetcharr.conf`:**

```ini
# BBR + fair-queue pacing: keeps long, slightly lossy routes at full speed
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr

# Allow buffers up to 16 MB per connection (≈ 400 Mbit/s at 320 ms)
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.ipv4.tcp_rmem = 4096 131072 16777216
net.ipv4.tcp_wmem = 4096 65536 16777216

# Recover when a router on the path drops large packets
net.ipv4.tcp_mtu_probing = 1
```

**4. Apply it and check:**

```bash
sudo sysctl --system
sudo sysctl net.ipv4.tcp_congestion_control net.core.rmem_max
```

During a download, `ss -tin | grep -c bbr` counts connections using BBR. The Network
page shows throughput and retransmits.

**Sizing:** a connection needs a buffer of about *bandwidth × round-trip time*. For
200 Mbit/s at 300 ms that is 7.5 MB, so the 16 MB ceiling has headroom. Only raise it
for faster lines, and check the round-trip time on the Network page. Smaller buffers
mean you need more connections (`segments_per_file` × `parallel_files`) to fill the line.

**Leave `tcp_mem` alone on a normal host.** The VM script sets it because a 2 GB VM's
default allowance for TCP memory is small. The default grows with RAM, so on a bigger
host it is already larger, and lowering it would throttle every other service's traffic.

**Side effects:** BBR and bigger buffers suit almost all traffic, and many cloud hosts
already use BBR. Where it matters is a busy shared box: BBR competes harder than CUBIC
for a congested uplink, and big buffers let each connection use more memory.

**NAS and appliance hosts** often reset `/etc` on updates, so use their own startup hook
to run `sysctl -p /path/to/99-fetcharr.conf` (or the same lines as `sysctl -w`):

- **Unraid:** add the commands to `/boot/config/go`.
- **Synology DSM:** Control Panel → Task Scheduler → Create → Triggered Task →
  User-defined script, event *Boot-up*, user *root*.
- **TrueNAS SCALE:** System → Advanced → Sysctl, one entry per setting.

**To undo:** delete `/etc/sysctl.d/99-fetcharr.conf` and `/etc/modules-load.d/bbr.conf`,
then reboot. Or, without rebooting, set each value back from
`~/sysctl-before-fetcharr.txt` with `sudo sysctl -w name="value"`.

### On a Proxmox VE VM (example scripts)

`infra/` holds the scripts used to build such a VM. They're examples: every setting is
an environment variable with a neutral default, and they run from your workstation over
SSH.

| Script | Does |
|---|---|
| `01-create-vm.sh` | Debian 13 cloud-init VM on a Proxmox host, plus a `fetcharr` SSH alias |
| `02-provision-vm.sh` | Docker, guest agent, app folders |
| `03-probe-seedbox.sh` | checks SSH key auth and whether HTTPS honours Range requests |
| `04-deploy.sh` | ships the repo plus your `config/` over SSH, rebuilds and restarts |
| `05-productionize.sh` | virtiofs-mounts a host media folder into the VM, applies the TCP tuning |

```bash
PVE=myproxmox IP=192.168.1.50/24 GW=192.168.1.1 ./infra/01-create-vm.sh
./infra/02-provision-vm.sh
./infra/03-probe-seedbox.sh
PVE=myproxmox HOSTPATH=/tank/media ./infra/05-productionize.sh   # Proxmox VE 8.4+
./infra/04-deploy.sh                                              # again after every change
```

`04-deploy.sh` copies your `config/` folder, including `.env` and the SSH key, to the VM.
That is how the container gets its secrets, so keep the VM private.

## Releasing

Every push to `main` publishes `ghcr.io/blueturkey/fetcharr:edge`. To release a version,
push a tag; GitHub Actions ([workflow](.github/workflows/docker.yml)) builds for amd64 and
arm64 and publishes `:1.2.0`, `:1.2` and `:latest`:

```bash
git tag v1.2.0 && git push origin v1.2.0
```

## License

[MIT](LICENSE)
