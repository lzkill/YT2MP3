import os
import re
import json
import time
import uuid
import signal
import shutil
import asyncio
from collections import Counter
from typing import Dict, Optional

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

# The download queue, in insertion order. One item is processed at a time by
# `queue_worker`; adding or removing other items never touches the running one.
queue_items: Dict[str, dict] = {}
# Signals the worker that a new item may be waiting, so it can idle on an
# event instead of polling.
queue_wakeup = asyncio.Event()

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

def extract_flat(url: str) -> dict:
    """Extract without descending into every video of a playlist.

    `in_playlist` keeps playlist entries as stubs, which turns a 50-track album
    from minutes of extraction into a single request.
    """
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


# --- Extraction -------------------------------------------------------------

def stop_task(task_id: str, message: str = "Extraction cancelled by user") -> Optional[str]:
    """Cancel a running or pending task. Returns None if there was nothing to stop.

    Marking the task cancelled before killing matters: `run_yt_dlp` checks
    `is_cancelled` after the process exits and uses it to skip finalize and
    delete the partial download.
    """
    process = active_processes.get(task_id)
    if process:
        try:
            set_progress(task_id, status="cancelled", message=message)
            # Kill the whole process group (yt-dlp + ffmpeg children)
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            return "cancelling"
        except Exception as e:
            print(f"Error killing process group: {e}")

    if task_id in progress_data and progress_data[task_id]["status"] not in ("completed", "error"):
        set_progress(task_id, status="cancelled", message=message)
        shutil.rmtree(task_dir(task_id), ignore_errors=True)
        return "cancelled"

    return None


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
        # Record every finished file so we know what to serve.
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


async def run_yt_dlp(task_id: str, url: str, quality: str):
    is_playlist = False
    out_dir = task_dir(task_id)
    os.makedirs(out_dir, exist_ok=True)

    # Cheap flat probe for the title / track count shown while downloading.
    # It also decides playlist vs single: queued items arrive as bare URLs,
    # with nobody around to classify them.
    title = "audio"
    total_tracks = 1
    try:
        loop = asyncio.get_event_loop()
        info = await loop.run_in_executor(None, extract_flat, url)
        is_playlist = info.get("_type") == "playlist"
        set_progress(task_id, kind="playlist" if is_playlist else "single")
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
        kind="playlist" if is_playlist else "single",
        total_tracks=total_tracks,
        completed_tracks=0,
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

    def publish(speed="", eta=""):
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
                idx, n_entries, percent, speed, eta, _title = match.groups()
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
                )
                publish(speed.strip(), eta.strip())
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
                )
                continue

            # yt-dlp emits this bare in current versions and prefixed with
            # "[download] " in older ones; match both or a track never gets
            # marked done and the overall percentage freezes on track 1.
            if line_str.startswith(("Deleting original file", "[download] Deleting original file")):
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

        await finalize(task_id, out_dir, title, is_playlist, total_tracks, failures)

    except Exception as e:
        if not is_cancelled(task_id):
            set_progress(task_id, status="error", message=str(e))
    finally:
        active_processes.pop(task_id, None)


async def finalize(task_id, out_dir, title, is_playlist, total_tracks, failures):
    """Read the manifest and publish what actually landed on disk.

    The manifest is the source of truth: the progress lines say what yt-dlp
    attempted, this says what survived. The browser then writes these files
    into the folder the user picked, so nothing is packaged here.
    """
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

    completed = len(files)

    if is_playlist:
        set_progress(
            task_id,
            status="completed",
            progress="100",
            kind="playlist",
            title=title,
            # An album gets its own folder, named the way the ZIP used to be.
            folder=sanitize(title),
            files=files,
            completed_tracks=completed,
            total_tracks=max(total_tracks, completed),
            failed_tracks=max(0, max(total_tracks, completed) - completed),
        )
    else:
        set_progress(
            task_id,
            status="completed",
            progress="100",
            kind="single",
            title=title,
            # A lone video lands directly in the destination folder.
            folder=None,
            files=files,
            completed_tracks=1,
            total_tracks=1,
        )


