"""Local clipping: ffmpeg subclip + OpenCV face-aware vertical crop.

Two stages per highlight:
  1. Cut the source video to [start, end] with ffmpeg (re-encoded, audio kept).
  2. Reframe the cut to the target aspect ratio. For 9:16 we slide a vertical
     window horizontally across the frame to keep faces centred (Haar
     cascade — same approach as the original repo, no external models).
"""
import os
import subprocess
import shutil
from typing import Dict, List, Optional, Tuple
from pathlib import Path

from ..config import LOCAL_OUTPUT_DIR
from .transcriber import _load_srt_cache, _format_srt_timestamp


BG_MUSIC_URLS = {
    "upbeat": "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-1.mp3",
    "cinematic": "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-3.mp3",
    "lofi": "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-8.mp3",
}

def _get_bg_music_path(genre: str) -> Optional[str]:
    genre = (genre or "").lower().strip()
    if genre not in BG_MUSIC_URLS:
        return None
        
    bg_music_dir = os.path.join(LOCAL_OUTPUT_DIR, "bg_music")
    os.makedirs(bg_music_dir, exist_ok=True)
    dest_path = os.path.join(bg_music_dir, f"{genre}.mp3")
    
    if os.path.exists(dest_path):
        return dest_path
        
    url = BG_MUSIC_URLS[genre]
    print(f"[bg_music] downloading {genre} background track from {url}...", flush=True)
    try:
        import urllib.request
        req = urllib.request.Request(
            url,
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        with urllib.request.urlopen(req) as response, open(dest_path, 'wb') as out_file:
            out_file.write(response.read())
        print(f"[bg_music] successfully downloaded {genre} to {dest_path}", flush=True)
        return dest_path
    except Exception as e:
        print(f"[bg_music] failed to download background music: {e}", flush=True)
        return None

def _has_audio(file_path: str) -> bool:
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", file_path
        ]
        out = subprocess.check_output(cmd).decode().strip()
        return "audio" in out
    except Exception:
        return False

_FFMPEG_FILTERS: Optional[set] = None

def _ffmpeg_has_filter(filter_name: str) -> bool:
    global _FFMPEG_FILTERS
    if _FFMPEG_FILTERS is None:
        try:
            out = subprocess.check_output(
                ["ffmpeg", "-hide_banner", "-filters"],
                stderr=subprocess.STDOUT,
            ).decode("utf-8", errors="ignore")
            filters = set()
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].startswith(("T", ".", "S", "C", "A", "V", "N", "|")):
                    filters.add(parts[1])
            _FFMPEG_FILTERS = filters
        except Exception as e:
            print(f"[ffmpeg] failed to inspect filters: {e}", flush=True)
            _FFMPEG_FILTERS = set()
    return filter_name in _FFMPEG_FILTERS

def _ratio(aspect_ratio: str) -> float:
    """Parse '9:16' → 9/16, '1:1' → 1.0."""
    try:
        w, h = aspect_ratio.split(":")
        return float(w) / float(h)
    except (ValueError, ZeroDivisionError):
        return 9.0 / 16.0


