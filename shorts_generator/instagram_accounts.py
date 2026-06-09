import os
import glob
import json
import requests
from instagrapi import Client
from typing import List, Dict, Any

def sanitize_username(username: str) -> str:
    return "".join(c for c in username if c.isalnum() or c in ("_", ".")).strip()

def get_account_file_path(user_id: str, identifier: str) -> str:
    """Returns the file path for a connected Instagram account's credentials."""
    from shorts_generator.uploader import sanitize_user_id
    clean_user = sanitize_user_id(user_id)
    clean_id = sanitize_username(identifier)
    return f"instagram_account_{clean_user}_{clean_id}.json"

def find_account_file_path(user_id: str, identifier: str) -> str:
    """Find a saved Instagram account file for this user, with a legacy/global fallback."""
    file_path = get_account_file_path(user_id, identifier)
    if os.path.exists(file_path):
        return file_path

    clean_id = sanitize_username(identifier)
    matches = glob.glob(f"instagram_account_*_{clean_id}.json")
    if matches:
        return matches[0]

    return file_path

def safe_account_summary(data: Dict[str, Any], path: str = "") -> Dict[str, Any]:
    """Return account metadata without passwords, cookies, access tokens, or session dumps."""
    method = data.get("method", "instagrapi")
    username = data.get("username", "Unknown")
    acc_id = data.get("business_account_id", "") if method == "api" else username
    return {
        "id": acc_id,
        "username": username,
        "method": method,
        "profile_picture_url": data.get("profile_picture_url", ""),
        "needs_public_url": method == "api" and not data.get("public_url_prefix", "").strip(),
        "has_totp_secret": bool(data.get("totp_secret", "").strip()),
    }

def connect_instagram_account(
    user_id: str,
    method: str,
    username: str = "",
    password: str = "",
    business_account_id: str = "",
    access_token: str = "",
    public_url_prefix: str = "",
    verification_code: str = ""
) -> Dict[str, Any]:
    """Authenticates and connects a new Instagram account. Saves details to a local JSON file."""
    method = method.strip().lower()
    
    if method == "instagrapi":
        username = username.strip()
        password = password.strip()
        verification_code = verification_code.strip()
        if not username or not password:
            raise ValueError("Username and password are required for instagrapi connection.")
            
        print(f"[Instagram Manager] Verifying credentials for {username} via instagrapi...")
        cl = Client()
        
        code_to_use = None
        if verification_code:
            if verification_code.isdigit() and len(verification_code) == 6:
                code_to_use = verification_code
            else:
                try:
                    import pyotp
                    # Remove spaces if any (common in some 2FA keys)
                    clean_secret = verification_code.replace(" ", "")
                    totp = pyotp.TOTP(clean_secret)
                    code_to_use = totp.now()
                except Exception as e:
                    print(f"[Instagram Manager] Failed to parse 2FA secret: {e}")
                    
        if code_to_use:
            print(f"[Instagram Manager] Logging in using 2FA verification code: {code_to_use}")
            cl.login(username, password, verification_code=code_to_use)
        else:
            cl.login(username, password)
        settings = cl.get_settings()
        
        # Save credentials and session settings
        # Determine if we got a TOTP secret (not a 6-digit code) to save for future auto-login
        totp_secret = ""
        if verification_code and not (verification_code.isdigit() and len(verification_code) == 6):
            totp_secret = verification_code.replace(" ", "")
        
        data = {
            "method": "instagrapi",
            "username": username,
            "password": password,
            "totp_secret": totp_secret,
            "settings": settings
        }
        
        file_path = get_account_file_path(user_id, username)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            
        print(f"[Instagram Manager] Account {username} connected and settings cached at {file_path}")
        return {"username": username, "method": "instagrapi", "id": username}
        
    elif method == "sessionid":
        sessionid = password.strip()
        if not sessionid:
            raise ValueError("Session ID is required.")
            
        print(f"[Instagram Manager] Verifying Session ID via instagrapi...")
        cl = Client()
        cl.login_by_sessionid(sessionid)
        username = cl.username
        if not username:
            raise ValueError("Failed to retrieve username from Session ID. Make sure it is valid.")
            
        settings = cl.get_settings()
        
        data = {
            "method": "sessionid",
            "username": username,
            "password": sessionid,
            "settings": settings
        }
        
        file_path = get_account_file_path(user_id, username)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            
        print(f"[Instagram Manager] Account {username} connected via Session ID and settings cached at {file_path}")
        return {"username": username, "method": "sessionid", "id": username}
        
    elif method == "api":
        business_account_id = business_account_id.strip()
        access_token = access_token.strip()
        public_url_prefix = public_url_prefix.strip()
        
        if not business_account_id or not access_token:
            raise ValueError("Business Account ID and Access Token are required for official API connection.")
            
        # Try to verify by fetching page name
        print(f"[Instagram Manager] Verifying access token for Business ID {business_account_id}...")
        url = f"https://graph.facebook.com/v19.0/{business_account_id}"
        params = {
            "fields": "username,name",
            "access_token": access_token
        }
        res = requests.get(url, params=params)
        if res.status_code != 200:
            raise RuntimeError(f"Official API verification failed: {res.text}")
            
        res_data = res.json()
        display_name = res_data.get("username") or res_data.get("name") or f"API_{business_account_id}"
        
        data = {
            "method": "api",
            "username": display_name,
            "business_account_id": business_account_id,
            "access_token": access_token,
            "public_url_prefix": public_url_prefix
        }
        
        file_path = get_account_file_path(user_id, business_account_id)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            
        print(f"[Instagram Manager] Account {display_name} connected and details saved at {file_path}")
        return {"username": display_name, "method": "api", "id": business_account_id}
        
    else:
        raise ValueError("Unknown connection method. Use 'instagrapi' or 'api'.")

