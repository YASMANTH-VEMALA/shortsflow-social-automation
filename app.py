import os
import sys
import json
import threading
import uuid
import traceback
import base64
import hashlib
import hmac
import time
from fastapi import FastAPI, BackgroundTasks, HTTPException, Header, Request
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Dict, Optional, List
import re

# Ensure shorts_generator is importable
project_root = os.path.dirname(os.path.abspath(__file__))
sys.path.append(project_root)

# Inject local folder containing ffmpeg/ffprobe binaries into system PATH
os.environ["PATH"] = project_root + os.pathsep + os.environ["PATH"]

from shorts_generator.pipeline import generate_shorts
from shorts_generator.uploader import upload_video_to_youtube, list_connected_channels, authenticate_new_channel, mute_channel, unmute_channel, disconnect_channel, sanitize_user_id, get_channel_id_from_path
from shorts_generator.config import LOCAL_OUTPUT_DIR
from shorts_generator.seo import analyze_keyword, generate_seo_metadata, generate_optimization_feed
from shorts_generator.instagram_accounts import get_account_config

def check_token_access(token_file: str, user_id: str) -> bool:
    if not token_file:
        return False
    user_id = sanitize_user_id(user_id)
    if user_id == "default":
        return True
    
    filename = os.path.basename(token_file)
    if filename in ["token.json", "token.json.muted"]:
        return False
        
    base = filename.replace("token_", "")
    if base.endswith(".muted"):
        base = base[:-6]
    if base.endswith(".json"):
        base = base[:-5]
        
    parts = base.split("_")
    if len(parts) >= 2:
        token_user_id = parts[0]
        return token_user_id == user_id
    return False

def check_channel_ownership(channel_id: str, user_id: str) -> bool:
    user_id = sanitize_user_id(user_id)
    if user_id == "default":
        return True
    active_path = f"token_{user_id}_{channel_id}.json"
    muted_path = f"token_{user_id}_{channel_id}.json.muted"
    return os.path.exists(active_path) or os.path.exists(muted_path)

app = FastAPI(title="ShortsFlow AI Dashboard")

# Create output folder if it doesn't exist so we can serve generated files
os.makedirs(LOCAL_OUTPUT_DIR, exist_ok=True)
app.mount("/output", StaticFiles(directory=LOCAL_OUTPUT_DIR), name="output")

# Store in-memory status of generation and upload tasks
tasks: Dict[str, Dict] = {}
YOUTUBE_VIDEOS_CACHE_FILE = "youtube_videos_cache.json"


def _instagram_state_secret() -> bytes:
    secret = os.getenv("INSTAGRAM_APP_SECRET", "").strip() or os.getenv("SECRET_KEY", "").strip()
    if not secret:
        secret = "shortsflow-local-instagram-state"
    return secret.encode("utf-8")


