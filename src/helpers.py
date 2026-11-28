# Helper functions for initialization
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from yt_dlp import YoutubeDL
from yt_dlp.dependencies import yt_dlp_ejs
from yt_dlp.extractor.youtube.jsc._builtin import vendor as ejs_vendor
from yt_dlp.utils import DownloadError, version_tuple

METADATA_PIPELINE_VERSION = "2026-03-01.3"

homedir = Path(__file__).parent.parent.resolve()
with open(homedir / "config" / "app_config.json", "r") as f:
	_app_config = json.load(f)


def _current_runtime_config() -> dict:
	current = _app_config.get("current")
	if isinstance(current, str) and current in _app_config:
		candidate = _app_config[current]
		if isinstance(candidate, dict):
			return candidate
	return {}


def _build_audio_filter_chain(trim_silence_seconds) -> str | None:
	if not isinstance(trim_silence_seconds, (int, float)):
		trim_seconds = 0
	else:
		trim_seconds = trim_silence_seconds
	filters: list[str] = []

	if trim_seconds is not None and trim_seconds > 0:
		trim_value = f"{trim_seconds:g}"
		filters.append(
			"silenceremove=start_periods=1:start_duration="
			f"{trim_value}:start_threshold=-50dB:detection=peak"
		)
		filters.append(
			"areverse,silenceremove=start_periods=1:start_duration="
			f"{trim_value}:start_threshold=-50dB:detection=peak,areverse"
		)

	if not filters:
		return None
	return ",".join(filters)


def get_ytdl_opts(temp_dir: Path, playlist_folder: bool = True, album_name: str | None = None, suppress_logs: bool = True):
	"""
	Returns a ytdlp opt dictionary for a specified temp folder. Temp_dir must be a Path object.
	Downloads files to temp_dir.
	"""
	temp_dir = Path(temp_dir)

	os.umask(0o002)

	if not temp_dir.exists():
		temp_dir.mkdir(parents=True, exist_ok=True)

	if not os.access(str(temp_dir), mode=os.W_OK):
		raise ValueError(f"Invalid path or no write permission: {temp_dir}")

	if playlist_folder:
		outtmpl = str(temp_dir / "%(playlist_title)s" / "%(playlist_index)s - %(title)s.%(ext)s")
	else:
		outtmpl = str(temp_dir / "%(title)s.%(ext)s")

	runtime_config = _current_runtime_config()
	sleep_interval = runtime_config.get("sleep_interval", 3)
	max_sleep_interval = runtime_config.get("max_sleep_interval", 6)
	use_cookies = runtime_config.get("cookies", False)

	if not isinstance(sleep_interval, (int, float)):
		sleep_interval = 3
	if not isinstance(max_sleep_interval, (int, float)):
		max_sleep_interval = 6

	album_tag = (album_name or "").strip()
	album_meta_source = album_tag if album_tag else "%(playlist_title,playlist,uploader,channel,creator)s"
	cookie_file = str(homedir / "cookies" / "cookies.txt") if use_cookies else None


	ytdl_opts = {
		"format": "bestaudio[protocol!=m3u8_native][protocol!=m3u8]/bestaudio/best",
		"outtmpl": outtmpl,
		"extractor_args": {
			"youtube": {
				"player_client": ["default", "-android_sdkless"],
			}
		},
		"quiet": suppress_logs,
		"no_warnings": False,
		"noprogress": suppress_logs,
		"ignoreerrors": True,
		"retries": 5,
		"fragment_retries": 20,
		"continuedl": True,
		"concurrent_fragment_downloads": 4,
		"sleep_interval": sleep_interval,
		"max_sleep_interval": max_sleep_interval,
		"cookiefile": cookie_file,
		"writeinfojson": True,
		"writethumbnail": True,
		"parse_metadata": [
			"%(artists,artist,uploader,channel,creator)s:%(meta_artist)s",
			f"{album_meta_source}:%(meta_album)s",
			"%(track,title,fulltitle)s:%(meta_title)s",
			"%(playlist_index,track_number,track)s:%(meta_track)s",
			"%(release_year,release_date,upload_date,year)s:%(meta_date)s",
			"%(genre)s:%(meta_genre)s",
		],
		"postprocessors": [{"key": "FFmpegMetadata"}],
	}
	js_runtimes = normalize_js_runtimes(runtime_config.get("js_runtimes", None))
	if js_runtimes is not None:
		ytdl_opts["js_runtimes"] = js_runtimes

	logging.getLogger("dev").debug(
		"YT-DLP metadata pipeline=%s album_name=%r parse_metadata=%s postprocessors=%s",
		METADATA_PIPELINE_VERSION,
		album_name,
		ytdl_opts.get("parse_metadata"),
		[postprocessor.get("key") for postprocessor in ytdl_opts.get("postprocessors", [])],
	)

	return ytdl_opts


