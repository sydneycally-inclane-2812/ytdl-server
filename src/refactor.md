A redesign:

Scripts:
- More robust testing for scripts/up and scripts/start: Check file destinations in config to be reachable by the newly created users, make sure created files are 774, touch .database/database.db to initialize it and set it to 774
- Check that deno is available and reachable by celery-worker.

API:
- Need to add at least one CRD endpoint for user and playlists. admin can get all users and playlists

Celery:
- Enforces single worker pool, both for rate limiting and simplicity
- Add backoff timeout for automated syncing tasks, so syncing jobs needs to wait at least a certain amount of time before being triggered again.

Database:
UNREACHABLE means the source is not reachable via the internet (!200). DELETED means the source says this content is not available
- Move all metadata management to database.db
- add table CONTENT:
    - PLAY_ORDER INTEGER
    - PLAYLIST_ID CPK FK PLAYLIST.playlist_id
    - ID CPK VARCHAR: id of the clip
    - STATUS: "OK" or "DELETED"

- add to table PLAYLIST
    - STATUS VARCHAR: stores the status of the playlist. "SYNCED", "UNREACHABLE" or "DELETED".


Pipeline:
- Receives syncing signal, either from celery-beat or manual signal. If celery-beat, checks if backoff timeout expired, else exit.
- Scans all playlist folders and playlist database entries to ensure they match up (number of files is the same, sorted list of filename is the same). if not, match each entry's playlist_id with the song's embedded metadata, any file that doesn't have a corresponding entry or entry without file gets deleted
- Retrieve all playlists from PLAYLIST where STATUS not DELETED, query a sync job for each of the output.
- Loop through each playlist:
    - Retrieve list content from remote. If youtube says playlist deleted/not available put PLAYLIST.STATUS as DELETED and keep local, if network unavailable (not HTTP 200) then put PLAYLIST.STATUS as UNREACHABLE, exit. 
    - Retrieve playlist content from CONTENT where STATUS not DELETED, compare with remote to make changeset. if no changeset, exit.
    - Download changelist content to ytdl_temp/{playlist_id}. If file is reported by youtube as deleted/private, skip and add id to variable DELETED_ENTRIES
    - run postprocessing pipeline on the files - calculate replaygain, resize image, silence trimming, metadata edits 
    - === midway check: before this, if interrupted, remove the temporary files and exit. else, finish all of the subsequent tasks and exit.
    - Remove files in playlist folder as per changeset
    - Move files from ytdl_temp/{playlist_id} to the folder
    - Update table CONTENT with changeset, update CONTENT.STATUS for entries that has id in DELETED_ENTRIES to DELETED
    - Update playlist metadata order with ffmpeg
        - Match items by name and their embedded
    - Update table PLAYLIST.STATUS to SYNCED

