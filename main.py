from flask import Flask, request, jsonify
from flask_cors import CORS
import yt_dlp
import os
import re
import urllib.request
import tempfile
import base64
import subprocess
from pathlib import Path

app = Flask(__name__)
CORS(app)

@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "ok", "service": "venture-scout-extractor"})

@app.route('/extract', methods=['POST'])
def extract():
    data = request.get_json()
    url = data.get('url', '').strip()
    use_cookies = data.get('use_cookies', False)

    if not url:
        return jsonify({"error": "URL requerida"}), 400

    platform = detect_platform(url)

    try:
        result = extract_full(url, platform, use_cookies)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e), "platform": platform}), 500


def detect_platform(url):
    if 'tiktok.com' in url: return 'tiktok'
    if 'instagram.com' in url: return 'instagram'
    if 'facebook.com' in url or 'fb.watch' in url: return 'facebook'
    if 'youtube.com' in url or 'youtu.be' in url: return 'youtube'
    if 'linkedin.com' in url: return 'linkedin'
    return 'web'


def extract_full(url, platform, use_cookies=False):
    ydl_opts = {
        'skip_download': True,
        'quiet': True,
        'no_warnings': True,
        'writesubtitles': True,
        'writeautomaticsub': True,
        'subtitleslangs': ['es', 'es-419', 'es-MX', 'en'],
    }

    # Use Chrome cookies for Facebook and private content
    if use_cookies or platform == 'facebook':
        ydl_opts['cookiesfrombrowser'] = ('chrome',)

    metadata = {}
    transcript = ""
    frames = []
    thumbnail_url = ""

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

            metadata = {
                'title': info.get('title', ''),
                'uploader': info.get('uploader', '') or info.get('channel', ''),
                'description': (info.get('description', '') or '')[:2000],
                'platform': info.get('extractor', platform),
                'duration': info.get('duration', 0),
                'view_count': info.get('view_count', 0),
                'like_count': info.get('like_count', 0),
                'comment_count': info.get('comment_count', 0),
                'upload_date': info.get('upload_date', ''),
                'tags': info.get('tags', []),
                'categories': info.get('categories', []),
            }

            # Get thumbnail
            thumbnail_url = info.get('thumbnail', '')
            thumbnails = info.get('thumbnails', [])
            if thumbnails:
                # Get best quality thumbnail
                best = max(thumbnails, key=lambda t: (t.get('width', 0) or 0) * (t.get('height', 0) or 0), default={})
                thumbnail_url = best.get('url', thumbnail_url)

            # Extract transcript from subtitles
            transcript = extract_transcript_from_info(info)

            # Extract frames if video has duration
            duration = info.get('duration', 0) or 0
            if duration > 0:
                frames = extract_frames_from_video(url, duration, ydl_opts, info)

    except Exception as e:
        metadata['error'] = str(e)
        transcript = f"[No se pudo extraer transcript: {str(e)}]"

    # Build combined text for AI analysis
    combined = build_combined_text(metadata, transcript)

    return {
        "extracted": combined,
        "metadata": metadata,
        "transcript": transcript,
        "thumbnail_url": thumbnail_url,
        "frames": frames,
        "platform": platform
    }


def extract_transcript_from_info(info):
    subtitles = info.get('subtitles', {}) or {}
    auto_subs = info.get('automatic_captions', {}) or {}
    all_subs = {**auto_subs, **subtitles}

    for lang in ['es', 'es-419', 'es-MX', 'es-US', 'en']:
        if lang in all_subs:
            sub_formats = all_subs[lang]
            for fmt in sub_formats:
                if fmt.get('ext') in ['vtt', 'json3', 'srv3']:
                    text = fetch_and_parse_subtitle(fmt)
                    if text and len(text) > 50:
                        return text

    # Fallback to description
    desc = info.get('description', '')
    if desc and len(desc) > 100:
        return f"[Descripción del video]: {desc}"

    return "[No se encontró transcripción en este video]"


def fetch_and_parse_subtitle(fmt):
    try:
        sub_url = fmt.get('url', '')
        if not sub_url:
            return ""

        req = urllib.request.Request(sub_url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as response:
            content = response.read().decode('utf-8')

        ext = fmt.get('ext', '')

        if ext == 'vtt':
            return parse_vtt(content)
        elif ext == 'json3':
            return parse_json3(content)
        else:
            # Generic cleanup
            clean = re.sub(r'<[^>]+>', '', content)
            lines = [l.strip() for l in clean.split('\n') if l.strip() and '-->' not in l]
            return ' '.join(lines[:500])

    except Exception as e:
        return ""


def parse_vtt(content):
    lines = content.split('\n')
    text_lines = []
    prev = ""
    for line in lines:
        line = line.strip()
        if not line or line.startswith('WEBVTT') or '-->' in line or line.isdigit():
            continue
        # Remove HTML tags and timestamps
        clean = re.sub(r'<[^>]+>', '', line)
        clean = re.sub(r'\d{2}:\d{2}:\d{2}', '', clean).strip()
        if clean and clean != prev:  # Deduplicate
            text_lines.append(clean)
            prev = clean
    return ' '.join(text_lines[:1000])


def parse_json3(content):
    import json
    try:
        data = json.loads(content)
        events = data.get('events', [])
        texts = []
        for event in events:
            segs = event.get('segs', [])
            for seg in segs:
                t = seg.get('utf8', '').strip()
                if t and t != '\n':
                    texts.append(t)
        return ' '.join(texts[:1000])
    except:
        return ""


def extract_frames_from_video(url, duration, base_opts, info):
    """Extract 3 key frames from video using ffmpeg"""
    frames = []

    # Try to get thumbnail variants first (faster, no download needed)
    thumbnails = info.get('thumbnails', [])
    if len(thumbnails) >= 3:
        # Pick 3 thumbnails at different quality levels as proxy for frames
        selected = []
        if len(thumbnails) >= 3:
            indices = [0, len(thumbnails)//2, len(thumbnails)-1]
            for i in indices:
                t = thumbnails[i]
                url_t = t.get('url', '')
                if url_t:
                    selected.append(url_t)
        if len(selected) >= 2:
            return selected

    # Fallback: extract single thumbnail
    thumbnail = info.get('thumbnail', '')
    if thumbnail:
        return [thumbnail]

    return frames


def build_combined_text(metadata, transcript):
    duration_str = f"{metadata.get('duration', 0)} segundos" if metadata.get('duration') else "Desconocida"
    views = f"{metadata.get('view_count', 0):,}" if metadata.get('view_count') else "N/A"
    likes = f"{metadata.get('like_count', 0):,}" if metadata.get('like_count') else "N/A"

    tags = ', '.join(metadata.get('tags', [])[:10]) if metadata.get('tags') else 'N/A'

    text = f"""=== DATOS DEL VIDEO ===
TÍTULO: {metadata.get('title', 'N/A')}
AUTOR/CANAL: {metadata.get('uploader', 'N/A')}
PLATAFORMA: {metadata.get('platform', 'N/A')}
DURACIÓN: {duration_str}
VISTAS: {views}
LIKES: {likes}
COMENTARIOS: {metadata.get('comment_count', 'N/A')}
FECHA DE PUBLICACIÓN: {metadata.get('upload_date', 'N/A')}
TAGS: {tags}

=== DESCRIPCIÓN ===
{metadata.get('description', 'Sin descripción')}

=== TRANSCRIPCIÓN DEL AUDIO ===
{transcript}
"""
    return text.strip()


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5001))
    app.run(host='0.0.0.0', port=port, debug=False)
