#!/usr/bin/env python3
"""Enforces rolling N-day episode retention across Sonarr and Plex DVR.

Plex DVR's built-in 'Keep' policy only supports 3, 7, or 30 days (not custom
windows such as 14 days / 2 weeks) and does not coordinate with Sonarr. When a
daily or daytime series is recorded by Plex DVR and/or tracked by Sonarr, older
episodes and orphaned raw `.ts` broadcast captures accumulate rapidly.

`arr-dvr-pruner` enforces a rolling retention window (default: 14 days) per
configured show title across Sonarr, Plex Media Server, and mapped host storage:
  1. Cancels queued/active Sonarr downloads for episodes older than the cutoff.
  2. Unmonitors expired episodes and fully expired past seasons in Sonarr so
     purged episodes are never re-grabbed.
  3. Deletes expired Sonarr episode files via the Sonarr v3 API.
  4. Purges orphaned/duplicate DVR `.ts` and media files older than the cutoff
     across both Sonarr series folders and matching Plex TV library sections.
  5. Removes empty `Season *` directories and triggers targeted Sonarr & Plex
     rescans so both libraries reflect only the retained window immediately.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any


VERSION = "1.1.0"
DEFAULT_SONARR_URL = "http://127.0.0.1:8989/api/v3"
DEFAULT_PLEX_URL = "http://127.0.0.1:32400"


def _env_int(name: str, default: int, min_val: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= min_val else default
    except ValueError:
        return default


VIDEO_EXTS = {
    ".ts",
    ".m2ts",
    ".mkv",
    ".mp4",
    ".m4v",
    ".avi",
    ".mpg",
    ".mpeg",
    ".wmv",
    ".flv",
    ".webm",
}

MEDIA_AND_SIDECAR_EXTS = {
    ".ts",
    ".m2ts",
    ".mkv",
    ".mp4",
    ".m4v",
    ".avi",
    ".mpg",
    ".mpeg",
    ".wmv",
    ".flv",
    ".webm",
    ".srt",
    ".sub",
    ".idx",
    ".ass",
    ".ssa",
    ".vtt",
    ".nfo",
    ".thm",
    ".bif",
}

_SE_RE = re.compile(r"\bS(\d{1,3})E(\d{1,4})\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})[-.](\d{2})[-.](\d{2})\b")
_LONG_DATE_RE = re.compile(
    r"\b("
    r"January|February|March|April|May|June|July|August|September|October|November|December"
    r")\s+(\d{1,2}),\s+(20\d{2})\b",
    re.IGNORECASE,
)
_YEAR_SUFFIX_RE = re.compile(r"\s*\((?:19|20)\d{2}\)\s*$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_RULE_SUFFIX_RE = re.compile(r"^(.*\S):(\d+)$")


def log(msg: str) -> None:
    """Print a timestamped log line."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def format_bytes(num_bytes: int) -> str:
    """Format byte count using decimal GB/MB units."""
    if num_bytes >= 1_000_000_000:
        return f"{num_bytes / 1_000_000_000:.2f} GB"
    if num_bytes >= 1_000_000:
        return f"{num_bytes / 1_000_000:.2f} MB"
    if num_bytes >= 1_000:
        return f"{num_bytes / 1_000:.1f} KB"
    return f"{num_bytes} B"


def normalize_title(title: str) -> str:
    """Normalize a show title for resilient matching across Sonarr and Plex."""
    cleaned = _YEAR_SUFFIX_RE.sub("", title.strip())
    cleaned = cleaned.replace("&", " and ").lower()
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned).strip()
    return re.sub(r"\s+", " ", cleaned)


@dataclass(frozen=True)
class RetentionRule:
    """Retention rule for a single target show."""

    title: str
    normalized_title: str
    keep_days: int

    def cutoff_date(self, today: date) -> date:
        return today - timedelta(days=self.keep_days)


def parse_show_rule(spec: str, default_days: int) -> RetentionRule:
    """Parse 'Show Title' or 'Show Title:14' into a RetentionRule."""
    raw = spec.strip()
    if not raw:
        raise ValueError("Empty show specification.")
    m = _RULE_SUFFIX_RE.match(raw)
    if m:
        title = m.group(1).strip()
        days = int(m.group(2))
    else:
        title = raw
        days = default_days
    if days < 1:
        raise ValueError(f"Retention days must be >= 1 for {title!r} (got {days}).")
    norm = normalize_title(title)
    if not norm:
        raise ValueError(f"Invalid show title: {title!r}")
    return RetentionRule(title=title, normalized_title=norm, keep_days=days)


def parse_path_maps(specs: list[str]) -> list[tuple[str, str]]:
    """Parse repeatable '/Container/=/Host/' path mappings."""
    mappings: list[tuple[str, str]] = []
    for spec in specs:
        if "=" not in spec:
            raise ValueError(f"Invalid --path-map {spec!r}; expected CONTAINER_PREFIX=HOST_PREFIX")
        src, dst = spec.split("=", 1)
        src = src.strip()
        dst = dst.strip()
        if not src or not dst:
            raise ValueError(f"Invalid --path-map {spec!r}; prefixes must be non-empty")
        mappings.append((src, dst))
    return mappings


def map_to_host_path(path_str: str, path_maps: list[tuple[str, str]]) -> str:
    """Translate a container path to a host path using the first matching prefix."""
    for src, dst in path_maps:
        src_norm = src.rstrip("/")
        dst_norm = dst.rstrip("/")
        if path_str == src_norm or path_str.startswith(src_norm + "/"):
            suffix = path_str[len(src_norm) :]
            return dst_norm + suffix
    return path_str


def parse_iso_date(val: str | None) -> date | None:
    """Parse YYYY-MM-DD (or ISO timestamp prefix) into a date."""
    if not val:
        return None
    s = val.strip()
    if len(s) >= 10:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    return None


