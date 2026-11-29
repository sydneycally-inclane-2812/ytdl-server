"""Serialize playlist syncs and store their membership and tags in SQLite."""

import fcntl
import json
import logging
import random
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from celery import Celery
from celery.worker import state as worker_state
from yt_dlp.networking.exceptions import HTTPError, TransportError

from helpers import SolverYoutubeDL, _build_audio_filter_chain, get_ytdl_opts
from metadata_cleanup import _extract_video_id, _write_tags, analyze_replaygain, build_target_tags, ffprobe_tags, probe_mp3
from sync_database import connect, initialize

homedir = Path(__file__).resolve().parent.parent
config = json.loads((homedir / "config/app_config.json").read_text())
settings = config[config["current"]]
DATA_ROOT_PATH = homedir / settings["root_dir"]
TEMP_BASE_PATH = homedir / settings["temp_dir"]
DB_PATH = homedir / settings["database_path"]
logger = logging.getLogger(settings.get("logging_pattern", "dev"))

redis_url = settings["redis_url"].rstrip("/")
celery = Celery("ytdl_worker", broker=f"{redis_url}/0", backend=f"{redis_url}/1")
celery.conf.update(
    worker_pool="solo",
    worker_concurrency=1,
    worker_prefetch_multiplier=1,
    beat_schedule={"schedule-playlist-sync": {
        "task": "celery_app.schedule_scan", "schedule": 30, "options": {"expires": 30},
    }},
)

SYNC_INTERVAL = max(1, int(settings.get("scan_wait", 12))) * 60
SYNC_JITTER = max(0, int(settings.get("scan_wait_extra_maximum", 0))) * 60
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
# The cover-art regression produced 0.048-second MP3s that still had valid tags.
MIN_AUDIO_SECONDS = 0.1
UNAVAILABLE_VIDEO = (
    "private video", "video is private", "video unavailable", "video is unavailable",
    "has been removed", "members-only",
)
UNAVAILABLE_PLAYLIST = (
    "this playlist does not exist", "the playlist does not exist", "playlist not found",
    "playlist is private", "private playlist", "playlist has been deleted",
    "channel/playlist does not exist", "the playlist does not exist.",
)


class SyncInterrupted(BaseException):
    """Unwind staging even if a library catches ordinary download errors."""


class DownloaderLog:
    def __init__(self, quiet):
        self.quiet = quiet

    def debug(self, message):
        if self.quiet or message.startswith("[debug]"):
            logger.debug("%s", message)
        else:
            logger.info("%s", message)

    def warning(self, message):
        logger.warning("%s", message)

    def error(self, message):
        logger.error("%s", message)


@contextmanager
def shutdown_window():
    if threading.current_thread() is not threading.main_thread():
        yield lambda: None
        return

    publishing = False
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGALRM)}

    def timed_out(*_):
        raise SyncInterrupted("Publishing exceeded the one-minute shutdown window")

    def request_stop(sig, frame):
        previous = handlers[sig]
        if callable(previous) and previous is not signal.default_int_handler:
            previous(sig, frame)
        if not publishing:
            raise SyncInterrupted("Shutdown requested before publishing")
        if not signal.getitimer(signal.ITIMER_REAL)[0]:
            signal.alarm(60)

    def begin_publishing():
        nonlocal publishing
        publishing = True

    signal.signal(signal.SIGALRM, timed_out)
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        yield begin_publishing
    finally:
        signal.alarm(0)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


@contextmanager
def downloader(options, stage, cls=SolverYoutubeDL):
    options = options | {"logger": DownloaderLog(options.get("quiet", False)), "noprogress": True}
    if settings.get("cookies"):
        cookie_file = stage / "cookies.txt"
        shutil.copyfile(homedir / "cookies/cookies.txt", cookie_file)
        options = options | {"cookiefile": str(cookie_file)}
    with cls(options) as ydl:
        yield ydl


