import os
import time
import json
import requests
from instagrapi import Client
from dotenv import load_dotenv

load_dotenv()

SESSION_FILE = "instagram_session.json"

def get_instagram_client(account_config: dict = None):
    """Returns an authenticated instagrapi Client, using cached session if available."""
    from instagrapi.exceptions import TwoFactorRequired
    
    if account_config:
        username = account_config.get("username", "").strip()
        password = account_config.get("password", "").strip()
        settings = account_config.get("settings")
        method = account_config.get("method", "instagrapi")
        totp_secret = account_config.get("totp_secret", "").strip()
    else:
        username = os.getenv("INSTAGRAM_USERNAME", "").strip()
        password = os.getenv("INSTAGRAM_PASSWORD", "").strip()
        settings = None
        method = os.getenv("INSTAGRAM_METHOD", "instagrapi")
        totp_secret = os.getenv("INSTAGRAM_TOTP_SECRET", "").strip()
        
    if not username or not password:
        raise ValueError("INSTAGRAM_USERNAME or INSTAGRAM_PASSWORD is not set in the environment or account configuration.")
        
    cl = Client()
    
    def _get_2fa_code():
        """Generate a 2FA code from the saved TOTP secret."""
        if not totp_secret:
            return None
        try:
            import pyotp
            totp = pyotp.TOTP(totp_secret)
            code = totp.now()
            print(f"[Instagram] Auto-generated 2FA code from saved TOTP secret.")
            return code
        except Exception as e:
            print(f"[Instagram] Failed to generate 2FA code: {e}")
            return None
    
    def _do_login(client):
        """Perform login with automatic 2FA handling."""
        if method == "sessionid":
            client.login_by_sessionid(password)
        else:
            try:
                client.login(username, password)
            except TwoFactorRequired:
                print(f"[Instagram] 2FA required for {username}, generating code...")
                code = _get_2fa_code()
                if code:
                    client.two_factor_login(code)
                else:
                    raise ValueError(
                        f"2FA is required for {username} but no TOTP secret is saved. "
                        f"Please disconnect and reconnect this account with your 2FA secret key."
                    )
    
    # Try to load cached session to avoid frequent login triggers
    if settings:
        try:
            print(f"[Instagram] Loading cached session for {username}...")
            cl.set_settings(settings)
            _do_login(cl)
            print(f"[Instagram] Session loaded and logged in successfully for {username}.")
            return cl
        except Exception as e:
            print(f"[Instagram] Failed to load cached session for {username}: {e}. Retrying fresh login...")
    elif not account_config and os.path.exists(SESSION_FILE):
        # Fallback to legacy single session file
        try:
            print("[Instagram] Loading legacy cached session...")
            cl.load_settings(SESSION_FILE)
            _do_login(cl)
            print("[Instagram] Legacy session loaded and logged in successfully.")
            return cl
        except Exception as e:
            print(f"[Instagram] Failed to load legacy session: {e}. Retrying fresh login...")
            try:
                os.remove(SESSION_FILE)
            except Exception:
                pass

    # Fresh login
    print(f"[Instagram] Logging in as {username}...")
    try:
        cl = Client()  # Fresh client for clean login
        _do_login(cl)
        
        # Save back to config if using multi-account config
        if account_config and "file_path" in account_config:
            try:
                account_config["settings"] = cl.get_settings()
                with open(account_config["file_path"], "w", encoding="utf-8") as f:
                    json.dump(account_config, f, indent=4)
                print(f"[Instagram] Session settings updated in {account_config['file_path']}")
            except Exception as save_err:
                print(f"[Instagram] Failed to save updated session cache: {save_err}")
        elif not account_config:
            # Fallback legacy session save
            cl.dump_settings(SESSION_FILE)
            print("[Instagram] Legacy login successful. Session cached.")
            
        return cl
    except Exception as e:
        print(f"[Instagram] Login failed: {e}")
        raise e

def upload_via_instagrapi(video_path: str, caption: str, account_config: dict = None) -> str:
    """Uploads a local video path as an Instagram Reel using instagrapi."""
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Local video file not found for Instagram upload: {video_path}")
        
    print(f"[Instagram] Uploading Reels via instagrapi: {video_path}")
    cl = get_instagram_client(account_config)
    
    try:
        media = cl.clip_upload(
            path=video_path,
            caption=caption
        )
        media_id = media.pk
        code = media.code
        reel_url = f"https://www.instagram.com/reel/{code}/"
        print(f"[Instagram] Reel uploaded successfully! Media ID: {media_id}")
        print(f"[Instagram] Reel URL: {reel_url}")
        return reel_url
    except Exception as e:
        print(f"[Instagram] Failed to upload Reel via instagrapi: {e}")
        raise e