# --- Queue ------------------------------------------------------------------

def queue_view(item: dict) -> dict:
    """Public shape of a queue item, merged with its task's live progress."""
    view = {
        "id": item["id"],
        "url": item["url"],
        "quality": item["quality"],
        "status": item["status"],
        "title": item.get("title") or item["url"],
        "added_at": item["added_at"],
        "task_id": item.get("task_id"),
        "message": item.get("message"),
    }

    task = progress_data.get(item.get("task_id") or "")
    if task:
        view["title"] = task.get("title") or view["title"]
        view["kind"] = task.get("kind")
        view["progress"] = task.get("progress", "0")
        view["current_track"] = task.get("current_track")
        view["total_tracks"] = task.get("total_tracks")
        view["completed_tracks"] = task.get("completed_tracks")
        view["failed_tracks"] = task.get("failed_tracks")
        view["speed"] = task.get("speed")
        view["eta"] = task.get("eta")
        # Only a finished task has a file to offer.
        view["downloadable"] = task.get("status") == "completed"
    return view


def queue_snapshot() -> dict:
    items = [queue_view(queue_items[k]) for k in queue_items]
    return {
        "items": items,
        "active": sum(1 for i in items if i["status"] == "processing"),
        "pending": sum(1 for i in items if i["status"] == "queued"),
    }


@app.post("/queue")
async def add_to_queue(request: Request):
    data = await request.json()
    url = (data.get("url") or "").strip()
    quality = str(data.get("quality", "192"))

    if not url:
        raise HTTPException(status_code=400, detail="URL is required")
    if not re.fullmatch(r"\d{2,3}", quality):
        raise HTTPException(status_code=400, detail="Invalid quality")

    # Re-adding a URL that is still queued or running would download it twice.
    for item in queue_items.values():
        if item["url"] == url and item["status"] in ("queued", "processing"):
            raise HTTPException(status_code=409, detail="This URL is already in the queue")

    item_id = str(uuid.uuid4())
    queue_items[item_id] = {
        "id": item_id,
        "url": url,
        "quality": quality,
        "status": "queued",
        "title": None,
        "task_id": None,
        "message": None,
        "added_at": time.time(),
    }

    # Fetch the real title in the background: probing inline would block the
    # response for as long as YouTube takes to answer.
    asyncio.create_task(resolve_title(item_id, url))
    queue_wakeup.set()
    return queue_view(queue_items[item_id])


async def resolve_title(item_id: str, url: str):
    """Fill in a queued item's title so the list is readable before it runs."""
    try:
        loop = asyncio.get_event_loop()
        info = await loop.run_in_executor(None, extract_flat, url)
    except Exception:
        return
    item = queue_items.get(item_id)
    # The item may have been removed, or already started and set its own title.
    if not item or item["title"]:
        return
    if info.get("_type") == "playlist":
        item["title"] = display_title(info)
    else:
        item["title"] = info.get("title")