class PlaylistYoutubeDL(SolverYoutubeDL):
    def process_ie_result(self, ie_result, download=True, extra_info=None):
        # yt-dlp can fill playlist_count using the number of extracted entries.
        count = ie_result.get("playlist_count")
        result = super().process_ie_result(ie_result, download, extra_info)
        if ie_result.get("_type") == "playlist" and result is not None:
            result["_source_count"] = count
        return result


def remote_playlist(playlist_id, stage):
    options = {
        "quiet": True, "extract_flat": "in_playlist", "lazy_playlist": False,
        "skip_download": True, "ignoreerrors": False, "socket_timeout": 45, "extractor_retries": 2,
    }
    url = f"https://www.youtube.com/playlist?list={playlist_id}"
    with downloader(options, stage, PlaylistYoutubeDL) as ydl:
        info = ydl.extract_info(url, download=False)
    if info and info.get("availability") == "private":
        raise ValueError("Playlist is private")
    if not info or info.get("id") != playlist_id or info.get("entries") is None:
        raise ValueError("Remote playlist listing is missing or does not match the requested playlist")
    entries = list(info["entries"])
    positions = info.get("requested_entries")
    ordered = positions is None or list(positions) == list(range(1, len(entries) + 1))
    targets = {}
    for position, entry in enumerate(entries, 1):
        video = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(video, str) or not VIDEO_ID.fullmatch(video):
            ordered = False
            continue
        targets.setdefault(video, position)
    count = info.get("_source_count")
    complete = ordered and type(count) is int and count == len(entries)
    logger.info(
        "YouTube playlist %s: entries=%d unique_videos=%d reported_count=%s ordered=%s complete=%s",
        playlist_id, len(entries), len(targets), count, ordered, complete,
    )
    # An unconfirmed listing still permits adding verified IDs.
    return targets, complete


def playlist_folder(row):
    parts = (row["owner"], row["playlist_id"])
    if any(part in ("", ".", "..") or Path(part).name != part for part in parts):
        raise ValueError("Invalid playlist storage path")
    root = DATA_ROOT_PATH.resolve()
    folder = root.joinpath(*parts)
    if folder.resolve() != folder:
        raise ValueError("Playlist storage path contains a symbolic link")
    folder.mkdir(parents=True, exist_ok=True, mode=0o2770)
    return folder


def library_files(folder):
    return {
        path.name: path for path in folder.iterdir()
        if path.name != "archive.json" and (path.is_symlink() or path.is_file())
    }


def import_archive(row, folder):
    if row["content_initialized"]:
        return
    archive_path = folder / "archive.json"
    files = library_files(folder)
    if not archive_path.exists() and any(path.suffix.lower() == ".mp3" for path in files.values()):
        raise ValueError("Existing MP3s have no archive.json to migrate")
    archive = json.loads(archive_path.read_text()) if archive_path.exists() else {}
    if not isinstance(archive, dict) or any(
        not isinstance(video, str) or not VIDEO_ID.fullmatch(video)
        or Path(name).name != name or Path(name).suffix.lower() != ".mp3"
        for name, video in archive.items()
    ):
        raise ValueError("Invalid legacy archive.json")
    imported = {}
    for order, (name, video) in enumerate(archive.items(), 1):
        path = files.get(name)
        if path is None or path.is_symlink():
            continue
        try:
            tags, _ = probe_mp3(path)
        except RuntimeError:
            # Keep the archive mapping for unreadable audio so it can be repaired.
            tags = {}
        if _extract_video_id(tags) in (None, video):
            # Legacy cleanup could strip the only embedded URL. The validated
            # archive provides the ID for those files until the next tag write.
            imported.setdefault(video, (row["id"], video, order, name, json.dumps(tags)))
    with connect(DB_PATH) as db:
        db.executemany(
            """INSERT INTO content (playlist_row, id, play_order, status, filename, tags)
               VALUES (?, ?, ?, 'OK', ?, ?) ON CONFLICT(playlist_row, id) DO NOTHING""",
            imported.values(),
        )
        db.execute("UPDATE playlist SET content_initialized = 1 WHERE id = ?", (row["id"],))
    logger.info("Playlist %s migration: imported=%d archive_entries=%d", row["id"], len(imported), len(archive))


