import os
import uuid
import json
import asyncio
import re
import signal
from typing import Dict
from fastapi import FastAPI, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

# Note: yt_dlp is still used for extract_info, but the download is via subprocess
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
if not os.path.exists(DOWNLOAD_DIR):
    os.makedirs(DOWNLOAD_DIR)

def delete_file(path: str):
    if os.path.exists(path):
        try:
            os.remove(path)
            print(f"Deleted temporary file: {path}")
        except Exception as e:
            print(f"Error deleting file {path}: {e}")

class YTDLProgressLogger:
    def __init__(self, task_id: str):
        self.task_id = task_id

    def hook(self, d):
        if d['status'] == 'downloading':
            p = d.get('_percent_str', '0%').replace('%', '').strip()
            speed = d.get('_speed_str', 'unknown')
            eta = d.get('_eta_str', 'unknown')
            progress_data[self.task_id] = {
                "status": "downloading",
                "progress": p,
                "speed": speed,
                "eta": eta
            }
        elif d['status'] == 'finished':
            progress_data[self.task_id] = {
                "status": "processing",
                "progress": "100",
                "message": "Converting to MP3..."
            }

@app.post("/metadata")
async def get_metadata(request: Request):
    data = await request.json()
    url = data.get("url")
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    try:
        # We run this in a threadpool to not block the event loop
        loop = asyncio.get_event_loop()
        def extract():
            with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True}) as ydl:
                return ydl.extract_info(url, download=False)
        
        info = await loop.run_in_executor(None, extract)
        
        return {
            "title": info.get("title"),
            "thumbnail": info.get("thumbnail"),
            "description": info.get("description", "")[:200] + "...",
            "duration": info.get("duration"),
            "uploader": info.get("uploader")
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/extract")
async def start_extraction(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()
    url = data.get("url")
    quality = data.get("quality", "192") # default to 192kbps

    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    task_id = str(uuid.uuid4())
    progress_data[task_id] = {"status": "starting", "progress": "0"}
    
    # Start extraction
    asyncio.create_task(run_yt_dlp(task_id, url, quality))
    
    return {"task_id": task_id}

@app.post("/cancel/{task_id}")
async def cancel_extraction(task_id: str):
    process = active_processes.get(task_id)
    if process:
        try:
            # Kill the entire process group (yt-dlp + ffmpeg)
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            progress_data[task_id] = {"status": "cancelled", "message": "Extraction cancelled by user"}
            return {"status": "cancelling"}
        except Exception as e:
            print(f"Error killing process group: {e}")
            
    if task_id in progress_data and progress_data[task_id]["status"] not in ["completed", "error"]:
         progress_data[task_id] = {"status": "cancelled", "message": "Task cancelled"}
         return {"status": "cancelled"}
         
    raise HTTPException(status_code=404, detail="Task not found or already finished")

async def run_yt_dlp(task_id: str, url: str, quality: str):
    output_template = os.path.join(DOWNLOAD_DIR, f"{task_id}.%(ext)s")
    
    # Extract title first
    try:
        with yt_dlp.YoutubeDL({'quiet': True}) as ydl:
            info = ydl.extract_info(url, download=False)
            title = info.get('title', 'audio')
    except Exception as e:
        progress_data[task_id] = {"status": "error", "message": f"Failed to get info: {e}"}
        return

    cmd = [
        "yt-dlp",
        "--newline",
        "--format", "bestaudio/best",
        "--extract-audio",
        "--audio-format", "mp3",
        "--audio-quality", quality,
        "--output", output_template,
        url
    ]

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            preexec_fn=os.setsid # Create process group
        )
        active_processes[task_id] = process

        # Regex for progress: [download]  10.0% of 10.00MiB at  1.00MiB/s ETA 00:00
        progress_re = re.compile(r'\[download\]\s+(\d+\.\d+)%\s+of\s+.*?\s+at\s+(.*?)\s+ETA\s+(.*)')

        while True:
            line = await process.stdout.readline()
            if not line:
                break
            
            line_str = line.decode().strip()
            # print(f"DEBUG: {line_str}") # For debugging

            if "has already been downloaded" in line_str:
                progress_data[task_id]["status"] = "processing"
                progress_data[task_id]["progress"] = "100"

            match = progress_re.search(line_str)
            if match:
                progress_data[task_id] = {
                    "status": "downloading",
                    "progress": match.group(1),
                    "speed": match.group(2),
                    "eta": match.group(3),
                    "title": title
                }
            elif any(x in line_str for x in ["[ExtractAudio]", "[ffmpeg]", "Post-process", "Converting video"]):
                progress_data[task_id] = {
                    "status": "processing",
                    "progress": "100",
                    "message": "Converting to MP3...",
                    "title": title
                }

        await process.wait()

        if progress_data[task_id]["status"] != "cancelled":
            filename = os.path.join(DOWNLOAD_DIR, f"{task_id}.mp3")
            if os.path.exists(filename):
                progress_data[task_id] = {
                    "status": "completed",
                    "progress": "100",
                    "filename": filename,
                    "title": title
                }
            else:
                 if progress_data[task_id]["status"] != "error":
                    progress_data[task_id] = {"status": "error", "message": "File conversion failed"}

    except Exception as e:
        if progress_data[task_id]["status"] != "cancelled":
            progress_data[task_id] = {"status": "error", "message": str(e)}
    finally:
        active_processes.pop(task_id, None)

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

            yield {"data": json.dumps(data)}

            if data["status"] in ["completed", "error"]:
                break

            await asyncio.sleep(1)

    return EventSourceResponse(event_generator())

@app.get("/download/{task_id}")
async def download_file(task_id: str):
    data = progress_data.get(task_id)
    if not data or data["status"] != "completed":
        raise HTTPException(status_code=404, detail="File not ready or task failed")

    file_path = data["filename"]
    title = data.get("title", "audio")
    
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found on server")

    # FastAPI's FileResponse supports Range requests out of the box.
    # We NO LONGER delete the file immediately to allow for resumable downloads.
    return FileResponse(
        path=file_path,
        media_type="audio/mpeg",
        filename=f"{title}.mp3"
    )

async def cleanup_old_files():
    """Periodically clean up files older than 1 hour."""
    while True:
        try:
            now = asyncio.get_event_loop().time()
            # In a real app, we'd use file mtime. For simplicity here:
            for task_id, data in list(progress_data.items()):
                if data["status"] in ["completed", "error"]:
                    file_path = data.get("filename")
                    if file_path and os.path.exists(file_path):
                        # Simple rule: if it exists, check age or just clear if it's been there 'a while'
                        # For this demo, let's just clear anything that was completed > 1 hour ago
                        # (We'd need a timestamp in progress_data for better accuracy)
                        pass 
            
            # Alternative: simpler cleanup based on directory listing
            current_time = os.path.getmtime(DOWNLOAD_DIR) # dummy
            for f in os.listdir(DOWNLOAD_DIR):
                f_path = os.path.join(DOWNLOAD_DIR, f)
                # If file is older than 3600 seconds
                if os.path.getmtime(f_path) < (asyncio.get_event_loop().time() - 3600):
                    os.remove(f_path)
                    # Also clean memory
                    tid = f.split('.')[0]
                    progress_data.pop(tid, None)
        except Exception as e:
            print(f"Cleanup error: {e}")
        
        await asyncio.sleep(600) # Run every 10 minutes

@app.on_event("startup")
async def startup_event():
    asyncio.create_task(cleanup_old_files())

# Serve static files from frontend/dist
# Only if the directory exists (production mode)
FRONTEND_PATH = os.path.join(os.getcwd(), "frontend/dist")
if os.path.exists(FRONTEND_PATH):
    app.mount("/", StaticFiles(directory=FRONTEND_PATH, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
