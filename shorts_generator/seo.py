import os
import json
from openai import OpenAI

def get_llm_provider():
    provider = os.getenv("LLM_PROVIDER", "openai").lower()
    return provider

def analyze_keyword(keyword: str):
    """Uses LLM to estimate search volume, competition, and suggest related keywords."""
    prompt = (
        f"Analyze the YouTube search niche for the keyword: '{keyword}'.\n"
        f"Estimate the following metrics on a scale of 0 to 100:\n"
        f"1. Search Volume (how popular/highly searched it is)\n"
        f"2. Competition (how many other channels are targeting it)\n\n"
        f"Also list 6 highly related tags/keywords.\n"
        f"Provide the response ONLY as a raw valid JSON object with keys: "
        f"'search_volume' (int), 'competition' (int), and 'related' (list of strings). "
        f"Do not include markdown or formatting blocks."
    )
    
    provider = get_llm_provider()
    
    if provider == "gemini" and os.getenv("GEMINI_API_KEY"):
        try:
            from google import genai
            client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
            response = client.models.generate_content(
                model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
                contents=prompt,
            )
            if response.text:
                clean_text = response.text.strip().replace("```json", "").replace("```", "").strip()
                return json.loads(clean_text)
        except Exception as e:
            print(f"Gemini SEO analysis failed: {e}")

    if os.getenv("OPENAI_API_KEY"):
        try:
            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
            completion = client.chat.completions.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                messages=[
                    {"role": "system", "content": "You are a YouTube SEO research tool. Return JSON only."},
                    {"role": "user", "content": prompt}
                ],
                max_tokens=250,
                response_format={"type": "json_object"}
            )
            return json.loads(completion.choices[0].message.content.strip())
        except Exception as e:
            print(f"OpenAI SEO analysis failed: {e}")
            
    # Mock fallback to prevent crashes if API keys are missing
    import random
    return {
        "search_volume": random.randint(40, 95),
        "competition": random.randint(25, 80),
        "related": [f"{keyword} tutorial", f"{keyword} shorts", f"how to {keyword}", f"best {keyword}", f"{keyword} hacks", f"{keyword} secrets"]
    }

def generate_seo_metadata(topic: str, instructions: str = ""):
    """Generates viral titles, optimized description, and keyword tags for a video topic."""
    prompt = (
        f"Generate optimized YouTube SEO metadata for a short video about: '{topic}'.\n"
        f"Additional Guidelines: {instructions}\n\n"
        f"Provide the response ONLY as a JSON object containing:\n"
        f"1. 'titles': list of 5 catchy, high-CTR titles designed for Shorts (short, punchy, emojis allowed).\n"
        f"2. 'description': an SEO-optimized description with hashtags.\n"
        f"3. 'tags': a list of 10 relevant search tags.\n"
        f"Provide raw JSON only. Do not include markdown blocks."
    )
    
    provider = get_llm_provider()
    
    if provider == "gemini" and os.getenv("GEMINI_API_KEY"):
        try:
            from google import genai
            client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
            response = client.models.generate_content(
                model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
                contents=prompt,
            )
            if response.text:
                clean_text = response.text.strip().replace("```json", "").replace("```", "").strip()
                return json.loads(clean_text)
        except Exception as e:
            print(f"Gemini SEO generation failed: {e}")

    if os.getenv("OPENAI_API_KEY"):
        try:
            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
            completion = client.chat.completions.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                messages=[
                    {"role": "system", "content": "You are a YouTube metadata strategist. Return JSON only."},
                    {"role": "user", "content": prompt}
                ],
                max_tokens=600,
                response_format={"type": "json_object"}
            )
            return json.loads(completion.choices[0].message.content.strip())
        except Exception as e:
            print(f"OpenAI SEO generation failed: {e}")

    # Mock fallback
    return {
        "titles": [
            f"Why You Need {topic} Right NOW! 🔥",
            f"The Ultimate {topic} Hack 😱",
            f"Stop Doing This to {topic}!",
            f"5 Secrets of {topic} Revealed 🤫",
            f"How I Mastered {topic} in 24 Hours!"
        ],
        "description": f"Master the art of {topic} in this quick YouTube Short! We cover the best tips, workflows, and strategies to level up.\n\n#shorts #{topic.replace(' ', '')} #creator",
        "tags": [topic, f"{topic} tutorial", f"{topic} hack", "shorts", "youtube shorts", "trending"]
    }

def generate_optimization_feed(videos: list):
    """Generates a structured list of optimization recommendations (tags, descriptions, titles) for the videos."""
    feed = []
    
    for v in videos:
        title = v.get("title", "")
        video_id = v.get("video_id", "")
        thumbnail = v.get("thumbnail", "")
        
        import random
        extracted_tags = [t.replace("#", "").strip() for t in title.split() if t.startswith("#")]
        
        clean_title = title
        for t in title.split():
            if t.startswith("#") or t.startswith("@"):
                clean_title = clean_title.replace(t, "")
        clean_title = clean_title.strip()
        
        tags_data = analyze_keyword(clean_title or "shorts")
        tags_list = []
        
        merged_tags = list(dict.fromkeys(extracted_tags + tags_data.get("related", [])))
        for tag in merged_tags[:6]:
            tags_list.append({
                "tag": tag,
                "score": random.randint(55, 88)
            })
            
        if len(tags_list) < 3:
            tags_list = [
                {"tag": "shorts", "score": 82},
                {"tag": "viral", "score": 75},
                {"tag": "trending", "score": 68}
            ]
            
        desc_data = generate_seo_metadata(clean_title or "shorts", "Write a short, engaging description for YouTube Shorts.")
        suggested_desc = desc_data.get("description", f"Check out this amazing short video about {title}! Don't forget to like, share and subscribe for more content.")
        
        suggested_titles = desc_data.get("titles", [])
        if not suggested_titles:
            suggested_titles = [
                f"Why You Need To Watch '{title}' Right NOW! 🔥",
                f"The Ultimate '{title}' Secret Revealed 🤫",
                f"I Tried '{title}' For 24 Hours... 😱"
            ]
            
        feed.append({
            "video_id": video_id,
            "title": title,
            "thumbnail": thumbnail,
            "suggested_tags": tags_list,
            "suggested_description": suggested_desc,
            "suggested_titles": suggested_titles
        })
        
    return feed