def list_instagram_accounts(user_id: str) -> List[Dict[str, Any]]:
    """Scans and retrieves a list of all connected Instagram accounts for a specific user."""
    from shorts_generator.uploader import sanitize_user_id
    clean_user = sanitize_user_id(user_id)
    
    pattern = f"instagram_account_{clean_user}_*.json"
    files = glob.glob(pattern)
    if clean_user == "default" and not files:
        files = glob.glob("instagram_account_*.json")
    accounts = []
    
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            
            accounts.append(safe_account_summary(data, path))
        except Exception as e:
            print(f"[Instagram Manager] Error reading file {path}: {e}")
            
    return accounts

def verify_instagram_account(user_id: str, identifier: str) -> Dict[str, Any]:
    """Check whether a saved Instagram connection can still authenticate."""
    file_path = find_account_file_path(user_id, identifier)
    if not os.path.exists(file_path):
        raise FileNotFoundError("Instagram account config was not found.")

    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    method = data.get("method", "instagrapi")
    if method == "api":
        account_id = data.get("business_account_id", "").strip()
        access_token = data.get("access_token", "").strip()
        api_base_url = data.get("api_base_url", "https://graph.facebook.com/v19.0").rstrip("/")
        if not account_id or not access_token:
            raise ValueError("Official Instagram account is missing its account ID or access token.")

        res = requests.get(
            f"{api_base_url}/{account_id}",
            params={"fields": "username,name,profile_picture_url", "access_token": access_token},
            timeout=20,
        )
        if res.status_code != 200:
            raise RuntimeError(f"Official Instagram token check failed: {res.text}")
        info = res.json()
        return {
            "status": "ok",
            "method": "api",
            "username": info.get("username") or data.get("username"),
            "message": "Official Instagram connection is valid.",
        }

    from shorts_generator.instagram_uploader import get_instagram_client
    config = {"file_path": file_path, **data}
    client = get_instagram_client(config)
    username = getattr(client, "username", None) or data.get("username")
    return {
        "status": "ok",
        "method": method,
        "username": username,
        "message": "Instagram direct-login session is valid.",
    }

def disconnect_instagram_account(user_id: str, identifier: str) -> bool:
    """Disconnects and deletes credentials file for a connected Instagram account."""
    file_path = find_account_file_path(user_id, identifier)
    if os.path.exists(file_path):
        try:
            os.remove(file_path)
            # Also try to clean up any cached instagrapi session dump file if it exists separately
            # but usually they are inline in the file.
            print(f"[Instagram Manager] Account {identifier} disconnected.")
            return True
        except Exception as e:
            print(f"[Instagram Manager] Failed to disconnect {identifier}: {e}")
            return False
    return False

def get_all_instagram_account_configs() -> List[Dict[str, Any]]:
    """Scan and return config dicts for all connected Instagram accounts across all users."""
    pattern = "instagram_account_*.json"
    files = glob.glob(pattern)
    accounts = []
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            method = data.get("method", "instagrapi")
            username = data.get("username", "Unknown")
            if method == "api":
                acc_id = data.get("business_account_id", "")
            else:
                acc_id = data.get("username", "")
            
            basename = os.path.basename(path).replace(".json", "")
            parts = basename.split("_")
            user_id = "default"
            if len(parts) >= 3:
                user_id = parts[2]
                
            accounts.append({
                "id": acc_id,
                "username": username,
                "method": method,
                "user_id": user_id,
                "file_path": path,
                **data
            })
        except Exception as e:
            print(f"[Instagram Manager] Error reading config file {path}: {e}")
    return accounts