def reconcile(row, folder):
    import_archive(row, folder)
    with connect(DB_PATH) as db:
        tracks = {
            track["id"]: dict(track) for track in db.execute(
                "SELECT * FROM content WHERE playlist_row = ?", (row["id"],),
            )
        }
    files = library_files(folder)
    kept = set()
    probed = {}
    missing = {}
    for video, track in tracks.items():
        if track["status"] == "DELETED":
            continue
        path = files.get(track["filename"])
        reason = "recorded filename is missing"
        if path is not None and not path.is_symlink():
            try:
                actual_tags, duration = probe_mp3(path)
            except RuntimeError as exc:
                # Keep the known path and row until a verified replacement is ready.
                track.update(actual_tags={}, audio_problem=f"cannot read saved MP3: {exc}")
                kept.add(path.name)
                continue
            probed[path.name] = (actual_tags, duration)
            embedded_id = _extract_video_id(actual_tags)
            old_tags = json.loads(track["tags"])
            if embedded_id == video or (embedded_id is None and actual_tags == old_tags):
                track.update(actual_tags=actual_tags, audio_problem=audio_problem(duration))
                kept.add(path.name)
                continue
            reason = f"embedded YouTube ID is {embedded_id!r}"
        elif path is not None:
            reason = "recorded filename is a symlink"
        missing[video] = reason

    # A file renamed outside sync or moved before a database commit is still
    # a confirmed pair when its embedded ID matches a known track.
    recovered = []
    for name, path in sorted(files.items()):
        if not missing:
            break
        if name in kept or path.is_symlink() or path.suffix.lower() != ".mp3":
            continue
        try:
            tags, duration = probed[name] if name in probed else probe_mp3(path)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            logger.warning("Playlist %s cannot verify %r for recovery: %s", row["id"], name, exc)
            continue
        video = _extract_video_id(tags)
        if video not in missing:
            continue
        track = tracks[video]
        logger.info("Playlist %s recovered track %s: %r -> %r (embedded ID matched)",
                    row["id"], video, track["filename"], name)
        track.update(filename=name, actual_tags=tags, audio_problem=audio_problem(duration))
        missing.pop(video)
        kept.add(name)
        recovered.append(video)

    orphans = files.keys() - kept
    for name in sorted(orphans):
        logger.info("Playlist %s deleting unmatched file %r", row["id"], name)
        files[name].unlink()
    if missing or recovered:
        with connect(DB_PATH) as db:
            # Reinsert recovered rows together so manually swapped names can be repaired.
            db.executemany(
                "DELETE FROM content WHERE playlist_row = ? AND id = ?",
                ((row["id"], video) for video in [*missing, *recovered]),
            )
            db.executemany(
                """INSERT INTO content (playlist_row, id, play_order, status, filename, tags, missed)
                   VALUES (:playlist_row, :id, :play_order, :status, :filename, :tags, :missed)""",
                (tracks[video] for video in recovered),
            )
    for video, reason in missing.items():
        logger.info("Playlist %s no usable local file for track %s (%r): %s",
                    row["id"], video, tracks[video]["filename"], reason)
        del tracks[video]
    logger.info("Playlist %s local scan: matched=%d recovered=%d missing=%d orphans_deleted=%d",
                row["id"], len(kept), len(recovered), len(missing), len(orphans))
    return tracks, missing


def audio_problem(duration):
    if duration is None:
        return "no MP3 audio stream with a measurable duration"
    if duration < MIN_AUDIO_SECONDS:
        return f"MP3 audio lasts only {duration:.3f}s"
    return None


def uses_id_as_name(stem, video):
    return stem == video or re.fullmatch(rf"{re.escape(video)}-[0-9a-f]{{32}}", stem) is not None


