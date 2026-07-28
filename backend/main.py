import os
import re
import json
import time
import uuid
import signal
import shutil
import asyncio
import zipfile
from collections import Counter
from typing import Dict, Optional
from urllib.parse import urlparse, parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

# yt_dlp is used for metadata extraction; downloads run via subprocess so they
# can be cancelled by killing the process group.
import yt_dlp

app = FastAPI(title="YouTube to MP3 API")

# Storage for progress and active tasks
progress_data: Dict[str, dict] = {}
active_processes: Dict[str, asyncio.subprocess.Process] = {}

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "/tmp/downloads")
# Hard cap on how many tracks a single playlist/album task may download.
MAX_PLAYLIST_ITEMS = int(os.getenv("MAX_PLAYLIST_ITEMS", "100"))
# Files older than this are removed by the janitor.
FILE_TTL_SECONDS = int(os.getenv("FILE_TTL_SECONDS", "3600"))

if not os.path.exists(DOWNLOAD_DIR):
    os.makedirs(DOWNLOAD_DIR)


def task_dir(task_id: str) -> str:
    """Each task owns a directory, so playlist tracks never collide."""
    return os.path.join(DOWNLOAD_DIR, task_id)


def set_progress(task_id: str, **fields):
    """Merge fields into a task's progress instead of replacing the dict.

    Replacing wholesale used to drop keys like `title` and `kind`, which then
    had to be re-injected at every call site.
    """
    progress_data.setdefault(task_id, {}).update(fields)


def is_cancelled(task_id: str) -> bool:
    return progress_data.get(task_id, {}).get("status") == "cancelled"


def sanitize(name: str) -> str:
    """Make a title safe for use in a Content-Disposition filename."""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip(" .")
    return cleaned[:120] or "audio"


def clean_artist(name: str) -> str:
    """Strip YouTube's auto-generated channel suffixes from an artist name.

    Album tracks usually come from an auto-generated "<Artist> - Topic"
    channel; "VEVO" shows up on label-run channels. Neither belongs in a
    filename the user sees.
    """
    name = re.sub(r"\s*-\s*Topic$", "", (name or "").strip())
    name = re.sub(r"VEVO$", "", name).strip()
    return name


def playlist_artist(info: dict) -> Optional[str]:
    """Best guess at the artist behind a playlist, from its entries.

    A playlist's own metadata carries no uploader (YouTube leaves `channel`
    and `uploader` null on OLAK5uy album playlists), so the only signal is
    the tracks themselves.

    Consensus alone is not enough: a fan-curated playlist whose videos all
    come from one channel would get named after that uploader, who is not the
    artist. So we also require evidence that this really is a release —
    either YouTube's auto-generated album ID, or auto-generated "- Topic"
    artist channels.
    """
    entries = [e for e in (info.get("entries") or []) if e]
    if not entries:
        return None

    raw = [(e.get("channel") or e.get("uploader") or "").strip() for e in entries]
    names = [clean_artist(n) for n in raw if n]
    if not names:
        return None

    top, count = Counter(names).most_common(1)[0]
    # Two thirds is loose enough for an album with one guest-artist track,
    # tight enough to reject a genuinely mixed playlist.
    if count < len(entries) * 2 / 3:
        return None

    # YouTube mints OLAK5uy_ ids for real releases; RDCLAK5uy_ for auto mixes.
    is_album_id = str(info.get("id") or "").startswith(("OLAK5uy_", "RDCLAK5uy_"))
    topic_channels = sum(1 for n in raw if n.endswith("- Topic"))
    if is_album_id or topic_channels >= len(entries) * 2 / 3:
        return top
    return None


def display_title(info: dict) -> str:
    """Build the user-facing name: "Artist - Album" when we can identify both.

    YouTube Music also prefixes some album playlists with a literal "Album - ",
    which reads as noise once the real artist is in front of it.
    """
    title = (info.get("title") or "").strip()
    title = re.sub(r"^Album\s+-\s+", "", title).strip()
    if not title:
        return "audio"

    artist = playlist_artist(info)
    if not artist:
        return title
    # Don't build "Artist - Artist - Album" out of an already-qualified title.
    if re.match(rf"^{re.escape(artist)}\s*[-–]\s*", title, re.IGNORECASE):
        return title
    return f"{artist} - {title}"


