#!/usr/bin/env python3
"""Unit tests for arr_dvr_pruner."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

from arr_dvr_pruner import (
    RetentionRule,
    extract_date_from_name,
    map_to_host_path,
    normalize_title,
    parse_path_maps,
    parse_show_rule,
    prune_show,
)


class FakeSonarr:
    def __init__(self, episodes: list[dict[str, Any]], epfiles: list[dict[str, Any]]) -> None:
        self.episodes = episodes
        self.epfiles = epfiles
        self.deleted_queue: list[str] = []
        self.unmonitored_eps: list[int] = []
        self.updated_series: list[dict[str, Any]] = []
        self.deleted_epfiles: list[int] = []
        self.commands: list[dict[str, Any]] = []
        self.host_root: Path | None = None

    def get(self, path: str) -> Any:
        if path.startswith("/episode?seriesId="):
            return self.episodes
        if path.startswith("/episodefile?seriesId="):
            return self.epfiles
        raise AssertionError(f"Unexpected GET {path}")

    def put(self, path: str, payload: Any) -> Any:
        if path == "/episode/monitor":
            assert payload["monitored"] is False
            self.unmonitored_eps.extend(payload["episodeIds"])
            return {}
        if path.startswith("/series/"):
            self.updated_series.append(payload)
            return payload
        raise AssertionError(f"Unexpected PUT {path}")

    def post(self, path: str, payload: Any) -> Any:
        if path == "/command":
            self.commands.append(payload)
            return {}
        raise AssertionError(f"Unexpected POST {path}")

    def delete(self, path: str, payload: Any = None) -> Any:
        if path.startswith("/queue/"):
            self.deleted_queue.append(path)
            return {}
        if path == "/episodefile/bulk":
            ids = payload["episodeFileIds"]
            self.deleted_epfiles.extend(ids)
            if self.host_root is not None:
                for ef in self.epfiles:
                    if ef["id"] in ids:
                        fp = self.host_root / ef["relativePath"]
                        if fp.exists():
                            fp.unlink()
            return {}
        raise AssertionError(f"Unexpected DELETE {path}")


class FakePlex:
    def __init__(self, leaves_by_rk: dict[str, list[dict[str, Any]]]) -> None:
        self.leaves_by_rk = leaves_by_rk
        self.refreshes: list[str] = []

    def get(self, path: str) -> Any:
        for rk, leaves in self.leaves_by_rk.items():
            if path == f"/library/metadata/{rk}/allLeaves":
                return {"MediaContainer": {"Metadata": leaves}}
        if "/refresh" in path:
            self.refreshes.append(path)
            return {}
        raise AssertionError(f"Unexpected Plex GET {path}")


class ArrDvrPrunerTests(unittest.TestCase):
    def test_normalize_and_parse_rule(self) -> None:
        self.assertEqual(
            normalize_title("The Young & the Restless (1973)"),
            "the young and the restless",
        )
        r1 = parse_show_rule("The Bold and the Beautiful", default_days=14)
        self.assertEqual(r1.keep_days, 14)
        self.assertEqual(r1.cutoff_date(date(2026, 12, 9)), date(2026, 11, 25))

        r2 = parse_show_rule("CSI: Miami:7", default_days=14)
        self.assertEqual(r2.title, "CSI: Miami")
        self.assertEqual(r2.keep_days, 7)

    def test_extract_date_from_name(self) -> None:
        air_map = {(54, 35): date(2026, 11, 25), (53, 121): date(2026, 4, 1)}
        self.assertEqual(
            extract_date_from_name(
                "The Young and the Restless (1973) - S53E121 - The Young and the Restless.ts",
                air_map,
            ),
            date(2026, 4, 1),
        )
        self.assertEqual(
            extract_date_from_name(
                "Show - S01E99 - Wednesday, November 25, 2026 WEBDL-1080p.mkv",
                air_map,
            ),
            date(2026, 11, 25),
        )
        self.assertEqual(
            extract_date_from_name("Show.2026.02.27.1080p.WEB-DL.mkv", {}),
            date(2026, 2, 27),
        )

    def test_path_mapping(self) -> None:
        maps = parse_path_maps(["/Media/=/mnt/media/"])
        self.assertEqual(
            map_to_host_path("/Media/dvr/Show/Season 01/ep.ts", maps),
            "/mnt/media/dvr/Show/Season 01/ep.ts",
        )

    def test_prune_show_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            show_dir = root / "dvr1" / "The Bold and the Beautiful"
            s39_dir = show_dir / "Season 39"
            s40_dir = show_dir / "Season 40"
            stray_dir = root / "dvr1" / "Other" / "The Bold and the Beautiful (1987)" / "Season 40"
            s39_dir.mkdir(parents=True)
            s40_dir.mkdir(parents=True)
            stray_dir.mkdir(parents=True)

            old_sonarr_f = s39_dir / "The.Bold.and.the.Beautiful.S39E01.mkv"
            old_orphan_ts = s39_dir / "The Bold and the Beautiful (1987) - S39E01 - Ep.ts"
            kept_sonarr_f = s40_dir / "The Bold and the Beautiful - S40E57.mkv"
            stray_old_ts = stray_dir / "The Bold and the Beautiful (1987) - S40E47.ts"
            stray_new_ts = stray_dir / "The Bold and the Beautiful (1987) - S40E64.ts"

            for fp in [old_sonarr_f, old_orphan_ts, kept_sonarr_f, stray_old_ts, stray_new_ts]:
                fp.write_bytes(b"x" * 1024)

            episodes = [
                {
                    "id": 101,
                    "seasonNumber": 39,
                    "episodeNumber": 1,
                    "airDate": "2025-09-18",
                    "monitored": True,
                    "hasFile": True,
                    "episodeFileId": 501,
                },
                {
                    "id": 102,
                    "seasonNumber": 40,
                    "episodeNumber": 47,
                    "airDate": "2026-11-11",
                    "monitored": True,
                    "hasFile": False,
                    "episodeFileId": 0,
                },
                {
                    "id": 103,
                    "seasonNumber": 40,
                    "episodeNumber": 57,
                    "airDate": "2026-11-25",
                    "monitored": True,
                    "hasFile": True,
                    "episodeFileId": 502,
                },
                {
                    "id": 104,
                    "seasonNumber": 40,
                    "episodeNumber": 64,
                    "airDate": "2026-12-08",
                    "monitored": True,
                    "hasFile": False,
                    "episodeFileId": 0,
                },
            ]
            epfiles = [
                {
                    "id": 501,
                    "relativePath": "Season 39/The.Bold.and.the.Beautiful.S39E01.mkv",
                    "size": 1024,
                    "dateAdded": "2026-09-19T00:00:00Z",
                },
                {
                    "id": 502,
                    "relativePath": "Season 40/The Bold and the Beautiful - S40E57.mkv",
                    "size": 1024,
                    "dateAdded": "2026-11-26T00:00:00Z",
                },
            ]
            series = {
                "id": 14,
                "title": "The Bold and the Beautiful",
                "path": "/Media/dvr1/The Bold and the Beautiful",
                "seasons": [
                    {"seasonNumber": 39, "monitored": True},
                    {"seasonNumber": 40, "monitored": True},
                ],
            }
            queue_records = [
                {
                    "id": 9001,
                    "downloadId": "dl_old",
                    "seriesId": 14,
                    "episodeId": 101,
                    "title": "The.Bold.and.the.Beautiful.S39E01.1080p",
                },
                {
                    "id": 9002,
                    "downloadId": "dl_new",
                    "seriesId": 14,
                    "episodeId": 104,
                    "title": "The.Bold.and.the.Beautiful.S40E64.1080p",
                },
            ]

            sonarr = FakeSonarr(episodes=episodes, epfiles=epfiles)
            sonarr.host_root = show_dir

            plex_leaves = [
                {
                    "ratingKey": "1",
                    "parentIndex": 40,
                    "index": 47,
                    "originallyAvailableAt": "2026-11-11",
                    "Media": [
                        {
                            "Part": [
                                {
                                    "file": "/Media/dvr1/Other/The Bold and the Beautiful (1987)/Season 40/The Bold and the Beautiful (1987) - S40E47.ts"
                                }
                            ]
                        }
                    ],
                },
                {
                    "ratingKey": "2",
                    "parentIndex": 40,
                    "index": 64,
                    "originallyAvailableAt": "2026-12-08",
                    "Media": [
                        {
                            "Part": [
                                {
                                    "file": "/Media/dvr1/Other/The Bold and the Beautiful (1987)/Season 40/The Bold and the Beautiful (1987) - S40E64.ts"
                                }
                            ]
                        }
                    ],
                },
            ]
            plex = FakePlex(leaves_by_rk={"999": plex_leaves})
            plex_shows = {
                "the bold and the beautiful": [
                    ("9", {"ratingKey": "999", "title": "The Bold and the Beautiful"})
                ]
            }

            rule = RetentionRule("The Bold and the Beautiful", "the bold and the beautiful", 14)
            dry_rep = prune_show(
                rule=rule,
                today=date(2026, 12, 9),
                sonarr=sonarr,  # type: ignore[arg-type]
                sonarr_series_list=[series],
                sonarr_queue_records=queue_records,
                plex=plex,  # type: ignore[arg-type]
                plex_shows_by_norm=plex_shows,
                path_maps=[("/Media", str(root))],
                dry_run=True,
            )
            self.assertEqual(dry_rep.sonarr_files_deleted, 1)
            self.assertEqual(dry_rep.disk_files_deleted, 2)

            rep = prune_show(
                rule=rule,
                today=date(2026, 12, 9),
                sonarr=sonarr,  # type: ignore[arg-type]
                sonarr_series_list=[series],
                sonarr_queue_records=queue_records,
                plex=plex,  # type: ignore[arg-type]
                plex_shows_by_norm=plex_shows,
                path_maps=[("/Media", str(root))],
                dry_run=False,
            )

            self.assertEqual(rep.queue_cancelled, 1)
            self.assertEqual(len(sonarr.deleted_queue), 1)
            self.assertIn("9001", sonarr.deleted_queue[0])

            self.assertEqual(sorted(sonarr.unmonitored_eps), [101, 102])
            self.assertEqual(rep.seasons_unmonitored, 1)
            self.assertFalse(sonarr.updated_series[0]["seasons"][0]["monitored"])
            self.assertTrue(sonarr.updated_series[0]["seasons"][1]["monitored"])

            self.assertEqual(rep.sonarr_files_deleted, 1)
            self.assertEqual(rep.disk_files_deleted, 2)  # old_orphan_ts + stray_old_ts
            self.assertFalse(old_sonarr_f.exists())
            self.assertFalse(old_orphan_ts.exists())
            self.assertFalse(stray_old_ts.exists())
            self.assertFalse(s39_dir.exists())  # empty Season 39 removed

            self.assertTrue(kept_sonarr_f.exists())
            self.assertTrue(stray_new_ts.exists())
            self.assertEqual(len(plex.refreshes), 1)


if __name__ == "__main__":
    unittest.main()