def upload_via_graph_api(video_url: str, caption: str, account_config: dict = None) -> str:
    """Uploads a video to Instagram via the official Graph API.
    
    Requires:
      - INSTAGRAM_BUSINESS_ACCOUNT_ID / business_account_id
      - INSTAGRAM_ACCESS_TOKEN / access_token
    The video MUST be a publicly accessible URL.
    """
    if account_config:
        account_id = account_config.get("business_account_id", "").strip()
        access_token = account_config.get("access_token", "").strip()
        api_base_url = account_config.get("api_base_url", "https://graph.facebook.com/v19.0").rstrip("/")
    else:
        account_id = os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "").strip()
        access_token = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip()
        api_base_url = "https://graph.facebook.com/v19.0"
        
    if not account_id or not access_token:
        raise ValueError("Instagram Business Account ID and Access Token must be configured for official API upload.")
        
    # Step 1: Create a container for the Reel
    print("[Instagram Graph API] Initializing media container upload...")
    url = f"{api_base_url}/{account_id}/media"
    payload = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "access_token": access_token
    }
    
    res = requests.post(url, data=payload)
    if res.status_code != 200:
        raise RuntimeError(f"Failed to create media container: {res.text}")
        
    container_id = res.json().get("id")
    print(f"[Instagram Graph API] Created container {container_id}. Polling for processing status...")
    
    # Step 2: Poll container status until it is ready
    status_url = f"{api_base_url}/{container_id}"
    params = {
        "fields": "status_code",
        "access_token": access_token
    }
    
    max_retries = 30
    for i in range(max_retries):
        time.sleep(10)
        status_res = requests.get(status_url, params=params)
        if status_res.status_code != 200:
            print(f"[Instagram Graph API] Warning: status check failed: {status_res.text}")
            continue
            
        status_code = status_res.json().get("status_code")
        print(f"[Instagram Graph API] Container status: {status_code}")
        
        if status_code == "FINISHED":
            break
        elif status_code == "ERROR":
            raise RuntimeError(f"Reel processing failed on Instagram's server: {status_res.text}")
    else:
        raise TimeoutError("Timeout waiting for Instagram Reel container processing.")
        
    # Step 3: Publish the Reel container
    print("[Instagram Graph API] Publishing container...")
    publish_url = f"{api_base_url}/{account_id}/media_publish"
    publish_payload = {
        "creation_id": container_id,
        "access_token": access_token
    }
    
    pub_res = requests.post(publish_url, data=publish_payload)
    if pub_res.status_code != 200:
        raise RuntimeError(f"Failed to publish media: {pub_res.text}")
        
    media_id = pub_res.json().get("id")
    print(f"[Instagram Graph API] Reel published successfully! Media ID: {media_id}")
    
    # Get permalink (best effort)
    try:
        media_url = f"{api_base_url}/{media_id}"
        media_params = {
            "fields": "permalink",
            "access_token": access_token
        }
        m_res = requests.get(media_url, params=media_params)
        if m_res.status_code == 200:
            return m_res.json().get("permalink")
    except Exception:
        pass
        
    return f"https://www.instagram.com/reel_id/{media_id}/"

def upload_video_to_instagram(video_path_or_url: str, caption: str, account_config: dict = None) -> str:
    """Wrapper function that automatically uploads a video to Instagram Reels.
    
    Uses INSTAGRAM_METHOD (defaulting to 'instagrapi' if username/password is present,
    or 'api' if official tokens are configured).
    """
    if account_config:
        method = account_config.get("method", "").strip().lower()
    else:
        method = os.getenv("INSTAGRAM_METHOD", "").strip().lower()
    
    # Auto-detect if method not specified
    if not method:
        if account_config:
            if account_config.get("password"):
                method = "instagrapi"
            elif account_config.get("access_token"):
                method = "api"
        else:
            if os.getenv("INSTAGRAM_USERNAME") and os.getenv("INSTAGRAM_PASSWORD"):
                method = "instagrapi"
            elif os.getenv("INSTAGRAM_ACCESS_TOKEN") and os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID"):
                method = "api"
            
    if not method:
        raise ValueError("No Instagram connection method detected. Please configure INSTAGRAM_METHOD or connect an account.")
            
    if method in ["instagrapi", "sessionid"]:
        # instagrapi requires a local file path
        local_path = video_path_or_url
        is_remote = video_path_or_url.startswith("http://") or video_path_or_url.startswith("https://")
        
        if is_remote:
            print(f"[Instagram] Downloading remote video to local temp file: {video_path_or_url}")
            local_path = "temp_instagram_reel.mp4"
            import urllib.request
            try:
                urllib.request.urlretrieve(video_path_or_url, local_path)
            except Exception as e:
                raise RuntimeError(f"Failed to download remote video for instagrapi: {e}")
                
        try:
            return upload_via_instagrapi(local_path, caption, account_config)
        finally:
            if is_remote and os.path.exists(local_path):
                try:
                    os.remove(local_path)
                except Exception:
                    pass
    elif method == "api":
        # Official API requires a public URL
        is_remote = video_path_or_url.startswith("http://") or video_path_or_url.startswith("https://")
        if not is_remote:
            # If it's a local file, we need a public URL prefix
            if account_config:
                public_prefix = account_config.get("public_url_prefix", "").strip()
            else:
                public_prefix = os.getenv("INSTAGRAM_PUBLIC_URL_PREFIX", "").strip()
                
            if not public_prefix:
                raise ValueError("Official Instagram Graph API requires a publicly accessible video URL. "
                                 "Please configure INSTAGRAM_PUBLIC_URL_PREFIX in your connection settings.")
                                 
            # Construct public URL assuming file is served from output/
            filename = os.path.basename(video_path_or_url)
            video_url = f"{public_prefix.rstrip('/')}/output/{filename}"
            print(f"[Instagram] Local file mapped to public URL: {video_url}")
        else:
            video_url = video_path_or_url
            
        return upload_via_graph_api(video_url, caption, account_config)
    else:
        raise ValueError(f"Unknown INSTAGRAM_METHOD: {method}. Must be 'instagrapi' or 'api'.")