def validate_true_playlist_url(url: str) -> str:
	"""
	Verify a playlist URL and return a normalized URL. This standardizes the input and output.

	Scheme is optional, but the playlist must follow:
	www.youtube.com/playlist?list=<PLAYLIST_ID>
	"""
	pattern = re.compile(
		r"^(?:https?://)?(?:www\.)?youtube\.com/playlist\?"
		r"(?:.*&)?list=([A-Za-z0-9_-]+)(?:&.*)?$",
		re.IGNORECASE,
	)
	match = pattern.match(url.strip())
	if not match:
		raise ValueError(f"Invalid YouTube playlist URL {url}")
	playlist_id = match.group(1)
	try:
		check_playlist_accessible(url)
		return f"https://www.youtube.com/playlist?list={playlist_id}"
	except Exception as exc:
		raise ValueError(f"Invalid YouTube playlist URL {url}") from exc


class SolverYoutubeDL(YoutubeDL):
	"""Require Deno and the packaged YouTube challenge solver."""

	def __init__(self, options):
		configured = _current_runtime_config().get("js_runtimes")
		runtimes = normalize_js_runtimes(configured)
		if isinstance(configured, str) and os.path.isabs(configured.strip()):
			runtimes = {"deno": {"path": configured.strip()}}
		if runtimes and "deno" not in runtimes:
			raise RuntimeError("Deno is required. Set js_runtimes to deno or deno:/absolute/path/to/deno.")
		deno_config = (runtimes or {}).get("deno", {})
		super().__init__(options | {"js_runtimes": {"deno": deno_config}})
		try:
			if not yt_dlp_ejs:
				raise RuntimeError("Install yt-dlp-ejs to enable the YouTube JavaScript solver")
			if version_tuple(yt_dlp_ejs.version)[:2] != version_tuple(ejs_vendor.VERSION)[:2]:
				raise RuntimeError("The installed yt-dlp-ejs version is incompatible with yt-dlp. Install yt-dlp[default].")
			deno = self._js_runtimes["deno"].info
			if deno is None:
				location = deno_config.get("path") or "deno on the service PATH"
				raise RuntimeError(
					f"Cannot execute Deno at {location}. Set js_runtimes to "
					"deno:/absolute/path/to/deno and check executable and parent-directory permissions."
				)
			if not deno.supported:
				raise RuntimeError(f"Deno {deno.version} at {deno.path} is unsupported by the installed yt-dlp.")
		except Exception:
			self.close()
			raise

	def report_warning(self, message, *args, **kwargs):
		if "solving failed:" in message.lower():
			raise RuntimeError(f"YouTube JavaScript solver: {message}")
		super().report_warning(message, *args, **kwargs)


def check_youtube_solver():
	with SolverYoutubeDL({}):
		pass


def check_playlist_accessible(url: str) -> dict:
	"""
	Confirms that:
	- URL refers to a playlist
	- yt-dlp can access it (not private/deleted)
	Returns normalized playlist metadata.
	"""
	parsed = urlparse(url)
	qs = parse_qs(parsed.query)
	url_playlist_id = qs.get("list", [None])[0]

	opts = {
		"quiet": True,
		"skip_download": True,
		"extract_flat": True,
		"noplaylist": False,
		"playlist_items": "1",
	}

	try:
		with SolverYoutubeDL(opts) as ydl:
			info = ydl.extract_info(url, download=False)

		if not info:
			raise RuntimeError("No information returned")

		playlist_id = info.get("playlist_id") or info.get("id") or url_playlist_id
		if not playlist_id:
			raise RuntimeError("URL is not a playlist")

		if info.get("availability") == "private":
			raise RuntimeError("Playlist is private")

		return {
			"playlist_id": playlist_id,
			"title": info.get("title"),
			"count": info.get("playlist_count"),
		}
	except DownloadError as e:
		raise RuntimeError(str(e))

def normalize_js_runtimes(raw_js_runtimes):
	if raw_js_runtimes is None:
		return None

	if isinstance(raw_js_runtimes, dict):
		return raw_js_runtimes or None

	if isinstance(raw_js_runtimes, str):
		raw_js_runtimes = raw_js_runtimes.strip()
		if not raw_js_runtimes:
			return None

		if ":" in raw_js_runtimes:
			runtime, path = raw_js_runtimes.split(":", 1)
			runtime = runtime.strip()
			path = path.strip()

			if not runtime:
				return None

			if path:
				return {
					runtime: {
						"path": path,
					}
				}

			return {
				runtime: {},
			}

		return {
			raw_js_runtimes: {},
		}

	if isinstance(raw_js_runtimes, list):
		normalized = {}

		for item in raw_js_runtimes:
			if not isinstance(item, str):
				continue

			item = item.strip()
			if not item:
				continue

			if ":" in item:
				runtime, path = item.split(":", 1)
				runtime = runtime.strip()
				path = path.strip()

				if not runtime:
					continue

				normalized[runtime] = {"path": path} if path else {}
			else:
				normalized[item] = {}

		return normalized or None

	return None