def _cut_subclip(source_path: str, start: float, end: float, out_path: str) -> str:
    """ffmpeg -ss start -t duration → re-encoded mp4 with audio."""
    duration = max(0.1, end - start)
    tmp_path = out_path + ".tmp.mp4"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", f"{start:.3f}",
        "-i", source_path,
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "fast", "-crf", "16",
        "-c:a", "aac", "-b:a", "192k",
        tmp_path,
    ]
    try:
        subprocess.run(cmd, check=True)
        shutil.move(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return out_path


def _extract_subtitles(srt_path: str, start_time: float, end_time: float, out_srt_path: str) -> bool:
    """Read a full srt file, filter lines within [start_time, end_time], shift to 0s timeline, and save."""
    if not os.path.exists(srt_path):
        return False
    try:
        data = _load_srt_cache(Path(srt_path))
        segments = data.get("segments", [])
        clip_segments = []
        for s in segments:
            s_start = float(s["start"])
            s_end = float(s["end"])
            # If the subtitle overlaps with the highlight window
            if s_start >= start_time and s_end <= end_time:
                clip_segments.append({
                    "start": s_start - start_time,
                    "end": s_end - start_time,
                    "text": s["text"]
                })
        
        if not clip_segments:
            return False
            
        lines = []
        for idx, segment in enumerate(clip_segments, start=1):
            start = _format_srt_timestamp(segment["start"])
            end = _format_srt_timestamp(segment["end"])
            text = segment["text"]
            lines.append(str(idx))
            lines.append(f"{start} --> {end}")
            lines.append(text)
            lines.append("")
            
        with open(out_srt_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return True
    except Exception as e:
        print(f"[subtitles] failed to extract subtitles: {e}", flush=True)
        return False


def _reframe_vertical(
    in_path: str,
    out_path: str,
    aspect_ratio: str,
    clip_srt_path: Optional[str] = None,
    watermark_text: Optional[str] = None,
    caption_style: Optional[str] = "standard",
    bg_music: Optional[str] = None,
) -> str:
    """Crop the cut clip to the target aspect ratio, tracking faces if possible."""
    try:
        import cv2  # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "opencv-python is required for --mode local. Install it with:\n"
            "    pip install -r requirements-local.txt"
        ) from e

    target_ratio = _ratio(aspect_ratio)
    cap = cv2.VideoCapture(in_path)
    if not cap.isOpened():
        raise RuntimeError(f"could not open {in_path}")

    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0

    # Compute the largest crop that fits inside the frame at the target ratio.
    if target_ratio < src_w / src_h:
        crop_h = src_h
        crop_w = int(crop_h * target_ratio)
    else:
        crop_w = src_w
        crop_h = int(crop_w / target_ratio)
    crop_w = max(2, crop_w - (crop_w % 2))
    crop_h = max(2, crop_h - (crop_h % 2))

    face_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")

    silent_path = out_path + ".silent.mp4"
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(silent_path, fourcc, fps, (crop_w, crop_h))

    last_center: Optional[Tuple[int, int]] = None
    target_center: Optional[Tuple[int, int]] = None
    smoothing = 0.04  # how aggressively to chase a new face position
    frame_count = 0
    # Adaptive performance: scale detection based on resolution
    if src_h >= 2160:  # 4K+
        detect_scale = 0.15
        detect_interval = 10
    elif src_h >= 1440:  # 2K
        detect_scale = 0.2
        detect_interval = 8
    else:
        detect_scale = 0.25
        detect_interval = 6

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        # Run face detection at adaptive interval based on resolution
        if frame_count % detect_interval == 0:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            # Downsample for speed
            small_gray = cv2.resize(gray, (0, 0), fx=detect_scale, fy=detect_scale)
            min_sz = max(10, int(40 * detect_scale))
            faces = face_cascade.detectMultiScale(small_gray, scaleFactor=1.1, minNeighbors=8, minSize=(min_sz, min_sz))
            if len(faces) > 0:
                # Pick the largest face
                x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
                # Scale coordinates back
                cx = int((x + w // 2) / detect_scale)
                cy = int((y + h // 2) / detect_scale)
                target_center = (cx, cy)

        # Smoothly interpolate the center towards the target center on every frame
        if target_center is not None:
            if last_center is None:
                last_center = target_center
            else:
                lx, ly = last_center
                tx, ty = target_center
                last_center = (
                    int(lx + (tx - lx) * smoothing),
                    int(ly + (ty - ly) * smoothing),
                )

        if last_center is None:
            last_center = (src_w // 2, src_h // 2)

        cx, cy = last_center
        x0 = max(0, min(src_w - crop_w, cx - crop_w // 2))
        y0 = max(0, min(src_h - crop_h, cy - crop_h // 2))
        cropped = frame[y0:y0 + crop_h, x0:x0 + crop_w]
        writer.write(cropped)
        
        frame_count += 1

    cap.release()
    writer.release()

    # Build video filters for scaling, subtitles, and watermarking
    video_filters = ["scale=1080:1920"]
    
    if clip_srt_path and os.path.exists(clip_srt_path):
        escaped_srt = clip_srt_path.replace("\\", "/").replace(":", "\\:")
        # Apply custom style parameters
        style_option = (caption_style or "standard").lower()
        if style_option == "suspense":
            style = "Alignment=2,FontSize=28,PrimaryColour=&H00FFFFFF,OutlineColour=&H000000FF,Outline=3,MarginV=60,BorderStyle=1"
        elif style_option == "minimalist":
            style = "Alignment=2,FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=1,MarginV=40"
        elif style_option == "none":
            style = None
        else: # standard
            style = "Alignment=2,FontSize=24,PrimaryColour=&H0000FFFF,OutlineColour=&H00000000,Outline=2,MarginV=60"
            
        if style:
            video_filters.append(f"subtitles='{escaped_srt}':force_style='{style}'")
        
    if watermark_text and _ffmpeg_has_filter("drawtext"):
        escaped_watermark = watermark_text.replace("'", "'\\''").replace(":", "\\:")
        font_path = "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf"
        font_filter = f":fontfile='{font_path}'" if os.path.exists(font_path) else ""
        video_filters.append(f"drawtext=text='{escaped_watermark}'{font_filter}:fontcolor=white:fontsize=28:shadowcolor=black@0.6:shadowx=2:shadowy=2:x=40:y=40")
    elif watermark_text:
        print("[ffmpeg] drawtext filter is unavailable; rendering clip without watermark.", flush=True)

    bg_music_path = _get_bg_music_path(bg_music) if bg_music else None

    # Mux audio from the cut clip back onto the silent reframed video, and re-encode to H.264 for HTML5 browser compatibility.
    if bg_music_path and os.path.exists(bg_music_path):
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", silent_path,
            "-i", in_path,
            "-i", bg_music_path,
        ]
        if video_filters:
            cmd += ["-vf", ",".join(video_filters)]
            
        if _has_audio(in_path):
            # Mix voice track (1.0 volume) and bg music track (0.12 volume)
            cmd += [
                "-filter_complex", "[1:a]volume=1.0[a1];[2:a]volume=0.12[a2];[a1][a2]amix=inputs=2:duration=first:dropout_transition=0[a]",
                "-c:v", "libx264", "-preset", "medium", "-crf", "14", "-profile:v", "high", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-map", "0:v:0", "-map", "[a]",
                "-shortest",
                out_path,
            ]
        else:
            # Just background music (0.4 volume) since original is silent
            cmd += [
                "-filter_complex", "[2:a]volume=0.4[a2]",
                "-c:v", "libx264", "-preset", "medium", "-crf", "14", "-profile:v", "high", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-map", "0:v:0", "-map", "[a2]",
                "-shortest",
                out_path,
            ]
    else:
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", silent_path,
            "-i", in_path,
        ]
        if video_filters:
            cmd += ["-vf", ",".join(video_filters)]
            
        cmd += [
            "-c:v", "libx264", "-preset", "medium", "-crf", "14", "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-map", "0:v:0", "-map", "1:a:0?",
            "-shortest",
            out_path,
        ]
    subprocess.run(cmd, check=True)
    os.remove(silent_path)
    return out_path


def crop_clip_local(
    source_path: str,
    start_time: float,
    end_time: float,
    aspect_ratio: str,
    out_path: str,
    burn_captions: bool = True,
    watermark_text: Optional[str] = None,
    caption_style: Optional[str] = "standard",
    bg_music: Optional[str] = None,
) -> str:
    """Cut + reframe one highlight, returning the local mp4 path."""
    cut_path = out_path + ".cut.mp4"
    clip_srt_path = os.path.splitext(out_path)[0] + ".srt"
    
    # Extract subtitles for the [start_time, end_time] subclip timeline
    srt_source = os.path.splitext(source_path)[0] + ".srt"
    has_subtitles = False
    if burn_captions and caption_style != "none":
        has_subtitles = _extract_subtitles(srt_source, start_time, end_time, clip_srt_path)
    
    try:
        _cut_subclip(source_path, start_time, end_time, cut_path)
        _reframe_vertical(
            cut_path,
            out_path,
            aspect_ratio,
            clip_srt_path if has_subtitles else None,
            watermark_text=watermark_text,
            caption_style=caption_style,
            bg_music=bg_music,
        )
    finally:
        if os.path.exists(cut_path):
            os.remove(cut_path)
        if has_subtitles and os.path.exists(clip_srt_path):
            os.remove(clip_srt_path)
    return out_path


def crop_highlights_local(
    source_path: str,
    highlights: List[Dict],
    aspect_ratio: str = "9:16",
    out_dir: Optional[str] = None,
    burn_captions: bool = True,
    watermark_text: Optional[str] = None,
    progress_callback: Optional[callable] = None,
    caption_style: Optional[str] = "standard",
    bg_music: Optional[str] = None,
) -> List[Dict]:
    out_dir = out_dir or LOCAL_OUTPUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    results: List[Dict] = []
    for i, h in enumerate(highlights, 1):
        out_path = os.path.join(out_dir, f"short_{i:02d}.mp4")
        print(f"[clip/local] {i}/{len(highlights)}: {h.get('title', '(untitled)')}", flush=True)
        if progress_callback:
            try:
                progress_callback(i, len(highlights), h.get('title', f"Part {i}"))
            except Exception as cb_err:
                print(f"[progress_callback] Error in callback: {cb_err}", flush=True)
        try:
            crop_clip_local(
                source_path,
                float(h["start_time"]),
                float(h["end_time"]),
                aspect_ratio,
                out_path,
                burn_captions=burn_captions,
                watermark_text=watermark_text,
                caption_style=caption_style,
                bg_music=bg_music,
            )
            results.append({**h, "clip_url": out_path})
        except Exception as e:
            print(f"[clip/local] {i} failed: {e}", flush=True)
            results.append({**h, "clip_url": None, "error": str(e)})
    return results
