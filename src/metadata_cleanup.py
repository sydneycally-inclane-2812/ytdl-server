from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from pathlib import Path


NOISY_FIELDS = ("description", "synopsis", "purl")


def analyze_replaygain(audio_file: Path) -> dict[str, str] | None:
	cmd = [
		"ffmpeg",
		"-v",
		"info",
		"-i",
		str(audio_file),
		"-af",
		"replaygain",
		"-f",
		"null",
		"-",
	]
	# FFmpeg can truncate displayed tags in the middle of a UTF-8 character.
	result = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=300)
	if result.returncode != 0:
		raise RuntimeError(result.stderr.strip() or f"ffmpeg replaygain analyze failed with exit code {result.returncode}")

	stderr_text = result.stderr or ""
	gain_match = re.search(r"track_gain\s*=\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*dB", stderr_text)
	peak_match = re.search(r"track_peak\s*=\s*([0-9]+(?:\.[0-9]+)?)", stderr_text)

	if not gain_match or not peak_match:
		return None

	gain_db = float(gain_match.group(1))
	peak = float(peak_match.group(1))
	return {
		"replaygain_track_gain": f"{gain_db:+.2f} dB",
		"replaygain_track_peak": f"{peak:.6f}",
	}


def _ffprobe(audio_file: Path, entries: str) -> dict:
	cmd = [
		"ffprobe",
		"-v",
		"error",
		"-show_entries",
		entries,
		"-of",
		"json",
		str(audio_file),
	]
	result = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=30)
	if result.returncode != 0:
		raise RuntimeError(result.stderr.strip() or f"ffprobe failed with exit code {result.returncode}")

	return json.loads(result.stdout or "{}")


def _format_tags(payload: dict) -> dict[str, str]:
	tags = payload.get("format", {}).get("tags", {})
	if not isinstance(tags, dict):
		return {}
	return {str(key).lower(): str(value) for key, value in tags.items()}


def ffprobe_tags(audio_file: Path) -> dict[str, str]:
	return _format_tags(_ffprobe(audio_file, "format_tags"))


def probe_mp3(audio_file: Path) -> tuple[dict[str, str], float | None]:
	payload = _ffprobe(audio_file, "stream=codec_type,codec_name,duration:format_tags")
	for stream in payload.get("streams", ()):
		if stream.get("codec_type") != "audio" or stream.get("codec_name") != "mp3":
			continue
		try:
			duration = float(stream.get("duration", "nan"))
		except (TypeError, ValueError):
			continue
		if math.isfinite(duration) and duration > 0:
			return _format_tags(payload), duration
	return _format_tags(payload), None


def _normalize(value: str | None) -> str:
	if value is None:
		return ""
	return value.strip()


def _normalize_track(value: str) -> str:
	text = _normalize(value)
	if not text:
		return ""
	main = text.split("/", 1)[0].strip()
	if not main:
		return ""
	if main.isdigit():
		return str(int(main))
	return main


def _extract_video_id(tags: dict[str, str]) -> str | None:
	comment = _normalize(tags.get("comment"))
	if comment:
		match = re.search(r"youtube_id=([A-Za-z0-9_-]{11})", comment)
		if match:
			return match.group(1)
		match = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", comment)
		if match:
			return match.group(1)

	for key in ("purl", "description", "synopsis"):
		value = _normalize(tags.get(key))
		if not value:
			continue
		match = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", value)
		if match:
			return match.group(1)

	return None


def build_target_tags(
	audio_file: Path,
	tags: dict[str, str],
	preferred_track: str | None = None,
	playlist_name: str | None = None,
) -> dict[str, str]:
	existing_title = _normalize(tags.get("title"))
	existing_artist = _normalize(tags.get("artist"))
	existing_album = _normalize(tags.get("album"))
	preferred_track_normalized = _normalize_track(preferred_track or "")
	if not preferred_track_normalized:
		raise ValueError("Missing playlist track index for file")

	title = existing_title or audio_file.stem
	artist = existing_artist or "Unknown Artist"
	album = _normalize(playlist_name) or existing_album or audio_file.parent.name
	album_artist = album
	track = preferred_track_normalized

	target = {
		"title": title,
		"artist": artist,
		"album": album,
		"album_artist": album_artist,
		"track": track,
		"date": "2025",
	}

	for optional_key in ("genre", "disc"):
		value = _normalize(tags.get(optional_key))
		if value:
			target[optional_key] = value

	return target


def _write_tags(audio_file: Path, target_tags: dict[str, str]) -> tuple[bool, dict[str, str], dict[str, str]]:
	current_tags = ffprobe_tags(audio_file)

	changed = False
	for key, value in target_tags.items():
		if _normalize(current_tags.get(key)) != _normalize(value):
			changed = True
			break

	if not changed and not any(_normalize(current_tags.get(field)) for field in NOISY_FIELDS):
		return False, current_tags, current_tags

	with tempfile.NamedTemporaryFile(suffix=".mp3", dir=audio_file.parent, delete=False) as temp_file:
		temp_path = Path(temp_file.name)

	cmd = [
		"ffmpeg",
		"-v",
		"error",
		"-y",
		"-i",
		str(audio_file),
		"-map",
		"0",
		"-c",
		"copy",
		"-id3v2_version",
		"3",
	]

	for key, value in target_tags.items():
		cmd.extend(["-metadata", f"{key}={value}"])

	for noisy_key in NOISY_FIELDS:
		cmd.extend(["-metadata", f"{noisy_key}="])

	cmd.append(str(temp_path))

	try:
		result = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=180)
		if result.returncode != 0:
			raise RuntimeError(result.stderr.strip() or f"ffmpeg failed with exit code {result.returncode}")
		temp_path.replace(audio_file)
		return True, current_tags, ffprobe_tags(audio_file)
	finally:
		temp_path.unlink(missing_ok=True)