# --- Metadata ---------------------------------------------------------------

def extract_flat(url: str, noplaylist: bool = False) -> dict:
    """Extract without descending into every video of a playlist.

    `in_playlist` keeps playlist entries as stubs, which turns a 50-track album
    from minutes of extraction into a single request. `noplaylist` mirrors the
    download's `--no-playlist`, so a watch?v=..&list=.. URL probed for a single
    track reports that track instead of the album around it.
    """
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "noplaylist": noplaylist,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def entry_thumbnail(entry: dict) -> Optional[str]:
    if entry.get("thumbnail"):
        return entry["thumbnail"]
    thumbs = entry.get("thumbnails") or []
    return thumbs[-1].get("url") if thumbs else None


def points_at_one_video(url: str) -> bool:
    """True for watch?v=..&list=.., which can be read as a track or a playlist.

    A bare /playlist?list=.. also carries `list`, but names no single video,
    so offering "just this track" there would have nothing to download.
    """
    try:
        query = parse_qs(urlparse(url).query)
        return bool(query.get("v") and query.get("list"))
    except Exception:
        return False


@app.post("/metadata")
async def get_metadata(request: Request):
    data = await request.json()
    url = data.get("url")
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    try:
        loop = asyncio.get_event_loop()
        info = await loop.run_in_executor(None, extract_flat, url)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    if info is None:
        raise HTTPException(status_code=400, detail="Could not read this URL")

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        tracks = [
            {
                "index": i + 1,
                "title": e.get("title") or f"Track {i + 1}",
                "duration": e.get("duration"),
                "uploader": e.get("uploader") or e.get("channel"),
            }
            for i, e in enumerate(entries)
        ]
        total = info.get("playlist_count") or len(tracks)
        return {
            "kind": "playlist",
            # Same name the ZIP will carry, so the preview matches the download.
            "title": display_title(info),
            "uploader": playlist_artist(info) or info.get("uploader") or info.get("channel"),
            "thumbnail": entry_thumbnail(entries[0]) if entries else None,
            "track_count": total,
            "tracks": tracks[:MAX_PLAYLIST_ITEMS],
            "truncated": total > MAX_PLAYLIST_ITEMS,
            "max_items": MAX_PLAYLIST_ITEMS,
            # A watch?v=..&list=.. URL can be taken either way, so let the user pick.
            "single_available": points_at_one_video(url),
        }

    return {
        "kind": "single",
        "title": info.get("title"),
        "thumbnail": info.get("thumbnail"),
        "description": (info.get("description") or "")[:200],
        "duration": info.get("duration"),
        "uploader": info.get("uploader"),
    }


# --- Extraction -------------------------------------------------------------

@app.post("/extract")
async def start_extraction(request: Request):
    data = await request.json()
    url = data.get("url")
    quality = str(data.get("quality", "192"))
    # "playlist" downloads every track; anything else downloads the single video.
    mode = data.get("mode", "single")

    if not url:
        raise HTTPException(status_code=400, detail="URL is required")
    if not re.fullmatch(r"\d{2,3}", quality):
        raise HTTPException(status_code=400, detail="Invalid quality")

    task_id = str(uuid.uuid4())
    set_progress(task_id, status="starting", progress="0", kind=mode)
    asyncio.create_task(run_yt_dlp(task_id, url, quality, mode))
    return {"task_id": task_id}


@app.post("/cancel/{task_id}")
async def cancel_extraction(task_id: str):
    process = active_processes.get(task_id)
    if process:
        try:
            # Kill the whole process group (yt-dlp + ffmpeg children)
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            set_progress(task_id, status="cancelled", message="Extraction cancelled by user")
            return {"status": "cancelling"}
        except Exception as e:
            print(f"Error killing process group: {e}")

    if task_id in progress_data and progress_data[task_id]["status"] not in ("completed", "error"):
        set_progress(task_id, status="cancelled", message="Task cancelled")
        shutil.rmtree(task_dir(task_id), ignore_errors=True)
        return {"status": "cancelled"}

    raise HTTPException(status_code=404, detail="Task not found or already finished")