def extract_date_from_name(
    text: str,
    air_by_se: dict[tuple[int, int], date],
) -> date | None:
    """Infer an episode air date from SxxExx metadata or date tokens in filename/title."""
    se_matches = list(_SE_RE.finditer(text))
    if se_matches:
        matched_dates = [
            air_by_se[(int(m.group(1)), int(m.group(2)))]
            for m in se_matches
            if (int(m.group(1)), int(m.group(2))) in air_by_se
        ]
        if matched_dates:
            return max(matched_dates)

    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass

    m_long = _LONG_DATE_RE.search(text)
    if m_long:
        try:
            dt = datetime.strptime(
                f"{m_long.group(1)} {m_long.group(2)} {m_long.group(3)}",
                "%B %d %Y",
            )
            return dt.date()
        except ValueError:
            pass

    return None


def read_sonarr_key_from_xml(xml_path: Path) -> str:
    """Extract <ApiKey> from Sonarr config.xml."""
    root = ET.parse(xml_path).getroot()
    key = root.findtext("ApiKey")
    if not key or not key.strip():
        raise RuntimeError(f"ApiKey not found in {xml_path}")
    return key.strip()


def read_plex_token_from_xml(xml_path: Path) -> str:
    """Extract PlexOnlineToken from Plex Preferences.xml."""
    root = ET.parse(xml_path).getroot()
    token = root.attrib.get("PlexOnlineToken", "").strip()
    if not token:
        raise RuntimeError(f"PlexOnlineToken not found in {xml_path}")
    return token


class SonarrClient:
    """Minimal HTTP JSON client for Sonarr v3 API."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 120) -> None:
        base = base_url.rstrip("/")
        if not base.endswith("/api/v3"):
            base = f"{base}/api/v3"
        self.base_url = base
        self.api_key = api_key
        self.timeout = timeout

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"X-Api-Key": self.api_key}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def put(self, path: str, payload: Any) -> Any:
        return self.request("PUT", path, payload=payload)

    def post(self, path: str, payload: Any) -> Any:
        return self.request("POST", path, payload=payload)

    def delete(self, path: str, payload: Any = None) -> Any:
        return self.request("DELETE", path, payload=payload)


class PlexClient:
    """Minimal HTTP JSON client for Plex Media Server."""

    def __init__(self, base_url: str, token: str, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(self, method: str, path: str) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {
            "X-Plex-Token": self.token,
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            if not raw.strip():
                return {}
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {}

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)


@dataclass
class ShowPruneReport:
    """Summary metrics for one show's retention pass."""

    title: str
    keep_days: int
    cutoff: date
    min_keep_episodes: int = 0
    queue_cancelled: int = 0
    episodes_unmonitored: int = 0
    seasons_unmonitored: int = 0
    sonarr_files_deleted: int = 0
    sonarr_bytes_freed: int = 0
    sonarr_files_kept: int = 0
    disk_files_deleted: int = 0
    disk_bytes_freed: int = 0
    disk_files_kept: int = 0
    hiatus_protected_count: int = 0
    empty_dirs_removed: int = 0
    kept_episodes: list[str] = field(default_factory=list)
    hiatus_protected_episodes: list[str] = field(default_factory=list)

    @property
    def total_files_deleted(self) -> int:
        return self.sonarr_files_deleted + self.disk_files_deleted

    @property
    def total_bytes_freed(self) -> int:
        return self.sonarr_bytes_freed + self.disk_bytes_freed

    @property
    def total_files_kept(self) -> int:
        return self.sonarr_files_kept + self.disk_files_kept

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "keep_days": self.keep_days,
            "cutoff": self.cutoff.isoformat(),
            "min_keep_episodes": self.min_keep_episodes,
            "queue_cancelled": self.queue_cancelled,
            "episodes_unmonitored": self.episodes_unmonitored,
            "seasons_unmonitored": self.seasons_unmonitored,
            "sonarr_files_deleted": self.sonarr_files_deleted,
            "sonarr_bytes_freed": self.sonarr_bytes_freed,
            "sonarr_reclaimed_human": format_bytes(self.sonarr_bytes_freed),
            "disk_files_deleted": self.disk_files_deleted,
            "disk_bytes_freed": self.disk_bytes_freed,
            "disk_reclaimed_human": format_bytes(self.disk_bytes_freed),
            "total_files_deleted": self.total_files_deleted,
            "total_bytes_freed": self.total_bytes_freed,
            "total_reclaimed_human": format_bytes(self.total_bytes_freed),
            "sonarr_files_kept": self.sonarr_files_kept,
            "disk_files_kept": self.disk_files_kept,
            "total_files_kept": self.total_files_kept,
            "hiatus_protected_count": self.hiatus_protected_count,
            "hiatus_protected_episodes": list(self.hiatus_protected_episodes),
            "empty_dirs_removed": self.empty_dirs_removed,
            "kept_episodes": list(self.kept_episodes),
        }


def build_reclaimed_summary(
    reports: list[ShowPruneReport],
    *,
    dry_run: bool = False,
    min_keep_episodes: int = 0,
) -> dict[str, Any]:
    """Aggregate reclaimed-bytes and retention accounting across all pruned shows."""
    sonarr_files = sum(r.sonarr_files_deleted for r in reports)
    sonarr_bytes = sum(r.sonarr_bytes_freed for r in reports)
    disk_files = sum(r.disk_files_deleted for r in reports)
    disk_bytes = sum(r.disk_bytes_freed for r in reports)
    total_files = sonarr_files + disk_files
    total_bytes = sonarr_bytes + disk_bytes
    return {
        "version": VERSION,
        "dry_run": dry_run,
        "min_keep_episodes": int(min_keep_episodes),
        "shows_processed": len(reports),
        "total_files_deleted": total_files,
        "sonarr_files_deleted": sonarr_files,
        "disk_files_deleted": disk_files,
        "total_bytes_reclaimed": total_bytes,
        "total_reclaimed_human": format_bytes(total_bytes),
        "sonarr_bytes_reclaimed": sonarr_bytes,
        "sonarr_reclaimed_human": format_bytes(sonarr_bytes),
        "disk_bytes_reclaimed": disk_bytes,
        "disk_reclaimed_human": format_bytes(disk_bytes),
        "total_files_kept": sum(r.total_files_kept for r in reports),
        "total_hiatus_protected": sum(r.hiatus_protected_count for r in reports),
        "total_queue_cancelled": sum(r.queue_cancelled for r in reports),
        "total_episodes_unmonitored": sum(r.episodes_unmonitored for r in reports),
        "total_seasons_unmonitored": sum(r.seasons_unmonitored for r in reports),
        "total_empty_dirs_removed": sum(r.empty_dirs_removed for r in reports),
        "shows": [r.to_dict() for r in reports],
    }


