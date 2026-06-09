import os
import io
import json
import time
import glob
from datetime import datetime, date
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from shorts_generator.instagram_uploader import upload_video_to_instagram
from shorts_generator.uploader import SCOPES, CLIENT_SECRETS_FILE, TOKEN_FILE, upload_video_to_youtube

POSTED_REELS_FILE = "posted_reels.json"
DRIVE_SETTINGS_FILE = "drive_automation_settings.json"

def get_drive_service(token_path=None):
    """Authenticates and returns the Google Drive service object."""
    creds = None
    target_token = token_path or TOKEN_FILE
    
    if os.path.exists(target_token):
        try:
            creds = Credentials.from_authorized_user_file(target_token)
        except Exception:
            creds = None
            
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                with open(target_token, 'w') as token:
                    token.write(creds.to_json())
            except Exception as e:
                print(f"[Drive Service] Failed to refresh credentials: {e}")
                creds = None
        
    if not creds:
        # Scan for user tokens as fallback
        user_tokens = glob.glob("token_*.json")
        # Remove muted ones
        user_tokens = [t for t in user_tokens if not t.endswith(".muted")]
        if user_tokens:
            target_token = user_tokens[0]
            print(f"[Drive Service] Falling back to user token: {target_token}")
            try:
                creds = Credentials.from_authorized_user_file(target_token)
            except Exception:
                creds = None
                
    if not creds or not creds.valid:
        raise ValueError(f"Google credentials are not authorized. Please link your channel/Google account first.")
        
    return build('drive', 'v3', credentials=creds)

def load_posted_reels():
    if os.path.exists(POSTED_REELS_FILE):
        try:
            with open(POSTED_REELS_FILE, 'r') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_posted_reels(data):
    with open(POSTED_REELS_FILE, 'w') as f:
        json.dump(data, f, indent=4)

def load_drive_settings():
    if os.path.exists(DRIVE_SETTINGS_FILE):
        try:
            with open(DRIVE_SETTINGS_FILE, 'r') as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "enabled": False,
        "folder_id": "",
        "instagram_account_id": "", # selected username/id
        "youtube_channel_id": "", # selected channel title/id
        "posts_per_day": 10,
        "last_post_time": 0,
        "google_token_file": TOKEN_FILE
    }

def save_drive_settings(settings):
    with open(DRIVE_SETTINGS_FILE, 'w') as f:
        json.dump(settings, f, indent=4)

def list_videos_in_folder(folder_id, token_path=None):
    """Lists all MP4 files inside the Google Drive folder."""
    try:
        service = get_drive_service(token_path)
    except Exception as e:
        print(f"[Drive Syncer] Auth Error: {e}")
        return []
        
    query = f"'{folder_id}' in parents and mimeType = 'video/mp4' and trashed = false"
    try:
        results = service.files().list(
            q=query,
            spaces='drive',
            fields='files(id, name, createdTime)',
            orderBy='createdTime asc'
        ).execute()
        return results.get('files', [])
    except Exception as e:
        print(f"[Drive Syncer] Error listing files from folder {folder_id}: {e}")
        return []

def download_file_from_drive(file_id, dest_path, token_path=None):
    """Downloads a file from Google Drive to local temp path."""
    service = get_drive_service(token_path)
    request = service.files().get_media(fileId=file_id)
    
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request)
    done = False
    
    print(f"[Drive Syncer] Starting download for file ID {file_id}...")
    while done is False:
        status, done = downloader.next_chunk()
        if status:
            print(f"[Drive Syncer] Download progress: {int(status.progress() * 100)}%")
            
    # Write to local file
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    with open(dest_path, 'wb') as f:
        f.write(fh.getvalue())
    print(f"[Drive Syncer] Successfully saved download to {dest_path}")

def find_youtube_token_file(channel_id):
    """Finds the token JSON file for a given YouTube channel ID."""
    if not channel_id:
        return None
    candidates = glob.glob(f"token_*_{channel_id}.json") + glob.glob(f"token_{channel_id}.json")
    if candidates:
        return candidates[0]
    return None

