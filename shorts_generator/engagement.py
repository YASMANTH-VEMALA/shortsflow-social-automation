import os
import json
import time
import glob
import random
from openai import OpenAI
from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request

SETTINGS_FILE = "automation_settings.json"
REPLIES_LOG_FILE = "automation_replies_log.json"
SCOPES = [
    'https://www.googleapis.com/auth/youtube.upload',
    'https://www.googleapis.com/auth/youtube.readonly',
    'https://www.googleapis.com/auth/youtube.force-ssl'
]

def load_settings():
    try:
        from shorts_generator.supabase_sync import load_settings_from_supabase
        supabase_settings = load_settings_from_supabase()
        if supabase_settings:
            # Merge and write local cache
            local_settings = {}
            if os.path.exists(SETTINGS_FILE):
                try:
                    with open(SETTINGS_FILE, "r") as f:
                        local_settings = json.load(f)
                except Exception:
                    pass
            for k, v in supabase_settings.items():
                if k == "video_rules":
                    if "video_rules" not in local_settings:
                        local_settings["video_rules"] = {}
                    for vid, rule in v.items():
                        local_settings["video_rules"][vid] = rule
                else:
                    local_settings[k] = v
            with open(SETTINGS_FILE, "w") as f:
                json.dump(local_settings, f, indent=4)
            return local_settings
    except Exception as e:
        print(f"[Supabase Sync] Failed settings fetch load merge: {e}")

    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_settings(settings):
    with open(SETTINGS_FILE, "w") as f:
        json.dump(settings, f, indent=4)

def load_replies_log():
    if os.path.exists(REPLIES_LOG_FILE):
        try:
            with open(REPLIES_LOG_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return []

def save_replies_log(logs):
    # Cap log size at last 200 replies
    with open(REPLIES_LOG_FILE, "w") as f:
        json.dump(logs[-200:], f, indent=4)

def get_youtube_client(token_path):
    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(token_path, 'w') as token:
                token.write(creds.to_json())
    return build('youtube', 'v3', credentials=creds)

def generate_ai_reply(comment_text, channel_title, custom_instructions=None, inject_cta=False, platform="youtube"):
    provider = os.getenv("LLM_PROVIDER", "openai").lower()
    
    if platform == "instagram":
        prompt = (
            f"You are the Instagram creator '@{channel_title}'. A user left this comment on your Reel/post:\n"
            f"\"{comment_text}\"\n\n"
            f"Write a short, highly engaging, and friendly reply. Keep it under 2 sentences. "
        )
    else:
        prompt = (
            f"You are the YouTube creator '{channel_title}'. A viewer left this comment on your video:\n"
            f"\"{comment_text}\"\n\n"
            f"Write a short, engaging, and friendly reply. Keep it under 2 sentences. "
        )
        
    if custom_instructions:
        prompt += f"Follow these instructions: {custom_instructions}"
        
    if inject_cta:
        if platform == "instagram":
            prompt += " Conclude the reply with a natural, friendly invitation to follow the page (e.g. 'Drop a follow for more daily reels!' or 'Follow for daily tips!'). Keep it natural."
        else:
            prompt += " Conclude the reply with a natural, friendly invitation to subscribe to the channel (e.g. 'Drop a sub for daily tip videos!' or 'Subscribe for more!'). Keep it natural."
        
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
            print(f"Gemini reply gen failed: {e}")
            
    if os.getenv("OPENAI_API_KEY"):
        try:
            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
            completion = client.chat.completions.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                messages=[
                    {"role": "system", "content": f"You are a helpful {platform} creator replying to comments."},
                    {"role": "user", "content": prompt}
                ],
                max_tokens=80
            )
            return completion.choices[0].message.content.strip().replace('"', '')
        except Exception as e:
            print(f"OpenAI reply gen failed: {e}")
            
    return "Thanks for watching! Really appreciate the feedback!"