def track_filename(title, video, order, reserved):
    stem = unicodedata.normalize("NFC", title or "")
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', " ", stem)
    stem = " ".join(stem.split()).strip(". ")
    if not stem or uses_id_as_name(stem, video):
        stem = f"Track {order}"
    number = 1
    while True:
        suffix = ".mp3" if number == 1 else f" ({number}).mp3"
        truncated = stem.encode("utf-8")[:240 - len(suffix)].decode("utf-8", errors="ignore").rstrip(". ")
        filename = (truncated or "Track") + suffix
        key = unicodedata.normalize("NFC", filename).casefold()
        if key not in reserved:
            reserved.add(key)
            return filename
        number += 1


def prepare_tags(path, video, order, album, stored_tags=None):
    tags = ffprobe_tags(path)
    source = stored_tags or tags
    target = build_target_tags(path, source, str(order), album)
    if not source.get("title") or uses_id_as_name(target["title"], video):
        target["title"] = f"Track {order}"
    replay = {key: source[key] for key in ("replaygain_track_gain", "replaygain_track_peak") if key in source}
    if len(replay) != 2:
        replay = analyze_replaygain(path) or {}
    target.update(replay, comment=f"youtube_id={video}")
    _write_tags(path, target)
    if _extract_video_id(ffprobe_tags(path)) != video:
        raise ValueError(f"Published metadata has the wrong video ID for {video}")
    return target


def download_track(row, video, order, stage):
    options = get_ytdl_opts(stage, playlist_folder=False, album_name=row["name"],
                            suppress_logs=bool(settings.get("suppress_logs", True)))
    options.update(
        outtmpl=str(stage / "source.%(ext)s"), ignoreerrors=False, writeinfojson=False,
        noplaylist=True, socket_timeout=45, retries=2, fragment_retries=3,
    )
    options.pop("cookiefile", None)
    options["postprocessors"] = [{"key": "FFmpegMetadata", "add_chapters": False, "add_infojson": False}]
    with downloader(options, stage) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video}", download=True)
    if not info or info.get("id") != video:
        raise ValueError(f"Download returned an unexpected video for {video}")
    downloaded = info.get("requested_downloads") or []
    if len(downloaded) != 1 or not downloaded[0].get("filepath"):
        raise ValueError(f"Download did not return a source file for {video}")
    source = Path(downloaded[0]["filepath"])
    if source.parent != stage or not source.is_file():
        raise ValueError(f"Download did not produce a staged source file for {video}")
    cover = next(
        (Path(item["filepath"]) for item in info.get("thumbnails", ()) if item.get("filepath")),
        None,
    )
    path = stage / f"{video}.mp3"
    if cover is not None and (cover.parent != stage or not cover.is_file()):
        raise ValueError(f"Thumbnail did not produce a staged image for {video}")
    transcode_mp3(source, path, cover)
    tags = prepare_tags(path, video, order, row["name"])
    _, duration = probe_mp3(path)
    problem = audio_problem(duration)
    if problem:
        raise ValueError(f"MP3 verification failed for {video}: {problem}")
    expected = info.get("duration")
    if (
        not _build_audio_filter_chain(settings.get("postprocessing_trim_silence_seconds"))
        and isinstance(expected, (int, float))
        and duration < expected - max(1, expected * 0.10)
    ):
        raise ValueError(f"MP3 verification failed for {video}: audio lasts {duration:.2f}s, "
                         f"expected {expected:.2f}s from YouTube")
    return path, tags


def transcode_mp3(source, path, cover):
    if cover is not None:
        # Limit frames only in the separate image command. A frame limit in
        # the MP3 mux can end all output streams after the cover is written.
        with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
            jpeg = Path(scratch) / "cover.jpg"
            run_ffmpeg([
                "-i", str(cover), "-map", "0:v:0",
                "-vf", "scale=1000:1000:force_original_aspect_ratio=decrease",
                "-frames:v", "1", "-update", "1", str(jpeg),
            ])
            encode_mp3(source, path, jpeg)
    else:
        encode_mp3(source, path, None)


