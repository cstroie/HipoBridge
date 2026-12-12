# Installing and running HippoBridge

## Prerequisites

- Python 3.10+ (the codebase uses `X | None` union-type hints)
- Access to a Hipocrate instance
- Hipocrate credentials
- `pynetdicom` + `pydicom` — optional, required only for the DICOM MWL server (see [docs/WORKLIST.md](docs/WORKLIST.md))

## Install

```bash
git clone https://github.com/cstroie/HipoBridge.git hippobridge
cd hippobridge
./install
```

`./install` creates a `.python` virtualenv and installs `requirements.txt` into it. Re-run it whenever `requirements.txt` changes — it's idempotent, reusing the existing venv if present. `./hippobridge` and the systemd/OpenRC service files all use `.python/bin/python3` automatically once it exists.

## Configuration

Every config file follows the same pattern: only `examples/*.cfg` is tracked in git, fully documenting every option and its default. Copy it to `*.cfg` in the project root (gitignored) and edit:

```bash
cp examples/hippobridge.cfg hippobridge.cfg   # server, hipocrate, cache, logging, radiology
cp examples/llm.cfg llm.cfg                    # AI provider config
cp examples/regions.cfg regions.cfg            # imaging region keyword rules
cp examples/snippets.cfg snippets.cfg          # report-editor ;name + Tab snippets (optional)
cp examples/worklist.cfg worklist.cfg          # DICOM MWL — see docs/WORKLIST.md
```

`hippobridge.cfg` example:

```ini
[server]
port = 8080

[hipocrate]
service_url = http://192.168.3.230/hipocrate
```

The server itself takes no fixed credentials — `@require_auth` reads Basic Auth off each incoming request and forwards it to Hipocrate per-request. `HYP_USER`/`HYP_PASS` are only needed by client/test scripts (`runtests.py`, `client.py`, `tests/*.py`) and as a fallback for the worklist SCP if `worklist.cfg`'s `[worklist] username`/`password` aren't set:

```bash
export HYP_USER=<username> HYP_PASS=<password>
```

### State worth backing up

`match.db` (next to `hippobridge.py`, or `[match] db`) keeps the study ↔ request links that `$match` settled; it is the one file that is not a cache. Back it up with the config files. `cache.db` and `search.db` in the cache dir can be rebuilt.

## Running directly

```bash
python3 hippobridge.py
```

Listens on `http://0.0.0.0:44660` by default. CLI switches take precedence over config files:

```bash
python3 hippobridge.py --port 8080 --host 127.0.0.1
python3 hippobridge.py --service-url http://192.168.3.230/hipocrate
python3 hippobridge.py --log-level DEBUG    # DEBUG | INFO | WARNING | ERROR — console only
python3 hippobridge.py --log-file hippobridge.log  # also log to file, always at DEBUG regardless of --log-level
python3 hippobridge.py --no-disk-cache      # disable FilesystemCache even if configured
python3 hippobridge.py --no-worklist        # skip DICOM MWL SCP even if worklist.cfg exists
python3 hippobridge.py --pidfile hippobridge.pid  # write PID for ./hippobridge, remove on clean exit
```

`--log-level`/`LOG_LEVEL` only controls the console; a configured log file (`--log-file` or `[logging] file` in `hippobridge.cfg`) always captures everything at `DEBUG`, so the console can stay quiet while the file keeps full detail.

## Running via ./hippobridge

`SIGTERM`/`SIGINT` trigger a graceful shutdown (`runner.cleanup()` runs, in-flight requests finish) — no abrupt kill.

```bash
./hippobridge start [extra args]     # foreground; refuses if already running
./hippobridge stop
./hippobridge restart [extra args]   # stop, then start (foreground)
./hippobridge status
```

`start`/`restart` do **not** background the process themselves (no fork, no `nohup`) — they `exec` `hippobridge.py` in the foreground, same as `Type=simple` in the systemd unit below. Background it yourself if you need that:

```bash
./hippobridge start &
nohup ./hippobridge start &
```

The pidfile at `hippobridge.pid` (override with `PIDFILE=...`) distinguishes a running instance from a stale one. `stop`/`restart` wait up to `STOP_TIMEOUT` (default 15s) before escalating to `SIGKILL`. Extra args after the subcommand pass straight through to `hippobridge.py` (`./hippobridge start --port 8080`).

## System-wide install (systemd or OpenRC)

`./install systemd [user]` and `./install openrc [user]` (OpenRC covers Alpine
and other OpenRC systems) automate the whole system-wide setup on top of the
regular venv install. `./install service [user]` auto-detects which one to
use (checks for `systemctl`, then `rc-update`):

```bash
git clone https://github.com/cstroie/HipoBridge.git /opt/hippobridge
cd /opt/hippobridge
sudo ./install service            # auto-detect, or: sudo ./install systemd / openrc
sudo ./install systemd daemon     # reuse an existing account instead of creating "hippobridge"
```

