# Arr DVR Pruner (`v1.1.0`)

Zero-dependency Python 3 CLI and scheduled retention engine that enforces custom rolling N-day episode retention (such as a 14-day / 2-week window) across **Sonarr** and **Plex DVR**, with a built-in `--min-keep-episodes` holiday-hiatus safeguard and cross-backend reclaimed-bytes accounting.

## Why It Exists

Plex DVR's built-in per-show **Keep** setting only supports preset thresholds (`3`, `7`, or `30` days — no `14`-day option), applies separately to unwatched vs. watched items, and does not coordinate with Sonarr. When daily/daytime broadcasts are recorded by Plex DVR and/or tracked by Sonarr:

- Purging files on disk alone can leave past seasons or episodes monitored in Sonarr or actively queued in download clients.
- Raw OTA/cable `.ts` broadcast captures recorded by Plex DVR remain orphaned on disk alongside Sonarr `.mkv` upgrades.
- Duplicate Plex DVR subscriptions targeting secondary library roots can leave stray recordings outside Sonarr's series directory.
- During a multi-week holiday broadcast hiatus, pure date-cutoff pruning can accidentally wipe a show all the way down to `0` episodes.

`arr-dvr-pruner` reconciles all three layers in a single pass.

## Features

- **Custom Rolling Window (`--days 14` or per-show `Show Title:DAYS`):** Keeps episodes aired within the trailing `N` days (`airDate >= today - N days`) and purges older recordings.
- **Holiday-Hiatus Safeguard (`--min-keep-episodes`, default `1`):** Protects the newest `N` episodes (and matching sidecars) across Sonarr and Plex DVR/disk so a show going on holiday break is never wiped down to `0` episodes (`--min-keep-episodes 0` disables the floor).
- **Reclaimed-Bytes Accounting Summary:** Prints a per-backend (Sonarr vs. Disk/Plex DVR) and grand-total reclaimed bytes summary with kept & hiatus-protected episode counts, and emits pure machine-readable JSON under `--json`.
- **Sonarr Queue Cancellation:** Automatically cancels and removes active/queued downloads for episodes older than the retention cutoff while preserving recent episode grabs.
- **Sonarr Episode & Season Unmonitoring:** Bulk-unmonitors expired episodes and fully expired past seasons so purged episodes are never re-downloaded, while keeping the current season and hiatus-protected episodes monitored.
- **Sonarr + Plex DVR + Orphan `.ts` Purge:** Bulk-deletes expired Sonarr episode files via the v3 API, sweeps mapped series folders for untracked raw `.ts` recordings and sidecars older than the cutoff, and scans matching Plex TV library sections for stray recordings across secondary roots.
- **Clean Library State:** Prunes empty `Season *` directories and triggers targeted `RescanSeries` and Plex path refreshes so both UIs update immediately.
- **Safe Preview (`--dry-run`) & Pure JSON Output (`--json`):** Inspect exact file counts, queue cancellations, hiatus-protected episodes, and recoverable disk space before deleting.
- **Zero Dependencies:** Uses only the Python 3 standard library.

## Quick Start

```bash
chmod +x arr_dvr_pruner.py

# Preview a 14-day retention pass with a 3-episode holiday-hiatus floor as JSON
./arr_dvr_pruner.py \
  --days 14 \
  --min-keep-episodes 3 \
  --show "The Young and the Restless" \
  --show "The Bold and the Beautiful" \
  --sonarr-config-xml /path/to/sonarr/config.xml \
  --plex-preferences-xml "/path/to/Plex Media Server/Preferences.xml" \
  --path-map /Media/=/mnt/media/ \
  --dry-run --json

# Enforce live and schedule hourly via cron (see examples/cron.example)
./arr_dvr_pruner.py \
  --days 14 \
  --show "The Young and the Restless" \
  --show "The Bold and the Beautiful" \
  --sonarr-config-xml /path/to/sonarr/config.xml \
  --plex-preferences-xml "/path/to/Plex Media Server/Preferences.xml" \
  --path-map /Media/=/mnt/media/
```

## Testing

```bash
python3 -m unittest discover -v
```

## License

GPL-3.0-or-later (see `LICENSE`).