def format_reclaimed_summary(summary: dict[str, Any]) -> str:
    mode = "DRY-RUN RECLAIMABLE" if summary.get("dry_run") else "RECLAIMED"
    lines = [
        f"=== {mode} BYTES ACCOUNTING SUMMARY ===",
        f"Shows Processed   : {summary['shows_processed']} (min-keep-episodes={summary['min_keep_episodes']})",
        f"Total Reclaimed   : {summary['total_reclaimed_human']} ({summary['total_bytes_reclaimed']:,} bytes across {summary['total_files_deleted']} file(s))",
        f"  - Sonarr Media  : {summary['sonarr_reclaimed_human']} ({summary['sonarr_bytes_reclaimed']:,} bytes, {summary['sonarr_files_deleted']} file(s))",
        f"  - Disk/Plex DVR : {summary['disk_reclaimed_human']} ({summary['disk_bytes_reclaimed']:,} bytes, {summary['disk_files_deleted']} file(s))",
        f"Retention Guard   : {summary['total_files_kept']} episode(s) kept ({summary['total_hiatus_protected']} rescued by hiatus floor)",
        f"Cleanup Actions   : queue_cancelled={summary['total_queue_cancelled']}, unmonitored_eps={summary['total_episodes_unmonitored']}, unmonitored_seasons={summary['total_seasons_unmonitored']}, empty_dirs={summary['total_empty_dirs_removed']}",
    ]
    return "\n".join(lines)


def is_video_file(filename: str) -> bool:
    lower = filename.lower()
    if lower.startswith("."):
        return False
    return Path(lower).suffix in VIDEO_EXTS


def is_prunable_media_or_sidecar(filename: str) -> bool:
    """Return True if filename is a video recording or sidecar file eligible for cleanup."""
    lower = filename.lower()
    if lower.startswith("."):
        return False
    if lower.endswith("-thumb.jpg") or lower.endswith("-thumb.jpeg"):
        return True
    return Path(lower).suffix in MEDIA_AND_SIDECAR_EXTS


def remove_empty_season_dirs(show_dir: Path, dry_run: bool = False) -> int:
    """Remove empty 'Season *' subdirectories inside a show folder."""
    if not show_dir.is_dir():
        return 0
    removed = 0
    for child in sorted(show_dir.iterdir()):
        if not child.is_dir():
            continue
        if not child.name.lower().startswith("season"):
            continue
        try:
            entries = list(child.iterdir())
        except OSError:
            continue
        if not entries:
            if not dry_run:
                try:
                    child.rmdir()
                    removed += 1
                except OSError:
                    pass
            else:
                removed += 1
    return removed