def encode_mp3(source, path, cover):
    command = ["-i", str(source)]
    if cover is not None:
        command.extend(["-i", str(cover)])
    command.extend(["-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "3"])
    audio_filter = _build_audio_filter_chain(settings.get("postprocessing_trim_silence_seconds"))
    if audio_filter:
        command.extend(["-af", audio_filter])
    if cover is not None:
        command.extend(["-map", "1:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic"])
    run_ffmpeg([*command, str(path)])


def run_ffmpeg(args):
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", *args],
        capture_output=True, encoding="utf-8", errors="replace", timeout=300,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "FFmpeg could not process the staged media")


def remote_failure_status(error):
    message = str(error).lower()
    if any(hint in message for hint in UNAVAILABLE_PLAYLIST):
        return "DELETED"
    details = getattr(error, "exc_info", None)
    wrapped = details[1] if details else error
    cause = getattr(wrapped, "cause", None) or wrapped
    if isinstance(cause, (HTTPError, TransportError)) or any(hint in message for hint in (
        "http error", "connection", "timed out", "network", "unreachable",
        "temporary failure in name resolution", "unable to download webpage",
    )):
        return "UNREACHABLE"
    return None


def record_result(row_id, status, error=None, *, reset_removals=False):
    with connect(DB_PATH) as db:
        if reset_removals:
            db.execute("UPDATE content SET missed = 0 WHERE playlist_row = ? AND missed <> 0", (row_id,))
        db.execute(
            "UPDATE playlist SET status = ?, sync_error = ? WHERE id = ?",
            (status, error[:1000] if error else None, row_id),
        )


def sync_playlist(row, stage, begin_publishing):
    started = time.monotonic()
    logger.info("Playlist %s sync started: owner=%s playlist_id=%s name=%r",
                row["id"], row["owner"], row["playlist_id"], row["name"])
    folder = playlist_folder(row)
    tracks, missing = reconcile(row, folder)
    try:
        targets, complete = remote_playlist(row["playlist_id"], stage)
    except Exception as exc:
        status = remote_failure_status(exc)
        logger.warning("Playlist %s %s: %s", row["id"], status, exc)
        record_result(row["id"], status, str(exc), reset_removals=True)
        return {"status": status or "failed"}

    pending_removals = {
        video: track["missed"] + 1 if complete else 0
        for video, track in tracks.items() if video not in targets
    }
    removals = {video for video, count in pending_removals.items() if count >= 2}
    changes = {}
    staged = {}
    renames = {}
    reserved = {unicodedata.normalize("NFC", path.name).casefold() for path in folder.iterdir()}
    repairs = {video: track["audio_problem"] for video, track in tracks.items() if track.get("audio_problem")}
    for video, track in tracks.items():
        filename = track["filename"]
        if filename and video not in removals and video not in repairs and uses_id_as_name(Path(filename).stem, video):
            title = track["actual_tags"].get("title") or json.loads(track["tags"]).get("title")
            new_filename = track_filename(title, video, targets.get(video, track["play_order"]), reserved)
            renames[video] = new_filename
            changes[video] = (track["play_order"], "OK", new_filename, track["tags"])

    to_repair = targets.keys() & repairs.keys()
    to_download = (targets.keys() - tracks.keys()) | to_repair
    held = len(pending_removals) - len(removals)
    logger.info(
        "Playlist %s plan: remote=%d complete=%s matched=%d downloads_needed=%d repairs_needed=%d filename_updates=%d "
        "removals_confirmed=%d removals_held=%d",
        row["id"], len(targets), complete, len(targets) - len(to_download), len(to_download),
        len(to_repair), len(renames), len(removals), held,
    )
    errors = []
    downloaded = 0
    retagged = 0
    unavailable = 0
    end = max((track["play_order"] for track in tracks.values()), default=0)
    for video, order in targets.items():
        track = tracks.get(video)
        if not complete:
            # Preserve known ordering on partial results and append discoveries.
            order = track["play_order"] if track else end + order
        if track and track["status"] == "DELETED":
            if track["play_order"] != order:
                changes[video] = (order, "DELETED", None, "{}")
            continue
        if track and video not in to_repair:
            tags = json.loads(track["tags"])
            tag_updates = []
            if tags.get("track") != str(order):
                tag_updates.append(f"track number {tags.get('track')!r} -> {order}")
            if tags.get("comment") != f"youtube_id={video}":
                tag_updates.append("missing canonical YouTube ID tag")
            if row["name"] and tags.get("album") != row["name"]:
                tag_updates.append("album changed")
            differing = [key for key, value in tags.items() if track["actual_tags"].get(key) != value]
            if differing:
                tag_updates.append(f"file tags differ: {', '.join(differing)}")
            if not tag_updates:
                logger.debug("Playlist %s keeping track %s (%r): file and tags match",
                             row["id"], video, track["filename"])
                continue
            logger.info("Playlist %s updating tags locally for %s (%r): %s",
                        row["id"], video, track["filename"], "; ".join(tag_updates))
            source = folder / track["filename"]
            path = stage / f"tags-{video}.mp3"
            shutil.copyfile(source, path)
            stored_tags = tags if tags.get("comment") == f"youtube_id={video}" else None
            prepared = prepare_tags(path, video, order, row["name"], stored_tags)
            filename = renames.get(video, track["filename"])
            retagged += 1
        else:
            reason = repairs.get(video) or missing.get(video, "no saved content record")
            logger.info("Playlist %s downloading track %s (position %d): %s", row["id"], video, order, reason)
            try:
                with tempfile.TemporaryDirectory(prefix=f"{video}-", dir=stage) as scratch:
                    path, prepared = download_track(row, video, order, Path(scratch))
                    path = path.rename(stage / f"{video}.mp3")
            except Exception as exc:
                if track is None and any(hint in str(exc).lower() for hint in UNAVAILABLE_VIDEO):
                    changes[video] = (order, "DELETED", None, "{}")
                    unavailable += 1
                    logger.info("Playlist %s track %s marked unavailable: %s", row["id"], video, exc)
                else:
                    logger.warning("Playlist %s track %s failed during download or processing: %s",
                                   row["id"], video, exc, exc_info=True)
                    errors.append(f"{video}: {exc}")
                continue
            filename = track["filename"] if track else track_filename(prepared.get("title"), video, order, reserved)
            downloaded += 1
        changes[video] = (order, "OK", filename, json.dumps(prepared))
        staged[video] = path

    begin_publishing()
    for video in removals:
        filename = tracks[video]["filename"]
        if filename:
            logger.info("Playlist %s removing track %s (%r): absent from two complete scans",
                        row["id"], video, filename)
            (folder / filename).unlink(missing_ok=True)
    for video, filename in renames.items():
        old_filename = tracks[video]["filename"]
        if video not in staged:
            (folder / old_filename).rename(folder / filename)
        logger.info("Playlist %s renaming track %s locally: %r -> %r", row["id"], video, old_filename, filename)
    for video, path in staged.items():
        destination = folder / changes[video][2]
        if video in tracks:
            (folder / tracks[video]["filename"]).unlink(missing_ok=True)
        path.chmod(0o774)
        shutil.move(path, destination)
        logger.info("Playlist %s published %s: %r", row["id"], video, destination.name)

    if not complete:
        errors.append("Remote playlist listing could not be confirmed complete")
    if pending_removals.keys() - removals and complete:
        errors.append("Waiting for a second complete scan to confirm removals")
    status = "SYNCED" if not errors else None
    with connect(DB_PATH) as db:
        db.executemany("DELETE FROM content WHERE playlist_row = ? AND id = ?",
                       ((row["id"], video) for video in removals))
        db.execute("UPDATE content SET missed = 0 WHERE playlist_row = ? AND missed <> 0", (row["id"],))
        db.executemany("UPDATE content SET missed = ? WHERE playlist_row = ? AND id = ?",
                       ((count, row["id"], video) for video, count in pending_removals.items() if video not in removals))
        db.executemany(
            """INSERT INTO content (playlist_row, id, play_order, status, filename, tags)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(playlist_row, id) DO UPDATE SET
                   play_order = excluded.play_order, status = excluded.status,
                   filename = excluded.filename, tags = excluded.tags""",
            ((row["id"], video, *change) for video, change in changes.items()),
        )
        db.execute(
            "UPDATE playlist SET status = ?, sync_error = ? WHERE id = ?",
            (status, "; ".join(errors)[:1000] if errors else None, row["id"]),
        )
    logger.info(
        "Playlist %s finished: status=%s downloaded=%d retagged=%d renamed=%d removed=%d "
        "unavailable=%d download_failures=%d elapsed=%.1fs",
        row["id"], status or "pending", downloaded, retagged, len(renames), len(removals),
        unavailable, len(to_download) - downloaded - unavailable, time.monotonic() - started,
    )
    return {"status": status or "pending", "published": len(staged), "downloaded": downloaded,
            "renamed": len(renames), "removed": len(removals)}


def run_global_sync(requested_at=None, *, manual=False):
    initialize(DB_PATH)
    with DB_PATH.with_name(f"{DB_PATH.name}.sync-lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "skipped", "playlists": 0}
        return sync_all_playlists(requested_at, manual=manual)


def sync_all_playlists(requested_at, *, manual):
    now = time.time()
    interval = SYNC_INTERVAL + random.uniform(0, SYNC_JITTER)
    with connect(DB_PATH) as db:
        schedule = db.execute("SELECT * FROM sync_state WHERE id = 1").fetchone()
        if (not manual and schedule["next_sync_at"] > now) or (
            requested_at is not None and schedule["started_at"] >= requested_at
        ):
            return {"status": "skipped", "playlists": 0}
        db.execute("UPDATE sync_state SET next_sync_at = ?, started_at = ? WHERE id = 1", (now + interval, now))
        playlist_ids = [
            row["id"] for row in db.execute(
                """SELECT p.id FROM playlist p JOIN user u ON u.name = p.owner
                   WHERE p.active = 1 AND u.active = 1 AND p.status IS NOT 'DELETED'
                   ORDER BY p.id"""
            )
        ]

    results = []
    logger.info("Global sync started: trigger=%s eligible_playlists=%d", "manual" if manual else "beat", len(playlist_ids))
    for row_id in playlist_ids:
        if worker_state.should_stop is not None:
            return {"status": "interrupted", "playlists": len(results)}
        with connect(DB_PATH) as db:
            row = db.execute(
                """SELECT p.* FROM playlist p JOIN user u ON u.name = p.owner
                   WHERE p.id = ? AND p.active = 1 AND u.active = 1 AND p.status IS NOT 'DELETED'""",
                (row_id,),
            ).fetchone()
        if row is None:
            continue
        try:
            with shutdown_window() as begin_publishing:
                workspace = TEMP_BASE_PATH / ".playlist-sync" / str(row_id)
                workspace.mkdir(parents=True, exist_ok=True, mode=0o2770)
                for stale in workspace.glob("run-*"):
                    if stale.is_dir() and not stale.is_symlink():
                        shutil.rmtree(stale)
                with tempfile.TemporaryDirectory(prefix="run-", dir=workspace) as scratch:
                    result = sync_playlist(row, Path(scratch), begin_publishing)
        except SyncInterrupted as exc:
            logger.info("Playlist %s: %s", row_id, exc)
            return {"status": "interrupted", "playlists": len(results)}
        except Exception as exc:
            logger.exception("Playlist %s sync failed", row_id)
            record_result(row_id, None, str(exc), reset_removals=True)
            result = {"status": "failed"}
        results.append(result | {"playlist_row": row_id})

    with connect(DB_PATH) as db:
        db.execute("UPDATE sync_state SET next_sync_at = ? WHERE id = 1", (time.time() + interval,))
    status = "success" if all(result["status"] == "SYNCED" for result in results) else "partial"
    logger.info("Global sync finished: status=%s playlists=%d automated_cooldown=%.0fs", status, len(results), interval)
    return {"status": status, "playlists": len(results), "results": results}


@celery.task
def schedule_scan():
    return run_global_sync()


@celery.task
def enqueue_all(requested_at=None):
    return run_global_sync(requested_at, manual=True)