def build_command(task_id: str, url: str, quality: str, is_playlist: bool) -> list:
    out_dir = task_dir(task_id)
    manifest = os.path.join(out_dir, "manifest.txt")

    if is_playlist:
        output_template = os.path.join(out_dir, "%(playlist_index)02d - %(title)s.%(ext)s")
    else:
        output_template = os.path.join(out_dir, "%(title)s.%(ext)s")

    cmd = [
        "yt-dlp",
        "--newline",
        "--no-color",
        # Emit one parseable line per progress tick, carrying playlist position.
        "--progress-template",
        (
            "download:PROG|%(info.playlist_index)s|%(info.n_entries)s"
            "|%(progress._percent_str)s|%(progress._speed_str)s"
            "|%(progress._eta_str)s|%(info.title)s"
        ),
        # Record every finished file so we know what to zip / serve.
        "--print-to-file", "after_move:%(filepath)s", manifest,
        "--format", "bestaudio/best",
        "--extract-audio",
        "--audio-format", "mp3",
        "--audio-quality", quality,
        # Tag the MP3s so an album lands in a player correctly ordered.
        "--embed-metadata",
        "--embed-thumbnail",
        "--output", output_template,
    ]

    if is_playlist:
        cmd += [
            "--yes-playlist",
            # One dead track must not abort the rest of the album.
            "--ignore-errors",
            "--playlist-items", f"1-{MAX_PLAYLIST_ITEMS}",
            "--parse-metadata", "%(playlist_index)s:%(meta_track)s",
            "--parse-metadata", "%(playlist_title)s:%(meta_album)s",
        ]
    else:
        # Without this, a watch?v=..&list=.. URL silently downloads the whole list.
        cmd.append("--no-playlist")

    cmd.append(url)
    return cmd


