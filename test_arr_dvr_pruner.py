#!/usr/bin/env python3
"""Unit tests for arr_dvr_pruner."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from datetime import date
from pathlib import Path
from typing import Any

from arr_dvr_pruner import (
    RetentionRule,
    build_reclaimed_summary,
    extract_date_from_name,
    format_reclaimed_summary,
    main as pruner_main,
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

    def test_holiday_hiatus_min_keep_episodes_safeguard_sonarr_and_dvr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            show_dir = root / "dvr1" / "Daily Show"
            s10 = show_dir / "Season 10"
            s10.mkdir(parents=True)

            # All 3 episodes are older than 14-day cutoff (holiday hiatus!)
            f1 = s10 / "Daily.Show.S10E01.mkv"
            f2 = s10 / "Daily.Show.S10E02.mkv"
            f3 = s10 / "Daily.Show.S10E03.mkv"
            f1.write_bytes(b"a" * 2048)
            f2.write_bytes(b"b" * 4096)
            f3.write_bytes(b"c" * 8192)

            episodes = [
                {"id": 1, "seasonNumber": 10, "episodeNumber": 1, "airDate": "2026-11-10", "monitored": True, "episodeFileId": 11},
                {"id": 2, "seasonNumber": 10, "episodeNumber": 2, "airDate": "2026-11-15", "monitored": True, "episodeFileId": 12},
                {"id": 3, "seasonNumber": 10, "episodeNumber": 3, "airDate": "2026-11-20", "monitored": True, "episodeFileId": 13},
            ]
            epfiles = [
                {"id": 11, "relativePath": "Season 10/Daily.Show.S10E01.mkv", "size": 2048},
                {"id": 12, "relativePath": "Season 10/Daily.Show.S10E02.mkv", "size": 4096},
                {"id": 13, "relativePath": "Season 10/Daily.Show.S10E03.mkv", "size": 8192},
            ]
            series = {
                "id": 20,
                "title": "Daily Show",
                "path": "/Media/dvr1/Daily Show",
                "seasons": [{"seasonNumber": 10, "monitored": True}],
            }
            sonarr = FakeSonarr(episodes=episodes, epfiles=epfiles)
            sonarr.host_root = show_dir

            rule = RetentionRule("Daily Show", "daily show", 14)
            rep = prune_show(
                rule=rule,
                today=date(2026, 12, 10),
                sonarr=sonarr,  # type: ignore[arg-type]
                sonarr_series_list=[series],
                sonarr_queue_records=[],
                plex=None,
                plex_shows_by_norm={},
                path_maps=[("/Media", str(root))],
                dry_run=False,
                min_keep_episodes=2,
                quiet=True,
            )
            # Only oldest episode (S10E01) deleted; newest 2 (S10E02 & S10E03) rescued!
            self.assertEqual(rep.sonarr_files_deleted, 1)
            self.assertEqual(rep.sonarr_bytes_freed, 2048)
            self.assertEqual(rep.sonarr_files_kept, 2)
            self.assertEqual(rep.hiatus_protected_count, 2)
            self.assertEqual(sonarr.unmonitored_eps, [1])
            self.assertFalse(f1.exists())
            self.assertTrue(f2.exists())
            self.assertTrue(f3.exists())

            # Plex-DVR-only show hiatus protection + sidecar preservation
            plex_dir = root / "plex_dvr" / "News Hour" / "Season 01"
            plex_dir.mkdir(parents=True)
            p_old = plex_dir / "News Hour - 2026-11-01.ts"
            p_mid = plex_dir / "News Hour - 2026-11-18.ts"
            p_mid_srt = plex_dir / "News Hour - 2026-11-18.srt"
            p_old.write_bytes(b"1" * 5000)
            p_mid.write_bytes(b"2" * 6000)
            p_mid_srt.write_bytes(b"sub")

            plex = FakePlex(
                leaves_by_rk={
                    "77": [
                        {
                            "ratingKey": "10",
                            "parentIndex": 1,
                            "index": 1,
                            "originallyAvailableAt": "2026-11-01",
                            "Media": [{"Part": [{"file": "/Media/plex_dvr/News Hour/Season 01/News Hour - 2026-11-01.ts"}]}],
                        },
                        {
                            "ratingKey": "11",
                            "parentIndex": 1,
                            "index": 2,
                            "originallyAvailableAt": "2026-11-18",
                            "Media": [{"Part": [{"file": "/Media/plex_dvr/News Hour/Season 01/News Hour - 2026-11-18.ts"}]}],
                        },
                    ]
                }
            )
            rep_dvr = prune_show(
                rule=RetentionRule("News Hour", "news hour", 14),
                today=date(2026, 12, 10),
                sonarr=None,
                sonarr_series_list=[],
                sonarr_queue_records=[],
                plex=plex,  # type: ignore[arg-type]
                plex_shows_by_norm={"news hour": [("1", {"ratingKey": "77", "title": "News Hour"})]},
                path_maps=[("/Media", str(root))],
                dry_run=False,
                min_keep_episodes=1,
                quiet=True,
            )
            self.assertEqual(rep_dvr.disk_files_deleted, 1)
            self.assertEqual(rep_dvr.disk_bytes_freed, 5000)
            self.assertEqual(rep_dvr.hiatus_protected_count, 1)
            self.assertFalse(p_old.exists())
            self.assertTrue(p_mid.exists())
            self.assertTrue(p_mid_srt.exists())

            # Reclaimed-bytes accounting summary aggregates across both shows
            summary = build_reclaimed_summary([rep, rep_dvr], dry_run=False, min_keep_episodes=2)
            self.assertEqual(summary["shows_processed"], 2)
            self.assertEqual(summary["sonarr_bytes_reclaimed"], 2048)
            self.assertEqual(summary["disk_bytes_reclaimed"], 5000)
            self.assertEqual(summary["total_bytes_reclaimed"], 7048)
            self.assertEqual(summary["total_hiatus_protected"], 3)
            self.assertEqual(len(json.loads(json.dumps(summary))["shows"]), 2)
            text = format_reclaimed_summary(summary)
            self.assertIn("RECLAIMED BYTES ACCOUNTING SUMMARY", text)
            self.assertIn("7,048 bytes", text)

    def test_api_only_delete_failure_accounting_and_lang_sidecars_and_cli_errors(self) -> None:
        class FailingApiSonarr(FakeSonarr):
            def __init__(self, episodes, epfiles, fail_ids: set[int]) -> None:
                super().__init__(episodes, epfiles)
                self.fail_ids = set(fail_ids)

            def delete(self, path: str, payload: Any = None) -> Any:
                if path == "/episodefile/bulk":
                    raise urllib.error.HTTPError(
                        "http://sonarr/api/v3/episodefile/bulk", 500, "Server Error", {}, io.BytesIO(b"")
                    )
                if path.startswith("/episodefile/"):
                    ef_id = int(path.rsplit("/", 1)[-1])
                    if ef_id in self.fail_ids:
                        raise urllib.error.HTTPError(
                            f"http://sonarr/api/v3{path}", 500, "Server Error", {}, io.BytesIO(b"")
                        )
                    self.deleted_epfiles.append(ef_id)
                    return {}
                return super().delete(path, payload)

        episodes = [
            {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "airDate": "2026-10-01", "monitored": False, "episodeFileId": 11},
            {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "airDate": "2026-10-02", "monitored": False, "episodeFileId": 12},
        ]
        epfiles = [
            {"id": 11, "relativePath": "Season 01/Show.S01E01.mkv", "size": 500_000_000},
            {"id": 12, "relativePath": "Season 01/Show.S01E02.mkv", "size": 300_000_000},
        ]
        series = {
            "id": 99,
            "title": "Remote Show",
            "path": "/unmapped/container/Remote Show",
            "seasons": [{"seasonNumber": 1, "monitored": False}],
        }

        # Both fail with HTTP 500 -> 0 files deleted, 0 bytes reclaimed!
        sonarr_all_fail = FailingApiSonarr(episodes, epfiles, fail_ids={11, 12})
        rep_fail = prune_show(
            rule=RetentionRule("Remote Show", "remote show", 14),
            today=date(2026, 12, 10),
            sonarr=sonarr_all_fail,  # type: ignore[arg-type]
            sonarr_series_list=[series],
            sonarr_queue_records=[],
            plex=None,
            plex_shows_by_norm={},
            path_maps=[],
            dry_run=False,
            min_keep_episodes=0,
            quiet=True,
        )
        self.assertEqual(rep_fail.sonarr_files_deleted, 0)
        self.assertEqual(rep_fail.sonarr_bytes_freed, 0)
        self.assertEqual(sonarr_all_fail.commands, [])

        # Only #12 succeeds -> exactly 1 file and 300_000_000 bytes counted!
        sonarr_partial = FailingApiSonarr(episodes, epfiles, fail_ids={11})
        rep_part = prune_show(
            rule=RetentionRule("Remote Show", "remote show", 14),
            today=date(2026, 12, 10),
            sonarr=sonarr_partial,  # type: ignore[arg-type]
            sonarr_series_list=[series],
            sonarr_queue_records=[],
            plex=None,
            plex_shows_by_norm={},
            path_maps=[],
            dry_run=False,
            min_keep_episodes=0,
            quiet=True,
        )
        self.assertEqual(rep_part.sonarr_files_deleted, 1)
        self.assertEqual(rep_part.sonarr_bytes_freed, 300_000_000)

        # Language-tagged subtitles (.en.srt, .en.forced.srt) & -thumb preserved for rescued episode,
        # while sidecars of deleted episode are pruned; corrupt Plex addedAt does not crash.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s_dir = root / "plex_dvr" / "Late Talk" / "Season 01"
            s_dir.mkdir(parents=True)
            old_v = s_dir / "Late Talk - S01E01 - 2026-11-01.mkv"
            old_en = s_dir / "Late Talk - S01E01 - 2026-11-01.en.srt"
            new_v = s_dir / "Late Talk - S01E02 - 2026-11-18.mkv"
            new_en = s_dir / "Late Talk - S01E02 - 2026-11-18.en.srt"
            new_forced = s_dir / "Late Talk - S01E02 - 2026-11-18.en.forced.srt"
            new_thumb = s_dir / "Late Talk - S01E02 - 2026-11-18-thumb.jpg"
            for fp in (old_v, old_en, new_v, new_en, new_forced, new_thumb):
                fp.write_bytes(b"z" * 512)

            plex = FakePlex(
                leaves_by_rk={
                    "88": [
                        {
                            "ratingKey": "1",
                            "parentIndex": 1,
                            "index": 1,
                            "originallyAvailableAt": "2026-11-01",
                            "Media": [{"Part": [{"file": "/Media/plex_dvr/Late Talk/Season 01/Late Talk - S01E01 - 2026-11-01.mkv"}]}],
                        },
                        {
                            "ratingKey": "2",
                            "parentIndex": 1,
                            "index": 2,
                            "originallyAvailableAt": "2026-11-18",
                            "Media": [{"Part": [{"file": "/Media/plex_dvr/Late Talk/Season 01/Late Talk - S01E02 - 2026-11-18.mkv"}]}],
                        },
                        {
                            "ratingKey": "3",
                            "parentIndex": 1,
                            "index": 3,
                            "addedAt": "not-a-timestamp",
                            "Media": [],
                        },
                    ]
                }
            )
            rep_sub = prune_show(
                rule=RetentionRule("Late Talk", "late talk", 14),
                today=date(2026, 12, 10),
                sonarr=None,
                sonarr_series_list=[],
                sonarr_queue_records=[],
                plex=plex,  # type: ignore[arg-type]
                plex_shows_by_norm={"late talk": [("1", {"ratingKey": "88", "title": "Late Talk"})]},
                path_maps=[("/Media", str(root))],
                dry_run=False,
                min_keep_episodes=1,
                quiet=True,
            )
            self.assertEqual(rep_sub.hiatus_protected_count, 1)
            self.assertFalse(old_v.exists())
            self.assertFalse(old_en.exists())
            self.assertTrue(new_v.exists())
            self.assertTrue(new_en.exists())
            self.assertTrue(new_forced.exists())
            self.assertTrue(new_thumb.exists())

        # CLI rejects invalid --show / --path-map with parser.error exit 2 (no raw ValueError)
        for bad_argv in (
            ["--show", "MyShow:0"],
            ["--show", "MyShow", "--path-map", "badmap"],
        ):
            with self.assertRaises(SystemExit) as ctx:
                pruner_main(bad_argv)
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