def get_account_config(identifier: str) -> Dict[str, Any]:
    """Finds the configuration dictionary for a given Instagram account ID (username or business ID)."""
    pattern = "instagram_account_*.json"
    files = glob.glob(pattern)
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            method = data.get("method", "instagrapi")
            acc_id = data.get("business_account_id", "") if method == "api" else data.get("username", "")
            if acc_id == identifier:
                basename = os.path.basename(path).replace(".json", "")
                parts = basename.split("_")
                user_id = "default"
                if len(parts) >= 3:
                    user_id = parts[2]
                return {
                    "id": acc_id,
                    "username": data.get("username"),
                    "method": method,
                    "user_id": user_id,
                    "file_path": path,
                    **data
                }
        except Exception:
            pass
    return None

def handle_instagram_oauth_callback(code: str, redirect_uri: str, user_id: str) -> List[Dict[str, Any]]:
    """Exchange Instagram Login OAuth code and save the connected professional account."""
    app_id = os.getenv("INSTAGRAM_APP_ID", "").strip()
    app_secret = os.getenv("INSTAGRAM_APP_SECRET", "").strip()
    
    if not app_secret:
        raise ValueError("INSTAGRAM_APP_SECRET is not configured in .env")
        
    # 1. Exchange code for short-lived token
    token_url = "https://api.instagram.com/oauth/access_token"
    payload = {
        "client_id": app_id,
        "client_secret": app_secret,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code": code
    }
    
    print("[Instagram OAuth] Exchanging Instagram Login code for access token...")
    res = requests.post(token_url, data=payload)
    if res.status_code != 200:
        raise RuntimeError(f"Failed to exchange code: {res.text}")
    
    token_data = res.json()
    short_token = token_data.get("access_token")
    ig_user_id = str(token_data.get("user_id") or "")
    if not short_token:
        raise RuntimeError("No access token returned from Instagram.")
        
    # 2. Exchange short-lived token for long-lived token
    print("[Instagram OAuth] Exchanging for long-lived Instagram token...")
    exchange_url = "https://graph.instagram.com/access_token"
    exchange_params = {
        "grant_type": "ig_exchange_token",
        "client_secret": app_secret,
        "access_token": short_token
    }
    res = requests.get(exchange_url, params=exchange_params)
    if res.status_code != 200:
        raise RuntimeError(f"Failed to exchange for long-lived token: {res.text}")
        
    long_lived_token = res.json().get("access_token") or short_token
    if not long_lived_token:
        raise RuntimeError("No long-lived token returned.")

    print("[Instagram OAuth] Fetching connected Instagram account details...")
    profile_url = "https://graph.instagram.com/v19.0/me"
    profile_params = {
        "fields": "user_id,username,name,profile_picture_url",
        "access_token": long_lived_token,
    }
    res = requests.get(profile_url, params=profile_params)
    if res.status_code != 200:
        profile_params["fields"] = "id,username"
        res = requests.get(profile_url, params=profile_params)
    if res.status_code != 200:
        raise RuntimeError(f"Failed to retrieve Instagram account details: {res.text}")

    ig_data = res.json()
    ig_id = str(ig_data.get("user_id") or ig_data.get("id") or ig_user_id)
    username = ig_data.get("username") or ig_data.get("name") or f"IG_{ig_id}"
    profile_picture_url = ig_data.get("profile_picture_url", "")
    if not ig_id:
        raise RuntimeError("Instagram did not return an account ID.")
    
    public_url_prefix = os.getenv("INSTAGRAM_PUBLIC_URL_PREFIX", "").strip()
    account_data = {
        "method": "api",
        "api_base_url": "https://graph.instagram.com/v19.0",
        "username": username,
        "business_account_id": ig_id,
        "access_token": long_lived_token,
        "public_url_prefix": public_url_prefix,
        "profile_picture_url": profile_picture_url
    }

    file_path = get_account_file_path(user_id, ig_id)
    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(account_data, f, indent=4)

    print(f"[Instagram OAuth] Connected Instagram Account @{username} (ID: {ig_id}) for user {user_id}")
    return [{
        "username": username,
        "id": ig_id,
        "method": "api",
        "profile_picture_url": profile_picture_url
    }]
