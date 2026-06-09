import os
import sys
import glob
import json
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request

# The CLIENT_SECRETS_FILE is expected in the root directory.
CLIENT_SECRETS_FILE = 'client_secrets.json'
TOKEN_FILE = 'token.json'

# Scope for uploading videos, reading profiles, and accessing Google Drive files
SCOPES = [
    'https://www.googleapis.com/auth/youtube.upload',
    'https://www.googleapis.com/auth/youtube.readonly',
    'https://www.googleapis.com/auth/youtube.force-ssl',
    'https://www.googleapis.com/auth/drive.readonly'
]

def get_youtube_service(token_path=None):
    """Authenticates and returns the YouTube service object."""
    creds = None
    target_token = token_path or TOKEN_FILE
    
    # Load credentials if they already exist
    if os.path.exists(target_token):
        try:
            creds = Credentials.from_authorized_user_file(target_token)
        except Exception:
            creds = None
        
    # If there are no (valid) credentials, prompt user to log in.
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            print(f"Refreshing YouTube credentials for {target_token}...")
            try:
                creds.refresh(Request())
                with open(target_token, 'w') as token:
                    token.write(creds.to_json())
            except Exception as e:
                print(f"Failed to refresh credentials: {e}")
                creds = None
        
        if not creds:
            if not os.path.exists(CLIENT_SECRETS_FILE):
                raise FileNotFoundError(f"Missing {CLIENT_SECRETS_FILE} file in project root.")
                
            print("Initiating YouTube OAuth2 browser authentication flow...")
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
            
            # Save credentials under target token path
            with open(target_token, 'w') as token:
                token.write(creds.to_json())
            print(f"Successfully saved YouTube credentials to {target_token}")
            
    return build('youtube', 'v3', credentials=creds)

CHANNELS_CACHE_FILE = 'channels_cache.json'

def load_channels_cache():
    if os.path.exists(CHANNELS_CACHE_FILE):
        try:
            with open(CHANNELS_CACHE_FILE, 'r') as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_channel_to_cache(info):
    if not info or not info.get("channel_id"):
        return
    cache = load_channels_cache()
    cache[info["channel_id"]] = {
        "title": info.get("title"),
        "thumbnail": info.get("thumbnail")
    }
    try:
        with open(CHANNELS_CACHE_FILE, 'w') as f:
            json.dump(cache, f, indent=4)
    except Exception:
        pass

def get_channel_id_from_path(path, user_id=None):
    if not path:
        return None
    filename = os.path.basename(path)
    base = filename
    if base.startswith("token_"):
        base = base[len("token_"):]
    if base.endswith(".muted"):
        base = base[:-6]
    if base.endswith(".json"):
        base = base[:-5]

    if base in ["token", "token.json"]:
        return None

    clean_user = sanitize_user_id(user_id) if user_id else None
    if clean_user and clean_user != "default":
        prefix = f"{clean_user}_"
        if base.startswith(prefix):
            return base[len(prefix):]

    # Backward-compatible fallback for tokens saved as token_<uuid>_<channel>.json.
    match = re.match(r"^[0-9a-fA-F-]{32,36}_(.+)$", base)
    if match:
        return match.group(1)

    return base
    return None

def get_channel_info_from_creds(creds, path=None):
    """Queries YouTube API to find the channel title, ID, and thumbnail with local cache fallback."""
    import json
    try:
        youtube = build('youtube', 'v3', credentials=creds)
        res = youtube.channels().list(part="snippet", mine=True).execute()
        if res.get("items"):
            item = res["items"][0]
            info = {
                "channel_id": item["id"],
                "title": item["snippet"]["title"],
                "thumbnail": item["snippet"]["thumbnails"]["default"]["url"]
            }
            save_channel_to_cache(info)
            return info
    except Exception as e:
        print(f"Error fetching channel metadata: {e}")
        
    # Fallback to local cache or log file when API quota limit is reached
    channel_id = get_channel_id_from_path(path)
    if channel_id:
        # 1. Check local cache file
        cache = load_channels_cache()
        if channel_id in cache:
            return {
                "channel_id": channel_id,
                "title": cache[channel_id].get("title") or f"YouTube Channel ({channel_id[:8]})",
                "thumbnail": cache[channel_id].get("thumbnail") or "https://www.youtube.com/s/desktop/9c719e7a/img/favicon_144x144.png"
            }
            
        # 2. Check automation_replies_log.json
        if os.path.exists("automation_replies_log.json"):
            try:
                with open("automation_replies_log.json", "r") as f:
                    logs = json.load(f)
                    for log in logs:
                        if log.get("channel_id") == channel_id and log.get("channel_title"):
                            info = {
                                "channel_id": channel_id,
                                "title": log["channel_title"],
                                "thumbnail": "https://www.youtube.com/s/desktop/9c719e7a/img/favicon_144x144.png"
                            }
                            save_channel_to_cache(info)
                            return info
            except Exception:
                pass
                
        # 3. Generic fallback
        short_label = channel_id[-8:] if len(channel_id) > 8 else channel_id
        return {
            "channel_id": channel_id,
            "title": f"YouTube Channel ({short_label})",
            "thumbnail": "https://www.youtube.com/s/desktop/9c719e7a/img/favicon_144x144.png"
        }
    return None

