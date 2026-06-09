import os
import json
import requests
from dotenv import load_dotenv

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

def is_supabase_configured():
    return bool(SUPABASE_URL and SUPABASE_ANON_KEY and SUPABASE_SERVICE_ROLE_KEY)

def get_headers(use_service_role=False, prefer=None):
    key = SUPABASE_SERVICE_ROLE_KEY if use_service_role else SUPABASE_ANON_KEY
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json"
    }
    if prefer:
        headers["Prefer"] = prefer
    return headers

# ----------------- Settings Sync -----------------

def load_settings_from_supabase():
    """Loads all settings from Supabase, returning a unified dictionary matching local settings format."""
    if not is_supabase_configured():
        return {}
    
    settings = {}
    try:
        # Load channel settings
        ch_url = f"{SUPABASE_URL}/rest/v1/channel_settings"
        res = requests.get(ch_url, headers=get_headers())
        if res.status_code == 200:
            for row in res.json():
                settings[row["channel_id"]] = {
                    "enabled": row["enabled"],
                    "instructions": row["instructions"],
                    "append_sub_link": row["append_sub_link"],
                    "inject_cta": row["inject_cta"]
                }
        
        # Load video rules
        vr_url = f"{SUPABASE_URL}/rest/v1/video_rules"
        res = requests.get(vr_url, headers=get_headers())
        if res.status_code == 200:
            settings["video_rules"] = {}
            for row in res.json():
                settings["video_rules"][row["video_id"]] = {
                    "mode": row["mode"],
                    "ai_instructions": row["ai_instructions"],
                    "keywords": row["keywords"]
                }
    except Exception as e:
        print(f"[Supabase Sync] Error loading settings: {e}")
    return settings

def save_channel_settings_to_supabase(channel_id, enabled, instructions, append_sub_link, inject_cta):
    """Upserts channel settings to Supabase."""
    if not is_supabase_configured():
        return False
    
    try:
        url = f"{SUPABASE_URL}/rest/v1/channel_settings"
        payload = {
            "channel_id": channel_id,
            "enabled": enabled,
            "instructions": instructions,
            "append_sub_link": append_sub_link,
            "inject_cta": inject_cta
        }
        res = requests.post(
            url,
            headers=get_headers(use_service_role=True, prefer="resolution=merge-duplicates"),
            json=payload
        )
        return res.status_code in [200, 201]
    except Exception as e:
        print(f"[Supabase Sync] Error saving channel settings: {e}")
        return False

def save_video_rule_to_supabase(video_id, mode, ai_instructions, keywords):
    """Upserts video keyword rules to Supabase."""
    if not is_supabase_configured():
        return False
    
    try:
        url = f"{SUPABASE_URL}/rest/v1/video_rules"
        payload = {
            "video_id": video_id,
            "mode": mode,
            "ai_instructions": ai_instructions,
            "keywords": keywords
        }
        res = requests.post(
            url,
            headers=get_headers(use_service_role=True, prefer="resolution=merge-duplicates"),
            json=payload
        )
        return res.status_code in [200, 201]
    except Exception as e:
        print(f"[Supabase Sync] Error saving video rule: {e}")
        return False

# ----------------- Logs Sync -----------------

def write_log_to_supabase(channel_id, video_id, video_title, comment_id, commenter, comment_text, reply_text):
    """Inserts a new auto-reply log entry to Supabase."""
    if not is_supabase_configured():
        return False
    
    try:
        url = f"{SUPABASE_URL}/rest/v1/automation_logs"
        payload = {
            "channel_id": channel_id,
            "video_id": video_id,
            "video_title": video_title,
            "comment_id": comment_id,
            "commenter": commenter,
            "comment_text": comment_text,
            "reply_text": reply_text
        }
        res = requests.post(url, headers=get_headers(use_service_role=True), json=payload)
        return res.status_code in [200, 201]
    except Exception as e:
        print(f"[Supabase Sync] Error writing log: {e}")
        return False

def fetch_logs_from_supabase():
    """Fetches replies logs from Supabase."""
    if not is_supabase_configured():
        return []
    
    try:
        url = f"{SUPABASE_URL}/rest/v1/automation_logs?order=created_at.asc"
        res = requests.get(url, headers=get_headers())
        if res.status_code == 200:
            return res.json()
    except Exception as e:
        print(f"[Supabase Sync] Error fetching logs: {e}")
    return []

# ----------------- Tokens Sync -----------------

def push_token_to_supabase(token_file):
    """Pushes a local token JSON file's credentials payload into Supabase."""
    if not is_supabase_configured() or not os.path.exists(token_file):
        return False
    
    try:
        with open(token_file, "r") as f:
            token_data = json.load(f)
            
        # Extrapolate channel ID from filename if possible
        channel_id = None
        if token_file.startswith("token_") and token_file.endswith(".json"):
            channel_id = token_file.replace("token_", "").replace(".json", "")
            
        url = f"{SUPABASE_URL}/rest/v1/channel_tokens"
        payload = {
            "token_file": token_file,
            "channel_id": channel_id,
            "token_data": token_data
        }
        res = requests.post(
            url,
            headers=get_headers(use_service_role=True, prefer="resolution=merge-duplicates"),
            json=payload
        )
        return res.status_code in [200, 201]
    except Exception as e:
        print(f"[Supabase Sync] Error syncing token {token_file}: {e}")
        return False

def pull_tokens_from_supabase():
    """Pulls all token data saved in Supabase and writes/updates local token JSON files."""
    if not is_supabase_configured():
        return False
    
    try:
        url = f"{SUPABASE_URL}/rest/v1/channel_tokens"
        res = requests.get(url, headers=get_headers())
        if res.status_code == 200:
            for row in res.json():
                token_file = row["token_file"]
                token_data = row["token_data"]
                # Write to disk securely
                with open(token_file, "w") as f:
                    json.dump(token_data, f, indent=4)
                print(f"[Supabase Sync] Pulled and saved token file: {token_file}")
            return True
    except Exception as e:
        print(f"[Supabase Sync] Error pulling tokens: {e}")
    return False

def delete_token_from_supabase(token_file):
    """Deletes a token JSON row from Supabase to permanently remove a channel."""
    if not is_supabase_configured():
        return False
    try:
        url = f"{SUPABASE_URL}/rest/v1/channel_tokens?token_file=eq.{token_file}"
        res = requests.delete(url, headers=get_headers(use_service_role=True))
        return res.status_code in [200, 204]
    except Exception as e:
        print(f"[Supabase Sync] Error deleting token {token_file}: {e}")
        return False
