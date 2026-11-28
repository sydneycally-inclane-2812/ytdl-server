# Configuration Guide

## app_config.json

Main application configuration file with the following options:

### Directory Settings

- **`root_dir`**: Root directory where downloaded media files are organized by user/playlist structure  
  Example: `"/srv/hgst/ytdl"`

- **`temp_dir`**: Temporary directory for in-progress downloads before moving to final location  
  Example: `"/srv/hgst/ytdl_temp"`

- **`database_path`**: Path to SQLite database file for tracking downloads and playlist state. Can be relative to the project root.  
  Example: `".database/database.db"`

### Service Settings

- **`redis_url`**: Redis server URL for Celery task queue  
  Example: `"redis://localhost:6379"`

- **`port`**: Port number for the FastAPI/Uvicorn server  
  Example: `8080`

### Logging

- **`logging_pattern`**: Logging configuration profile (matches patterns in logger_config.yaml)  
  Example: `"dev"` or `"prod"`

### Worker Behavior

- **`sleep_interval`** and **`max_sleep_interval`** set the lower and upper delay in seconds between yt-dlp media downloads.
- **`scan_wait`** sets the minimum number of minutes between automated global syncs.
- **`scan_wait_extra_maximum`** adds up to this many random minutes to the global backoff.
- **`js_runtimes`** accepts `deno` to use the service PATH or `deno:/absolute/path/to/deno` for an explicit binary.

### Post-Processing

- **`postprocessing_trim_silence_seconds`**: Number of seconds of silence to trim from start/end of audio files (null to disable)  
  Example: `null` or `2`