import re

def sanitize_user_id(user_id: str) -> str:
    if not user_id:
        return "default"
    # Keep only alphanumeric, hyphen, underscore, dot, or at sign
    sanitized = re.sub(r'[^a-zA-Z0-9_\-@\.]', '', user_id)
    return sanitized or "default"

def list_connected_channels(user_id: str = "default"):
    """Scans and retrieves list of all authenticated accounts for a specific user."""
    user_id = sanitize_user_id(user_id)
    channels = []
    
    # Scan for any token_*.json and token_*.json.muted files
    token_files = glob.glob("token_*.json") + glob.glob("token_*.json.muted")
    if os.path.exists(TOKEN_FILE) and TOKEN_FILE not in token_files and (TOKEN_FILE + ".muted") not in token_files:
        token_files.append(TOKEN_FILE)
        
    for path in token_files:
        filename = os.path.basename(path)
        is_muted = path.endswith(".muted")
        
        belongs_to_user = False
        
        if filename in ["token.json", "token.json.muted"]:
            # Legacy/global token - only show if user_id is "default"
            if user_id == "default":
                belongs_to_user = True
        else:
            # Strip prefix "token_" and suffix ".json" or ".json.muted"
            base = filename
            if base.startswith("token_"):
                base = base[len("token_"):]
            if base.endswith(".muted"):
                base = base[:-6]
            if base.endswith(".json"):
                base = base[:-5]

            if user_id == "default":
                # Auth is currently bypassed, so the dashboard should show legacy
                # tokens and previously user-scoped tokens instead of hiding them.
                belongs_to_user = True
            elif base.startswith(f"{user_id}_"):
                belongs_to_user = True
                    
        if not belongs_to_user:
            continue
            
        try:
            creds = Credentials.from_authorized_user_file(path)
            if not creds or not creds.valid:
                if creds and creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                    with open(path, 'w') as token:
                        token.write(creds.to_json())
            
            info = get_channel_info_from_creds(creds, path)
            if info:
                info["token_file"] = path
                info["muted"] = is_muted
                channels.append(info)
        except Exception as e:
            print(f"Skipping credentials file {path} due to error: {e}")
            
    return channels

def mute_channel(channel_id: str, user_id: str = "default"):
    """Mutes a channel by renaming its token file to end with .muted."""
    user_id = sanitize_user_id(user_id)
    if user_id == "default":
        active_path = f"token_{channel_id}.json"
        muted_path = f"token_{channel_id}.json.muted"
    else:
        active_path = f"token_{user_id}_{channel_id}.json"
        muted_path = f"token_{user_id}_{channel_id}.json.muted"
    
    # Check if default token.json belongs to this channel
    if user_id == "default" and os.path.exists(TOKEN_FILE):
        try:
            creds = Credentials.from_authorized_user_file(TOKEN_FILE)
            info = get_channel_info_from_creds(creds, TOKEN_FILE)
            if info and info["channel_id"] == channel_id:
                os.rename(TOKEN_FILE, muted_path)
                return True
        except Exception:
            pass
            
    if os.path.exists(active_path):
        os.rename(active_path, muted_path)
        return True
    return False

def unmute_channel(channel_id: str, user_id: str = "default"):
    """Unmutes a channel by renaming its token file back to normal .json."""
    user_id = sanitize_user_id(user_id)
    if user_id == "default":
        active_path = f"token_{channel_id}.json"
        muted_path = f"token_{channel_id}.json.muted"
    else:
        active_path = f"token_{user_id}_{channel_id}.json"
        muted_path = f"token_{user_id}_{channel_id}.json.muted"
    
    if os.path.exists(muted_path):
        os.rename(muted_path, active_path)
        return True
    return False