def prune_show(
    rule: RetentionRule,
    today: date,
    sonarr: SonarrClient | None,
    sonarr_series_list: list[dict[str, Any]],
    sonarr_queue_records: list[dict[str, Any]],
    plex: PlexClient | None,
    plex_shows_by_norm: dict[str, list[tuple[str, dict[str, Any]]]],
    path_maps: list[tuple[str, str]],
    dry_run: bool = False,
    min_keep_episodes: int = 0,
    quiet: bool = False,
) -> ShowPruneReport:
    """Execute rolling retention pruning for one show across Sonarr, Plex, and disk."""
    def _emit(msg: str) -> None:
        if not quiet:
            log(msg)

    cutoff = rule.cutoff_date(today)
    floor_keep = max(0, int(min_keep_episodes))
    report = ShowPruneReport(
        title=rule.title,
        keep_days=rule.keep_days,
        cutoff=cutoff,
        min_keep_episodes=floor_keep,
    )

    air_by_se: dict[tuple[int, int], date] = {}
    kept_host_paths: set[Path] = set()
    kept_video_stems: set[tuple[Path, str]] = set()
    host_show_dirs: set[Path] = set()
    touched_sonarr_sids: list[int] = []

    # 1. Pre-populate air_by_se from Plex leaves too (helps Plex-only shows or unmatched episodes)
    matching_plex_shows = plex_shows_by_norm.get(rule.normalized_title, [])
    plex_leaves_by_show: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
    if plex is not None:
        for sec_key, sh in matching_plex_shows:
            rk = str(sh["ratingKey"])
            leaves_resp = plex.get(f"/library/metadata/{rk}/allLeaves")
            leaves = leaves_resp.get("MediaContainer", {}).get("Metadata", [])
            plex_leaves_by_show.append((sec_key, sh, leaves))
            for ep in leaves:
                s_num = ep.get("parentIndex")
                e_num = ep.get("index")
                ep_air = parse_iso_date(ep.get("originallyAvailableAt"))
                if isinstance(s_num, int) and isinstance(e_num, int) and ep_air is not None:
                    air_by_se[(s_num, e_num)] = ep_air

    # 2. Sonarr processing
    already_deleted_paths: set[Path] = set()
    matching_sonarr = [
        s for s in sonarr_series_list if normalize_title(s.get("title", "")) == rule.normalized_title
    ]
    for series in matching_sonarr:
        assert sonarr is not None
        sid = int(series["id"])
        series_path = series.get("path", "")
        host_dir = Path(map_to_host_path(series_path, path_maps)) if series_path else None
        if host_dir is not None:
            host_show_dirs.add(host_dir)

        episodes: list[dict[str, Any]] = sonarr.get(f"/episode?seriesId={sid}")
        epfiles: list[dict[str, Any]] = sonarr.get(f"/episodefile?seriesId={sid}")

        ep_by_id: dict[int, dict[str, Any]] = {}
        eps_by_file_id: dict[int, list[dict[str, Any]]] = {}
        for ep in episodes:
            ep_id = int(ep["id"])
            ep_by_id[ep_id] = ep
            s_num = ep.get("seasonNumber")
            e_num = ep.get("episodeNumber")
            ep_air = parse_iso_date(ep.get("airDate"))
            if isinstance(s_num, int) and isinstance(e_num, int) and ep_air is not None:
                air_by_se[(s_num, e_num)] = ep_air
            ef_id = ep.get("episodeFileId")
            if ef_id:
                eps_by_file_id.setdefault(int(ef_id), []).append(ep)

        # Pre-evaluate Sonarr episode files to apply --min-keep-episodes holiday-hiatus floor
        kept_ef_records: list[dict[str, Any]] = []
        expired_ef_records: list[dict[str, Any]] = []
        for ef in epfiles:
            ef_id = int(ef["id"])
            rel_path = str(ef.get("relativePath") or "")
            size = int(ef.get("size") or 0)
            linked_eps = eps_by_file_id.get(ef_id, [])
            linked_dates = [
                d for e in linked_eps if (d := parse_iso_date(e.get("airDate"))) is not None
            ]
            if linked_dates:
                eff_date: date | None = max(linked_dates)
            else:
                eff_date = extract_date_from_name(rel_path, air_by_se) or parse_iso_date(
                    ef.get("dateAdded")
                )
            max_se = max(
                ((int(e.get("seasonNumber", 0)), int(e.get("episodeNumber", 0))) for e in linked_eps),
                default=(0, 0),
            )
            rec = {
                "ef_id": ef_id,
                "rel_path": rel_path,
                "size": size,
                "linked_eps": linked_eps,
                "eff_date": eff_date,
                "max_se": max_se,
                "ef_host_p": (host_dir / rel_path) if (host_dir is not None and rel_path) else None,
            }
            if eff_date is not None and eff_date < cutoff:
                expired_ef_records.append(rec)
            else:
                kept_ef_records.append(rec)

        rescued_ef_records: list[dict[str, Any]] = []
        if floor_keep > 0 and len(kept_ef_records) < floor_keep and expired_ef_records:
            expired_ef_records.sort(
                key=lambda r: (r["eff_date"] or date.min, r["max_se"], r["ef_id"]),
                reverse=True,
            )
            need = min(floor_keep - len(kept_ef_records), len(expired_ef_records))
            rescued_ef_records = expired_ef_records[:need]
            expired_ef_records = expired_ef_records[need:]

        rescued_ep_ids: set[int] = {
            int(ep["id"]) for r in rescued_ef_records for ep in r["linked_eps"]
        }

        def _format_ef_label(rec: dict[str, Any]) -> str:
            linked = rec["linked_eps"]
            eff_d = rec["eff_date"]
            if linked:
                ep0 = sorted(
                    linked,
                    key=lambda x: (x.get("seasonNumber", 0), x.get("episodeNumber", 0)),
                )[0]
                return f"S{int(ep0.get('seasonNumber', 0)):02d}E{int(ep0.get('episodeNumber', 0)):02d} ({eff_d})"
            return f"{Path(rec['rel_path']).name} ({eff_d})"

        for rec in kept_ef_records + rescued_ef_records:
            report.sonarr_files_kept += 1
            ef_host_p = rec["ef_host_p"]
            if ef_host_p is not None:
                res_p = ef_host_p.resolve(strict=False)
                kept_host_paths.add(res_p)
                kept_video_stems.add((res_p.parent, res_p.stem.lower()))
            lbl = _format_ef_label(rec)
            report.kept_episodes.append(lbl)
            if rec in rescued_ef_records:
                report.hiatus_protected_count += 1
                report.hiatus_protected_episodes.append(lbl)

        if rescued_ef_records:
            _emit(
                f"{'[DRY-RUN] ' if dry_run else ''}Holiday-hiatus safeguard (--min-keep-episodes={floor_keep}): "
                f"protected {len(rescued_ef_records)} expired Sonarr episode(s) for {series.get('title')}"
            )

        # 2a. Cancel queued downloads for expired episodes
        by_dl: dict[str, list[dict[str, Any]]] = {}
        for rec in sonarr_queue_records:
            if rec.get("seriesId") != sid:
                continue
            dl_key = str(rec.get("downloadId") or rec.get("id"))
            by_dl.setdefault(dl_key, []).append(rec)

        for dl_key, recs in by_dl.items():
            resolved_dates: list[date] = []
            for rec in recs:
                ep_id = rec.get("episodeId")
                ep_obj = ep_by_id.get(int(ep_id)) if ep_id else None
                d = parse_iso_date(ep_obj.get("airDate")) if ep_obj else None
                if d is None:
                    d = extract_date_from_name(str(rec.get("title") or ""), air_by_se)
                if d is not None:
                    resolved_dates.append(d)
            if resolved_dates and all(d < cutoff for d in resolved_dates):
                target = recs[0]
                if dry_run:
                    _emit(
                        f"[DRY-RUN] Cancel expired queue item #{target['id']} "
                        f"({target.get('title')}, airDate={max(resolved_dates)})"
                    )
                    report.queue_cancelled += 1
                else:
                    try:
                        sonarr.delete(
                            f"/queue/{target['id']}?removeFromClient=true&blocklist=false"
                        )
                        _emit(
                            f"Cancelled expired queue item #{target['id']}: "
                            f"{target.get('title')} (airDate={max(resolved_dates)})"
                        )
                        report.queue_cancelled += 1
                    except urllib.error.HTTPError as exc:
                        if exc.code != 404:
                            _emit(f"Warning: failed cancelling queue item #{target['id']}: {exc}")

        # 2b. Unmonitor expired episodes (< cutoff), preserving hiatus-protected episodes
        expired_monitored_ids = [
            int(ep["id"])
            for ep in episodes
            if ep.get("monitored")
            and int(ep["id"]) not in rescued_ep_ids
            and (ep_air := parse_iso_date(ep.get("airDate"))) is not None
            and ep_air < cutoff
        ]
        if expired_monitored_ids:
            if dry_run:
                _emit(
                    f"[DRY-RUN] Would unmonitor {len(expired_monitored_ids)} expired episode(s) "
                    f"in Sonarr for {series.get('title')}"
                )
                report.episodes_unmonitored += len(expired_monitored_ids)
            else:
                for i in range(0, len(expired_monitored_ids), 200):
                    chunk = expired_monitored_ids[i : i + 200]
                    sonarr.put("/episode/monitor", {"episodeIds": chunk, "monitored": False})
                report.episodes_unmonitored += len(expired_monitored_ids)
                _emit(
                    f"Unmonitored {len(expired_monitored_ids)} expired episode(s) "
                    f"in Sonarr for {series.get('title')}"
                )

        # 2c. Unmonitor past seasons where all dated episodes are < cutoff (and none rescued)
        seasons = series.get("seasons") or []
        max_season = max((int(sn.get("seasonNumber", 0)) for sn in seasons), default=0)
        eps_by_season: dict[int, list[dict[str, Any]]] = {}
        for ep in episodes:
            eps_by_season.setdefault(int(ep.get("seasonNumber", 0)), []).append(ep)

        updated_series = copy.deepcopy(series)
        seasons_changed = 0
        for sn in updated_series.get("seasons") or []:
            s_num = int(sn.get("seasonNumber", 0))
            if s_num <= 0 or s_num >= max_season or not sn.get("monitored"):
                continue
            s_eps = eps_by_season.get(s_num, [])
            has_recent_or_undated = any(
                int(e["id"]) in rescued_ep_ids
                or (d := parse_iso_date(e.get("airDate"))) is None
                or d >= cutoff
                for e in s_eps
            )
            if not has_recent_or_undated:
                sn["monitored"] = False
                seasons_changed += 1

        if seasons_changed:
            if dry_run:
                _emit(
                    f"[DRY-RUN] Would unmonitor {seasons_changed} expired past season(s) "
                    f"for {series.get('title')}"
                )
                report.seasons_unmonitored += seasons_changed
            else:
                sonarr.put(f"/series/{sid}", updated_series)
                report.seasons_unmonitored += seasons_changed
                _emit(
                    f"Unmonitored {seasons_changed} expired past season(s) "
                    f"for {series.get('title')}"
                )

        # 2d. Delete expired Sonarr episode files (< cutoff, excluding hiatus-rescued)
        delete_ef_items: list[tuple[int, Path | None, int]] = []
        delete_ef_bytes = 0
        for rec in expired_ef_records:
            ef_id = int(rec["ef_id"])
            ef_host_p = rec["ef_host_p"]
            size = int(rec["size"])
            delete_ef_items.append((ef_id, ef_host_p, size))
            delete_ef_bytes += size

        if delete_ef_items:
            if dry_run:
                _emit(
                    f"[DRY-RUN] Would delete {len(delete_ef_items)} Sonarr episode file(s) "
                    f"({format_bytes(delete_ef_bytes)}) for {series.get('title')}"
                )
                for _ef_id, ef_host_p, _sz in delete_ef_items:
                    if ef_host_p is not None:
                        already_deleted_paths.add(ef_host_p.resolve(strict=False))
                report.sonarr_files_deleted += len(delete_ef_items)
                report.sonarr_bytes_freed += delete_ef_bytes
            elif host_dir is not None and host_dir.is_dir():
                # Fast & SMB/NFS-safe path: unlink directly on mapped host mount and
                # reconcile Sonarr's database in one RescanSeries pass.
                deleted_cnt = 0
                deleted_sz = 0
                api_fallback_items: list[tuple[int, Path | None, int]] = []
                for ef_id, ef_host_p, sz in delete_ef_items:
                    if ef_host_p is None:
                        api_fallback_items.append((ef_id, None, sz))
                        continue
                    try:
                        ef_host_p.unlink(missing_ok=True)
                        deleted_cnt += 1
                        deleted_sz += sz
                        already_deleted_paths.add(ef_host_p.resolve(strict=False))
                    except OSError as exc:
                        _emit(f"Warning: direct unlink failed for {ef_host_p} ({exc}); queuing API delete")
                        api_fallback_items.append((ef_id, ef_host_p, sz))
                for ef_id, ef_host_p, sz in api_fallback_items:
                    try:
                        sonarr.delete(f"/episodefile/{ef_id}")
                        deleted_cnt += 1
                        deleted_sz += sz
                        if ef_host_p is not None:
                            already_deleted_paths.add(ef_host_p.resolve(strict=False))
                    except urllib.error.HTTPError as exc2:
                        exc2.close()
                        if exc2.code != 404:
                            _emit(f"Warning: Sonarr API delete failed for #{ef_id}: {exc2}")
                    except (urllib.error.URLError, TimeoutError) as exc2:
                        _emit(f"Warning: Sonarr API delete failed for #{ef_id}: {exc2}")
                report.sonarr_files_deleted += deleted_cnt
                report.sonarr_bytes_freed += deleted_sz
                if deleted_cnt > 0:
                    touched_sonarr_sids.append(sid)
                _emit(
                    f"Deleted {deleted_cnt} Sonarr episode file(s) "
                    f"({format_bytes(deleted_sz)}) for {series.get('title')}"
                )
            else:
                deleted_cnt = 0
                deleted_sz = 0
                for i in range(0, len(delete_ef_items), 25):
                    chunk = delete_ef_items[i : i + 25]
                    chunk_ids = [ef_id for ef_id, _, _ in chunk]
                    try:
                        sonarr.delete("/episodefile/bulk", {"episodeFileIds": chunk_ids})
                        deleted_cnt += len(chunk)
                        deleted_sz += sum(sz for _, _, sz in chunk)
                        for _ef_id, ef_host_p, _sz in chunk:
                            if ef_host_p is not None:
                                already_deleted_paths.add(ef_host_p.resolve(strict=False))
                    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
                        if isinstance(exc, urllib.error.HTTPError):
                            exc.close()
                        for ef_id, ef_host_p, sz in chunk:
                            try:
                                sonarr.delete(f"/episodefile/{ef_id}")
                                deleted_cnt += 1
                                deleted_sz += sz
                                if ef_host_p is not None:
                                    already_deleted_paths.add(ef_host_p.resolve(strict=False))
                            except urllib.error.HTTPError as exc2:
                                exc2.close()
                                if exc2.code != 404:
                                    _emit(f"Warning: Sonarr API delete failed for #{ef_id}: {exc2}")
                            except (urllib.error.URLError, TimeoutError) as exc2:
                                _emit(f"Warning: Sonarr API delete failed for #{ef_id}: {exc2}")
                report.sonarr_files_deleted += deleted_cnt
                report.sonarr_bytes_freed += deleted_sz
                if deleted_cnt > 0:
                    touched_sonarr_sids.append(sid)
                _emit(
                    f"Deleted {deleted_cnt} Sonarr episode file(s) "
                    f"({format_bytes(deleted_sz)}) for {series.get('title')}"
                )

    # 3 & 4. Collect Plex DVR & disk candidates so holiday-hiatus floor protects Plex-only/DVR-only shows
    # and discovers Plex show directories before walking on-disk sidecars/orphans.
    plex_refresh_targets: set[tuple[str, str]] = set()
    disk_expired_videos: list[tuple[date, Path, int, str | None, str | None]] = []
    disk_expired_sidecars: list[tuple[Path, int]] = []
    seen_disk_candidates: set[Path] = set()

    if plex is not None:
        for sec_key, sh, leaves in plex_leaves_by_show:
            for ep in leaves:
                s_num = ep.get("parentIndex")
                e_num = ep.get("index")
                eff_date = parse_iso_date(ep.get("originallyAvailableAt"))
                if eff_date is None and isinstance(s_num, int) and isinstance(e_num, int):
                    eff_date = air_by_se.get((s_num, e_num))
                if eff_date is None and ep.get("addedAt") is not None:
                    raw_added = ep.get("addedAt")
                    if not isinstance(raw_added, bool):
                        try:
                            ts_added = int(raw_added)
                            if ts_added > 0:
                                eff_date = date.fromtimestamp(ts_added)
                        except (ValueError, TypeError, OverflowError, OSError):
                            pass

                for media in ep.get("Media") or []:
                    for part in media.get("Part") or []:
                        c_file = str(part.get("file") or "")
                        if not c_file:
                            continue
                        h_file = Path(map_to_host_path(c_file, path_maps))
                        parent = h_file.parent
                        if parent.name.lower().startswith("season"):
                            host_show_dirs.add(parent.parent)
                            c_show_dir = str(Path(c_file).parent.parent)
                        else:
                            host_show_dirs.add(parent)
                            c_show_dir = str(Path(c_file).parent)

                        resolved_p = h_file.resolve(strict=False)
                        if eff_date is None or eff_date >= cutoff:
                            if resolved_p not in kept_host_paths and h_file.exists():
                                report.disk_files_kept += 1
                                kept_host_paths.add(resolved_p)
                                kept_video_stems.add((resolved_p.parent, resolved_p.stem.lower()))
                                report.kept_episodes.append(f"{h_file.name} ({eff_date})")
                            continue

                        if resolved_p in kept_host_paths:
                            continue
                        if resolved_p in already_deleted_paths:
                            plex_refresh_targets.add((sec_key, c_show_dir))
                            continue
                        if resolved_p in seen_disk_candidates:
                            plex_refresh_targets.add((sec_key, c_show_dir))
                            continue
                        if h_file.exists():
                            try:
                                sz = h_file.stat().st_size
                            except FileNotFoundError:
                                continue
                            seen_disk_candidates.add(resolved_p)
                            disk_expired_videos.append((eff_date, h_file, sz, sec_key, c_show_dir))
                        else:
                            plex_refresh_targets.add((sec_key, c_show_dir))

    for host_dir in sorted(host_show_dirs):
        if not host_dir.is_dir():
            continue
        for root, dirs, files in os.walk(host_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in sorted(files):
                if not is_prunable_media_or_sidecar(fn):
                    continue
                full_p = Path(root) / fn
                resolved_p = full_p.resolve(strict=False)
                if resolved_p in kept_host_paths or resolved_p in already_deleted_paths or resolved_p in seen_disk_candidates:
                    continue
                try:
                    st = full_p.stat()
                except FileNotFoundError:
                    continue
                eff_date = extract_date_from_name(fn, air_by_se) or date.fromtimestamp(st.st_mtime)
                seen_disk_candidates.add(resolved_p)
                if eff_date < cutoff:
                    if is_video_file(fn):
                        disk_expired_videos.append((eff_date, full_p, st.st_size, None, None))
                    else:
                        disk_expired_sidecars.append((full_p, st.st_size))
                elif is_video_file(fn):
                    report.disk_files_kept += 1
                    kept_host_paths.add(resolved_p)
                    kept_video_stems.add((resolved_p.parent, resolved_p.stem.lower()))
                    report.kept_episodes.append(f"{fn} ({eff_date})")

    # Apply holiday-hiatus floor to disk/Plex videos when total kept episodes < floor_keep
    total_kept_now = report.sonarr_files_kept + report.disk_files_kept
    if floor_keep > 0 and total_kept_now < floor_keep and disk_expired_videos:
        disk_expired_videos.sort(key=lambda item: (item[0], str(item[1])), reverse=True)
        need_disk = min(floor_keep - total_kept_now, len(disk_expired_videos))
        rescued_disk = disk_expired_videos[:need_disk]
        disk_expired_videos = disk_expired_videos[need_disk:]
        for eff_d, fp, _sz, _sk, _cd in rescued_disk:
            res_p = fp.resolve(strict=False)
            kept_host_paths.add(res_p)
            kept_video_stems.add((res_p.parent, res_p.stem.lower()))
            lbl = f"{fp.name} ({eff_d})"
            report.disk_files_kept += 1
            report.hiatus_protected_count += 1
            report.kept_episodes.append(lbl)
            report.hiatus_protected_episodes.append(lbl)
        _emit(
            f"{'[DRY-RUN] ' if dry_run else ''}Holiday-hiatus safeguard (--min-keep-episodes={floor_keep}): "
            f"protected {len(rescued_disk)} expired disk/DVR recording(s) for {rule.title}"
        )

    # Delete remaining expired disk/Plex video files
    for _eff_d, full_p, sz, sec_key, c_show_dir in disk_expired_videos:
        resolved_p = full_p.resolve(strict=False)
        if resolved_p in kept_host_paths or resolved_p in already_deleted_paths:
            continue
        if dry_run:
            report.disk_files_deleted += 1
            report.disk_bytes_freed += sz
            already_deleted_paths.add(resolved_p)
        else:
            try:
                full_p.unlink()
                report.disk_files_deleted += 1
                report.disk_bytes_freed += sz
                already_deleted_paths.add(resolved_p)
                if sec_key is not None and c_show_dir is not None:
                    plex_refresh_targets.add((sec_key, c_show_dir))
                if sid_list := [int(s["id"]) for s in matching_sonarr]:
                    for s_id in sid_list:
                        if s_id not in touched_sonarr_sids:
                            touched_sonarr_sids.append(s_id)
            except FileNotFoundError:
                pass
            except OSError as exc:
                _emit(f"Warning: failed unlinking {full_p}: {exc}")

    # Delete expired sidecars whose parent video is not kept/rescued
    for full_p, sz in disk_expired_sidecars:
        resolved_p = full_p.resolve(strict=False)
        stem_low = resolved_p.stem.lower()
        base_stem = stem_low[:-6] if stem_low.endswith("-thumb") else stem_low
        matches_kept = resolved_p in kept_host_paths or any(
            k_parent == resolved_p.parent
            and (
                stem_low == k_stem
                or base_stem == k_stem
                or stem_low.startswith(k_stem + ".")
                or base_stem.startswith(k_stem + ".")
            )
            for k_parent, k_stem in kept_video_stems
        )
        if matches_kept:
            continue
        if resolved_p in already_deleted_paths:
            continue
        if dry_run:
            report.disk_files_deleted += 1
            report.disk_bytes_freed += sz
            already_deleted_paths.add(resolved_p)
        else:
            try:
                full_p.unlink()
                report.disk_files_deleted += 1
                report.disk_bytes_freed += sz
                already_deleted_paths.add(resolved_p)
            except FileNotFoundError:
                pass
            except OSError as exc:
                _emit(f"Warning: failed unlinking {full_p}: {exc}")

    # 5. Remove empty Season subdirectories
    for host_dir in sorted(host_show_dirs):
        report.empty_dirs_removed += remove_empty_season_dirs(host_dir, dry_run=dry_run)

    # 6. Trigger targeted Sonarr & Plex refreshes when changes occurred
    if not dry_run:
        if sonarr is not None:
            for sid in touched_sonarr_sids:
                try:
                    sonarr.post("/command", {"name": "RescanSeries", "seriesId": sid})
                except urllib.error.URLError as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                    _emit(f"Warning: Sonarr RescanSeries({sid}) failed: {exc}")

        if plex is not None and (report.total_files_deleted > 0 or plex_refresh_targets):
            if not plex_refresh_targets:
                for sec_key, sh, _ in plex_leaves_by_show:
                    plex_refresh_targets.add((sec_key, ""))
            for sec_key, c_dir in sorted(plex_refresh_targets):
                q = f"?path={urllib.parse.quote(c_dir)}" if c_dir else ""
                try:
                    plex.get(f"/library/sections/{sec_key}/refresh{q}")
                except urllib.error.URLError as exc:
                    _emit(f"Warning: Plex section {sec_key} refresh failed: {exc}")

    return report


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Enforce rolling N-day episode retention across Sonarr and Plex DVR."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument(
        "--show",
        action="append",
        default=[],
        help=(
            "Show title to prune (repeatable). Optionally append ':DAYS' to override "
            "--days for a specific show (e.g. 'The Young and the Restless:14'). "
            "Can also be set via ARR_DVR_PRUNER_SHOWS (semicolon-separated)."
        ),
    )
    parser.add_argument(
        "--days",
        type=int,
        default=_env_int("ARR_DVR_PRUNER_DAYS", 14, min_val=1),
        help="Default rolling retention window in days (default: 14).",
    )
    parser.add_argument(
        "--min-keep-episodes",
        type=int,
        default=_env_int("ARR_DVR_PRUNER_MIN_KEEP_EPISODES", 1, min_val=0),
        help=(
            "Holiday-hiatus safeguard: minimum newest episodes to keep per show even if older than "
            "--days (default: 1; set 0 to allow pruning down to 0 episodes)."
        ),
    )
    parser.add_argument(
        "--sonarr-url",
        default=os.environ.get("SONARR_URL", DEFAULT_SONARR_URL),
        help=f"Sonarr base or v3 API URL (default: {DEFAULT_SONARR_URL}).",
    )
    parser.add_argument(
        "--sonarr-api-key",
        default=os.environ.get("SONARR_API_KEY", ""),
        help="Sonarr API key (or set SONARR_API_KEY / --sonarr-config-xml).",
    )
    parser.add_argument(
        "--sonarr-config-xml",
        default=os.environ.get("SONARR_CONFIG_XML", ""),
        help="Path to Sonarr config.xml to read <ApiKey> automatically.",
    )
    parser.add_argument(
        "--no-sonarr",
        action="store_true",
        help="Disable Sonarr API integration (Plex/filesystem only).",
    )
    parser.add_argument(
        "--plex-url",
        default=os.environ.get("PLEX_URL", DEFAULT_PLEX_URL),
        help=f"Plex Media Server URL (default: {DEFAULT_PLEX_URL}).",
    )
    parser.add_argument(
        "--plex-token",
        default=os.environ.get("PLEX_TOKEN", ""),
        help="Plex X-Plex-Token (or set PLEX_TOKEN / --plex-preferences-xml).",
    )
    parser.add_argument(
        "--plex-preferences-xml",
        default=os.environ.get("PLEX_PREFERENCES_XML", ""),
        help="Path to Plex Preferences.xml to read PlexOnlineToken automatically.",
    )
    parser.add_argument(
        "--no-plex",
        action="store_true",
        help="Disable Plex API integration (Sonarr/filesystem only).",
    )
    parser.add_argument(
        "--path-map",
        action="append",
        default=[],
        help="Repeatable CONTAINER_PREFIX=HOST_PREFIX mapping (e.g. /Media/=/mnt/media/).",
    )
    parser.add_argument(
        "--today",
        default="",
        help="Override reference date YYYY-MM-DD (for testing).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary at completion.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview queue cancellations, unmonitoring, and file deletions without modifying state.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    raw_shows: list[str] = list(args.show)
    env_shows = os.environ.get("ARR_DVR_PRUNER_SHOWS", "").strip()
    if env_shows and not raw_shows:
        raw_shows = [s.strip() for s in env_shows.split(";") if s.strip()]
    if not raw_shows:
        parser.error("At least one --show (or ARR_DVR_PRUNER_SHOWS) is required.")

    if args.days < 1:
        parser.error("--days must be >= 1.")
    if args.min_keep_episodes < 0:
        parser.error("--min-keep-episodes must be >= 0.")

    try:
        rules = [parse_show_rule(spec, args.days) for spec in raw_shows]
        path_maps = parse_path_maps(args.path_map)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        today = date.fromisoformat(args.today) if args.today else date.today()
    except ValueError as exc:
        parser.error(f"Invalid --today date {args.today!r}: {exc}")

    sonarr: SonarrClient | None = None
    sonarr_series_list: list[dict[str, Any]] = []
    sonarr_queue_records: list[dict[str, Any]] = []
    if not args.no_sonarr and (args.sonarr_api_key or args.sonarr_config_xml):
        s_key = (
            args.sonarr_api_key.strip()
            if args.sonarr_api_key.strip()
            else read_sonarr_key_from_xml(Path(args.sonarr_config_xml))
        )
        sonarr = SonarrClient(base_url=args.sonarr_url, api_key=s_key)
        sonarr_series_list = sonarr.get("/series")
        q_resp = sonarr.get("/queue?pageSize=500&includeUnknownSeriesItems=false")
        sonarr_queue_records = q_resp.get("records", [])

    plex: PlexClient | None = None
    plex_shows_by_norm: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    if not args.no_plex and (args.plex_token or args.plex_preferences_xml):
        p_tok = (
            args.plex_token.strip()
            if args.plex_token.strip()
            else read_plex_token_from_xml(Path(args.plex_preferences_xml))
        )
        plex = PlexClient(base_url=args.plex_url, token=p_tok)
        sections = plex.get("/library/sections").get("MediaContainer", {}).get("Directory", [])
        for sec in sections:
            if sec.get("type") != "show":
                continue
            sec_key = str(sec["key"])
            shows = (
                plex.get(f"/library/sections/{sec_key}/all")
                .get("MediaContainer", {})
                .get("Metadata", [])
            )
            for sh in shows:
                norm = normalize_title(str(sh.get("title") or ""))
                if norm:
                    plex_shows_by_norm.setdefault(norm, []).append((sec_key, sh))

    if sonarr is None and plex is None:
        parser.error(
            "Configure at least one backend (--sonarr-api-key/--sonarr-config-xml "
            "and/or --plex-token/--plex-preferences-xml)."
        )

    reports: list[ShowPruneReport] = []
    for rule in rules:
        rep = prune_show(
            rule=rule,
            today=today,
            sonarr=sonarr,
            sonarr_series_list=sonarr_series_list,
            sonarr_queue_records=sonarr_queue_records,
            plex=plex,
            plex_shows_by_norm=plex_shows_by_norm,
            path_maps=path_maps,
            dry_run=args.dry_run,
            min_keep_episodes=args.min_keep_episodes,
            quiet=bool(args.json),
        )
        reports.append(rep)
        if not args.json:
            prefix = "[DRY-RUN] " if args.dry_run else ""
            log(
                f"{prefix}{rep.title} (keep={rep.keep_days}d, cutoff={rep.cutoff}, min_keep={rep.min_keep_episodes}): "
                f"purged {rep.total_files_deleted} file(s) ({format_bytes(rep.total_bytes_freed)}) "
                f"[sonarr={rep.sonarr_files_deleted}, disk/dvr={rep.disk_files_deleted}], "
                f"kept={rep.total_files_kept} (hiatus_protected={rep.hiatus_protected_count}), "
                f"unmonitored_eps={rep.episodes_unmonitored}, unmonitored_seasons={rep.seasons_unmonitored}, "
                f"queue_cancelled={rep.queue_cancelled}"
            )

    summary = build_reclaimed_summary(
        reports,
        dry_run=bool(args.dry_run),
        min_keep_episodes=args.min_keep_episodes,
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print()
        print(format_reclaimed_summary(summary))

    return 0


if __name__ == "__main__":
    sys.exit(main())
