"""CLI entry point.

Usage:
    python main.py "https://www.youtube.com/watch?v=..." \
        --num-clips 3 --aspect-ratio 9:16
"""
import argparse
import json
import sys

import os
# Inject local folder containing ffmpeg/ffprobe binaries into system PATH
project_root = os.path.dirname(os.path.abspath(__file__))
os.environ["PATH"] = project_root + os.pathsep + os.environ["PATH"]

from shorts_generator import generate_shorts


def main() -> int:
    parser = argparse.ArgumentParser(description="AI YouTube Shorts Generator")
    parser.add_argument("url", help="YouTube URL, file:// URL, or local file path")
    parser.add_argument(
        "--mode",
        choices=["api", "local"],
        default="api",
        help="api (default, MuAPI) or local (remote URL, file://, or local path + faster-whisper + LLM provider + ffmpeg).",
    )
    parser.add_argument("--num-clips", type=int, default=3, help="How many shorts to render (default: 3)")
    parser.add_argument("--aspect-ratio", default="9:16", help="Output aspect ratio (default: 9:16)")
    parser.add_argument("--format", default="720", help="Source download resolution: 360 / 480 / 720 / 1080 (default: 720)")
    parser.add_argument("--language", default=None, help="Force Whisper language code, e.g. 'en' (default: auto-detect)")
    parser.add_argument("--output-json", default=None, help="Write the full result JSON to this path")
    parser.add_argument("--upload-youtube", action="store_true", help="Automatically upload all generated shorts to YouTube")
    parser.add_argument("--upload-instagram", action="store_true", help="Automatically upload all generated shorts to Instagram Reels")
    parser.add_argument(
        "--privacy",
        choices=["public", "private", "unlisted"],
        default="public",
        help="Privacy status of the uploaded YouTube Shorts (default: public)"
    )
    args = parser.parse_args()

    try:
        result = generate_shorts(
            youtube_url=args.url,
            num_clips=args.num_clips,
            aspect_ratio=args.aspect_ratio,
            download_format=args.format,
            language=args.language,
            mode=args.mode,
        )
    except Exception as e:
        print(f"\nFAILED: {e}", file=sys.stderr)
        return 1

    print("\n" + "=" * 72)
    print(f"Mode:          {result.get('mode', args.mode)}")
    print(f"Source video:  {result['source_video_url']}")
    print(f"Highlights:    {len(result['highlights'])} candidates → kept top {len(result['shorts'])}")
    print("=" * 72)
    for i, s in enumerate(result["shorts"], 1):
        print(f"\n#{i}  score={s.get('score')}  {s.get('start_time'):.1f}s → {s.get('end_time'):.1f}s")
        print(f"     title:  {s.get('title')}")
        print(f"     hook:   {s.get('hook_sentence')}")
        if s.get("clip_url"):
            print(f"     clip:   {s['clip_url']}")
        else:
            print(f"     clip:   FAILED ({s.get('error')})")

    if args.output_json:
        with open(args.output_json, "w") as f:
            json.dump(result, f, indent=2)
        print(f"\nFull JSON written to {args.output_json}")

    # Automate uploading to YouTube
    if args.upload_youtube:
        print("\n" + "=" * 72)
        print("Starting Automated YouTube Upload Pipeline...")
        print("=" * 72)
        from shorts_generator.uploader import upload_video_to_youtube
        for i, s in enumerate(result["shorts"], 1):
            clip_path = s.get("clip_url")
            if not clip_path:
                print(f"Skipping short #{i} because the video file was not generated successfully.")
                continue
            
            title = s.get("title", f"Short #{i}")
            hook = s.get("hook_sentence", "")
            reason = s.get("virality_reason", "")
            description = f"{hook}\n\nReason for selection:\n{reason}"
            
            print(f"\n[YouTube Uploader] Uploading clip #{i}/{len(result['shorts'])}: '{title}'")
            try:
                upload_video_to_youtube(
                    video_path=clip_path,
                    title=title,
                    description=description,
                    privacy_status=args.privacy
                )
            except Exception as e:
                print(f"[YouTube Uploader] Failed to upload short #{i}: {e}", file=sys.stderr)

    # Automate uploading to Instagram
    if args.upload_instagram:
        print("\n" + "=" * 72)
        print("Starting Automated Instagram Upload Pipeline...")
        print("=" * 72)
        from shorts_generator.instagram_uploader import upload_video_to_instagram
        for i, s in enumerate(result["shorts"], 1):
            clip_path = s.get("clip_url")
            if not clip_path:
                print(f"Skipping short #{i} because the video file was not generated successfully.")
                continue
            
            title = s.get("title", f"Short #{i}")
            hook = s.get("hook_sentence", "")
            caption = f"{title}\n\n{hook}"
            
            print(f"\n[Instagram Uploader] Uploading clip #{i}/{len(result['shorts'])}: '{title}'")
            try:
                upload_video_to_instagram(
                    video_path_or_url=clip_path,
                    caption=caption
                )
            except Exception as e:
                print(f"[Instagram Uploader] Failed to upload short #{i}: {e}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
