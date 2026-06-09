"""Instagram DM Auto-Reply Engine.

Polls connected Instagram accounts for new unread DMs and replies
using AI (Gemini/GPT) based on user-defined personality instructions.
Users can exclude specific friends so the AI won't interfere with
personal conversations.

IMPORTANT: Includes human-like delays and rate limiting to avoid
Instagram's anti-bot detection and account suspension.
"""
import os
import json
import time
import random
from typing import List, Dict, Optional

DM_SETTINGS_FILE = "dm_settings.json"
DM_LOG_FILE = "dm_replies_log.json"

# ─── Rate Limiting Constants ───
# Max DM replies per account per cycle
MAX_DM_REPLIES_PER_CYCLE = 3
# Delay between each DM reply (seconds) — randomized for human-like behavior
MIN_REPLY_DELAY = 15
MAX_REPLY_DELAY = 45
# Delay between processing each account
ACCOUNT_SWITCH_DELAY = 10


def load_dm_settings() -> Dict:
    if os.path.exists(DM_SETTINGS_FILE):
        try:
            with open(DM_SETTINGS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"enabled": False, "instructions": "", "excluded_users": []}


def load_dm_log() -> List[Dict]:
    if os.path.exists(DM_LOG_FILE):
        try:
            with open(DM_LOG_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_dm_log(logs: List[Dict]):
    with open(DM_LOG_FILE, "w") as f:
        json.dump(logs[-200:], f, indent=4)


def generate_dm_reply(dm_text: str, from_user: str, account_username: str, instructions: str = "") -> str:
    """Generate an AI reply to an Instagram DM."""
    prompt = (
        f"You are the Instagram creator '@{account_username}'. "
        f"A follower '@{from_user}' sent you this DM:\n"
        f"\"{dm_text}\"\n\n"
        f"Write a short, friendly, and helpful reply. Keep it natural and conversational (1-3 sentences max). "
    )
    if instructions:
        prompt += f"Follow these personality guidelines: {instructions}"

    # Try Gemini first
    provider = os.getenv("LLM_PROVIDER", "openai").lower()
    
    if provider == "gemini" and os.getenv("GEMINI_API_KEY"):
        try:
            from google import genai
            client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
            response = client.models.generate_content(
                model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
                contents=prompt,
            )
            if response.text:
                return response.text.strip().replace('"', '')
        except Exception as e:
            print(f"[DM AI] Gemini failed: {e}")

    # Fallback to OpenAI
    if os.getenv("OPENAI_API_KEY"):
        try:
            from openai import OpenAI
            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
            completion = client.chat.completions.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                messages=[
                    {"role": "system", "content": "You are a helpful Instagram creator replying to DMs. Be friendly and concise."},
                    {"role": "user", "content": prompt}
                ],
                max_tokens=120
            )
            return completion.choices[0].message.content.strip().replace('"', '')
        except Exception as e:
            print(f"[DM AI] OpenAI failed: {e}")

    return "Hey, thanks for reaching out! 🙏 I'll get back to you soon!"


def run_dm_auto_reply_cycle() -> str:
    """Polls all connected Instagram accounts for new DMs and replies using AI.
    
    Rate-limited to MAX_DM_REPLIES_PER_CYCLE per account with human-like delays
    between each reply to avoid Instagram's anti-bot detection.
    """
    settings = load_dm_settings()
    
    if not settings.get("enabled", False):
        return "DM auto-reply is disabled."
    
    excluded_users = [u.lower().strip() for u in settings.get("excluded_users", [])]
    instructions = settings.get("instructions", "")
    
    logs = load_dm_log()
    # Track which threads we've already replied to by thread_id
    processed_thread_ids = {log.get("thread_id") for log in logs if log.get("thread_id")}
    
    from shorts_generator.instagram_accounts import get_all_instagram_account_configs
    from shorts_generator.instagram_uploader import get_instagram_client
    
    configs = get_all_instagram_account_configs()
    total_replies = 0
    
    for cfg in configs:
        username = cfg.get("username", "unknown")
        method = cfg.get("method", "instagrapi")
        
        # Only instagrapi and sessionid methods support DMs
        if method not in ("instagrapi", "sessionid"):
            continue
        
        account_replies = 0  # Track replies per account
            
        try:
            cl = get_instagram_client(cfg)
            
            # Fetch pending/unread DM threads (limit to 5 to reduce API calls)
            try:
                threads = cl.direct_threads(amount=5, selected_filter="unread")
            except Exception:
                # Fallback: get recent threads
                try:
                    threads = cl.direct_threads(amount=5)
                except Exception as e:
                    print(f"[DM] Failed to fetch threads for @{username}: {e}")
                    continue
            
            for thread in threads:
                # Rate limit: stop after MAX_DM_REPLIES_PER_CYCLE per account
                if account_replies >= MAX_DM_REPLIES_PER_CYCLE:
                    print(f"[DM] Rate limit reached for @{username} ({MAX_DM_REPLIES_PER_CYCLE} replies). Pausing until next cycle.")
                    break
                
                thread_id = str(thread.id)
                
                # Skip if already processed
                if thread_id in processed_thread_ids:
                    continue
                
                # Get the other user in the conversation
                other_users = [u for u in thread.users if u.username != username]
                if not other_users:
                    continue
                    
                from_user = other_users[0].username
                
                # Skip excluded users (friends)
                if from_user.lower() in excluded_users:
                    print(f"[DM] Skipping @{from_user} (excluded/friend)")
                    continue
                
                # Get the latest message in the thread
                try:
                    messages = cl.direct_messages(thread_id, amount=1)
                except Exception:
                    continue
                    
                if not messages:
                    continue
                    
                last_msg = messages[0]
                
                # Only reply if the last message is from the other user (not from us)
                if last_msg.user_id == cl.user_id:
                    continue
                
                dm_text = last_msg.text or ""
                if not dm_text.strip():
                    # Skip non-text messages (photos, reels, etc.)
                    continue
                
                # ── Human-like delay before replying ──
                delay = random.uniform(MIN_REPLY_DELAY, MAX_REPLY_DELAY)
                print(f"[DM] Waiting {delay:.0f}s before replying to @{from_user} (human-like delay)...")
                time.sleep(delay)
                
                # Generate AI reply
                reply_text = generate_dm_reply(dm_text, from_user, username, instructions)
                
                try:
                    cl.direct_send(reply_text, thread_ids=[int(thread_id)])
                    
                    log_entry = {
                        "thread_id": thread_id,
                        "account": username,
                        "from_user": from_user,
                        "dm_text": dm_text,
                        "reply_text": reply_text,
                        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
                    }
                    logs.append(log_entry)
                    processed_thread_ids.add(thread_id)
                    save_dm_log(logs)
                    
                    account_replies += 1
                    total_replies += 1
                    print(f"[DM] Replied to @{from_user} on @{username}: {reply_text[:50]}...")
                    
                except Exception as send_err:
                    print(f"[DM] Failed to send reply to @{from_user}: {send_err}")
                    
        except Exception as e:
            print(f"[DM] Error processing account @{username}: {e}")
        
        # Delay between accounts to avoid rapid switching
        if len(configs) > 1:
            time.sleep(ACCOUNT_SWITCH_DELAY)
    
    return f"Replied to {total_replies} new DM(s)."
