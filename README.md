# ytdl-server

A yt-dlp wrapper with ffmpeg for automated downloading and organizing of YouTube playlists as MP3 files. Manages multiple users and playlists with automated synchronization. Could this have been a docker image? Yes. It wouldn't have been a fun experiment with Linux, handling least privilages and non-root execution though. 

## Features

- Automated YouTube playlist downloading and conversion to MP3
- Multi-user support with organized file structure
- RESTful API for configuration and control
- Background task processing with Celery workers
- Automatic playlist scanning and synchronization
- Database tracking of downloaded content

## Architecture

### Uvicorn Server
FastAPI application handling:
- REST API endpoints for user interactions
- Worker configuration and job management
- Database operations and state management
- Systemd service integration for production deployment

### Global playlist sync

A single Celery worker with concurrency 1 syncs all active playlists in one run.
Celery Beat uses the global backoff configured in `scan_wait` and
`scan_wait_extra_maximum`. `POST /api/tasks/enqueue` requests a manual global
run and bypasses that backoff.

The first sync of an existing playlist imports its `archive.json` into SQLite.
Keep the legacy archive available for that first sync. If a legacy playlist
contains MP3s and has no archive, the worker records an error and leaves those
files in place. After migration, SQLite owns the filenames, ordering, and
published tags. At the start of each sync, the worker deletes unmatched files
and drops rows for missing files. Two complete remote listings must confirm an
absent track before the worker deletes it from the local copy.

Downloads and updates to existing tags are prepared in staging. If the worker
is asked to stop during staging, it removes those temporary files. If shutdown
starts during publishing, the current playlist has up to 60 seconds to finish
its file moves and database updates. A later sync reconciles any mismatches
left by an interrupted publish.

### File organization

Playlists live under `{user}/{playlist_id}/`. MP3 filenames use the track title,
with a numeric suffix when two names collide. The YouTube ID is stored in the
MP3 comment and in SQLite. Sync renames older ID-based filenames from their
title tags using the existing local files.

## Prerequisites

- Python >= 3.11
- ffmpeg
- Redis (for Celery task queue)
- yt-dlp and yt-dlp-ejs
- Deno, executable by both service accounts

## Installation

1. Clone the repository:
```bash
git clone https://github.com/sydneycally-inclane-2812/ytdl-server.git
cd ytdl-server
```

2. Install uv:
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

3. Install system dependencies:
```bash
# Debian/Ubuntu
sudo apt install ffmpeg redis

# Arch Linux
sudo pacman -S ffmpeg redis
```

4. Install Python dependencies:
```bash
uv sync
```

5. Configure environment variables:
```bash
cp env.template .env
# Edit .env with your settings
```

6. Configure application:
```bash
# Edit config/app_config.json with your settings
```

## Configuration

- `config/app_config.json`: Main application configuration, database path, Redis URL, etc.
- `config/logger_config.yaml`: Logging configuration
- `.env`: Environment variables (Only passkey for administration for now)
- `config/systemd/`: Systemd service template for production

See [config/README.md](config/README.md) for detailed configuration options.

## Usage

### Development

Start the development server:
```bash
./scripts/up
```

### Production

1. Set up systemd service:
```bash
sudo cp config/systemd/ytdl-server.service.template /etc/systemd/system/ytdl-server.service
# Edit service file with your paths
sudo systemctl enable ytdl-server
sudo systemctl start ytdl-server
```

2. Or use the production startup script:
```bash
./scripts/start
# Once up, stop service with either
systemctl stop ytdl-server
# Or
./scripts/stop
```

### API Endpoints

The server exposes REST endpoints for:
- Managing users and playlists
- Triggering scans and syncs
- Querying download status
- Configuring worker behavior

Access API documentation at `http://localhost:<8081 or your preconfigured port in config/app_config.json>/docs` when running.

Administrators can call `GET /api/user/get_all` or
`GET /api/playlist/get_all?include_all=true` with the configured `PASSKEY`
in the `X-Passkey` header. The playlist response includes sync status and the
most recent sync error when one is recorded.

## Development

### Project Structure
```
src/          # Main application code
  main.py     # FastAPI application
  celery_app.py  # Celery worker configuration
  helpers.py  # Utility functions
config/       # Configuration files
scripts/      # Startup and utility scripts
test/         # Test files
checks/       # Health check scripts
```

### Notes on deployment
This code was originally written in a linux container in Proxmox, deployed in another Proxmox container. 
- Permissions are pretty much all handled by `scripts/start` and `scripts/up`, but if you used a passed through drive as storage, make sure to create the folders on host beforehand and set the right permissions to the right gid. Example:
``` bash
# GID is set to 3638 for ytdl group
setfacl -R -m u:103638:rx /srv/shared/ytdl
setfacl -R -d -m u:103638:rx /srv/shared/ytdl
```
Be smart and use setfacl, don't waste 5 hours fixing permissions with `chmod` and `chown` like me.

## Dependencies

- **FastAPI + Uvicorn**: REST API server
- **Celery + Redis**: Distributed task queue
- **yt-dlp**: YouTube content downloading
- **ffmpeg**: Audio conversion
- **aiosqlite**: Async database operations
- **pyyaml**: Configuration parsing

## License

AGPL-3.0