async def run_yt_dlp(task_id: str, url: str, quality: str, mode: str):
    is_playlist = mode == "playlist"
    out_dir = task_dir(task_id)
    os.makedirs(out_dir, exist_ok=True)

    # Cheap flat probe for the title / track count shown while downloading.
    title = "audio"
    total_tracks = 1
    try:
        loop = asyncio.get_event_loop()
        # Probe the same scope we are about to download, or a single track taken
        # from a watch?v=..&list=.. URL would be named after the whole album.
        info = await loop.run_in_executor(None, extract_flat, url, not is_playlist)
        if is_playlist:
            title = display_title(info)
            total_tracks = min(
                info.get("playlist_count") or len(info.get("entries") or []) or 1,
                MAX_PLAYLIST_ITEMS,
            )
        else:
            title = info.get("title") or title
    except Exception as e:
        set_progress(task_id, status="error", message=f"Failed to get info: {e}")
        return

    if is_cancelled(task_id):
        shutil.rmtree(out_dir, ignore_errors=True)
        return

    set_progress(
        task_id,
        status="downloading",
        title=title,
        kind=mode,
        total_tracks=total_tracks,
        completed_tracks=0,
        tracks=[],
        progress="0",
    )

    cmd = build_command(task_id, url, quality, is_playlist)

    # PROG|index|total|percent|speed|eta|title
    prog_re = re.compile(r"^PROG\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|(.*)$")
    item_re = re.compile(r"\[download\] Downloading item (\d+) of (\d+)")
    # Fallback if --progress-template yields NA for playlist fields.
    plain_re = re.compile(r"\[download\]\s+(\d+\.\d+)%\s+of\s+.*?\s+at\s+(\S+)\s+ETA\s+(\S+)")

    tracks: Dict[int, dict] = {}
    current_index = 1
    failures: list = []

    def num(value: str) -> Optional[int]:
        return int(value) if value.isdigit() else None

    def mark(index: int, **fields):
        entry = tracks.setdefault(index, {"index": index, "status": "pending", "progress": "0"})
        entry.update(fields)

    def publish(speed="", eta="", track_title=""):
        done = sum(1 for t in tracks.values() if t["status"] == "completed")
        current = tracks.get(current_index, {})
        fraction = 0.0
        if current.get("status") not in ("completed", "failed"):
            try:
                fraction = float(current.get("progress", 0)) / 100
            except (TypeError, ValueError):
                fraction = 0.0
        overall = min(100.0, ((done + fraction) / max(total_tracks, 1)) * 100)
        set_progress(
            task_id,
            status="downloading",
            progress=f"{overall:.1f}",
            speed=speed,
            eta=eta,
            current_track=current_index,
            total_tracks=total_tracks,
            completed_tracks=done,
            track_title=track_title or current.get("title", ""),
            tracks=[tracks[k] for k in sorted(tracks)],
        )

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            preexec_fn=os.setsid,  # own process group, so cancel kills ffmpeg too
        )
        active_processes[task_id] = process

        while True:
            line = await process.stdout.readline()
            if not line:
                break
            line_str = line.decode("utf-8", errors="replace").strip()

            match = prog_re.match(line_str)
            if match:
                idx, n_entries, percent, speed, eta, track_title = match.groups()
                parsed_idx = num(idx)
                if parsed_idx:
                    current_index = parsed_idx
                parsed_total = num(n_entries)
                if is_playlist and parsed_total:
                    total_tracks = min(parsed_total, MAX_PLAYLIST_ITEMS)
                pct = percent.replace("%", "").strip()
                mark(
                    current_index,
                    status="downloading",
                    progress=pct if pct and pct != "NA" else "0",
                    title=track_title if track_title != "NA" else "",
                )
                publish(speed.strip(), eta.strip(), track_title)
                continue

            item_match = item_re.search(line_str)
            if item_match:
                current_index = int(item_match.group(1))
                total_tracks = min(int(item_match.group(2)), MAX_PLAYLIST_ITEMS)
                mark(current_index, status="downloading")
                publish()
                continue

            plain_match = plain_re.search(line_str)
            if plain_match:
                mark(current_index, status="downloading", progress=plain_match.group(1))
                publish(plain_match.group(2), plain_match.group(3))
                continue

            if "[ExtractAudio]" in line_str or ("Destination:" in line_str and ".mp3" in line_str):
                mark(current_index, status="converting", progress="100")
                set_progress(
                    task_id,
                    status="processing" if not is_playlist else "downloading",
                    message="Converting to MP3...",
                    tracks=[tracks[k] for k in sorted(tracks)],
                )
                continue

            if line_str.startswith("[download] Deleting original file"):
                mark(current_index, status="completed", progress="100")
                publish()
                continue

            if line_str.startswith("ERROR:"):
                failures.append(line_str[:200])
                mark(current_index, status="failed", error=line_str[:200])
                publish()

        await process.wait()

        if is_cancelled(task_id):
            shutil.rmtree(out_dir, ignore_errors=True)
            return

        await finalize(task_id, out_dir, title, is_playlist, tracks, total_tracks, failures)

    except Exception as e:
        if not is_cancelled(task_id):
            set_progress(task_id, status="error", message=str(e))
    finally:
        active_processes.pop(task_id, None)


async def finalize(task_id, out_dir, title, is_playlist, tracks, total_tracks, failures):
    """Read the manifest, mark real results, and package the output."""
    manifest_path = os.path.join(out_dir, "manifest.txt")
    files = []
    if os.path.exists(manifest_path):
        with open(manifest_path, encoding="utf-8") as fh:
            files = [ln.strip() for ln in fh if ln.strip().endswith(".mp3")]
    files = [f for f in files if os.path.exists(f)]
    files.sort()

    if not files:
        detail = failures[0] if failures else "File conversion failed"
        set_progress(task_id, status="error", message=detail)
        return

    # The manifest is the source of truth for what actually landed on disk.
    for position, path in enumerate(files, start=1):
        entry = tracks.setdefault(position, {"index": position})
        entry.update(
            status="completed",
            progress="100",
            title=entry.get("title") or os.path.splitext(os.path.basename(path))[0],
            file=os.path.basename(path),
        )
    for index, entry in tracks.items():
        if entry.get("status") not in ("completed", "failed"):
            entry["status"] = "failed"

    track_list = [tracks[k] for k in sorted(tracks)]
    completed = len(files)

    if is_playlist:
        zip_name = f"{sanitize(title)}.zip"
        zip_path = os.path.join(out_dir, zip_name)
        loop = asyncio.get_event_loop()
        # Written to disk (not streamed) so the response keeps Content-Length,
        # which browsers need for progress display and resumable downloads.
        await loop.run_in_executor(None, write_zip, zip_path, files)
        set_progress(
            task_id,
            status="completed",
            progress="100",
            kind="playlist",
            title=title,
            filename=zip_path,
            zip_name=zip_name,
            files=files,
            tracks=track_list,
            completed_tracks=completed,
            total_tracks=max(total_tracks, completed),
            failed_tracks=max(0, max(total_tracks, completed) - completed),
            errors=failures[:5],
        )
    else:
        set_progress(
            task_id,
            status="completed",
            progress="100",
            kind="single",
            title=title,
            filename=files[0],
            files=files,
            tracks=track_list,
            completed_tracks=1,
            total_tracks=1,
        )