def get_channel_title_from_token(token_file):
    """Gets the channel title for watermark branding from a token file."""
    if not token_file or not os.path.exists(token_file):
        return None
    try:
        from shorts_generator.uploader import get_channel_info_from_creds
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)
        info = get_channel_info_from_creds(creds)
        if info and info.get("title"):
            return info["title"]
    except Exception as e:
        print(f"[Drive Syncer] Error getting channel title: {e}")
    return None

def post_next_reel_from_drive():
    """Runs a single post cycle: checks schedule, downloads, clips with AI, watermarks, uploads to YouTube & Instagram, and logs."""
    settings = load_drive_settings()
    if not settings.get("enabled"):
        print("[Drive Syncer] Auto-posting is disabled in settings.")
        return False
        
    folder_id = settings.get("folder_id")
    instagram_id = settings.get("instagram_account_id")
    youtube_id = settings.get("youtube_channel_id")
    posts_per_day = settings.get("posts_per_day", 10)
    last_post_time = settings.get("last_post_time", 0)
    token_path = settings.get("google_token_file", TOKEN_FILE)
    
    if not folder_id:
        print("[Drive Syncer] Google Drive Folder ID is not configured.")
        return False
    if not instagram_id and not youtube_id:
        print("[Drive Syncer] Neither Instagram nor YouTube targets are configured.")
        return False
        
    # Check limit & frequency
    # 10 posts a day means 1 post every 2.4 hours (8640 sec)
    min_interval = int(86400 / posts_per_day)
    current_time = int(time.time())
    time_elapsed = current_time - last_post_time
    
    if time_elapsed < min_interval:
        remaining = min_interval - time_elapsed
        print(f"[Drive Syncer] Cooldown active. Next post in {remaining // 60} minutes.")
        return False
        
    # Check posted reels today count
    posted_reels = load_posted_reels()
    today_str = date.today().isoformat()
    today_posts = [f_id for f_id, info in posted_reels.items() if info.get("posted_date") == today_str]
    
    if len(today_posts) >= posts_per_day:
        print(f"[Drive Syncer] Daily limit of {posts_per_day} posts reached for today ({today_str}).")
        return False
        
    # Find all videos in Drive
    files = list_videos_in_folder(folder_id, token_path)
    if not files:
        print(f"[Drive Syncer] No videos found in Google Drive folder {folder_id}.")
        return False
        
    # Select first unposted video
    target_file = None
    for f in files:
        file_id = f["id"]
        if file_id not in posted_reels:
            target_file = f
            break
            
    if not target_file:
        print("[Drive Syncer] All videos in the Google Drive folder have already been posted!")
        return False
        
    file_id = target_file["id"]
    file_name = target_file["name"]
    print(f"[Drive Syncer] Selected next video: '{file_name}' (ID: {file_id})")
    
    # Download
    temp_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "output")
    temp_path = os.path.join(temp_dir, f"drive_reel_{file_id}.mp4")
    
    try:
        download_file_from_drive(file_id, temp_path, token_path)
        
        # Build watermark handle dynamically based on destination accounts
        watermark_text = None
        
        # 1. Check YouTube channel title
        youtube_token_file = find_youtube_token_file(youtube_id) if youtube_id else None
        if youtube_token_file:
            channel_title = get_channel_title_from_token(youtube_token_file)
            if channel_title:
                # Format to a handle: "@ChannelName"
                watermark_text = "@" + "".join(c for c in channel_title if c.isalnum())
                
        # 2. Check Instagram handle (fallback or overlay if YouTube is empty)
        instagram_config = None
        if instagram_id and not watermark_text:
            from shorts_generator.instagram_accounts import list_instagram_accounts
            accounts = list_instagram_accounts()
            for acc in accounts:
                if acc.get("id") == instagram_id or acc.get("username") == instagram_id:
                    instagram_config = acc
                    break
            if not instagram_config:
                match = glob.glob(f"instagram_account_*_{instagram_id}.json")
                if match:
                    with open(match[0], "r", encoding="utf-8") as ac_file:
                        instagram_config = json.load(ac_file)
                        instagram_config["file_path"] = match[0]
            if instagram_config and instagram_config.get("username"):
                watermark_text = "@" + instagram_config["username"]

        if not watermark_text:
            watermark_text = "@Shorts"

        caption_style = settings.get("caption_style", "standard")
        print(f"[Drive Syncer] Determined Watermark Text: {watermark_text}")
        print(f"[Drive Syncer] Selected Caption Style: {caption_style}")
        
        # Run local pipeline using Whisper + Gemini to find positive highlights
        # and crop them to Full HD 1080x1920 with subtitles + watermark
        print(f"[Drive Syncer] Processing local AI generation pipeline (Gemini + Whisper)...")
        from shorts_generator.pipeline import generate_shorts
        
        # We generate the top 1 positive segment to post
        pipeline_result = generate_shorts(
            youtube_url=temp_path,
            num_clips=1,
            aspect_ratio="9:16",
            download_format="1080", # Always output standard Full HD
            mode="local",
            watermark_text=watermark_text,
            positive_only=True,
            caption_style=caption_style
        )
        
        shorts = pipeline_result.get("shorts", [])
        if not shorts or not shorts[0].get("clip_url"):
            raise ValueError("AI Pipeline failed to generate clips.")
            
        clip_path = shorts[0]["clip_url"]
        clip_title = shorts[0].get("title", "AI Positive Short")
        print(f"[Drive Syncer] AI Clip generated successfully at: {clip_path}")

        # Build captions
        caption_base, _ = os.path.splitext(file_name)
        caption = f"{caption_base}\n\n#reels #shorts #positive #viral #ai"
        
        youtube_url = None
        instagram_url = None
        
        # 1. Post to YouTube Shorts
        if youtube_id and youtube_token_file:
            print(f"[Drive Syncer] Uploading short to YouTube channel '{youtube_id}'...")
            try:
                yt_video_id = upload_video_to_youtube(
                    video_path=clip_path,
                    title=clip_title,
                    description=caption,
                    token_file=youtube_token_file
                )
                if yt_video_id:
                    youtube_url = f"https://youtube.com/shorts/{yt_video_id}"
                    print(f"[Drive Syncer] YouTube Upload Success: {youtube_url}")
            except Exception as yt_err:
                print(f"[Drive Syncer] YouTube Upload Failed: {yt_err}")
                
        # 2. Post to Instagram Reels
        if instagram_id:
            if not instagram_config:
                from shorts_generator.instagram_accounts import list_instagram_accounts
                accounts = list_instagram_accounts()
                for acc in accounts:
                    if acc.get("id") == instagram_id or acc.get("username") == instagram_id:
                        instagram_config = acc
                        break
            if instagram_config:
                print(f"[Drive Syncer] Uploading reel to Instagram account '{instagram_id}'...")
                try:
                    instagram_url = upload_video_to_instagram(clip_path, caption, instagram_config)
                    print(f"[Drive Syncer] Instagram Upload Success: {instagram_url}")
                except Exception as ig_err:
                    print(f"[Drive Syncer] Instagram Upload Failed: {ig_err}")
                    
        if not youtube_url and not instagram_url:
            raise RuntimeError("Failed to publish to either YouTube or Instagram.")
            
        # Log success
        posted_reels[file_id] = {
            "name": file_name,
            "posted_at": datetime.utcnow().isoformat(),
            "posted_date": today_str,
            "youtube_url": youtube_url,
            "instagram_url": instagram_url,
            "youtube_channel": youtube_id,
            "instagram_account": instagram_id
        }
        save_posted_reels(posted_reels)
        
        # Update settings post time
        settings["last_post_time"] = current_time
        save_drive_settings(settings)
        
        print(f"[Drive Syncer] Auto-post cycle finished successfully.")
        
        # Cleanup generated clip path
        if os.path.exists(clip_path):
            try:
                os.remove(clip_path)
            except Exception:
                pass
                
        return True
        
    except Exception as e:
        print(f"[Drive Syncer] Failed to complete auto-post cycle: {e}")
        return False
    finally:
        # Cleanup raw downloaded video
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
                print(f"[Drive Syncer] Cleaned up temporary file: {temp_path}")
            except Exception:
                pass