def disconnect_channel(channel_id: str, user_id: str = "default"):
    """Deletes the saved token file for a connected YouTube channel."""
    user_id = sanitize_user_id(user_id)
    candidates = []

    if user_id == "default":
        candidates.extend(glob.glob(f"token_*{sanitize_user_id(channel_id)}.json"))
        candidates.extend(glob.glob(f"token_*{sanitize_user_id(channel_id)}.json.muted"))
        candidates.extend([TOKEN_FILE, TOKEN_FILE + ".muted"])
    else:
        candidates.extend([
            f"token_{user_id}_{channel_id}.json",
            f"token_{user_id}_{channel_id}.json.muted",
        ])

    for path in candidates:
        if not os.path.exists(path):
            continue
        if os.path.basename(path) in ["token.json", "token.json.muted"]:
            try:
                creds = Credentials.from_authorized_user_file(path)
                info = get_channel_info_from_creds(creds, path)
                if not info or info.get("channel_id") != channel_id:
                    continue
            except Exception:
                continue
        os.remove(path)
        return True

    return False

def authenticate_new_channel(user_id: str = "default"):
    """Triggers the browser OAuth flow to link a new YouTube account."""
    user_id = sanitize_user_id(user_id)
    if not os.path.exists(CLIENT_SECRETS_FILE):
        raise FileNotFoundError(f"Missing {CLIENT_SECRETS_FILE} file in project root.")
        
    flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
    creds = flow.run_local_server(port=0)
    
    try:
        info = get_channel_info_from_creds(creds)
    except Exception as e:
        print(f"Failed to query channel metadata: {e}")
        info = None
        
    if not info:
        # Generate fallback mock channel info so OAuth flow doesn't crash on API quota limits
        import time
        import hashlib
        token_str = getattr(creds, "token", None) or str(time.time())
        chan_hash = hashlib.md5(token_str.encode('utf-8')).hexdigest()[:8]
        info = {
            "channel_id": f"UC_mock_{chan_hash}",
            "title": f"YouTube Channel ({chan_hash})",
            "thumbnail": "https://www.youtube.com/s/desktop/9c719e7a/img/favicon_144x144.png"
        }
        
    # Save with user_id to avoid collision
    if user_id == "default":
        channel_token_file = f"token_{info['channel_id']}.json"
    else:
        channel_token_file = f"token_{user_id}_{info['channel_id']}.json"
        
    with open(channel_token_file, 'w') as token:
        token.write(creds.to_json())
    
    info["token_file"] = channel_token_file
    return info


import urllib.request

def upload_video_to_youtube(video_path, title, description, category_id="22", tags=None, privacy_status="public", publish_at=None, token_file=None):
    """Uploads a video file to YouTube as a Short.
    
    Automatically appends #Shorts to title and description if not present.
    Supports local file paths or remote HTTP URLs.
    """
    if token_file and token_file.endswith(".muted"):
        raise ValueError("Cannot upload to a muted channel.")

    is_remote = video_path.startswith("http://") or video_path.startswith("https://")
    local_path = video_path

    if is_remote:
        print(f"Downloading remote video from {video_path}...")
        local_path = "temp_remote_short.mp4"
        try:
            urllib.request.urlretrieve(video_path, local_path)
            print("Download complete.")
        except Exception as e:
            print(f"Failed to download remote video: {e}")
            return None
        
    try:
        if not os.path.exists(local_path):
            raise FileNotFoundError(f"Video file not found: {local_path}")
            
        print(f"\nPreparing to upload: {local_path}")
        
        # Standard Short naming best practices
        if "#Shorts" not in title:
            title = f"{title} #Shorts"
        if "#Shorts" not in description:
            description = f"{description}\n\n#Shorts #viral #autogenerated"
            
        try:
            youtube = get_youtube_service(token_path=token_file)
        except Exception as e:
            print(f"Authentication failed: {e}")
            return None
            
        body = {
            'snippet': {
                'title': title[:100],  # YouTube title limit is 100 characters
                'description': description[:5000],  # Limit is 5000 characters
                'tags': tags or ['Shorts', 'AI', 'Viral'],
                'categoryId': category_id
            },
            'status': {
                'privacyStatus': 'private' if publish_at else privacy_status,
                'selfDeclaredMadeForKids': False
            }
        }
        if publish_at:
            body['status']['publishAt'] = publish_at
        
        # Upload parameters
        media = MediaFileUpload(local_path, chunksize=1024*1024, resumable=True, mimetype='video/mp4')
        
        request = youtube.videos().insert(
            part=','.join(body.keys()),
            body=body,
            media_body=media
        )
        
        print("Uploading video to YouTube... Please wait...")
        response = None
        while response is None:
            status, response = request.next_chunk()
            if status:
                print(f"Uploaded {int(status.progress() * 100)}%")
                
        video_id = response.get('id')
        print(f"Successfully uploaded! Video ID: {video_id}")
        print(f"Short Link: https://youtube.com/shorts/{video_id}")
        
        return video_id
    finally:
        if is_remote and os.path.exists(local_path):
            try:
                os.remove(local_path)
            except Exception:
                pass