These modes need root — creating/reusing a system account, chowning the
checkout, and writing into `/etc` all require it. Before touching anything,
the script prints a plan (the account it'll create or reuse — with `id`
output if it already exists — the chown, the files it'll write) and asks
`Proceed? [y/N]`; pass `ASSUME_YES=1` to skip the prompt for automation. A
plain username that doesn't look like `[a-z_][a-z0-9_-]*` is rejected, and
picking a shared account (`daemon`, `nobody`, `www-data`, ...) prints a
warning but is still allowed.

The unit/init templates live in `deploy/` (`hippobridge.service`,
`hippobridge.openrc`, plus the optional `hippobridge-backfill.service`/`.timer`
described below); for a manual install, copy from there.

Once confirmed, for each mode:

- create the account (`useradd --system`/`adduser -S -D -H`, no shell, home
  = the checkout directory) if it doesn't already exist — if it does, it's
  reused as-is, untouched
- `chown -R` the checkout to that account (this includes `.git` — a later
  `git pull` as your own login will need `sudo` too) and `chmod 600` any
  `hippobridge.cfg`/`llm.cfg`/`worklist.cfg`/`hippobridge.env` found (they hold credentials)
- create `log/` under the checkout, owned by that account — logs (both the
  app's own `--log-file` output and, for OpenRC, `supervise-daemon`'s
  captured stdout/stderr) stay there rather than under `/var/log`
- **(re)build `.python` as the service account itself**, via `su`, not as
  root — root only ever chowns the checkout to that account first, so a
  stale or tampered venv from an earlier unprivileged run is never executed
  with root privileges
- render and install the unit/init script, backing up any file it would
  overwrite first (`<path>.bak.<timestamp>`):
  - systemd: `deploy/hippobridge.service` → `/etc/systemd/system/`, with its
    `/opt/hippobridge` paths and `User=`/`Group=hippobridge` rewritten to
    the actual checkout dir/account, then `systemctl daemon-reload`
  - OpenRC: `deploy/hippobridge.openrc` → `/etc/init.d/hippobridge` as-is, plus
    `/etc/conf.d/hippobridge` with `hippobridge_home`/`hippobridge_user`/
    `hippobridge_group` overrides for whichever differ from the shipped
    defaults
- (re)write `UNINSTALL.md` in the checkout (gitignored) with the exact
  commands to reverse this run — it only tells you to remove the account if
  this run actually created it, never for one that already existed

Neither mode enables, registers, or starts the service itself — that's a
separate, explicit last step (the install script prints these same commands
at the end):

```bash
# systemd
sudo systemctl enable --now hippobridge   # register at boot and start now
sudo systemctl status hippobridge         # verify it's running
journalctl -u hippobridge -f              # follow logs

# OpenRC
sudo rc-update add hippobridge default    # register to start at boot
sudo rc-service hippobridge start         # start now
sudo rc-service hippobridge status        # verify it's running
```

`EnvironmentFile=hippobridge.env` in the systemd unit (commented out by
default) and `HYP_USER`/`HYP_PASS` exports in the OpenRC script are only
needed for the worklist SCP's fallback if `worklist.cfg`'s `[worklist]
username`/`password` aren't set — never put credentials directly in the
unit/init file itself. Neither deployment uses a custom fork-based daemon
mode: forking after the asyncio event loop starts is fragile, and
`Type=simple` (systemd) / `supervise-daemon` (OpenRC) already cover
backgrounding, restart-on-crash, and log capture.

### Optional: search-index backfill timer (systemd)

`deploy/hippobridge-backfill.service` + `.timer` run daily (~06:17)
`tools/backfill_search.py --since 3d` to fill gaps in the search index. `./install`
does **not** install them. They hardcode `/opt/hippobridge` and
`User=`/`Group=hippobridge`; adjust those to match your checkout/account, then:

```bash
sudo cp deploy/hippobridge-backfill.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hippobridge-backfill.timer
```

Remove with `systemctl disable --now hippobridge-backfill.timer`, then delete
both files from `/etc/systemd/system/`. `UNINSTALL.md` doesn't cover them.

Re-running `./install systemd`/`openrc` is safe — it reuses the account if
it already exists and just refreshes the venv, permissions, unit/init file,
and `UNINSTALL.md`.

## Running tests

```bash
python3 runtests.py               # all groups
python3 runtests.py extractors    # offline
python3 runtests.py markdown      # offline
python3 runtests.py hippodata     # offline
python3 runtests.py worklist      # offline
python3 runtests.py llm           # offline
```

Groups requiring a live server: `root`, `auth`, `patients`, `analyses`, `reports`, `checkout`, `checkin`, `checkup`, `cnp`.