def automation_rule_matches(video_config, comment_text):
    if not video_config or video_config.get("mode") != "keyword":
        return False

    trigger_type = video_config.get("trigger_type", "keyword")
    keywords = video_config.get("keywords", [])
    first_rule = keywords[0] if keywords else {}
    trigger = (first_rule.get("trigger") or video_config.get("trigger") or "").strip().lower()

    if trigger_type == "any":
        return True
    return bool(trigger and trigger in (comment_text or "").lower())

def get_rule_automation_reply(video_config, comment_text):
    if not automation_rule_matches(video_config, comment_text):
        return None

    comment_reply = (video_config.get("comment_reply") or "").strip()
    keywords = video_config.get("keywords", [])
    first_rule = keywords[0] if keywords else {}
    return (first_rule.get("reply") or comment_reply).strip() or None

def build_rule_dm_text(video_config, author_username, account_username, fallback_reply=""):
    if not video_config or video_config.get("mode") != "keyword":
        return ""

    dm_text = (video_config.get("dm_reply") or "").strip()
    ask_follow = bool(video_config.get("ask_follow"))
    if not dm_text and not ask_follow:
        return ""

    if not dm_text:
        import re
        urls = re.findall(r'(https?://[^\s]+)', fallback_reply or "")
        if urls:
            dm_text = f"Hey @{author_username}! Here is the link you requested:\n" + "\n".join(urls)
        else:
            dm_text = f"Hey @{author_username}! Thanks for your comment!"

    if ask_follow:
        dm_text = f"{dm_text}\n\nIf you are not following @{account_username} yet, follow for more updates."
    return dm_text.strip()

