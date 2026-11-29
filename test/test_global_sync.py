import json
import os
import signal
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import celery_app as sync
from metadata_cleanup import probe_mp3
from sync_database import connect, initialize


VIDEO = "aaa00000000"
NEW_VIDEO = "bbb00000000"
PLAYLIST = "shared-playlist"


class GlobalSyncTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.db = self.root / "database.db"
        self.folder = self.root / "data" / "alice" / PLAYLIST
        self.folder.mkdir(parents=True)
        self.enterContext(patch.multiple(
            sync, DB_PATH=self.db, DATA_ROOT_PATH=self.root / "data",
            TEMP_BASE_PATH=self.root / "temp", SYNC_JITTER=0,
        ))
        initialize(self.db)
        with connect(self.db) as db:
            db.executemany("INSERT INTO user (name, display_name) VALUES (?, ?)",
                           [("alice", "Alice"), ("bob", "Bob")])
            db.executemany("INSERT INTO playlist (playlist_id, name, owner) VALUES (?, ?, ?)",
                           [(PLAYLIST, "Library", "alice"), (PLAYLIST, "Library", "bob")])

    def track_rows(self):
        with connect(self.db) as db:
            return [dict(row) for row in db.execute("SELECT * FROM content ORDER BY playlist_row, id")]

    def test_schema_adds_status_to_existing_playlist_table(self):
        legacy = self.root / "legacy.db"
        with connect(legacy) as db:
            db.executescript("""
                CREATE TABLE user (name TEXT PRIMARY KEY, display_name TEXT, admin INTEGER, active INTEGER);
                CREATE TABLE playlist (id INTEGER PRIMARY KEY, playlist_id TEXT, name TEXT, owner TEXT, active INTEGER);
                INSERT INTO user VALUES ('alice', 'Alice', 0, 1);
                INSERT INTO playlist VALUES (42, 'legacy-id', 'Legacy title', 'alice', 1);
            """)
        initialize(legacy)
        initialize(legacy)
        with connect(legacy) as db:
            row = db.execute("SELECT id, playlist_id, status, content_initialized FROM playlist").fetchone()
            self.assertEqual(tuple(row), (42, "legacy-id", None, 0))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0], 1)

    def test_migration_prunes_orphans_and_keeps_owners_independent(self):
        (self.folder / "archive.json").write_text(json.dumps({"old.mp3": VIDEO}))
        (self.folder / "old.mp3").write_bytes(b"existing audio")
        (self.folder / "orphan.mp3").write_bytes(b"orphan")
        (self.folder / "unused.info.json").write_text("{}")

        def fake_download(row, video, order, stage):
            path = stage / f"{video}.mp3"
            path.write_bytes(b"new audio")
            return path, {"title": f"Song {order}", "track": str(order),
                          "album": row["name"], "comment": f"youtube_id={video}"}

        probe = {"track": "1", "album": "Library", "comment": f"youtube_id={VIDEO}"}
        with (
            patch.object(sync, "probe_mp3", return_value=(probe, 30.0)),
            patch.object(sync, "remote_playlist", return_value=({VIDEO: 1, NEW_VIDEO: 2}, True)),
            patch.object(sync, "download_track", side_effect=fake_download) as downloader,
        ):
            self.assertEqual(sync.run_global_sync()["playlists"], 2)
            self.assertEqual(sync.run_global_sync()["status"], "skipped")
            self.assertEqual(downloader.call_count, 3)
            self.assertEqual(sync.run_global_sync(requested_at=1, manual=True)["status"], "skipped")
        self.assertTrue((self.folder / "old.mp3").exists())
        self.assertFalse((self.folder / "orphan.mp3").exists())
        self.assertFalse((self.folder / "unused.info.json").exists())
        self.assertTrue((self.folder / "Song 2.mp3").exists())
        self.assertEqual(
            [(row["playlist_row"], row["id"], row["play_order"]) for row in self.track_rows()],
            [(1, VIDEO, 1), (1, NEW_VIDEO, 2), (2, VIDEO, 1), (2, NEW_VIDEO, 2)],
        )

    def test_partial_scan_resets_removal_confirmation(self):
        (self.folder / "archive.json").write_text(json.dumps({"old.mp3": VIDEO}))
        track = self.folder / "old.mp3"
        track.write_bytes(b"audio")
        with patch.object(sync, "probe_mp3", return_value=({"comment": f"youtube_id={VIDEO}"}, 30.0)):
            for complete in (True, False, True):
                with patch.object(sync, "remote_playlist", return_value=({}, complete)):
                    sync.run_global_sync(manual=True)
                self.assertTrue(track.exists())
            with patch.object(sync, "remote_playlist", return_value=({}, True)):
                sync.run_global_sync(manual=True)
        self.assertFalse(track.exists())
        self.assertEqual(self.track_rows(), [])

    def test_unchanged_playlist_renames_id_files_and_reuses_the_audio(self):
        with connect(self.db) as db:
            db.execute("UPDATE user SET active = 0 WHERE name = 'bob'")
        old_filename = f"{VIDEO}.mp3"
        (self.folder / "archive.json").write_text(json.dumps({old_filename: VIDEO}))
        original = self.folder / old_filename
        original.write_bytes(b"existing audio")
        inode = original.stat().st_ino
        tags = {"title": "曲名 / Live", "track": "1", "album": "Library", "comment": f"youtube_id={VIDEO}"}
        with (
            patch.object(sync, "probe_mp3", return_value=(tags, 30.0)),
            patch.object(sync, "remote_playlist", return_value=({VIDEO: 1}, True)),
            patch.object(sync, "download_track") as download,
            patch.object(sync, "prepare_tags") as retag,
        ):
            with self.assertLogs(sync.logger, level="INFO") as log:
                first = sync.run_global_sync(manual=True)["results"][0]
            second = sync.run_global_sync(manual=True)["results"][0]
            download.assert_not_called()
            retag.assert_not_called()
        self.assertIn("downloads_needed=0", "\n".join(log.output))
        self.assertEqual((first["renamed"], second["renamed"]), (1, 0))
        self.assertEqual((first["downloaded"], second["downloaded"]), (0, 0))
        self.assertFalse(original.exists())
        self.assertEqual((self.folder / "曲名 Live.mp3").stat().st_ino, inode)
        self.assertEqual(self.track_rows()[0]["filename"], "曲名 Live.mp3")

    def test_reconcile_keeps_a_moved_file_when_embedded_id_matches(self):
        with connect(self.db) as db:
            db.execute("UPDATE user SET active = 0 WHERE name = 'bob'")
            db.execute("UPDATE playlist SET content_initialized = 1 WHERE id = 1")
            tags = {"title": "Song", "track": "1", "album": "Library", "comment": f"youtube_id={VIDEO}"}
            db.execute(
                """INSERT INTO content (playlist_row, id, play_order, status, filename, tags)
                   VALUES (1, ?, 1, 'OK', ?, ?)""",
                (VIDEO, f"{VIDEO}.mp3", json.dumps(tags)),
            )
        moved = self.folder / "Song.mp3"
        moved.write_bytes(b"existing audio")
        with (
            patch.object(sync, "probe_mp3", return_value=(tags, 30.0)),
            patch.object(sync, "remote_playlist", return_value=({VIDEO: 1}, True)),
            patch.object(sync, "download_track") as download,
        ):
            self.assertEqual(sync.run_global_sync(manual=True)["status"], "success")
            download.assert_not_called()
        self.assertEqual(moved.read_bytes(), b"existing audio")
        self.assertEqual(self.track_rows()[0]["filename"], moved.name)

    def test_title_filenames_avoid_collisions_and_respect_utf8_byte_limit(self):
        reserved = {"same.mp3"}
        self.assertEqual(sync.track_filename("Same", VIDEO, 1, reserved), "Same (2).mp3")
        self.assertEqual(sync.track_filename(VIDEO, VIDEO, 3, reserved), "Track 3.mp3")
        title = "楽曲" * 120
        first = sync.track_filename(title, VIDEO, 1, reserved)
        second = sync.track_filename(title, NEW_VIDEO, 2, reserved)
        self.assertLessEqual(len(first.encode()), 240)
        self.assertLessEqual(len(second.encode()), 240)
        self.assertTrue(second.endswith(" (2).mp3"))

    def test_deleted_and_unreachable_playlists_keep_confirmed_files(self):
        (self.folder / "archive.json").write_text(json.dumps({"old.mp3": VIDEO}))
        track = self.folder / "old.mp3"
        track.write_bytes(b"audio")
        with (
            patch.object(sync, "probe_mp3", return_value=({"comment": f"youtube_id={VIDEO}"}, 30.0)),
            patch.object(sync, "remote_playlist", side_effect=[
                RuntimeError("The playlist does not exist"),
                RuntimeError("HTTP Error 503: Service Unavailable"),
            ]),
        ):
            self.assertEqual(sync.run_global_sync(manual=True)["playlists"], 2)
        self.assertTrue(track.exists())
        with connect(self.db) as db:
            statuses = [row[0] for row in db.execute("SELECT status FROM playlist ORDER BY id")]
        self.assertEqual(statuses, ["DELETED", "UNREACHABLE"])

    def test_shutdown_before_publishing_cleans_staging(self):
        def interrupt(_playlist, stage):
            (stage / "partial.part").touch()
            os.kill(os.getpid(), signal.SIGTERM)

        with patch.object(sync, "remote_playlist", side_effect=interrupt):
            result = sync.run_global_sync(manual=True)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(list((self.root / "temp").rglob("run-*")), [])

    def test_shutdown_after_midpoint_arms_grace_period(self):
        with sync.shutdown_window() as begin_publishing:
            begin_publishing()
            os.kill(os.getpid(), signal.SIGTERM)
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            self.assertGreater(remaining, 58)
            self.assertLessEqual(remaining, 60)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)

    def test_sync_retries_short_audio_and_keeps_original_until_replacement(self):
        saved = self.folder / "Song.mp3"
        saved.write_bytes(b"truncated audio")
        tags = {"title": "Song", "track": "1", "album": "Library", "comment": f"youtube_id={VIDEO}"}
        with connect(self.db) as db:
            db.execute("UPDATE user SET active = 0 WHERE name = 'bob'")
            db.execute("UPDATE playlist SET content_initialized = 1 WHERE id = 1")
            db.execute(
                """INSERT INTO content (playlist_row, id, play_order, status, filename, tags)
                   VALUES (1, ?, 1, 'OK', ?, ?)""",
                (VIDEO, saved.name, json.dumps(tags)),
            )

        def retry(row, video, order, stage):
            self.assertEqual(saved.read_bytes(), b"truncated audio")
            replacement = stage / f"{video}.mp3"
            replacement.write_bytes(b"complete audio")
            return replacement, tags

        def probe(path):
            duration = 0.048 if path.read_bytes() == b"truncated audio" else 180
            return tags, duration

        with (
            patch.object(sync, "probe_mp3", side_effect=probe),
            patch.object(sync, "remote_playlist", return_value=({VIDEO: 1}, True)),
            patch.object(sync, "download_track", side_effect=ValueError("processing failed")),
        ):
            with self.assertLogs(sync.logger, level="INFO") as log:
                self.assertEqual(sync.run_global_sync(manual=True)["status"], "partial")
            self.assertIn("MP3 audio lasts only 0.048s", "\n".join(log.output))
            self.assertEqual(saved.read_bytes(), b"truncated audio")
            self.assertEqual(self.track_rows()[0]["filename"], saved.name)
        with (
            patch.object(sync, "probe_mp3", side_effect=probe),
            patch.object(sync, "remote_playlist", return_value=({VIDEO: 1}, True)),
            patch.object(sync, "download_track", side_effect=retry) as download,
        ):
            result = sync.run_global_sync(manual=True)["results"][0]
            self.assertEqual(result["downloaded"], 1)
            self.assertEqual(saved.read_bytes(), b"complete audio")
            self.assertEqual(sync.run_global_sync(manual=True)["results"][0]["downloaded"], 0)
            download.assert_called_once()

    def test_ffmpeg_transcodes_and_publishes_order_and_identity_tags(self):
        source = self.root / "test.wav"
        cover = self.root / "test.png"
        title = "A" + "日本語" * 120
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-metadata", f"title={title}", str(source),
        ], check=True)
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=1200x600",
            "-frames:v", "1", "-threads", "1", str(cover),
        ], check=True)
        extractor = Mock()
        extractor.extract_info.return_value = {
            "id": VIDEO, "duration": 3,
            "requested_downloads": [{"filepath": str(source)}],
            "thumbnails": [{"filepath": str(cover)}],
        }
        with (
            patch.dict(sync.settings, {"postprocessing_trim_silence_seconds": None}),
            patch.object(sync, "downloader", return_value=nullcontext(extractor)),
        ):
            target, _ = sync.download_track({"name": "Test"}, VIDEO, 3, self.root)
        tags, duration = probe_mp3(target)
        self.assertAlmostEqual(duration, 3, delta=0.1)
        self.assertEqual(tags["track"], "3")
        self.assertEqual(tags["title"], title)
        self.assertEqual(tags["comment"], f"youtube_id={VIDEO}")
        self.assertIn("replaygain_track_gain", tags)
        probe = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", str(target),
        ], text=True)
        self.assertEqual(json.loads(probe)["streams"], [{"width": 1000, "height": 500}])