def write_zip(zip_path: str, files: list):
    # MP3 is already compressed; storing avoids burning CPU for ~no gain.
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for path in files:
            zf.write(path, arcname=os.path.basename(path))


# --- Progress & download ----------------------------------------------------

@app.get("/progress/{task_id}")
async def get_progress(task_id: str, request: Request):
    async def event_generator():
        while True:
            if await request.is_disconnected():
                break

            data = progress_data.get(task_id)
            if not data:
                yield {"event": "error", "data": json.dumps({"message": "Task not found"})}
                break

            # `filename`/`files` are server paths; never leak them to the client.
            payload = {k: v for k, v in data.items() if k not in ("filename", "files")}
            yield {"data": json.dumps(payload)}

            if data["status"] in ("completed", "error", "cancelled"):
                break

            await asyncio.sleep(1)

    return EventSourceResponse(event_generator())


@app.get("/download/{task_id}")
async def download_file(task_id: str):
    data = progress_data.get(task_id)
    if not data or data["status"] != "completed":
        raise HTTPException(status_code=404, detail="File not ready or task failed")

    file_path = data["filename"]
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found on server")

    title = sanitize(data.get("title", "audio"))
    if data.get("kind") == "playlist":
        return FileResponse(file_path, media_type="application/zip", filename=f"{title}.zip")

    # FileResponse supports Range requests, so downloads stay resumable.
    return FileResponse(file_path, media_type="audio/mpeg", filename=f"{title}.mp3")


@app.get("/download/{task_id}/{index}")
async def download_track(task_id: str, index: int):
    """Fetch a single track out of a finished album."""
    data = progress_data.get(task_id)
    if not data or data["status"] != "completed":
        raise HTTPException(status_code=404, detail="File not ready or task failed")

    files = data.get("files") or []
    if not 1 <= index <= len(files):
        raise HTTPException(status_code=404, detail="Track not found")

    path = files[index - 1]
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="File not found on server")

    return FileResponse(path, media_type="audio/mpeg", filename=os.path.basename(path))


# --- Cleanup ----------------------------------------------------------------

async def cleanup_old_files():
    """Remove task directories older than FILE_TTL_SECONDS."""
    while True:
        try:
            cutoff = time.time() - FILE_TTL_SECONDS
            for name in os.listdir(DOWNLOAD_DIR):
                path = os.path.join(DOWNLOAD_DIR, name)
                try:
                    if os.path.getmtime(path) >= cutoff:
                        continue
                    if name in active_processes:
                        continue
                    # One directory per task, so the task id is the entry name.
                    if os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        os.remove(path)
                    progress_data.pop(name, None)
                except FileNotFoundError:
                    continue
        except Exception as e:
            print(f"Cleanup error: {e}")

        await asyncio.sleep(600)  # every 10 minutes


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(cleanup_old_files())


# Serve the built frontend in production, when the directory exists.
FRONTEND_PATH = os.path.join(os.getcwd(), "frontend/dist")
if os.path.exists(FRONTEND_PATH):
    app.mount("/", StaticFiles(directory=FRONTEND_PATH, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