def make_instagram_oauth_state(user_id: str) -> str:
    payload = json.dumps(
        {"user_id": sanitize_user_id(user_id), "ts": int(time.time())},
        separators=(",", ":"),
    ).encode("utf-8")
    body = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(_instagram_state_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def parse_instagram_oauth_state(state: str) -> str:
    if "." not in state:
        # Keep legacy callbacks working for auth requests started before this patch.
        return sanitize_user_id(state)
    body, sig = state.rsplit(".", 1)
    expected = hmac.new(_instagram_state_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("Invalid Instagram OAuth state. Please start the connection again.")
    padded = body + ("=" * (-len(body) % 4))
    payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    if int(time.time()) - int(payload.get("ts", 0)) > 1800:
        raise ValueError("Instagram OAuth state expired. Please start the connection again.")
    return sanitize_user_id(payload.get("user_id", "default"))


def get_transcript_text_for_range(segments: list, start: float, end: float) -> str:
    text_parts = []
    for s in segments:
        s_start = float(s.get("start", 0))
        s_end = float(s.get("end", 0))
        if start <= s_end and s_start <= end:
            text_parts.append(s.get("text", "").strip())
    return " ".join(text_parts).strip()


def generate_clip_metadata_llm(clip_text: str, source_title: str, source_desc: str, part_idx: int, default_title: str = "", default_hook: str = "") -> dict:
    from shorts_generator.local.llm import call_local_llm
    import json
    
    source_desc_truncated = source_desc[:1000] if source_desc else ""
    
    prompt = f"""You are a master YouTube Shorts growth expert.
We have extracted a short clip from a longer video. We need to generate a highly optimized, viral Title and Description for this short clip.

Source Video Title: "{source_title}"
Source Video Description: "{source_desc_truncated}"

Proposed Clip Title (draft): "{default_title}"
Proposed Clip Hook/Captions: "{default_hook}"
Clip Spoken Transcript:
"{clip_text}"

Please generate:
1. "title": A viral, high-click-through title for the short (under 50 characters, with appropriate emojis).
2. "description": An engaging description summarizing the main point, written in a hook style.
3. "hashtags": A list of 4 viral hashtags (e.g. #Shorts, #viral, plus 2 related niche hashtags).

Respond ONLY with a JSON object:
{{"title": "your title", "description": "your description", "hashtags": ["#tag1", "#tag2", "#tag3", "#tag4"]}}"""

    try:
        raw_res = call_local_llm(prompt)
        clean_text = raw_res.strip().replace("```json", "").replace("```", "").strip()
        data = json.loads(clean_text)
        return {
            "title": data.get("title", default_title or f"Part {part_idx} | {source_title[:30]}"),
            "description": data.get("description", default_hook or "Check out this highlight segment!"),
            "hashtags": data.get("hashtags", ["#Shorts", "#viral"])
        }
    except Exception as e:
        print(f"[generate_clip_metadata_llm] Failed: {e}")
        return {
            "title": default_title or f"Part {part_idx} | {source_title[:30]}",
            "description": default_hook or f"Highlight segment from the video: {source_title}",
            "hashtags": ["#Shorts", "#viral"]
        }


class GenerationRequest(BaseModel):
    url: str
    mode: str = "local"
    num_clips: int = 3
    aspect_ratio: str = "9:16"
    format: str = "2160"
    language: Optional[str] = None
    split_mode: str = "ai"           # "ai" or "contiguous"
    target_duration: int = 30        # Seconds per clip for contiguous split
    burn_captions: bool = True       # Whether to burn subtitles onto video
    caption_style: Optional[str] = "standard"
    bg_music: Optional[str] = "none"
    watermark_text: Optional[str] = None


class UploadRequest(BaseModel):
    video_path: str
    title: str
    description: str
    privacy: str = "public"
    publish_at: Optional[str] = None
    token_file: Optional[str] = None
    token_files: Optional[List[str]] = []


class MuteRequest(BaseModel):
    channel_id: str

def get_video_duration(video_path: str) -> float:
    import subprocess
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
    return float(result.stdout.strip())

def run_generation_task(task_id: str, req: GenerationRequest):
    tasks[task_id]["status"] = "processing"
    
    try:
        # Step 0: Fetch Source Video Metadata (Title and Description)
        video_title = "Source Video"
        video_desc = ""
        try:
            import subprocess
            import json
            cmd = ["yt-dlp", "--dump-json", "--skip-download", req.url]
            meta_res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
            if meta_res.returncode == 0:
                meta_data = json.loads(meta_res.stdout)
                video_title = meta_data.get("title", "Source Video")
                video_desc = meta_data.get("description", "")
        except Exception as e:
            print(f"[metadata] Failed to extract source metadata: {e}", flush=True)

        # Step 1: Downloading
        tasks[task_id]["progress"] = 15
        tasks[task_id]["message"] = "Downloading source video from YouTube..."
        
        # If Contiguous Split Mode is selected
        if req.mode == "local" and req.split_mode == "contiguous":
            from shorts_generator.local.downloader import download_youtube_local
            from shorts_generator.local.clipper import crop_highlights_local
            from shorts_generator.local.transcriber import transcribe_local
            
            # Step 1: Download
            source_path = download_youtube_local(req.url, fmt=req.format)
            
            # Step 2: Transcribe (fast cache load if already run once)
            tasks[task_id]["progress"] = 30
            tasks[task_id]["message"] = "Transcribing audio to find smart sentence boundaries..."
            try:
                transcript = transcribe_local(source_path, language=req.language)
            except Exception as e:
                print(f"[smart_split] Transcription failed, falling back to exact cuts: {e}", flush=True)
                transcript = {"segments": []}
            
            # Step 3: Get Duration
            tasks[task_id]["progress"] = 45
            tasks[task_id]["message"] = "Analyzing video duration and preparing contiguous slices..."
            duration = get_video_duration(source_path)
            
            # Step 4: Smart Segment calculation
            target = float(req.target_duration)
            segments = transcript.get("segments", [])
            
            top = []
            current_start = 0.0
            part_idx = 1
            
            while current_start < duration:
                ideal_end = current_start + target
                
                # If remaining duration is small, make it one final chunk to avoid tiny trailing clips
                if duration - current_start <= target + 10.0:
                    current_end = duration
                else:
                    # Look for closest sentence boundary in [ideal_end - 7, ideal_end + 7]
                    # while ensuring the clip is at least 15 seconds long
                    candidates = []
                    for s in segments:
                        s_end = float(s["end"])
                        if current_start + 15.0 <= s_end <= current_start + target + 10.0:
                            candidates.append(s_end)
                    
                    if candidates:
                        current_end = min(candidates, key=lambda val: abs(val - ideal_end))
                    else:
                        current_end = ideal_end
                
                # Reconstruct transcript text for this clip
                clip_text = get_transcript_text_for_range(segments, current_start, current_end)
                
                # Call LLM to generate custom viral metadata for this segment
                tasks[task_id]["message"] = f"Generating viral SEO metadata for Part {part_idx}..."
                metadata_res = generate_clip_metadata_llm(
                    clip_text=clip_text,
                    source_title=video_title,
                    source_desc=video_desc,
                    part_idx=part_idx,
                    default_title=f"Part {part_idx} | {video_title[:30]}",
                    default_hook=f"Segment from {int(current_start)}s to {int(current_end)}s"
                )
                
                hook_combined = metadata_res["description"]
                if metadata_res["hashtags"]:
                    hook_combined += "\n\n" + " ".join(metadata_res["hashtags"])
                
                top.append({
                    "start_time": current_start,
                    "end_time": current_end,
                    "title": metadata_res["title"],
                    "score": 100 - (part_idx - 1),
                    "hook_sentence": hook_combined,
                    "virality_reason": f"Contiguous smart split #{part_idx} of the full video."
                })
                
                part_idx += 1
                current_start = current_end
                
            # Step 5: Cropping
            tasks[task_id]["progress"] = 75
            tasks[task_id]["message"] = f"Auto-cropping & rendering {len(top)} contiguous vertical clips..."
            
            def on_progress(current, total, title):
                tasks[task_id]["progress"] = 75 + int((current - 1) / total * 23)
                tasks[task_id]["message"] = f"Auto-cropping & rendering clip {current}/{total} ('{title}')..."

            shorts = crop_highlights_local(
                source_path,
                top,
                aspect_ratio=req.aspect_ratio,
                burn_captions=req.burn_captions,
                progress_callback=on_progress
            )
            
            result = {
                "mode": "local",
                "source_video_url": source_path,
                "transcript": transcript,
                "highlights": top,
                "shorts": shorts,
            }
        else:
            # We run the pipeline locally or via cloud (standard AI Mode)
            if req.mode == "local":
                from shorts_generator.local.downloader import download_youtube_local
                from shorts_generator.local.transcriber import transcribe_local
                from shorts_generator.local.llm import call_local_llm
                from shorts_generator.local.clipper import crop_highlights_local
                from shorts_generator.highlights import get_highlights
                
                # Step 1 execution
                source_path = download_youtube_local(req.url, fmt=req.format)
                
                # Step 2: Transcribing
                tasks[task_id]["progress"] = 40
                tasks[task_id]["message"] = "Transcribing audio locally using Whisper..."
                transcript = transcribe_local(source_path, language=req.language)
                
                if not transcript["segments"]:
                    raise RuntimeError("Whisper produced no segments. The video might not contain clear speech.")
                    
                # Step 3: Highlight Detection
                tasks[task_id]["progress"] = 65
                tasks[task_id]["message"] = "Analyzing hooks and ranking viral moments via AI..."
                highlights_result = get_highlights(transcript, num_clips=req.num_clips, llm_fn=call_local_llm)
                all_highlights = highlights_result.get("highlights", [])
                
                if not all_highlights:
                    raise RuntimeError("AI highlighted zero clips from this video.")
                    
                top = sorted(all_highlights, key=lambda h: int(h.get("score", 0)), reverse=True)[:req.num_clips]
                
                # Enrich highlights with source video metadata (title, description, tags)
                for idx, h in enumerate(top):
                    h_start = float(h.get("start_time", 0))
                    h_end = float(h.get("end_time", 0))
                    clip_text = get_transcript_text_for_range(transcript.get("segments", []), h_start, h_end)
                    
                    tasks[task_id]["message"] = f"Generating viral SEO metadata for Highlight #{idx + 1}..."
                    metadata_res = generate_clip_metadata_llm(
                        clip_text=clip_text,
                        source_title=video_title,
                        source_desc=video_desc,
                        part_idx=idx + 1,
                        default_title=h.get("title", ""),
                        default_hook=h.get("hook_sentence", "")
                    )
                    
                    h["title"] = metadata_res["title"]
                    hook_combined = metadata_res["description"]
                    if metadata_res["hashtags"]:
                        hook_combined += "\n\n" + " ".join(metadata_res["hashtags"])
                    h["hook_sentence"] = hook_combined
                
                # Step 4: Cropping
                tasks[task_id]["progress"] = 85
                tasks[task_id]["message"] = "Auto-cropping faces and cutting vertical clips..."
                
                def on_progress(current, total, title):
                    tasks[task_id]["progress"] = 85 + int((current - 1) / total * 13)
                    tasks[task_id]["message"] = f"Auto-cropping & rendering clip {current}/{total} ('{title}')..."

                music_option = req.bg_music if req.bg_music != "none" else None
                shorts = crop_highlights_local(
                    source_path,
                    top,
                    aspect_ratio=req.aspect_ratio,
                    burn_captions=req.burn_captions,
                    progress_callback=on_progress,
                    caption_style=req.caption_style,
                    bg_music=music_option,
                    watermark_text=req.watermark_text,
                )
                
                result = {
                    "mode": "local",
                    "source_video_url": source_path,
                    "transcript": transcript,
                    "highlights": all_highlights,
                    "shorts": shorts,
                }
            else:
                # API Cloud Mode
                result = generate_shorts(
                    youtube_url=req.url,
                    num_clips=req.num_clips,
                    aspect_ratio=req.aspect_ratio,
                    download_format=req.format,
                    language=req.language,
                    mode="api"
                )
            
        tasks[task_id]["progress"] = 100
        tasks[task_id]["status"] = "completed"
        tasks[task_id]["message"] = "Completed successfully!"
        tasks[task_id]["result"] = result
        
    except Exception as e:
        traceback.print_exc()
        tasks[task_id]["status"] = "failed"
        tasks[task_id]["progress"] = 100
        tasks[task_id]["message"] = f"Failed: {str(e)}"

@app.post("/api/generate")
def start_generation(req: GenerationRequest, background_tasks: BackgroundTasks):
    task_id = str(uuid.uuid4())
    tasks[task_id] = {
        "id": task_id,
        "status": "pending",
        "progress": 0,
        "message": "Initializing pipeline...",
        "result": None
    }
    background_tasks.add_task(run_generation_task, task_id, req)
    return {"task_id": task_id}

@app.get("/api/task/{task_id}")
def get_task_status(task_id: str):
    if task_id not in tasks:
        raise HTTPException(status_code=404, detail="Task not found")
    return tasks[task_id]

@app.get("/api/info")
def get_video_info(url: str):
    try:
        import subprocess
        import json
        cmd = ["yt-dlp", "--dump-json", "--skip-download", url]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=12)
        if result.returncode != 0:
            raise HTTPException(status_code=400, detail="Could not extract metadata from this YouTube URL.")
        metadata = json.loads(result.stdout)
        return {
            "title": metadata.get("title"),
            "duration": metadata.get("duration"),
            "thumbnail": metadata.get("thumbnail"),
        }
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Timeout while loading YouTube metadata.")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
@app.get("/api/channels")
def get_channels(x_user_id: str = Header(default="default")):
    try:
        # Supabase pull bypassed to avoid restoration of deleted channels
        # try:
        #     from shorts_generator.supabase_sync import pull_tokens_from_supabase
        #     pull_tokens_from_supabase()
        # except Exception as sb_err:
        #     print(f"[Supabase Sync] Failed to pull tokens on channel list query: {sb_err}")
            
        return list_connected_channels(x_user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/channels/connect")
def connect_channel(x_user_id: str = Header(default="default")):
    try:
        info = authenticate_new_channel(x_user_id)
        if info and "token_file" in info:
            try:
                from shorts_generator.supabase_sync import push_token_to_supabase
                push_token_to_supabase(info["token_file"])
            except Exception as sb_err:
                print(f"[Supabase Sync] Failed to upload new token to cloud: {sb_err}")
        return info
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/channels/mute")
def mute_yt_channel(req: MuteRequest, x_user_id: str = Header(default="default")):
    success = mute_channel(req.channel_id, x_user_id)
    if not success:
        raise HTTPException(status_code=400, detail="Could not mute channel. Check channel ID.")
    return {"status": "success", "message": "Channel muted successfully."}

@app.post("/api/channels/unmute")
def unmute_yt_channel(req: MuteRequest, x_user_id: str = Header(default="default")):
    success = unmute_channel(req.channel_id, x_user_id)
    if not success:
        raise HTTPException(status_code=400, detail="Could not unmute channel. Check channel ID.")
    return {"status": "success", "message": "Channel unmuted successfully."}

@app.post("/api/channels/disconnect")
def disconnect_yt_channel(req: MuteRequest, x_user_id: str = Header(default="default")):
    success = disconnect_channel(req.channel_id, x_user_id)
    if not success:
        raise HTTPException(status_code=400, detail="Could not disconnect channel. Check channel ID.")
    return {"status": "success", "message": "Channel disconnected successfully."}

@app.post("/api/upload")
def upload_clip(req: UploadRequest, background_tasks: BackgroundTasks, x_user_id: str = Header(default="default")):
    token_files = req.token_files
    if not token_files:
        if req.token_file:
            token_files = [req.token_file]
        else:
            token_files = []
            
    for token_file in token_files:
        if token_file and not check_token_access(token_file, x_user_id):
            raise HTTPException(status_code=403, detail=f"Access denied to token: {token_file}")
            
    task_id = f"upload-{str(uuid.uuid4())[:8]}"
    tasks[task_id] = {
        "id": task_id,
        "status": "uploading",
        "progress": 20,
        "message": "Initiating multi-channel YouTube upload flow..."
    }
    
    def run_upload():
        try:
            if not os.path.exists('client_secrets.json') and not os.path.exists('token.json'):
                raise FileNotFoundError("Missing client_secrets.json file. Please configure Google OAuth credentials first.")
                
            if not token_files:
                raise ValueError("No YouTube channels selected for upload.")
                
            results = {}
            success_count = 0
            
            for i, token_file in enumerate(token_files):
                chan_label = os.path.basename(token_file)
                tasks[task_id]["message"] = f"Uploading to {chan_label} ({i+1}/{len(token_files)})..."
                tasks[task_id]["progress"] = int(20 + (i / len(token_files)) * 80)
                
                try:
                    video_id = upload_video_to_youtube(
                        video_path=req.video_path,
                        title=req.title,
                        description=req.description,
                        privacy_status=req.privacy,
                        publish_at=req.publish_at,
                        token_file=token_file
                    )
                    if video_id:
                        remember_uploaded_youtube_video(token_file, video_id, req.title)
                        results[token_file] = f"https://youtube.com/shorts/{video_id}"
                        success_count += 1
                    else:
                        results[token_file] = "Error: Upload completed but no Video ID returned."
                except Exception as upload_err:
                    traceback.print_exc()
                    results[token_file] = f"Error: {str(upload_err)}"
            
            tasks[task_id]["status"] = "completed" if success_count > 0 else "failed"
            tasks[task_id]["progress"] = 100
            
            if success_count > 0:
                tasks[task_id]["message"] = f"Successfully uploaded to {success_count}/{len(token_files)} YouTube channels!"
                first_url = next(url for url in results.values() if not url.startswith("Error:"))
                tasks[task_id]["youtube_url"] = first_url
                tasks[task_id]["youtube_urls"] = results
            else:
                tasks[task_id]["message"] = f"YouTube upload failed for all selected channels: {str(results)}"
                
        except Exception as e:
            traceback.print_exc()
            tasks[task_id]["status"] = "failed"
            tasks[task_id]["progress"] = 100
            tasks[task_id]["message"] = f"YouTube upload pipeline failed: {str(e)}"

    background_tasks.add_task(run_upload)
    return {"upload_task_id": task_id}


class InstagramUploadRequest(BaseModel):
    video_path: str
    caption: str
    accounts: Optional[List[str]] = []


@app.post("/api/upload-instagram")
def upload_clip_instagram(req: InstagramUploadRequest, background_tasks: BackgroundTasks, x_user_id: str = Header(default="default")):
    task_id = f"ig-upload-{str(uuid.uuid4())[:8]}"
    tasks[task_id] = {
        "id": task_id,
        "status": "uploading",
        "progress": 20,
        "message": "Initiating multi-account Instagram upload..."
    }
    
    def run_upload():
        try:
            import json
            from shorts_generator.instagram_uploader import upload_video_to_instagram
            from shorts_generator.instagram_accounts import find_account_file_path
            
            accounts_to_upload = req.accounts
            if not accounts_to_upload:
                raise RuntimeError("No Instagram accounts selected for upload.")
                return

            results = {}
            success_count = 0
            
            for i, acc_id in enumerate(accounts_to_upload):
                tasks[task_id]["message"] = f"Uploading to {acc_id} ({i+1}/{len(accounts_to_upload)})..."
                tasks[task_id]["progress"] = int(20 + (i / len(accounts_to_upload)) * 80)
                
                # Load config
                config_path = find_account_file_path(x_user_id, acc_id)
                if not os.path.exists(config_path):
                    results[acc_id] = f"Error: Config file not found for {acc_id}"
                    continue
                    
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        config_data = json.load(f)
                    # Add path reference
                    config_data["file_path"] = config_path
                    
                    url = upload_video_to_instagram(req.video_path, req.caption, config_data)
                    if url:
                        results[acc_id] = url
                        success_count += 1
                    else:
                        results[acc_id] = "Error: Completed but returned no URL"
                except Exception as upload_err:
                    traceback.print_exc()
                    results[acc_id] = f"Error: {str(upload_err)}"
            
            tasks[task_id]["status"] = "completed" if success_count > 0 else "failed"
            tasks[task_id]["progress"] = 100
            if success_count > 0:
                tasks[task_id]["message"] = f"Successfully uploaded to {success_count}/{len(accounts_to_upload)} accounts!"
                # Set default instagram_url to the first successful upload's URL for basic redirect
                first_url = next(url for url in results.values() if not url.startswith("Error:"))
                tasks[task_id]["instagram_url"] = first_url
                tasks[task_id]["instagram_urls"] = results
            else:
                tasks[task_id]["message"] = f"Upload failed for all selected accounts: {str(results)}"
                
        except Exception as e:
            traceback.print_exc()
            tasks[task_id]["status"] = "failed"
            tasks[task_id]["progress"] = 100
            tasks[task_id]["message"] = f"Instagram upload pipeline failed: {str(e)}"
            
    background_tasks.add_task(run_upload)
    return {"upload_task_id": task_id}


@app.get("/api/instagram/accounts")
def get_instagram_accounts(x_user_id: str = Header(default="default")):
    try:
        from shorts_generator.instagram_accounts import list_instagram_accounts
        return list_instagram_accounts(x_user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class ConnectInstagramRequest(BaseModel):
    method: str
    username: Optional[str] = ""
    password: Optional[str] = ""
    business_account_id: Optional[str] = ""
    access_token: Optional[str] = ""
    public_url_prefix: Optional[str] = ""
    verification_code: Optional[str] = ""


@app.post("/api/instagram/connect")
def connect_ig_account(req: ConnectInstagramRequest, x_user_id: str = Header(default="default")):
    try:
        from shorts_generator.instagram_accounts import connect_instagram_account
        info = connect_instagram_account(
            user_id=x_user_id,
            method=req.method,
            username=req.username,
            password=req.password,
            business_account_id=req.business_account_id,
            access_token=req.access_token,
            public_url_prefix=req.public_url_prefix,
            verification_code=req.verification_code
        )
        return info
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/instagram/oauth/login")
def instagram_oauth_login(request: Request, user_id: str = "default"):
    import urllib.parse

    app_id = os.getenv("INSTAGRAM_APP_ID", "").strip()
    app_secret = os.getenv("INSTAGRAM_APP_SECRET", "").strip()

    def config_error(message: str):
        return RedirectResponse(
            url="/?error=instagram_oauth_not_configured&message="
            + urllib.parse.quote(message)
        )

    if not app_id or app_id == "your_meta_app_id":
        return config_error(
            "Official Instagram connect needs the Instagram app ID from Meta Developers in AI-Youtube-Shorts-Generator/.env."
        )
    if not app_secret or app_secret in ("your_instagram_app_secret", "your_meta_app_secret"):
        return config_error("Official Instagram connect needs the Instagram app secret from Meta Developers in .env.")
    
    # Construct redirect URI
    redirect_uri = os.getenv("INSTAGRAM_REDIRECT_URI", "").strip()
    if not redirect_uri:
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
        host = request.headers.get("x-forwarded-host", request.url.netloc)
        redirect_uri = f"{scheme}://{host}/api/instagram/oauth/callback"
        
    scopes = ",".join([
        "instagram_business_basic",
        "instagram_business_content_publish",
        "instagram_business_manage_comments",
        "instagram_business_manage_messages",
    ])
    state = make_instagram_oauth_state(user_id)
    
    oauth_url = "https://www.instagram.com/oauth/authorize?" + urllib.parse.urlencode({
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "response_type": "code",
        "enable_fb_login": "0",
        "force_authentication": "1",
    })
    return RedirectResponse(url=oauth_url)


@app.get("/api/instagram/oauth/callback")
def instagram_oauth_callback(request: Request, code: str, state: str):
    try:
        user_id = parse_instagram_oauth_state(state)
    except Exception as e:
        import urllib.parse
        err_msg = urllib.parse.quote(str(e))
        return RedirectResponse(url=f"/?error=instagram_oauth_failed&message={err_msg}")
    
    redirect_uri = os.getenv("INSTAGRAM_REDIRECT_URI", "").strip()
    if not redirect_uri:
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
        host = request.headers.get("x-forwarded-host", request.url.netloc)
        redirect_uri = f"{scheme}://{host}/api/instagram/oauth/callback"
        
    try:
        from shorts_generator.instagram_accounts import handle_instagram_oauth_callback
        connected = handle_instagram_oauth_callback(code, redirect_uri, user_id)
        
        if connected:
            import urllib.parse
            names = ",".join(acc["username"] for acc in connected)
            return RedirectResponse(
                url=(
                    f"/?success=instagram_connected"
                    f"&accounts={urllib.parse.quote(names)}"
                    f"&instagram_user_id={urllib.parse.quote(user_id)}"
                )
            )
        else:
            return RedirectResponse(url="/?error=no_instagram_accounts_found")
            
    except Exception as e:
        traceback.print_exc()
        import urllib.parse
        err_msg = urllib.parse.quote(str(e))
        return RedirectResponse(url=f"/?error=instagram_oauth_failed&message={err_msg}")


@app.get("/api/instagram/check")
def check_ig_account(account_id: str, x_user_id: str = Header(default="default")):
    try:
        from shorts_generator.instagram_accounts import verify_instagram_account
        return verify_instagram_account(x_user_id, account_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


class DisconnectInstagramRequest(BaseModel):
    identifier: str


@app.post("/api/instagram/disconnect")
def disconnect_ig_account(req: DisconnectInstagramRequest, x_user_id: str = Header(default="default")):
    try:
        from shorts_generator.instagram_accounts import disconnect_instagram_account
        success = disconnect_instagram_account(x_user_id, req.identifier)
        if not success:
            raise HTTPException(status_code=400, detail="Account not found or could not be removed.")
        return {"status": "success", "message": "Instagram account disconnected."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/instagram/videos")
def get_instagram_videos(account_id: str, x_user_id: str = Header(default="default")):
    import requests
    from shorts_generator.instagram_accounts import get_account_config
    config = get_account_config(account_id)
    if not config:
        raise HTTPException(status_code=404, detail="Instagram account not found.")
        
    if x_user_id != "default" and config.get("user_id") != x_user_id:
        raise HTTPException(status_code=403, detail="Access denied. You do not own this Instagram account.")
        
    if config.get("method") == "api":
        try:
            business_account_id = config.get("business_account_id")
            access_token = config.get("access_token")
            api_base_url = config.get("api_base_url", "https://graph.facebook.com/v19.0").rstrip("/")
            
            media_url = f"{api_base_url}/{business_account_id}/media"
            media_params = {
                "fields": "id,caption,media_type,media_product_type,thumbnail_url,permalink,like_count,comments_count,timestamp",
                "access_token": access_token,
                "limit": 10
            }
            res = requests.get(media_url, params=media_params)
            if res.status_code != 200:
                raise RuntimeError(f"Failed to fetch videos: {res.text}")
                
            medias = res.json().get("data", [])
            videos = []
            for m in medias:
                videos.append({
                    "video_id": str(m.get("id")),
                    "title": m.get("caption") or "No Caption",
                    "thumbnail": m.get("thumbnail_url") or "https://www.instagram.com/static/images/ico/favicon-192.png/b4a191e5e799.png",
                    "views": (int(m.get("like_count", 0)) + int(m.get("comments_count", 0))) * 12, # estimate
                    "likes": int(m.get("like_count", 0)),
                    "comments": int(m.get("comments_count", 0)),
                    "published_at": m.get("timestamp", "")
                })
            return videos
        except Exception as e:
            traceback.print_exc()
            raise HTTPException(status_code=500, detail=f"Graph API videos fetch failed: {str(e)}")

    try:
        from shorts_generator.instagram_uploader import get_instagram_client
        cl = get_instagram_client(config)
        
        user_id = cl.user_id
        try:
            medias = cl.user_clips(user_id, amount=10)
        except Exception:
            medias = cl.user_medias(user_id, amount=10)
        
        videos = []
        for m in medias:
            thumb = m.thumbnail_url
            if not thumb and m.resources:
                thumb = m.resources[0].thumbnail_url
            
            videos.append({
                "video_id": str(m.id),
                "title": m.caption_text or "No Caption",
                "thumbnail": str(thumb or "https://www.instagram.com/static/images/ico/favicon-192.png/b4a191e5e799.png"),
                "views": m.view_count or 0,
                "likes": m.like_count or 0,
                "comments": m.comment_count or 0,
                "published_at": m.taken_at.isoformat() if m.taken_at else ""
            })
        return videos
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))




class AutomationSettingsRequest(BaseModel):

    channel_id: str
    enabled: bool
    instructions: Optional[str] = ""
    append_sub_link: Optional[bool] = False
    inject_cta: Optional[bool] = False

class AutomationVideoRuleRequest(BaseModel):
    platform: str
    target_id: str
    video_id: str
    mode: str
    trigger_type: Optional[str] = "keyword"
    trigger: Optional[str] = ""
    reply: Optional[str] = ""
    dm_reply: Optional[str] = ""
    ask_follow: Optional[bool] = False
    ai_instructions: Optional[str] = ""

class SEOKeywordRequest(BaseModel):
    keyword: str

class SEOGenerateRequest(BaseModel):
    topic: str
    instructions: Optional[str] = ""

class SEOAuditRequest(BaseModel):
    title: str
    description: str
    tags: str

class SEOPublishRequest(BaseModel):
    token_file: str = None
    account_id: str = None
    video_id: str
    type: str
    value: str

def load_youtube_video_cache() -> List[Dict]:
    if os.path.exists(YOUTUBE_VIDEOS_CACHE_FILE):
        try:
            with open(YOUTUBE_VIDEOS_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception:
            pass
    return []


def save_youtube_video_cache(videos: List[Dict]) -> None:
    with open(YOUTUBE_VIDEOS_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(videos[-300:], f, indent=4)


def remember_uploaded_youtube_video(token_file: str, video_id: str, title: str, channel_id: Optional[str] = None) -> None:
    if not video_id:
        return
    token_file = token_file or ""
    channel_id = channel_id or get_channel_id_from_path(token_file)
    videos = load_youtube_video_cache()
    videos = [v for v in videos if v.get("video_id") != video_id or v.get("token_file") != token_file]
    videos.append({
        "platform": "youtube",
        "token_file": token_file,
        "channel_id": channel_id,
        "video_id": video_id,
        "title": title or f"YouTube video {video_id}",
        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        "views": 0,
        "likes": 0,
        "comments": 0,
        "published_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "uploaded"
    })
    save_youtube_video_cache(videos)


def load_cached_youtube_videos(channel_id: Optional[str] = None, token_file: Optional[str] = None) -> List[Dict]:
    videos = {}

    for item in load_youtube_video_cache():
        video_id = str(item.get("video_id") or "")
        if not video_id or not re.match(r"^[a-zA-Z0-9_-]{11}$", video_id):
            continue
        if token_file and item.get("token_file") and item.get("token_file") != token_file:
            continue
        if channel_id and item.get("channel_id") and item.get("channel_id") != channel_id:
            continue
        videos[video_id] = {
            "video_id": video_id,
            "title": item.get("title") or f"YouTube video {video_id}",
            "thumbnail": item.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
            "views": int(item.get("views", 0) or 0),
            "likes": int(item.get("likes", 0) or 0),
            "comments": int(item.get("comments", 0) or 0),
            "published_at": item.get("published_at", ""),
            "source": item.get("source") or "uploaded",
        }

    try:
        logs = load_replies_log()
    except Exception:
        logs = []

    for log in logs:
        log_channel_id = log.get("channel_id")
        video_id = str(log.get("video_id") or "")
        if not video_id or not re.match(r"^[a-zA-Z0-9_-]{11}$", video_id):
            continue
        if channel_id and log_channel_id != channel_id:
            continue
        if video_id not in videos:
            videos[video_id] = {
                "video_id": video_id,
                "title": log.get("video_title") or f"YouTube video {video_id}",
                "thumbnail": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
                "views": 0,
                "likes": 0,
                "comments": 0,
                "published_at": "",
                "source": "cached"
            }
        videos[video_id]["comments"] += 1

    return list(videos.values())[:20]

@app.get("/api/channels/videos")
def get_channel_videos(token_file: str, x_user_id: str = Header(default="default")):
    if not check_token_access(token_file, x_user_id):
        raise HTTPException(status_code=403, detail="Access denied to this channel token.")
    fallback_channel_id = None
    try:
        from googleapiclient.discovery import build
        from google.oauth2.credentials import Credentials
        from shorts_generator.uploader import SCOPES
        
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)
        youtube = build('youtube', 'v3', credentials=creds)
        
        ch_res = youtube.channels().list(part="contentDetails", mine=True).execute()
        if not ch_res.get("items"):
            raise HTTPException(status_code=400, detail="Channel not found.")
        fallback_channel_id = ch_res["items"][0].get("id")
            
        uploads_playlist_id = ch_res["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        
        playlist_res = youtube.playlistItems().list(
            part="snippet,contentDetails",
            playlistId=uploads_playlist_id,
            maxResults=10
        ).execute()
        
        videos = []
        video_ids = [v["contentDetails"]["videoId"] for v in playlist_res.get("items", [])]
        if video_ids:
            v_res = youtube.videos().list(part="statistics", id=",".join(video_ids)).execute()
            stats_map = {}
            for v in v_res.get("items", []):
                stats_map[v["id"]] = v["statistics"]
                
            for item in playlist_res.get("items", []):
                v_id = item["contentDetails"]["videoId"]
                v_stats = stats_map.get(v_id, {})
                snippet = item["snippet"]
                videos.append({
                    "video_id": v_id,
                    "title": snippet["title"],
                    "thumbnail": snippet["thumbnails"]["medium"]["url"] if "medium" in snippet["thumbnails"] else snippet["thumbnails"]["default"]["url"],
                    "views": int(v_stats.get("viewCount", 0)),
                    "likes": int(v_stats.get("likeCount", 0)),
                    "comments": int(v_stats.get("commentCount", 0)),
                    "published_at": snippet["publishedAt"]
                })
        return videos
    except Exception as e:
        cached_videos = (
            load_cached_youtube_videos(fallback_channel_id, token_file)
            or load_cached_youtube_videos(fallback_channel_id)
            or load_cached_youtube_videos(token_file=token_file)
            or load_cached_youtube_videos()
        )
        if cached_videos:
            return cached_videos

        err_text = str(e)
        if "quotaExceeded" in err_text or "exceeded your" in err_text:
            raise HTTPException(
                status_code=429,
                detail="YouTube API quota is exhausted, so uploaded videos cannot be fetched right now. Try again after quota resets or use another Google API project."
            )
        raise HTTPException(status_code=500, detail=err_text)

from shorts_generator.engagement import load_settings, save_settings, load_replies_log, run_auto_reply_cycle

@app.get("/api/automation/settings")
def get_automation_settings(x_user_id: str = Header(default="default")):
    settings = load_settings()
    if x_user_id == "default":
        return settings
    user_channels = list_connected_channels(x_user_id)
    user_channel_ids = {c["channel_id"] for c in user_channels}
    
    # Instagram accounts
    from shorts_generator.instagram_accounts import list_instagram_accounts
    user_igs = list_instagram_accounts(x_user_id)
    user_ig_ids = {ig["id"] for ig in user_igs}
    
    filtered_settings = {}
    for k, v in settings.items():
        if k in user_channel_ids or k in user_ig_ids:
            filtered_settings[k] = v
        elif k == "video_rules":
            filtered_settings[k] = v
    return filtered_settings


@app.post("/api/automation/settings")
def update_automation_settings(req: AutomationSettingsRequest, x_user_id: str = Header(default="default")):
    is_ig = False
    if x_user_id != "default":
        # Check YouTube ownership first (check_channel_ownership is defined at top of app.py)
        owns_yt = check_channel_ownership(req.channel_id, x_user_id)
        if not owns_yt:
            # Check Instagram ownership
            from shorts_generator.instagram_accounts import get_account_config
            cfg = get_account_config(req.channel_id)
            if cfg and cfg.get("user_id") == x_user_id:
                is_ig = True
            else:
                raise HTTPException(status_code=403, detail="Access denied. You do not own this channel or Instagram account.")
                
    settings = load_settings()
    settings[req.channel_id] = {
        "enabled": req.enabled,
        "instructions": req.instructions,
        "append_sub_link": req.append_sub_link,
        "inject_cta": req.inject_cta
    }
    save_settings(settings)
    
    # Only sync YouTube configurations to Supabase (Supabase tables match YouTube schema only)
    if not is_ig:
        try:
            from shorts_generator.supabase_sync import save_channel_settings_to_supabase
            save_channel_settings_to_supabase(
                channel_id=req.channel_id,
                enabled=req.enabled,
                instructions=req.instructions,
                append_sub_link=req.append_sub_link,
                inject_cta=req.inject_cta
            )
        except Exception as e:
            print(f"[Supabase Sync] Error updating settings: {e}")
            
    return {"status": "success", "settings": settings[req.channel_id]}


def _check_automation_target_access(platform: str, target_id: str, user_id: str) -> None:
    if user_id == "default":
        return
    if platform == "youtube":
        if not check_channel_ownership(target_id, user_id):
            raise HTTPException(status_code=403, detail="Access denied to this YouTube channel.")
        return
    if platform == "instagram":
        from shorts_generator.instagram_accounts import get_account_config
        cfg = get_account_config(target_id)
        if not cfg or cfg.get("user_id") != user_id:
            raise HTTPException(status_code=403, detail="Access denied to this Instagram account.")
        return
    raise HTTPException(status_code=400, detail="Unsupported platform.")


@app.get("/api/automation/video-rules")
def get_automation_video_rules(
    platform: Optional[str] = None,
    target_id: Optional[str] = None,
    x_user_id: str = Header(default="default")
):
    if platform and target_id:
        _check_automation_target_access(platform, target_id, x_user_id)

    settings = load_settings()
    rules = settings.get("video_rules", {})
    if platform and target_id:
        return {
            video_id: rule
            for video_id, rule in rules.items()
            if rule.get("platform") == platform and rule.get("target_id") == target_id
        }
    return rules


@app.post("/api/automation/video-rules")
def update_automation_video_rule(req: AutomationVideoRuleRequest, x_user_id: str = Header(default="default")):
    platform = req.platform.lower().strip()
    mode = req.mode.lower().strip()
    if platform not in {"youtube", "instagram"}:
        raise HTTPException(status_code=400, detail="Platform must be youtube or instagram.")
    if mode not in {"ai", "keyword", "disabled", "always_reply", "set_automation", "none"}:
        raise HTTPException(status_code=400, detail="Unsupported automation mode.")

    _check_automation_target_access(platform, req.target_id, x_user_id)

    normalized_mode = {
        "always_reply": "ai",
        "set_automation": "keyword",
        "none": "disabled",
    }.get(mode, mode)

    settings = load_settings()
    video_rules = settings.setdefault("video_rules", {})
    video_id = str(req.video_id)

    if normalized_mode == "ai":
        video_rules[video_id] = {
            "platform": platform,
            "target_id": req.target_id,
            "mode": "ai",
            "ai_instructions": req.ai_instructions or "",
        }
    elif normalized_mode == "keyword":
        trigger_type = (req.trigger_type or "keyword").lower().strip()
        if trigger_type not in {"keyword", "any"}:
            trigger_type = "keyword"
        video_rules[video_id] = {
            "platform": platform,
            "target_id": req.target_id,
            "mode": "keyword",
            "trigger_type": trigger_type,
            "comment_reply": req.reply or "",
            "dm_reply": req.dm_reply or "",
            "ask_follow": bool(req.ask_follow),
            "keywords": [{
                "trigger": req.trigger or "",
                "reply": req.reply or "",
            }],
        }
    else:
        video_rules[video_id] = {
            "platform": platform,
            "target_id": req.target_id,
            "mode": "disabled",
        }

    save_settings(settings)
    return {"status": "success", "rule": video_rules[video_id]}


@app.get("/api/automation/logs")
def get_automation_logs(x_user_id: str = Header(default="default")):
    try:
        from shorts_generator.supabase_sync import fetch_logs_from_supabase
        sb_logs = fetch_logs_from_supabase()
        logs = sb_logs if sb_logs else load_replies_log()
    except Exception as e:
        print(f"[Supabase Sync] Error fetching cloud logs: {e}")
        logs = load_replies_log()
        
    user_channels = list_connected_channels(x_user_id)
    user_channel_ids = {c["channel_id"] for c in user_channels}
    
    # Instagram accounts
    from shorts_generator.instagram_accounts import list_instagram_accounts
    user_igs = list_instagram_accounts(x_user_id)
    user_ig_ids = {ig["id"] for ig in user_igs}
    
    filtered_logs = []
    for log in logs:
        log_channel = log.get("channel_id")
        if x_user_id == "default" or log_channel in user_channel_ids or log_channel in user_ig_ids:
            ts = log.get("created_at") or log.get("timestamp") or ""
            filtered_logs.append({
                "channel_id": log_channel,
                "video_id": log.get("video_id"),
                "video_title": log.get("video_title"),
                "comment_id": log.get("comment_id"),
                "comment_text": log.get("comment_text"),
                "commenter": log.get("commenter"),
                "reply_text": log.get("reply_text"),
                "timestamp": ts[:19].replace("T", " ") if "T" in ts else ts
            })
    return filtered_logs


@app.post("/api/automation/trigger")
async def trigger_automation_manually():
    try:
        await asyncio.to_thread(run_auto_reply_cycle)
        return {"status": "success", "message": "Automation cycle executed successfully"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ─── Instagram DM Auto-Reply Endpoints ───

DM_SETTINGS_FILE = "dm_settings.json"
DM_LOG_FILE = "dm_replies_log.json"

class DmSettingsRequest(BaseModel):
    enabled: bool = False
    instructions: str = ""
    excluded_users: Optional[List[str]] = []

@app.get("/api/automation/dm-settings")
def get_dm_settings():
    if os.path.exists(DM_SETTINGS_FILE):
        try:
            with open(DM_SETTINGS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"enabled": False, "instructions": "", "excluded_users": []}

@app.post("/api/automation/dm-settings")
def save_dm_settings(req: DmSettingsRequest):
    data = {
        "enabled": req.enabled,
        "instructions": req.instructions,
        "excluded_users": req.excluded_users or []
    }
    with open(DM_SETTINGS_FILE, "w") as f:
        json.dump(data, f, indent=4)
    return {"status": "success"}

@app.get("/api/automation/dm-logs")
def get_dm_logs():
    if os.path.exists(DM_LOG_FILE):
        try:
            with open(DM_LOG_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return []

@app.post("/api/automation/dm-trigger")
async def trigger_dm_manually():
    try:
        from shorts_generator.dm_responder import run_dm_auto_reply_cycle
        result = await asyncio.to_thread(run_dm_auto_reply_cycle)
        return {"status": "success", "message": result or "DM check complete"}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}

@app.post("/api/seo/keyword")
def api_seo_keyword(req: SEOKeywordRequest):
    try:
        data = analyze_keyword(req.keyword)
        vol = data.get("search_volume", 50)
        comp = data.get("competition", 50)
        opp = int(vol * (100 - comp) / 100)
        data["opportunity"] = opp
        return data
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/seo/generate")
def api_seo_generate(req: SEOGenerateRequest):
    try:
        data = generate_seo_metadata(req.topic, req.instructions)
        return data
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/seo/audit")
def api_seo_audit(req: SEOAuditRequest):
    try:
        title = req.title.strip()
        desc = req.description.strip()
        tags_raw = req.tags.strip()
        
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
        
        checklist = []
        score = 0
        
        t_len = len(title)
        if 20 <= t_len <= 70:
            checklist.append({"item": "Title length is optimal (20-70 chars)", "passed": True, "points": 20})
            score += 20
        else:
            checklist.append({"item": f"Title length should be between 20-70 chars (currently {t_len})", "passed": False, "points": 0})
            
        d_len = len(desc)
        if d_len >= 120:
            checklist.append({"item": "Description detail is optimal (>120 chars)", "passed": True, "points": 20})
            score += 20
        else:
            checklist.append({"item": "Description is too short (ideally >120 chars)", "passed": False, "points": 0})
            
        has_links = "http://" in desc or "https://" in desc or "www." in desc
        if has_links:
            checklist.append({"item": "Call-to-Action Link is present in description", "passed": True, "points": 20})
            score += 20
        else:
            checklist.append({"item": "Missing Call-to-Action link in description (e.g. your link suffix)", "passed": False, "points": 0})
            
        if len(tags) >= 5:
            checklist.append({"item": "Has sufficient tags (>= 5 tags)", "passed": True, "points": 20})
            score += 20
        else:
            checklist.append({"item": f"Add more tags (ideally >= 5 tags, currently {len(tags)})", "passed": False, "points": 0})
            
        title_words = [w.lower().replace("#", "").strip() for w in title.split() if len(w) > 3]
        matched_in_desc = any(w in desc.lower() for w in title_words) if title_words else False
        matched_in_tags = any(any(w in t.lower() for t in tags) for w in title_words) if title_words and tags else False
        
        if matched_in_desc and matched_in_tags:
            checklist.append({"item": "Excellent keyword synergy (Title words appear in description and tags)", "passed": True, "points": 20})
            score += 20
        else:
            checklist.append({"item": "Improve keyword synergy (Include title keywords inside description and tags)", "passed": False, "points": 0})
            
        return {"score": score, "checklist": checklist}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/seo/optimize-feed")
def api_seo_optimize_feed(token_file: str = None, account_id: str = None, x_user_id: str = Header(default="default")):
    try:
        if token_file:
            if not check_token_access(token_file, x_user_id):
                raise HTTPException(status_code=403, detail="Access denied to this channel token.")
            videos = get_channel_videos(token_file, x_user_id)
        elif account_id:
            config = get_account_config(account_id)
            if not config:
                raise HTTPException(status_code=404, detail="Instagram account not found.")
            if x_user_id != "default" and config.get("user_id") != x_user_id:
                raise HTTPException(status_code=403, detail="Access denied.")
            from shorts_generator.instagram_uploader import get_instagram_client
            cl = get_instagram_client(config)
            user_id = cl.user_id
            try:
                medias = cl.user_clips(user_id, amount=10)
            except Exception:
                medias = cl.user_medias(user_id, amount=10)
            videos = []
            for m in medias:
                thumb = m.thumbnail_url
                if not thumb and m.resources:
                    thumb = m.resources[0].thumbnail_url
                videos.append({
                    "video_id": str(m.id),
                    "title": m.caption_text or "No Caption",
                    "thumbnail": str(thumb or "https://www.instagram.com/static/images/ico/favicon-192.png/b4a191e5e799.png")
                })
        else:
            raise HTTPException(status_code=400, detail="Missing parameter: token_file or account_id")
            
        feed = generate_optimization_feed(videos)
        return feed
    except Exception as e:
        print(f"Error generating optimization feed: {e}")
        return []

@app.get("/api/auth/config")
def get_auth_config():
    return {
        "supabase_url": os.getenv("SUPABASE_URL"),
        "supabase_anon_key": os.getenv("SUPABASE_ANON_KEY")
    }

@app.post("/api/seo/publish")
def api_seo_publish(req: SEOPublishRequest, x_user_id: str = Header(default="default")):
    if req.token_file and not check_token_access(req.token_file, x_user_id):
        raise HTTPException(status_code=403, detail="Access denied to this channel token.")
    try:
        if req.video_id.startswith("mock_id_"):
            return {"status": "success", "message": f"Successfully simulated metadata publish for {req.type}!"}
            
        if req.account_id:
            config = get_account_config(req.account_id)
            if not config:
                raise HTTPException(status_code=404, detail="Instagram account not found.")
            if x_user_id != "default" and config.get("user_id") != x_user_id:
                raise HTTPException(status_code=403, detail="Access denied.")
                
            from shorts_generator.instagram_uploader import get_instagram_client
            cl = get_instagram_client(config)
            
            if req.type in ("description", "title"):
                cl.media_edit(req.video_id, req.value)
                return {"status": "success", "message": "Successfully published update to Instagram caption!"}
            else:
                return {"status": "success", "message": "Instagram Reels do not support tag lists."}
                
        # YouTube fallback
        from googleapiclient.discovery import build
        from google.oauth2.credentials import Credentials
        from shorts_generator.uploader import SCOPES
        
        creds = Credentials.from_authorized_user_file(req.token_file, SCOPES)
        youtube = build('youtube', 'v3', credentials=creds)
        
        video_res = youtube.videos().list(part="snippet", id=req.video_id).execute()
        if not video_res.get("items"):
            raise HTTPException(status_code=404, detail="Video not found on YouTube.")
            
        video_item = video_res["items"][0]
        snippet = video_item["snippet"]
        
        if req.type == "tags":
            snippet["tags"] = [t.strip() for t in req.value.split(",") if t.strip()]
        elif req.type == "description":
            snippet["description"] = req.value
        elif req.type == "title":
            snippet["title"] = req.value
            
        youtube.videos().update(
            part="snippet",
            body={
                "id": req.video_id,
                "snippet": snippet
            }
        ).execute()
        
        return {"status": "success", "message": f"Successfully published {req.type} update directly to YouTube!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

import asyncio

async def comment_reply_background_worker():
    while True:
        try:
            await asyncio.to_thread(run_auto_reply_cycle)
        except Exception as e:
            print(f"Background automation worker error: {e}")
        import random
        # Reply very fast: Check for new comments every 30s (with 25-45s jitter)
        sleep_dur = 30 + random.randint(-5, 15)
        await asyncio.sleep(sleep_dur)

async def dm_reply_background_worker():
    while True:
        try:
            from shorts_generator.dm_responder import run_dm_auto_reply_cycle
            await asyncio.to_thread(run_dm_auto_reply_cycle)
        except Exception as e:
            print(f"DM automation worker error: {e}")
        await asyncio.sleep(180)

@app.on_event("startup")
async def start_background_workers():
    # Bypassed Supabase token pulling to avoid restoring deleted credentials
    # try:
    #     from shorts_generator.supabase_sync import pull_tokens_from_supabase
    #     pull_tokens_from_supabase()
    # except Exception as e:
    #     print(f"[Supabase Sync] Failed to pull tokens on startup: {e}")
    asyncio.create_task(comment_reply_background_worker())
    asyncio.create_task(dm_reply_background_worker())


# Serves UI Dashboard
@app.get("/")
def get_dashboard():
    if os.path.exists("index.html"):
        with open("index.html", "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse(content="<h1>Dashboard index.html is being compiled. Please refresh in a moment...</h1>")

if __name__ == "__main__":
    import uvicorn
    import os
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    reload = os.getenv("RELOAD", "false").lower() == "true"
    uvicorn.run("app:app", host=host, port=port, reload=reload)