def run_auto_reply_cycle():
    """Polls all active automated channels and replies to new comments using global or video-specific rules."""
    settings = load_settings()
    replies_log = load_replies_log()
    processed_comments = {log["comment_id"] for log in replies_log}
    
    # Scan for active token files
    token_files = glob.glob("token_*.json")
    if os.path.exists("token.json") and "token.json" not in token_files:
        token_files.append("token.json")
        
    video_rules = settings.get("video_rules", {})
        
    for path in token_files:
        try:
            youtube = get_youtube_client(path)
            ch_res = youtube.channels().list(part="snippet,contentDetails", mine=True).execute()
            if not ch_res.get("items"):
                continue
                
            channel_id = ch_res["items"][0]["id"]
            channel_title = ch_res["items"][0]["snippet"]["title"]
            
            chan_config = settings.get(channel_id, {"enabled": True, "instructions": ""})
            global_enabled = True
            
            # Fetch last 5 videos to check comments
            uploads_playlist_id = ch_res["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
            playlist_res = youtube.playlistItems().list(
                part="snippet",
                playlistId=uploads_playlist_id,
                maxResults=5
            ).execute()
            
            for item in playlist_res.get("items", []):
                video_id = item["snippet"]["resourceId"]["videoId"]
                video_title = item["snippet"]["title"]
                
                # Check video-specific rule overrides
                video_config = video_rules.get(video_id)
                
                # Always process comments unless explicitly disabled for this video
                should_process = True
                if video_config:
                    mode = video_config.get("mode", "default")
                    if mode == "disabled":
                        should_process = False
                    
                if not should_process:
                    continue
                
                try:
                    threads_res = youtube.commentThreads().list(
                        part="snippet",
                        videoId=video_id,
                        maxResults=5,
                        textFormat="plainText"
                    ).execute()
                    
                    for thread in threads_res.get("items", []):
                        top_comment = thread["snippet"]["topLevelComment"]
                        comment_id = top_comment["id"]
                        comment_text = top_comment["snippet"]["textDisplay"]
                        author_name = top_comment["snippet"]["authorDisplayName"]
                        
                        # Don't reply to ourselves or comments we already answered
                        if author_name == channel_title or comment_id in processed_comments:
                            continue
                            
                        reply_text = None
                        matched_rule_type = "global_ai"
                        
                        # Process based on video config mode
                        if video_config:
                            mode = video_config.get("mode", "default")
                            if mode == "keyword":
                                if automation_rule_matches(video_config, comment_text):
                                    reply_text = get_rule_automation_reply(video_config, comment_text)
                                    if not reply_text:
                                        reply_text = generate_ai_reply(comment_text, channel_title, chan_config.get("instructions"), inject_cta=chan_config.get("inject_cta", False))
                                    matched_rule_type = "video_keyword"
                            elif mode == "ai":
                                custom_instructions = video_config.get("ai_instructions")
                                reply_text = generate_ai_reply(comment_text, channel_title, custom_instructions, inject_cta=chan_config.get("inject_cta", False))
                                matched_rule_type = "video_ai"
                        
                        # Fallback to global AI instructions if no rule matched yet and channel is globally enabled
                        if not reply_text and global_enabled:
                            reply_text = generate_ai_reply(comment_text, channel_title, chan_config.get("instructions"), inject_cta=chan_config.get("inject_cta", False))
                            matched_rule_type = "global_ai"
                            
                        if not reply_text:
                            continue
                            
                        # Growth Hack: Append sub confirmation link if enabled
                        if chan_config.get("append_sub_link", False):
                            sub_link = f"https://www.youtube.com/channel/{channel_id}?sub_confirmation=1"
                            reply_text = f"{reply_text}\n\n👉 Click to Subscribe: {sub_link}"
                            
                        try:
                            # Post reply
                            youtube.comments().insert(
                                part="snippet",
                                body={
                                    "snippet": {
                                        "parentId": comment_id,
                                        "textOriginal": reply_text
                                    }
                                }
                            ).execute()
                            
                            # Log the reply
                            new_log = {
                                "channel_id": channel_id,
                                "channel_title": channel_title,
                                "video_id": video_id,
                                "video_title": video_title,
                                "comment_id": comment_id,
                                "comment_text": comment_text,
                                "commenter": author_name,
                                "reply_text": reply_text,
                                "rule_type": matched_rule_type,
                                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
                            }
                            replies_log.append(new_log)
                            processed_comments.add(comment_id)
                            save_replies_log(replies_log)
                            
                            try:
                                from shorts_generator.supabase_sync import write_log_to_supabase
                                write_log_to_supabase(
                                    channel_id=channel_id,
                                    video_id=video_id,
                                    video_title=video_title,
                                    comment_id=comment_id,
                                    commenter=author_name,
                                    comment_text=comment_text,
                                    reply_text=reply_text
                                )
                            except Exception as sb_err:
                                print(f"[Supabase Sync] Failed to write reply log: {sb_err}")
                            
                            print(f"Replied ({matched_rule_type}) to '{author_name}' on '{video_title}': {reply_text}")
                            
                        except Exception as reply_err:
                            print(f"Failed to reply to comment {comment_id}: {reply_err}")
                            
                except Exception as thread_err:
                    pass # comments might be disabled
                    
        except Exception as e:
            print(f"Skipping automation cycle for token file {path}: {e}")

    # Trigger Instagram comment automation cycle
    try:
        run_instagram_auto_reply_cycle()
    except Exception as ig_err:
        print(f"Error in Instagram auto-reply cycle: {ig_err}")

def run_instagram_auto_reply_cycle():
    """Polls all active automated Instagram accounts and replies to new comments using global or media-specific rules."""
    settings = load_settings()
    replies_log = load_replies_log()
    processed_comments = {str(log["comment_id"]) for log in replies_log}

    # Find all connected instagram account configs
    from shorts_generator.instagram_accounts import get_all_instagram_account_configs
    configs = get_all_instagram_account_configs()
    
    video_rules = settings.get("video_rules", {})
    
    for cfg in configs:
        account_id = cfg.get("id")
        username = cfg.get("username")
        
        # Always-on: auto-reply is enabled by default for all Instagram accounts
        acc_config = settings.get(account_id, {"enabled": True, "instructions": ""})
        global_enabled = True
        ig_reply_count = 0  # Rate limit counter for this account
        
        if cfg.get("method") == "api":
            try:
                import requests
                business_account_id = cfg.get("business_account_id")
                access_token = cfg.get("access_token")
                api_base_url = cfg.get("api_base_url", "https://graph.facebook.com/v19.0").rstrip("/")
                
                print(f"[Instagram Official] Checking comments for @{username}...")
                
                # Fetch recent media
                media_url = f"{api_base_url}/{business_account_id}/media"
                media_params = {
                    "fields": "id,caption",
                    "access_token": access_token,
                    "limit": 10
                }
                m_res = requests.get(media_url, params=media_params)
                if m_res.status_code != 200:
                    print(f"[Instagram Official] Failed to fetch media: {m_res.text}")
                    continue
                    
                medias = m_res.json().get("data", [])
                for m in medias:
                    if ig_reply_count >= 5:
                        print(f"[Instagram Official] Rate limit reached. Stopping Reel check early.")
                        break
                        
                    media_id = str(m.get("id"))
                    caption_text = m.get("caption") or "Instagram Reel"
                    
                    print(f"[Instagram Official] Scanning Reel {media_id} ('{caption_text[:30]}')...")
                    
                    # Check video-specific rules
                    video_config = video_rules.get(media_id)
                    should_process = True
                    if video_config:
                        mode = video_config.get("mode", "default")
                        if mode == "disabled":
                            should_process = False
                            
                    if not should_process:
                        print(f"[Instagram Official] Reel {media_id} is disabled for auto-reply. Skipping.")
                        continue
                        
                    # Fetch comments on the media
                    comments_url = f"{api_base_url}/{media_id}/comments"
                    comments_params = {
                        "fields": "id,text,username",
                        "access_token": access_token,
                        "limit": 10
                    }
                    c_res = requests.get(comments_url, params=comments_params)
                    if c_res.status_code != 200:
                        print(f"[Instagram Official] Failed to fetch comments for media {media_id}: {c_res.text}")
                        continue
                        
                    comments = c_res.json().get("data", [])
                    print(f"[Instagram Official] Found {len(comments)} comments on Reel {media_id}")
                    for c in comments:
                        comment_id = str(c.get("id"))
                        comment_text = c.get("text")
                        author_username = c.get("username")
                        
                        if not author_username:
                            continue
                            
                        # Don't reply to ourselves or comments we already answered
                        if author_username.lower() == username.lower():
                            print(f"[Instagram Official] Skipping comment {comment_id} from @{author_username} (self-comment)")
                            continue
                        if comment_id in processed_comments:
                            print(f"[Instagram Official] Skipping comment {comment_id} from @{author_username} (already replied)")
                            continue
                            
                        reply_text = None
                        matched_rule_type = "instagram_global_ai"
                        
                        # Process based on video config mode
                        if video_config:
                            mode = video_config.get("mode", "default")
                            if mode == "keyword":
                                if automation_rule_matches(video_config, comment_text):
                                    reply_text = get_rule_automation_reply(video_config, comment_text)
                                    if not reply_text:
                                        reply_text = generate_ai_reply(comment_text, username, acc_config.get("instructions"), inject_cta=acc_config.get("inject_cta", False), platform="instagram")
                                    matched_rule_type = "instagram_video_keyword"
                            elif mode == "ai":
                                custom_instructions = video_config.get("ai_instructions")
                                reply_text = generate_ai_reply(comment_text, username, custom_instructions, inject_cta=acc_config.get("inject_cta", False), platform="instagram")
                                matched_rule_type = "instagram_video_ai"
                                
                        # Fallback to global AI
                        if not reply_text and global_enabled:
                            reply_text = generate_ai_reply(comment_text, username, acc_config.get("instructions"), inject_cta=acc_config.get("inject_cta", False), platform="instagram")
                            matched_rule_type = "instagram_global_ai"
                            
                        if not reply_text:
                            continue
                            
                        try:
                            if ig_reply_count >= 5:
                                print(f"[IG Official Rate Limit] Reached 5 replies for @{username}, pausing until next cycle.")
                                break
                                
                            # Like the comment
                            try:
                                like_url = f"{api_base_url}/{comment_id}"
                                requests.post(like_url, data={"user_likes": "true", "access_token": access_token})
                                print(f"Auto-liked comment {comment_id} from @{author_username}")
                            except Exception as like_err:
                                print(f"Failed to like comment {comment_id}: {like_err}")
                                
                            # Delay
                            delay = random.uniform(2, 5)
                            print(f"[IG Official] Waiting {delay:.1f}s before replying...")
                            time.sleep(delay)
                            
                            # Post reply
                            reply_url = f"{api_base_url}/{comment_id}/replies"
                            r_res = requests.post(reply_url, data={"message": reply_text, "access_token": access_token})
                            if r_res.status_code != 200:
                                raise RuntimeError(f"Failed to post comment reply: {r_res.text}")

                            dm_text = build_rule_dm_text(video_config, author_username, username, reply_text)
                            if dm_text and matched_rule_type == "instagram_video_keyword":
                                try:
                                    private_reply_url = f"{api_base_url}/{comment_id}/private_replies"
                                    pr_res = requests.post(private_reply_url, data={"message": dm_text, "access_token": access_token})
                                    if pr_res.status_code != 200:
                                        print(f"[Instagram Official] Failed to send private reply to @{author_username}: {pr_res.text}")
                                    else:
                                        print(f"[Instagram Official] Sent private reply to @{author_username}.")
                                except Exception as dm_err:
                                    print(f"[Instagram Official] Failed to send private reply to @{author_username}: {dm_err}")
                                
                            ig_reply_count += 1
                            
                            # Log reply
                            new_log = {
                                "channel_id": account_id,
                                "channel_title": f"@{username} (Instagram)",
                                "video_id": media_id,
                                "video_title": caption_text,
                                "comment_id": comment_id,
                                "comment_text": comment_text,
                                "commenter": f"@{author_username}",
                                "reply_text": reply_text,
                                "rule_type": matched_rule_type,
                                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
                            }
                            replies_log.append(new_log)
                            processed_comments.add(comment_id)
                            save_replies_log(replies_log)
                            
                            print(f"Replied ({matched_rule_type}) to '@{author_username}' on Instagram: {reply_text}")
                            
                        except Exception as reply_err:
                            print(f"Failed to reply to Instagram comment {comment_id}: {reply_err}")
                            
            except Exception as e:
                print(f"Skipping Instagram official automation cycle for account {username}: {e}")
            continue

        try:
            from shorts_generator.instagram_uploader import get_instagram_client
            cl = get_instagram_client(cfg)
            
            # Use the actual logged-in handle (username might be the login email/phone number initially)
            try:
                username = cl.user_info_v1(cl.user_id).username
            except Exception:
                if cl.username:
                    username = cl.username
                
            print(f"[Instagram] Checking comments for @{username}...")
            
            # Fetch last 10 media/Reels to check comments
            user_id = cl.user_id
            try:
                medias = cl.user_clips(user_id, amount=10)
            except Exception:
                medias = cl.user_medias(user_id, amount=10)
            
            for m in medias:
                if ig_reply_count >= 5:
                    print(f"[Instagram] Rate limit reached. Stopping Reel check early.")
                    break
                # Fast checking: 1 second delay between Reel sweeps
                time.sleep(1)
                
                media_pk = m.pk  # Numeric PK for API calls
                media_id = str(m.pk)  # String version for rules/logging
                caption_text = m.caption_text or "Instagram Reel"
                
                print(f"[Instagram] Scanning Reel {media_id} ('{caption_text[:30]}')...")
                
                # Check video-specific rule overrides (which works for media_id too)
                video_config = video_rules.get(media_id)
                if not video_config:
                    # Also try the hyphenated/underscore format id (like 3911365619461868084_71560407976)
                    for rule_key in video_rules.keys():
                        if rule_key.startswith(media_id):
                            video_config = video_rules[rule_key]
                            break
                
                # Always process unless explicitly disabled
                should_process = True
                if video_config:
                    mode = video_config.get("mode", "default")
                    if mode == "disabled":
                        should_process = False
                    
                if not should_process:
                    print(f"[Instagram] Reel {media_id} is disabled for auto-reply. Skipping.")
                    continue
                
                try:
                    comments = cl.media_comments(media_pk, amount=10)
                    print(f"[Instagram] Found {len(comments)} comments on Reel {media_id}")
                    for c in comments:
                        comment_id = str(c.pk)
                        comment_text = c.text
                        author_username = c.user.username
                        
                        # Don't reply to ourselves or comments we already answered
                        if author_username.lower() == username.lower():
                            print(f"[Instagram] Skipping comment {comment_id} from @{author_username} (self-comment)")
                            continue
                        if comment_id in processed_comments:
                            print(f"[Instagram] Skipping comment {comment_id} from @{author_username} (already replied)")
                            continue
                            
                        reply_text = None
                        matched_rule_type = "instagram_global_ai"
                        
                        # Process based on video config mode
                        if video_config:
                            mode = video_config.get("mode", "default")
                            if mode == "keyword":
                                if automation_rule_matches(video_config, comment_text):
                                    reply_text = get_rule_automation_reply(video_config, comment_text)
                                    if not reply_text:
                                        reply_text = generate_ai_reply(comment_text, username, acc_config.get("instructions"), inject_cta=acc_config.get("inject_cta", False), platform="instagram")
                                    matched_rule_type = "instagram_video_keyword"
                            elif mode == "ai":
                                custom_instructions = video_config.get("ai_instructions")
                                reply_text = generate_ai_reply(comment_text, username, custom_instructions, inject_cta=acc_config.get("inject_cta", False), platform="instagram")
                                matched_rule_type = "instagram_video_ai"
                        
                        # Fallback to global AI instructions if no rule matched yet and account is globally enabled
                        if not reply_text and global_enabled:
                            reply_text = generate_ai_reply(comment_text, username, acc_config.get("instructions"), inject_cta=acc_config.get("inject_cta", False), platform="instagram")
                            matched_rule_type = "instagram_global_ai"
                            
                        if not reply_text:
                            continue
                            
                        try:
                            # Rate limit: max 5 comment replies per Instagram account per cycle
                            if ig_reply_count >= 5:
                                print(f"[IG Rate Limit] Reached 5 replies for @{username}, pausing until next cycle.")
                                break
                            
                            # Auto-like the comment to trigger a notification and increase follower conversion
                            try:
                                cl.comment_like(comment_id)
                                print(f"Auto-liked comment {comment_id} from @{author_username}")
                            except Exception as like_err:
                                print(f"Failed to like comment {comment_id}: {like_err}")
                            
                            # Fast delay before replying (2-5 seconds)
                            delay = random.uniform(2, 5)
                            print(f"[IG] Waiting {delay:.1f}s before replying (fast mode)...")
                            time.sleep(delay)
                            
                            # Post reply on Instagram
                            cl.media_comment(media_pk, reply_text, replied_to_comment_id=comment_id)
                            ig_reply_count += 1
                            
                            dm_text = build_rule_dm_text(video_config, author_username, username, reply_text)
                            if dm_text and matched_rule_type == "instagram_video_keyword":
                                try:
                                    cl.direct_send(dm_text, user_ids=[int(c.user.pk)])
                                    print(f"Sent automation DM to @{author_username}.")
                                except Exception as dm_err:
                                    print(f"Failed to send automation DM to @{author_username}: {dm_err}")
                            
                            # Log the reply
                            new_log = {
                                "channel_id": account_id, # Instagram Account ID (username or business account ID)
                                "channel_title": f"@{username} (Instagram)",
                                "video_id": media_id,
                                "video_title": caption_text,
                                "comment_id": comment_id,
                                "comment_text": comment_text,
                                "commenter": f"@{author_username}",
                                "reply_text": reply_text,
                                "rule_type": matched_rule_type,
                                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
                            }
                            replies_log.append(new_log)
                            processed_comments.add(comment_id)
                            save_replies_log(replies_log)
                            
                            print(f"Replied ({matched_rule_type}) to '@{author_username}' on Instagram: {reply_text}")
                            
                        except Exception as reply_err:
                            print(f"Failed to reply to Instagram comment {comment_id}: {reply_err}")
                            
                except Exception as media_comments_err:
                    print(f"Failed to fetch comments for media {media_id}: {media_comments_err}")
                    
        except Exception as e:
            print(f"Skipping Instagram automation cycle for account {username}: {e}")