@app.delete("/queue/{item_id}")
async def remove_from_queue(item_id: str):
    item = queue_items.get(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    running = item["status"] == "processing" and item.get("task_id")
    queue_items.pop(item_id, None)

    # Removing the item being processed cancels it; removing any other item
    # only edits the list, so the running download is never disturbed.
    if running:
        # Cleanup is left to run_yt_dlp: it is parked on the subprocess and
        # only notices the cancellation once the kill lands. Dropping the
        # progress entry here would make its `is_cancelled` check read False
        # and finalize a ZIP for an item the user just removed.
        stop_task(item["task_id"], message="Removed from queue")
    elif item.get("task_id"):
        shutil.rmtree(task_dir(item["task_id"]), ignore_errors=True)
        progress_data.pop(item["task_id"], None)
    return {"status": "removed"}


@app.get("/queue")
async def get_queue():
    return queue_snapshot()


@app.get("/queue/stream")
async def stream_queue(request: Request):
    """One SSE stream for the whole queue, so the UI needs no per-task stream."""
    async def event_generator():
        while True:
            if await request.is_disconnected():
                break
            yield {"data": json.dumps(queue_snapshot())}
            await asyncio.sleep(1)

    return EventSourceResponse(event_generator())


def completed_task(item_id: str) -> dict:
    """The finished progress entry behind a queue item, or 404."""
    item = queue_items.get(item_id)
    if not item or not item.get("task_id"):
        raise HTTPException(status_code=404, detail="Item not found")
    task = progress_data.get(item["task_id"])
    if not task or task.get("status") != "completed":
        raise HTTPException(status_code=404, detail="Files not ready")
    return task


@app.get("/queue/{item_id}/files")
async def list_queue_files(item_id: str):
    """What the browser should write, and where.

    Kept out of `queue_view` on purpose: the SSE stream serialises the whole
    queue once a second, and inlining a hundred filenames per item would bloat
    every tick. The frontend fetches this once, when an item completes.
    """
    task = completed_task(item_id)
    files = [f for f in task.get("files", []) if os.path.exists(f)]
    return {
        "folder": task.get("folder"),
        "files": [
            {"index": i, "name": os.path.basename(path), "size": os.path.getsize(path)}
            for i, path in enumerate(files)
        ],
    }


@app.get("/queue/{item_id}/files/{index}")
async def download_queue_file(item_id: str, index: int):
    task = completed_task(item_id)
    files = task.get("files", [])
    if index < 0 or index >= len(files):
        raise HTTPException(status_code=404, detail="Track not found")

    path = files[index]
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="File not found on server")

    # FileResponse supports Range requests, so downloads stay resumable.
    return FileResponse(path, media_type="audio/mpeg", filename=os.path.basename(path))


async def queue_worker():
    """Process queued URLs one at a time, forever.

    Serial by design: yt-dlp plus ffmpeg already saturate the CPU budget the
    container is given, and running albums concurrently would only make each
    one slower.
    """
    while True:
        item = next((i for i in queue_items.values() if i["status"] == "queued"), None)
        if not item:
            queue_wakeup.clear()
            # Woken by /queue, with a timeout so a lost signal cannot wedge it.
            try:
                await asyncio.wait_for(queue_wakeup.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
            continue

        item_id = item["id"]
        task_id = str(uuid.uuid4())
        item["status"] = "processing"
        item["task_id"] = task_id
        set_progress(task_id, status="starting", progress="0")

        try:
            await run_yt_dlp(task_id, item["url"], item["quality"])
        except Exception as e:
            set_progress(task_id, status="error", message=str(e))

        # The item may have been removed mid-download. run_yt_dlp has finished
        # reacting to the cancellation by now, so its leftovers are ours to drop.
        current = queue_items.get(item_id)
        if not current or current.get("task_id") != task_id:
            shutil.rmtree(task_dir(task_id), ignore_errors=True)
            progress_data.pop(task_id, None)
            continue

        task = progress_data.get(task_id, {})
        status = task.get("status")
        if status == "completed":
            current["status"] = "completed"
            current["title"] = task.get("title") or current["title"]
            current["message"] = None
        elif status == "cancelled":
            current["status"] = "cancelled"
            current["message"] = task.get("message") or "Cancelled"
        else:
            current["status"] = "error"
            current["message"] = task.get("message") or "Extraction failed"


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
                    # A queue item still offering this download must not have
                    # the file pulled out from under it.
                    if any(i.get("task_id") == name for i in queue_items.values()):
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
    asyncio.create_task(queue_worker())


# Serve the built frontend in production, when the directory exists.
FRONTEND_PATH = os.path.join(os.getcwd(), "frontend/dist")
if os.path.exists(FRONTEND_PATH):
    app.mount("/", StaticFiles(directory=FRONTEND_PATH, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
